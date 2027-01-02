#!/usr/bin/env python3
# Dashboard Server · dibuat oleh Aboe-BZ32 (https://github.com/akhangga-trial/Dashboard-Server)
"""Pelayan kendali agent untuk dashboard. Jalan sebagai root, hanya menerima
perintah dari layanan web lewat soket lokal, dan hanya perintah di daftar OPS.

Semua baca/tulis berkas agent dilakukan sebagai user pemilik agent lewat fileop.py.
Sebelum menimpa berkas, versi lamanya disimpan di /var/lib/server-dash/versions.
"""
import hashlib
import heapq
import functools
import json
import os
import pwd
import re
import shlex
import shutil
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import installer  # noqa: E402  daftar resep pemasangan
import papan  # noqa: E402  Papan Tugas
try:
    import sambung  # noqa: E402  gateway Hermes/OpenClaw tersambung lewat alamat + token
except ImportError:  # berkas belum ikut terpasang: fitur gateway tersambung mati, sisanya tetap jalan
    class sambung:  # noqa: N801
        @staticmethod
        def split(aid):
            return None

        @staticmethod
        def all_agents(force=False):
            return []

        @staticmethod
        def init(err):
            pass

        @staticmethod
        def _off(req):
            raise Err("fitur gateway tersambung belum terpasang (sambung.py)")
        op_list = op_save = op_remove = op_test = _off

SOCK = os.environ.get("SD_SOCK", "/run/server-dash-ctl/ctl.sock")
FILEOP = "/opt/server-dash/fileop.py"
VERS = os.environ.get("SD_VERS", "/var/lib/server-dash/versions")
MAX = 256 * 1024
KEEP = 50
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,40}\.md$")

SYSTEMS = {
    "openclaw": {"user": "openclaw", "label": "OpenClaw", "card": "AGENTS.md",
                 "unit": "openclaw-gateway.service"},
    "hermes": {"user": "hermes", "label": "Hermes", "card": "SOUL.md",
               "unit": "hermes-gateway.service"},
}
# Unit: OpenClaw tambahan, masing-masing di user Linux sendiri (misalnya unit lembaga YHC).
# Didaftarkan oleh skrip pemasangan unit (root) di UNITS_FILE, contoh:
#   [{"key": "yhc", "label": "YHC", "user": "yhc", "unit": "openclaw-gateway.service"}]
# Di dashboard, agent unit tetap bersistem "openclaw" dengan id "<key>~<id asli>", sesi
# "<key>~agent:..." dan tugas terjadwal "<key>~<id>". OpenClaw pusat (user openclaw) tanpa awalan.
# Pengaturan unit lewat skrip unit (skill, membuat/mengarsipkan agent); model dan MCP boleh dari dashboard.
UNITS_FILE = os.environ.get("SD_UNITS", "/var/lib/server-dash/units.json")
UNIT_KEY_RE = re.compile(r"^[a-z][a-z0-9]{0,15}$")
UNIT_SEP = "~"
OC_PUSAT = {"key": "", "label": "Pusat", "user": "openclaw", "unit": "openclaw-gateway.service",
            "home": "/home/openclaw/.openclaw"}
_units = {"mtime": None, "list": []}


def oc_units():
    """Unit terdaftar yang valid (tanpa pusat). Dibaca ulang bila berkasnya berubah."""
    try:
        mt = os.stat(UNITS_FILE).st_mtime
    except OSError:
        _units.update(mtime=None, list=[])
        return []
    if not root_owned(UNITS_FILE):
        # Daftar unit menentukan user Linux tempat perintah dijalankan: hanya root yang boleh menulisnya.
        if _units["mtime"] != mt:
            print("%s bukan milik root atau bisa ditulis user lain; unit diabaikan" % UNITS_FILE, flush=True)
        _units.update(mtime=mt, list=[])
        return []
    if mt == _units["mtime"]:
        return _units["list"]
    out = []
    try:
        with open(UNITS_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raw = []
    for u in raw if isinstance(raw, list) else []:
        if not isinstance(u, dict):
            continue
        key, user = str(u.get("key") or ""), str(u.get("user") or "")
        unit = str(u.get("unit") or "openclaw-gateway.service")
        if not UNIT_KEY_RE.match(key) or not ID_RE.match(user) or user in ("root", "openclaw", "hermes", "claude") \
                or not re.match(r"^[a-z0-9@._-]{1,60}\.service$", unit) or any(x["key"] == key for x in out):
            continue
        try:
            home = pwd.getpwnam(user).pw_dir
        except KeyError:
            continue
        out.append({"key": key, "label": str(u.get("label") or key.upper())[:24], "user": user,
                    "unit": unit, "home": home.rstrip("/") + "/.openclaw"})
    _units.update(mtime=mt, list=out)
    return out


def oc_insts():
    return [OC_PUSAT] + oc_units()


def oc_inst(key):
    for i in oc_insts():
        if i["key"] == key:
            return i
    raise Err("unit tidak dikenal")


def oc_split(v):
    """'yhc~lead' -> ('yhc', 'lead'); 'bos' -> ('', 'bos'). Berlaku juga untuk kunci sesi dan id tugas."""
    if isinstance(v, str) and UNIT_SEP in v:
        k, _, rest = v.partition(UNIT_SEP)
        if UNIT_KEY_RE.match(k):
            return k, rest
        return None, v
    return "", v


def oc_join(key, v):
    return v if not key else key + UNIT_SEP + v


def agent_user(a):
    return a.get("user") or SYSTEMS[a["system"]]["user"]


def agent_running(a):
    if a.get("remote"):
        return sambung.running(a)
    if a["system"] == "openclaw":
        i = oc_inst(a.get("unit_key") or "")
        return unit_running(i["user"], i["unit"])
    return gateway_running(a["system"])


def unit_running(user, unit):
    try:
        uid = pwd.getpwnam(user).pw_uid
        # cgroup.events "populated 1" juga menghitung sub-cgroup: OpenClaw baru menaruh prosesnya
        # di .../openclaw-gateway.service/gateway, sehingga cgroup.procs layanan itu sendiri kosong.
        p = "/sys/fs/cgroup/user.slice/user-%d.slice/user@%d.service/app.slice/%s/cgroup.events" % (uid, uid, unit)
        with open(p) as f:
            return "populated 1" in f.read()
    except (OSError, KeyError):
        return False


def pusat_only(a, what="Pengaturan ini"):
    if a.get("unit_key"):
        raise Err("%s untuk agent unit %s diatur lewat skrip unit, tidak dari dashboard" % (what, a.get("unit_label")))


# Berkas aturan yang boleh dibuka dari dashboard. Berkas ingatan (MEMORY.md dan
# sejenisnya) sengaja tidak termasuk: agent sendiri sering menulisnya.
OC_FILES = ["AGENTS.md", "SOUL.md", "IDENTITY.md", "USER.md", "TOOLS.md", "HEARTBEAT.md"]
HERMES_FILES = ["SOUL.md"]
HERMES_DEFAULT_NAME = "Hermes"  # diganti nama agent utama ruang kerja Hermes di Pengaturan

M_START = "<!-- KARTU-PERAN:MULAI (dikelola dashboard; ubah lewat dashboard) -->"
M_START_PREFIX = "<!-- KARTU-PERAN:MULAI"
M_END = "<!-- KARTU-PERAN:SELESAI -->"
FIELDS = [("tugas", "Tugas"), ("masukan", "Masukan"), ("hasil", "Hasil"),
          ("aturan", "Aturan"), ("izin", "Minta Izin")]
IZIN_LEAD = "Sebelum melakukan hal-hal berikut, tanya pemilik dulu dan tunggu jawabannya:"
CARD_LEAD = "Bagian ini ditetapkan pemilik lewat dashboard dan wajib diikuti."

wlock = threading.Lock()

# Chat (tahap 2). Hanya OpenClaw; lewat perintah resminya, bukan lewat berkas.
# Sesi "main" adalah percakapan utama agent: untuk agent yang punya Telegram,
# itu percakapan yang sama dengan Telegram.
CHAT_KEY = os.environ.get("SD_CHAT_KEY", "main")
CHAT_MAX = 16000        # karakter per pesan
CHAT_TIMEOUT = 900      # detik menunggu satu giliran agent
CHAT_HISTORY = 60       # pesan terakhir yang ditampilkan
CHAT_TEXT_MAX = 30000   # karakter per pesan saat ditampilkan
jobs = {}               # (system, id) -> keadaan kiriman terakhir
jlock = threading.Lock()
hist_lock = threading.Lock()            # satu pembacaan riwayat pada satu waktu
send_sem = threading.BoundedSemaphore(2)  # paling banyak dua giliran bersamaan


class Err(Exception):
    pass


papan.Err = Err
sambung.init(Err)


def unit_of(aid):
    """Untuk papan: (user Linux, id asli) agent unit, atau None untuk agent pusat/tak dikenal."""
    uk, native = oc_split(aid)
    if not uk:
        return None
    try:
        return oc_inst(uk)["user"], native
    except Err:
        return None


papan.UNIT_OF = unit_of


def run_as(user, args, data=None):
    pw = pwd.getpwnam(user)
    return papan.jalankan([sys.executable, FILEOP] + args, input=data,
                          user=pw.pw_uid, group=pw.pw_gid, extra_groups=[], cwd="/",
                          env={"PATH": "/usr/bin:/bin", "HOME": pw.pw_dir}, timeout=20)


def tar_as(user, args, berkas, tulis=False, timeout=300):
    """tar sebagai pemilik foldernya (bukan root, supaya symlink buatan agent tidak membawa tulisan ke
    home user lain). Arsipnya milik root: dibuka di sini dan disambungkan lewat stdin/stdout."""
    pw = pwd.getpwnam(user)
    with open(berkas, "xb" if tulis else "rb") as f:
        return subprocess.run(["tar"] + args, stdin=subprocess.DEVNULL if tulis else f,
                              stdout=f if tulis else subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              user=pw.pw_uid, group=pw.pw_gid, extra_groups=[], cwd="/", timeout=timeout,
                              env={"PATH": "/usr/bin:/bin", "HOME": pw.pw_dir})


def rm_as(user, path):
    pw = pwd.getpwnam(user)
    subprocess.run(["rm", "-rf", "--one-file-system", "--", path], stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, user=pw.pw_uid, group=pw.pw_gid,
                   extra_groups=[], cwd="/", timeout=120, env={"PATH": "/usr/bin:/bin", "HOME": pw.pw_dir})
    return not os.path.lexists(path)


def read_file(user, path):
    r = run_as(user, ["read", path])
    if r.returncode == 3:
        return ""
    if r.returncode != 0:
        raise Err("baca gagal")
    return r.stdout.decode("utf-8", "replace")


def write_file(user, path, text):
    r = run_as(user, ["write", path], text.encode("utf-8"))
    if r.returncode != 0:
        raise Err("tulis gagal")


def lsjson(user, op, path):
    r = run_as(user, [op, path])
    try:
        return json.loads(r.stdout.decode() or "[]")
    except ValueError:
        return []


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def gateway_running(system):
    s = SYSTEMS[system]
    return unit_running(s["user"], s["unit"])


def swr(state, build, ttl, force=False, fresh=False):
    """Kembalikan data tersimpan seketika. Kalau sudah lebih tua dari ttl detik,
    segarkan di latar supaya pengguna tidak menunggu perintah CLI yang lambat
    (tiap perintah openclaw butuh 5-13 detik). force=True selalu membuat data baru;
    fresh=True menunggu sampai data tidak lebih tua dari ttl (memakai hasil penyegaran
    latar yang sedang berjalan bila ada). Data yang ditandai dirty (setelah ada
    perubahan dari dashboard) selalu dibuat ulang sebelum dikembalikan."""
    lock = state["lock"]
    if force or fresh or state["data"] is None or state["dirty"]:
        with lock:
            if (force or state["data"] is None or state["dirty"]
                    or time.time() - state["t"] > ttl):
                state["dirty"] = False
                try:
                    state["data"] = build()
                except Exception:
                    state["dirty"] = state["data"] is not None
                    raise
                state["t"] = time.time()
            return state["data"]
    if time.time() - state["t"] > ttl:
        with state["guard"]:
            if state["busy"]:
                return state["data"]
            state["busy"] = True

        def bg():
            try:
                with lock:
                    if time.time() - state["t"] > ttl:
                        state["data"] = build()
                        state["t"] = time.time()
            except Exception as e:
                print("galat penyegaran latar:", repr(e), flush=True)
            finally:
                state["busy"] = False
        threading.Thread(target=bg, daemon=True).start()
    return state["data"]


def new_state():
    return {"t": 0, "data": None, "lock": threading.Lock(), "guard": threading.Lock(), "busy": False,
            "dirty": False}


def cached(state, build, ttl, req):
    """swr untuk satu tab dashboard. Jawaban membawa age (detik) dan stale; bila stale,
    halaman menampilkan data ini dulu lalu meminta ulang dengan fresh=1."""
    d = swr(state, build, ttl, bool(req.get("refresh")), bool(req.get("fresh")))
    if d.get("errors"):
        # Data yang sebagian gagal dibaca cepat dianggap basi supaya segera dicoba lagi.
        state["t"] = min(state["t"], time.time() - ttl + 5)
    age = time.time() - state["t"]
    out = dict(d)
    out["age"], out["stale"] = int(age), age > ttl
    return out


def par(*fns):
    """Jalankan beberapa fungsi bersamaan; hasilnya [(True, nilai) | (False, galat)]."""
    res = [None] * len(fns)

    def go(i, f):
        try:
            res[i] = (True, f())
        except Exception as e:
            res[i] = (False, e)
    ts = [threading.Thread(target=go, args=(i, f), daemon=True) for i, f in enumerate(fns)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return res


# Tembolok tab: work (Kerja), sessions, cron, skills; chat per agent; log per sumber.
VIEW_TTL = {"work": 15, "sessions": 60, "cron": 60, "skills": 300, "chat": 30, "logs": 8}
vstate = {k: new_state() for k in ("work", "sessions", "cron", "skills")}
keyed_lock = threading.Lock()
keyed = {}
hm_conf = {}            # kunci config Hermes -> (waktu, nilai)
hm_conf_lock = threading.Lock()
HM_CONF_TTL = 300


def keyed_state(kind, key):
    with keyed_lock:
        return keyed.setdefault((kind, key), new_state())


def invalidate(kinds=None):
    """Tandai tembolok basi setelah perubahan; pembacaan berikutnya menunggu data baru."""
    for k, s in vstate.items():
        if kinds is None or k in kinds:
            s["dirty"] = s["data"] is not None
    with keyed_lock:
        for (k, _), s in keyed.items():
            if kinds is None or k in kinds:
                s["dirty"] = s["data"] is not None
    if kinds is None or "model" in kinds:
        with hm_conf_lock:
            hm_conf.clear()


def discover_oc(inst):
    """Agent satu OpenClaw (pusat atau unit), dari daftar resmi CLI-nya."""
    key, user = inst["key"], inst["user"]
    try:
        r = oc_cli("openclaw agents list --json", timeout=90, unit=key)
        txt = r.stdout.decode("utf-8", "replace")
        lst = json.loads(txt[txt.index("["):])
    except Exception:
        # CLI gagal sesaat: pakai daftar terakhir supaya agent tidak hilang dari dashboard.
        prev = [a for a in (astate["data"] or []) if a["system"] == "openclaw" and (a.get("unit_key") or "") == key]
        if prev:
            print("daftar agent OpenClaw %s gagal dibaca, memakai daftar terakhir" % inst["label"], flush=True)
        return prev
    out = []
    for a in lst:
        aid = str(a.get("id", ""))
        ws = str(a.get("workspace", ""))
        if not ID_RE.match(aid) or not ws.startswith(os.path.dirname(inst["home"]) + "/") or "/../" in ws:
            continue
        have = {f["name"] for f in lsjson(user, "lsmd", ws)}
        files = [n for n in OC_FILES if n in have or n == "AGENTS.md"]
        d = {
            "system": "openclaw", "id": oc_join(key, aid),
            "name": a.get("identityName") or a.get("name") or aid,
            "emoji": a.get("identityEmoji") or "",
            "model": a.get("model") or "",
            "channel": "Telegram" if a.get("bindings") else "Hanya dashboard",
            "main": bool(a.get("isDefault")) and not key,
            "workspace": ws,
            "paths": {n: os.path.join(ws, n) for n in files},
        }
        if key:
            d.update(unit_key=key, unit_label=inst["label"], user=user, oid=aid,
                     unit_main=bool(a.get("isDefault")))
        out.append(d)
    return out


def discover():
    agents = []
    insts = oc_insts()
    res = par(*[(lambda i=i: discover_oc(i)) for i in insts])
    for inst, (ok, v) in zip(insts, res):
        if ok:
            agents.extend(v)
        else:
            print("galat daftar agent %s: %r" % (inst["label"], v), flush=True)
    # Hermes: profil bawaan + profil tambahan. Dilewati bila Hermes belum dipasang.
    try:
        pwd.getpwnam("hermes")
    except KeyError:
        return agents
    base = "/home/hermes/.hermes"
    agents.append({
        "system": "hermes", "id": "default", "name": HERMES_DEFAULT_NAME, "emoji": "",
        "model": "", "channel": "Telegram", "main": True,
        "paths": {n: os.path.join(base, n) for n in HERMES_FILES},
    })
    for name in lsjson("hermes", "lsdir", base + "/profiles"):
        if ID_RE.match(name):
            agents.append({
                "system": "hermes", "id": name, "name": name, "emoji": "", "model": "",
                "channel": "Hanya dashboard", "main": False,
                "paths": {n: os.path.join(base, "profiles", name, n) for n in HERMES_FILES},
            })
    return agents


astate = new_state()


def get_agents(force=False):
    return swr(astate, discover, 60, force)


def find(req, remote=False):
    system, aid = req.get("system"), req.get("id")
    if system not in SYSTEMS or not isinstance(aid, str):
        raise Err("agent tidak dikenal")
    if sambung.split(aid):
        if not remote:
            raise Err("belum tersedia untuk agent gateway tersambung")
        return sambung.find(system, aid)
    uk, native = oc_split(aid)
    if uk is None or not ID_RE.match(native) or (uk and system != "openclaw"):
        raise Err("agent tidak dikenal")
    for a in get_agents():
        if a["system"] == system and a["id"] == aid:
            return a
    raise Err("agent tidak dikenal")


def file_path(agent, name):
    if not isinstance(name, str) or not NAME_RE.match(name) or name not in agent["paths"]:
        raise Err("berkas tidak diizinkan")
    return agent["paths"][name]


def parse_card(text):
    card = {k: "" for k, _ in FIELDS}
    i = text.find(M_START_PREFIX)
    j = text.find(M_END, i) if i >= 0 else -1
    if i < 0 or j < 0:
        return card
    titles = {t: k for k, t in FIELDS}
    cur = None
    buf = {}
    for line in text[i:j].splitlines()[1:]:
        if line.startswith("### ") and line[4:].strip() in titles:
            cur = titles[line[4:].strip()]
            buf[cur] = []
        elif cur:
            buf[cur].append(line)
    for k, lines in buf.items():
        val = "\n".join(lines).strip()
        if k == "izin" and val.startswith(IZIN_LEAD):
            val = val[len(IZIN_LEAD):].strip()
        card[k] = val
    return card


def clean_field(v):
    if not isinstance(v, str):
        raise Err("isi kartu tidak sah")
    v = v.replace("\r\n", "\n").replace("\r", "\n").strip()
    v = v.replace("<!-- KARTU-PERAN", "<!- KARTU-PERAN")
    out = []
    for line in v.split("\n"):
        # Judul tingkat 1-3 di dalam isi akan merusak batas bagian kartu.
        m = re.match(r"^(#{1,3})\s", line)
        out.append("#### " + line[len(m.group(1)):].strip() if m else line)
    return "\n".join(out)


def render_card(card):
    vals = {k: clean_field(card.get(k, "")) for k, _ in FIELDS}
    if not any(vals.values()):
        return ""
    parts = [M_START, "## Kartu Peran", "", CARD_LEAD, ""]
    for k, title in FIELDS:
        if not vals[k]:
            continue
        parts.append("### " + title)
        if k == "izin":
            parts.append(IZIN_LEAD)
        parts.append(vals[k])
        parts.append("")
    parts.append(M_END)
    return "\n".join(parts)


def apply_card(text, card):
    block = render_card(card)
    i = text.find(M_START_PREFIX)
    j = text.find(M_END, i) if i >= 0 else -1
    if i >= 0 and j >= 0:
        head, tail = text[:i], text[j + len(M_END):]
        if block:
            return head + block + tail
        return head.rstrip("\n") + "\n" + tail.lstrip("\n") if tail.strip() else head.rstrip("\n") + "\n"
    if not block:
        return text
    if not text.strip():
        return block + "\n"
    return text.rstrip("\n") + "\n\n" + block + "\n"


def vdir(agent, name):
    return os.path.join(VERS, agent["system"], agent["id"], name)


def versions(agent, name):
    try:
        return sorted((int(f[:-3]) for f in os.listdir(vdir(agent, name)) if f.endswith(".md")), reverse=True)
    except (OSError, ValueError):
        return []


def save(agent, name, new, base):
    with wlock:
        return save_locked(agent, name, new, base)


def save_locked(agent, name, new, base):
    """Seperti save, untuk pemanggil yang sudah memegang wlock."""
    if len(new.encode("utf-8")) > MAX:
        raise Err("terlalu besar")
    user = agent_user(agent)
    path = file_path(agent, name)
    old = read_file(user, path)
    if digest(old) != base:
        raise Err("conflict")
    if new == old:
        return digest(old)
    if old:
        d = vdir(agent, name)
        os.makedirs(d, mode=0o700, exist_ok=True)
        ts = int(time.time())
        while os.path.exists(os.path.join(d, "%d.md" % ts)):
            ts += 1
        with open(os.path.join(d, "%d.md" % ts), "w", encoding="utf-8") as f:
            f.write(old)
        for t in versions(agent, name)[KEEP:]:
            os.unlink(os.path.join(d, "%d.md" % t))
    write_file(user, path, new)
    print("ubah %s/%s %s: %d -> %d byte" % (agent["system"], agent["id"], name,
                                             len(old.encode()), len(new.encode())), flush=True)
    return digest(new)


def public(agent, card=None):
    d = {k: agent[k] for k in ("system", "id", "name", "emoji", "model", "channel", "main")}
    d["system_label"] = SYSTEMS[agent["system"]]["label"]
    d["running"] = agent_running(agent)
    if agent.get("unit_key"):
        d.update(unit=agent["unit_key"], unit_label=agent["unit_label"], unit_main=agent["unit_main"],
                 system_label="%s · unit %s" % (d["system_label"], agent["unit_label"]))
    if card is not None:
        d["tugas"] = card["tugas"].split("\n")[0][:200]
    return d


def op_agents(req):
    agents = get_agents(bool(req.get("refresh")))
    cards = [None] * len(agents)

    def one(i, a):
        s = SYSTEMS[a["system"]]
        try:
            cards[i] = parse_card(read_file(agent_user(a), a["paths"][s["card"]]))
        except Exception:
            cards[i] = parse_card("")
    ts = [threading.Thread(target=one, args=(i, a)) for i, a in enumerate(agents)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    out = [public(a, c) for a, c in zip(agents, cards)]
    try:
        out += [sambung.public(a) for a in sambung.all_agents(bool(req.get("refresh")))]
    except Exception as e:
        print("galat gateway tersambung:", repr(e), flush=True)
    return {"agents": out}


def op_agent_remote(a):
    d = sambung.public(a)
    fl = sambung.files(a)
    card_file = "AGENTS.md" if "AGENTS.md" in fl else ""
    text, h = sambung.file_get(a, card_file) if card_file else ("", "")
    d.update({"card": parse_card(text), "card_file": card_file, "card_hash": h, "files": fl,
              "chat": True, "manage": False})
    return d


def op_agent(req):
    a = find(req, remote=True)
    if a.get("remote"):
        return op_agent_remote(a)
    s = SYSTEMS[a["system"]]
    text = read_file(agent_user(a), a["paths"][s["card"]])
    d = public(a)
    d.update({"card": parse_card(text), "card_file": s["card"], "card_hash": digest(text),
              "files": sorted(a["paths"].keys()), "chat": a["system"] == "openclaw",
              "manage": a["system"] == "openclaw" and not a.get("unit_key")})
    if a["system"] == "openclaw" and not a.get("unit_key"):
        try:
            ent = oc_entries().get(a["id"]) or {}
            deny = [str(x) for x in ((ent.get("tools") or {}).get("deny") or [])]
            d["exec_blocked"] = any(x in ("group:runtime", "exec", "bash") for x in deny)
            d["handoff"] = handoff_info(a)
        except Exception as e:
            print("galat info agent:", repr(e), flush=True)
    return d


def oc_cli(script, data=None, timeout=60, unit=""):
    """Jalankan perintah openclaw sebagai user pemilik OpenClaw itu (pusat: openclaw; unit:
    user unitnya). `script` hanya boleh berisi teks tetap dan nilai yang sudah lolos ID_RE;
    isi pesan lewat stdin."""
    kw = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
    return papan.jalankan(["runuser", "-l", oc_inst(unit)["user"], "-c", script], timeout=timeout, **kw)


def oid(a):
    """Id asli agent OpenClaw di instance-nya (tanpa awalan unit)."""
    return a.get("oid") or a["id"]


def first_json(raw):
    txt = raw.decode("utf-8", "replace")
    return json.loads(txt[txt.index("{"):])


def chat_agent(req):
    a = find(req, remote=True)
    if a.get("remote"):
        return a
    if a["system"] != "openclaw":
        raise Err("chat untuk agent ini belum tersedia")
    if not ID_RE.match(CHAT_KEY):
        raise Err("galat di server")
    return a


def msg_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n\n".join(x.get("text", "") for x in content
                           if isinstance(x, dict) and x.get("type") == "text" and x.get("text"))
    return ""


def chat_history(a):
    if a.get("remote"):
        try:
            return sambung.chat_history(a, CHAT_KEY, CHAT_HISTORY, CHAT_TEXT_MAX)
        except Err:
            raise
        except Exception:
            raise Err("riwayat chat tidak bisa dibaca")
    params = json.dumps({"sessionKey": "agent:%s:%s" % (oid(a), CHAT_KEY), "limit": CHAT_HISTORY})
    try:
        with hist_lock:
            r = oc_cli("openclaw gateway call chat.history --json --timeout 30000 --params '%s'" % params,
                       timeout=90, unit=a.get("unit_key") or "")
        d = first_json(r.stdout)
    except Exception:
        raise Err("riwayat chat tidak bisa dibaca")
    out = []
    for m in d.get("messages") or []:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        text = msg_text(m.get("content")).strip()
        if not text:
            continue  # giliran yang hanya berisi pemakaian alat
        if len(text) > CHAT_TEXT_MAX:
            text = text[:CHAT_TEXT_MAX] + "\n\n[dipotong]"
        ts = m.get("timestamp")
        out.append({"role": role, "text": text,
                    "ts": ts / 1000.0 if isinstance(ts, (int, float)) else None})
    return {"messages": out, "more": bool(d.get("hasMore"))}


def job_public(key):
    with jlock:
        j = jobs.get(key)
        return dict(j) if j else None


def chat_worker(a, text, key):
    t0 = time.time()
    state, err = "done", ""
    if a.get("remote"):
        try:
            with send_sem:
                sambung.chat_send(a, text, CHAT_KEY, CHAT_TIMEOUT)
        except TimeoutError:
            state, err = "error", "belum selesai setelah %d menit; jawabannya akan muncul di riwayat bila selesai" % (CHAT_TIMEOUT // 60)
        except Err as e:
            state, err = "error", str(e)[:300]
        except Exception as e:
            print("galat chat tersambung:", repr(e), flush=True)
            state, err = "error", "galat di server"
        invalidate({"chat"})
        with jlock:
            jobs[key] = {"state": state, "error": err, "started": t0, "ended": time.time()}
        print("chat %s/%s: %d karakter -> %s, %d dtk" % (a["system"], a["id"], len(text), state, time.time() - t0), flush=True)
        return
    script = ('f=$(mktemp) || exit 97; cat > "$f"; '
              'openclaw agent --agent %s --session-key %s --message-file "$f" --json --timeout %d; '
              'rc=$?; rm -f "$f"; exit $rc' % (oid(a), CHAT_KEY, CHAT_TIMEOUT))
    try:
        with send_sem:
            r = oc_cli(script, text.encode("utf-8"), CHAT_TIMEOUT + 60, unit=a.get("unit_key") or "")
        try:
            d = first_json(r.stdout)
        except ValueError:
            d = {}
        if d.get("status") != "ok":
            state = "error"
            err = str(d.get("summary") or d.get("error") or "agent tidak menjawab (kode %d)" % r.returncode)[:300]
            if "abort" in err.lower():
                err = "dihentikan sebelum selesai (tombol Hentikan semua)"
    except subprocess.TimeoutExpired:
        state = "error"
        err = "belum selesai setelah %d menit; jawabannya akan muncul di riwayat bila selesai" % (CHAT_TIMEOUT // 60)
    except Exception as e:
        print("galat chat:", repr(e), flush=True)
        state, err = "error", "galat di server"
    invalidate({"chat", "work", "sessions"})
    with jlock:
        jobs[key] = {"state": state, "error": err, "started": t0, "ended": time.time()}
    print("chat %s/%s: %d karakter -> %s, %d dtk" % (a["system"], a["id"], len(text), state,
                                                     time.time() - t0), flush=True)


def op_chat(req):
    a = chat_agent(req)
    d = cached(keyed_state("chat", a["id"]), lambda: chat_history(a), VIEW_TTL["chat"], req)
    d["job"] = job_public((a["system"], a["id"]))
    d["shared"] = a["channel"] == "Telegram"
    return d


def op_chat_status(req):
    a = chat_agent(req)
    return {"job": job_public((a["system"], a["id"]))}


def op_chat_send(req):
    a = chat_agent(req)
    text = req.get("text")
    if not isinstance(text, str) or not text.strip():
        raise Err("pesan kosong")
    text = text.replace("\r\n", "\n").strip()
    if len(text) > CHAT_MAX:
        raise Err("pesan terlalu panjang (maksimal %d karakter)" % CHAT_MAX)
    if not agent_running(a):
        raise Err("agent sedang berhenti")
    key = (a["system"], a["id"])
    with jlock:
        j = jobs.get(key)
        if j and j["state"] == "running":
            raise Err("agent masih mengerjakan pesan sebelumnya")
        jobs[key] = {"state": "running", "error": "", "started": time.time(), "ended": None}
    threading.Thread(target=chat_worker, args=(a, text, key), daemon=True).start()
    return {"job": job_public(key)}


def op_file_get(req):
    a = find(req, remote=True)
    name = req.get("name")
    if a.get("remote"):
        text, h = sambung.file_get(a, name)
        return {"content": text, "hash": h, "versions": []}
    text = read_file(agent_user(a), file_path(a, name))
    return {"content": text, "hash": digest(text), "versions": versions(a, name)}


def op_file_put(req):
    a = find(req, remote=True)
    content = req.get("content")
    if not isinstance(content, str) or not isinstance(req.get("base"), str):
        raise Err("permintaan tidak sah")
    content = content.replace("\r\n", "\n")
    if a.get("remote"):
        return {"hash": sambung.file_put(a, req.get("name"), content, req["base"])}
    return {"hash": save(a, req.get("name"), content, req["base"])}


def op_card_put(req):
    a = find(req, remote=True)
    s = SYSTEMS[a["system"]]
    card = req.get("card")
    if not isinstance(card, dict) or not isinstance(req.get("base"), str):
        raise Err("permintaan tidak sah")
    if a.get("remote"):
        text, h = sambung.file_get(a, "AGENTS.md")
        if h != req["base"]:
            raise Err("conflict")
        return {"hash": sambung.file_put(a, "AGENTS.md", apply_card(text, card), h)}
    text = read_file(agent_user(a), a["paths"][s["card"]])
    if digest(text) != req["base"]:
        raise Err("conflict")
    return {"hash": save(a, s["card"], apply_card(text, card), req["base"])}


def op_version_get(req):
    a = find(req)
    name = req.get("name")
    file_path(a, name)
    try:
        ts = int(req.get("ts"))
        with open(os.path.join(vdir(a, name), "%d.md" % ts), encoding="utf-8") as f:
            return {"content": f.read()}
    except (OSError, ValueError, TypeError):
        raise Err("versi tidak ada")


# ---------- Pemakaian token dan pilihan model ----------
USAGE_DAYS = 30
USAGE_TTL = 600
ustate = new_state()
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:-]{0,80}$")
# Hermes memakai id model tanpa awalan penyedia.
HERMES_MODELS = [("claude-opus-5-5", "Opus 5.5"), ("claude-sonnet-5-5", "Sonnet 5.5"),
                 ("claude-haiku-5-5", "Haiku 5.5"), ("claude-fable-5-2", "Fable 5.2"),
                 ("gpt-6.1-sol", "ChatGPT 6.1 Sol"), ("gpt-6.1-terra", "ChatGPT 6.1 Terra"),
                 ("gpt-6-sol", "ChatGPT 6 Sol"), ("gpt-6-luna", "ChatGPT 6 Luna"),
                 ("gpt-6-astra", "ChatGPT 6 Astra"), ("gpt-5.6-sol", "ChatGPT 5.6 Sol"),
                 ("gpt-5.6-terra", "ChatGPT 5.6 Terra"), ("gpt-5.6-luna", "ChatGPT 5.6 Luna")]
# Model Gemini lewat plugin tidak resmi antigravity-oauth (menu Koneksi). Daftarnya dibaca
# dari `agy models` milik user hermes, dan hanya muncul selama plugin itu terpasang dan nyala.
GEMINI_PLUGIN = "antigravity-oauth"
AGY_BIN = "/home/hermes/.local/bin/agy"
AGY_TTL = 3600
gstate = new_state()
# Cadangan bila `agy models` belum terbaca: id yang pernah terbaca di server (30 Nov 2026).
AGY_KNOWN = {"gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-high", "gemini-4-hydrogen-medium",
             "gemini-4-hydrogen-low", "gemini-3.8-flash-high", "gemini-3.8-flash-medium",
             "gemini-3.8-flash-low", "claude-sonnet-4-6", "claude-opus-4-6-thinking", "gpt-oss-120b-medium"}


def gemini_plugin_state():
    """(terpasang, nyala) untuk plugin antigravity-oauth di Hermes."""
    inst = os.path.isfile(os.path.join(HM_HOME, "plugins", GEMINI_PLUGIN, "plugin.yaml"))
    try:
        en = (hm_conf_full().get("plugins") or {}).get("enabled") or []
    except Err:
        en = []
    return inst, inst and GEMINI_PLUGIN in en


def build_agy_models():
    r = hm_cli("timeout 60 agy models", timeout=80)
    out = []
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        parts = [x.strip() for x in line.split("\t")]
        if len(parts) == 2 and MODEL_RE.match(parts[0]):
            out.append((parts[0], "Google OAuth · " + parts[1][:60]))
    if not out:
        raise Err("daftar model agy tidak terbaca")
    return out


def agy_models():
    try:
        return list(swr(gstate, build_agy_models, AGY_TTL))
    except Exception:
        return []


def agy_ids():
    return {i for i, _ in (gstate["data"] or [])} | AGY_KNOWN


# Model gratis Nous Portal ($0 untuk akun ini), dibaca dari pemilih model dashboard Hermes
# (/api/model/options, tanda pricing.free). Kosong bila Hermes belum login ke Nous.
NOUS_TTL = 3600
nstate = new_state()


def build_nous_free():
    d = hm_api("GET", "/api/model/options", timeout=120)
    row = next((x for x in (d or {}).get("providers") or [] if str(x.get("slug")).lower() == "nous"), None)
    if not row or not row.get("authenticated"):
        return []
    if row.get("pricing_pending"):
        raise Err("harga model Nous belum terbaca")   # jangan simpan daftar kosong; dicoba lagi
    pr = row.get("pricing") or {}
    return [(m, "Nous gratis · " + m.replace(":free", "")) for m in row.get("models") or []
            if isinstance(m, str) and MODEL_RE.match(m) and (pr.get(m) or {}).get("free") is True]


def nous_free():
    try:
        return list(swr(nstate, build_nous_free, NOUS_TTL))
    except Exception:
        return []


# Model dari endpoint preset di menu Koneksi (providers.<nama> di config Hermes).
HM_PRESET_MODELS = {"longcat": [("LongCat-2.0", "LongCat 2.0 (konteks 1 juta)")],
                    "groq": [("openai/gpt-oss-120b", "Groq gratis · GPT-OSS 120B"),
                             ("openai/gpt-oss-20b", "Groq gratis · GPT-OSS 20B")]}


def preset_models():
    try:
        provs = hm_conf_full().get("providers") or {}
    except Err:
        return []
    out = [m for n, ms in HM_PRESET_MODELS.items() if isinstance(provs.get(n), dict) for m in ms]
    return out + [(m, "%s · %s" % (n, m)) for n, m in hm_custom_models(provs)]


def hm_custom_models(provs=None):
    """(nama provider, model) dari koneksi model custom Hermes yang menyala (menu Koneksi)."""
    if provs is None:
        try:
            provs = hm_conf_full().get("providers") or {}
        except Err:
            return []
    out = []
    for n, v in provs.items():
        if isinstance(n, str) and n not in HM_PRESET_MODELS and isinstance(v, dict) \
                and v.get("enabled", True) not in (False, "false"):
            out += [(n, m) for m in model_ids(v.get("models")) or model_ids([v.get("default_model")])
                    if MODEL_RE.match(m)]
    return out


# Model gratis OpenCode Zen ($0 masuk dan keluar), dibaca dari katalog publik Zen. Hanya model
# chat-completions (yang lain memakai API khusus). Kosong bila Hermes belum punya key opencode-zen.
OPENCODE_HM = "opencode-zen"
OPENCODE_TTL = 3600
ozstate = new_state()


def build_opencode_free():
    if not any(r["provider"] == OPENCODE_HM for r in hm_auth_list()):
        return []
    r = hm_cli("curl -sS -m 30 https://opencode.ai/zen/v1/models", timeout=45)
    try:
        lst = json.loads(r.stdout.decode("utf-8", "replace")).get("data") or []
    except (ValueError, AttributeError):
        raise Err("katalog OpenCode Zen tidak terbaca")
    out = []
    for m in lst:
        t = (m.get("cost") or {}).get("text") or {}
        free = (t.get("input") or {}).get("price") == 0 and (t.get("output") or {}).get("price") == 0
        mid = m.get("id")
        if free and m.get("recommended_api") == "chat-completions" and isinstance(mid, str) and MODEL_RE.match(mid):
            out.append((mid, "OpenCode gratis · " + str(m.get("name") or mid)[:60]))
    return out


def opencode_free():
    try:
        return list(swr(ozstate, build_opencode_free, OPENCODE_TTL))
    except Exception:
        return []


# Model NVIDIA NIM (build.nvidia.com), dibaca dari katalog publik NIM. Hanya model chat (embedding,
# penjaga konten, reranker, dll. dilewati). Kosong bila Hermes belum punya key nvidia.
NVIDIA_HM = "nvidia"
NVIDIA_SKIP = re.compile(r"embed|safety|guard|rerank|reward|retriev|parse|ocr|asr|tts|clip|bolt|detector|translate|pii", re.I)
# Hanya keluarga model chat umum yang layak untuk agent (katalog NIM juga memuat model khusus).
NVIDIA_KEEP = re.compile(r"kimi|glm|mistral-large|nemotron-3|minimax|step-|laguna|gemma|qwen|deepseek|gpt-oss|llama", re.I)
nvstate = new_state()


def build_nvidia_models():
    if not any(r["provider"] == NVIDIA_HM for r in hm_auth_list()):
        return []
    r = hm_cli("curl -sS -m 30 https://integrate.api.nvidia.com/v1/models", timeout=45)
    try:
        lst = json.loads(r.stdout.decode("utf-8", "replace")).get("data") or []
    except (ValueError, AttributeError):
        raise Err("katalog NVIDIA NIM tidak terbaca")
    preset = {i for ms in HM_PRESET_MODELS.values() for i, _ in ms}   # id yang sama dipegang penyedia preset
    return [(m["id"], "NVIDIA · " + m["id"]) for m in lst
            if isinstance(m.get("id"), str) and MODEL_RE.match(m["id"]) and not NVIDIA_SKIP.search(m["id"])
            and NVIDIA_KEEP.search(m["id"])
            and m["id"] not in preset]


def nvidia_models():
    try:
        return list(swr(nvstate, build_nvidia_models, OPENCODE_TTL))
    except Exception:
        return []


# Model gratis OpenRouter (akhiran :free) yang mendukung tool calling dan konteks >= 64K, dibaca
# dari katalog publik OpenRouter. Kosong bila Hermes belum punya key openrouter.
OPENROUTER_HM = "openrouter"
orstate = new_state()


def build_openrouter_free():
    if not any(r["provider"] == OPENROUTER_HM for r in hm_auth_list()):
        return []
    r = hm_cli("curl -sS -m 40 https://openrouter.ai/api/v1/models", timeout=60)
    try:
        lst = json.loads(r.stdout.decode("utf-8", "replace")).get("data") or []
    except (ValueError, AttributeError):
        raise Err("katalog OpenRouter tidak terbaca")
    out = []
    for m in lst:
        mid = m.get("id")
        if (isinstance(mid, str) and mid.endswith(":free") and MODEL_RE.match(mid)
                and "tools" in (m.get("supported_parameters") or []) and (m.get("context_length") or 0) >= 64000):
            out.append((mid, "OpenRouter gratis · " + mid.replace(":free", "")))
    return out


def openrouter_free():
    try:
        nous_ids = {i for i, _ in (nstate["data"] or [])}
        return [m for m in swr(orstate, build_openrouter_free, OPENCODE_TTL) if m[0] not in nous_ids]
    except Exception:
        return []


def hermes_models():
    """Pilihan model Flash: daftar tetap, model gratis Nous, OpenCode Zen dan OpenRouter, model
    NVIDIA NIM, endpoint preset (LongCat, Groq), dan model Gemini bila plugin OAuth Gemini nyala."""
    base = (list(HERMES_MODELS) + nous_free() + opencode_free() + openrouter_free() + nvidia_models()
            + preset_models())
    if gemini_plugin_state()[1]:
        base += agy_models()
    return base


# Penyedia ikut diganti bersama model: model agy lewat plugin OAuth Gemini, model gratis Nous
# lewat Nous Portal, gpt-* lewat langganan ChatGPT, sisanya Claude.
def hermes_provider(model):
    if model in agy_ids():
        return GEMINI_PLUGIN
    for n, ms in HM_PRESET_MODELS.items():
        if model in [i for i, _ in ms]:
            return n
    for n, m in hm_custom_models():
        if m == model:
            return n
    if model in {i for i, _ in (ozstate["data"] or [])}:
        return OPENCODE_HM
    if model in {i for i, _ in (nvstate["data"] or [])}:
        return NVIDIA_HM
    if model not in {i for i, _ in (nstate["data"] or [])} and model in {i for i, _ in (orstate["data"] or [])}:
        return OPENROUTER_HM
    if model in {i for i, _ in (nstate["data"] or [])} or ("/" in model and model.endswith(":free")):
        return "nous"
    return "openai-codex" if model.startswith("gpt-") else "anthropic"
HERMES_KEYS = {"agent": ("model.default", "Model agent ini", "model.provider"),
               "sub": ("delegation.model", "Model sub-agent yang dibuat agent ini", "delegation.provider")}
mstate = new_state()
OC_KIND = {"main": "Percakapan utama", "subagent": "Tugas dari agent lain", "cron": "Tugas terjadwal"}
HM_KIND = {"telegram": "Percakapan Telegram", "subagent": "Sub-agent buatan agent ini",
           "oneshot": "Perintah sekali jalan", "tui": "Terminal", "cli": "Terminal"}
HERMES_USAGE_PY = r'''
import json, os, sqlite3, sys, time
cut = time.time() - int(sys.argv[1]) * 86400
c = sqlite3.connect("file:%s?mode=ro" % os.path.expanduser("~/.hermes/state.db"), uri=True, timeout=10)
q = ("select coalesce(profile_name, 'default'), source, model, count(*), sum(input_tokens), "
     "sum(output_tokens), sum(cache_read_tokens), sum(cache_write_tokens) from sessions "
     "where coalesce(last_activity_at, ended_at, started_at) >= ? group by 1, 2, 3")
print(json.dumps([list(r) for r in c.execute(q, (cut,))]))
'''


def hm_cli(script, timeout=60):
    return papan.jalankan(["runuser", "-l", "hermes", "-c", script], timeout=timeout)


def tok(t):
    t = t or {}
    return {"input": int(t.get("input") or 0), "output": int(t.get("output") or 0),
            "cacheRead": int(t.get("cacheRead") or 0), "cacheWrite": int(t.get("cacheWrite") or 0),
            "total": int(t.get("totalTokens") or 0)}


def oc_usage(aid, start, end, unit=""):
    params = json.dumps({"agentId": aid, "startDate": start, "endDate": end, "limit": 1000})
    r = oc_cli("openclaw gateway call sessions.usage --json --timeout 120000 --params '%s'" % params,
               timeout=180, unit=unit)
    d = first_json(r.stdout)
    if "totals" not in d:
        raise Err("pemakaian tidak terbaca")
    ag = d.get("aggregates") or {}
    out = tok(d["totals"])
    out["models"] = [dict(tok(m.get("totals")), model=str(m.get("model")), count=int(m.get("count") or 0))
                     for m in ag.get("byModel") or [] if (m.get("totals") or {}).get("totalTokens")]
    kinds = {}
    for s in d.get("sessions") or []:
        parts = str(s.get("key", "")).split(":")
        k = OC_KIND.get(parts[2] if len(parts) > 2 else "", "Lainnya")
        e = kinds.setdefault(k, {"kind": k, "sessions": 0, "total": 0})
        e["sessions"] += 1
        e["total"] += int((s.get("usage") or {}).get("totalTokens") or 0)
    out["kinds"] = sorted(kinds.values(), key=lambda e: -e["total"])
    out["daily"] = [{"date": str(x.get("date")), "total": int(x.get("tokens") or 0)}
                    for x in ag.get("daily") or []]
    out["count_label"] = "Giliran"
    return out


def hermes_usage():
    """Pemakaian per profil Hermes, dibaca dari state.db (hanya-baca) sebagai user hermes."""
    pw = pwd.getpwnam("hermes")
    r = papan.jalankan([sys.executable, "-c", HERMES_USAGE_PY, str(USAGE_DAYS)],
                       user=pw.pw_uid, group=pw.pw_gid, extra_groups=[], cwd="/",
                       env={"PATH": "/usr/bin:/bin", "HOME": pw.pw_dir}, timeout=40)
    rows = json.loads(r.stdout.decode() or "null")
    if not isinstance(rows, list):
        raise Err("pemakaian tidak terbaca")
    out = {}
    for prof, source, model, n, i, o, cr, cw in rows:
        i, o, cr, cw = int(i or 0), int(o or 0), int(cr or 0), int(cw or 0)
        t = i + o + cr + cw
        u = out.setdefault(prof, {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0,
                                  "_m": {}, "_k": {}})
        for k, v in (("input", i), ("output", o), ("cacheRead", cr), ("cacheWrite", cw), ("total", t)):
            u[k] += v
        if t:
            m = u["_m"].setdefault(model, {"model": str(model), "count": 0, "input": 0, "output": 0,
                                           "cacheRead": 0, "cacheWrite": 0, "total": 0})
            m["count"] += int(n or 0)
            for k, v in (("input", i), ("output", o), ("cacheRead", cr), ("cacheWrite", cw), ("total", t)):
                m[k] += v
        kn = HM_KIND.get(source, str(source))
        e = u["_k"].setdefault(kn, {"kind": kn, "sessions": 0, "total": 0})
        e["sessions"] += int(n or 0)
        e["total"] += t
    for u in out.values():
        u["models"] = sorted(u.pop("_m").values(), key=lambda e: -e["total"])
        u["kinds"] = sorted(u.pop("_k").values(), key=lambda e: -e["total"])
        u["daily"] = []
        u["count_label"] = "Sesi"
    return out


def hermes_get(key):
    with hm_conf_lock:
        hit = hm_conf.get(key)
    if hit and time.time() - hit[0] < HM_CONF_TTL:
        return hit[1]
    r = hm_cli("hermes config get " + key, timeout=40)
    lines = [x.strip() for x in r.stdout.decode("utf-8", "replace").splitlines() if x.strip()]
    v = lines[-1] if lines and r.returncode == 0 else ""
    v = v if MODEL_RE.match(v) else ""
    if r.returncode == 0:
        with hm_conf_lock:
            hm_conf[key] = (time.time(), v)
    return v


def quota_lines():
    try:
        r = hm_cli("hermes usage", timeout=40)
        return [x.strip()[:200] for x in r.stdout.decode("utf-8", "replace").splitlines() if "%" in x][:4]
    except Exception:
        return []


def build_usage():
    now = time.time()
    end = time.strftime("%Y-%m-%d", time.gmtime(now))
    start = time.strftime("%Y-%m-%d", time.gmtime(now - (USAGE_DAYS - 1) * 86400))
    agents = get_agents()
    res = {}

    def one(key, fn, *args):
        try:
            res[key] = fn(*args)
        except Exception as e:
            print("galat pemakaian %s: %r" % (key, e), flush=True)
            res[key] = None

    jobs_ = [threading.Thread(target=one, args=(("openclaw", a["id"]), oc_usage, oid(a), start, end,
                                                a.get("unit_key") or ""))
             for a in agents if a["system"] == "openclaw"]
    jobs_.append(threading.Thread(target=one, args=("hermes", hermes_usage)))
    jobs_.append(threading.Thread(target=one, args=("quota", quota_lines)))
    jobs_.append(threading.Thread(target=one, args=("hmodel", hermes_get, "model.default")))
    for t in jobs_:
        t.start()
    for t in jobs_:
        t.join()
    out = []
    for a in agents:
        d = {"system": a["system"], "id": a["id"], "name": a["name"], "main": a["main"],
             "system_label": SYSTEMS[a["system"]]["label"], "model": a["model"]}
        if a.get("unit_key"):
            d.update(unit=a["unit_key"], unit_label=a["unit_label"], unit_main=a["unit_main"],
                     system_label="%s · unit %s" % (d["system_label"], a["unit_label"]))
        if a["system"] == "openclaw":
            u = res.get(("openclaw", a["id"]))
        else:
            h = res.get("hermes")
            u = None if h is None else h.get(a["id"], {"input": 0, "output": 0, "cacheRead": 0,
                                                       "cacheWrite": 0, "total": 0, "models": [],
                                                       "kinds": [], "daily": [], "count_label": "Sesi"})
            if a["id"] == "default":
                d["model"] = res.get("hmodel") or ""
        if u is None:
            d["error"] = True
        else:
            d.update(u)
        out.append(d)
    return {"ts": now, "days": USAGE_DAYS, "agents": out, "quota": res.get("quota") or []}


def op_usage(req):
    return swr(ustate, build_usage, USAGE_TTL, bool(req.get("refresh")))


def build_models(unit=""):
    try:
        d = first_json(oc_cli("openclaw models list --json", timeout=90, unit=unit).stdout)
        lst = [{"id": m["key"], "name": str(m.get("name") or m["key"])} for m in d.get("models") or []
               if m.get("available") and isinstance(m.get("key"), str) and MODEL_RE.match(m["key"])]
    except Exception:
        lst = []
    if not lst:
        raise Err("daftar model tidak terbaca")
    return lst


_unit_mstate = {}


def oc_models(unit=""):
    """Model yang tersedia untuk login instance itu (tiap unit bisa punya akun dan paket berbeda)."""
    if not unit:
        return swr(mstate, build_models, 3600)
    st = _unit_mstate.setdefault(unit, new_state())
    if mstate.get("dirty"):
        st["dirty"] = st["data"] is not None
    return swr(st, lambda: build_models(unit), 3600)


def oc_entry_model(aid, unit=""):
    """(model utama, cadangan) milik agent OpenClaw ini, dibaca langsung dari openclaw.json
    (agents.entries.<id>.model). Utama "" bila tidak tertulis di sana."""
    try:
        i = oc_inst(unit)
        c = json.loads(read_file(i["user"], i["home"] + "/openclaw.json") or "{}")
        m = ((c.get("agents") or {}).get("entries") or {}).get(aid, {}).get("model")
    except (ValueError, Err, AttributeError):
        return "", []
    if isinstance(m, str):
        return (m if MODEL_RE.match(m) else ""), []
    if not isinstance(m, dict):
        return "", []
    prim = m.get("primary") if isinstance(m.get("primary"), str) and MODEL_RE.match(m.get("primary")) else ""
    fb = m.get("fallbacks")
    return prim, ([str(x) for x in fb if isinstance(x, str)] if isinstance(fb, list) else [])


def oc_entry_fallbacks(aid, unit=""):
    """Model cadangan milik agent OpenClaw ini sendiri (agents.entries.<id>.model.fallbacks)."""
    return oc_entry_model(aid, unit)[1]


OC_FB_LABEL = {"fb1": "Model cadangan 1 (dipakai bila model utama kena limit atau gagal)",
               "fb2": "Model cadangan 2 (dipakai bila cadangan 1 juga gagal)"}


def model_targets(a):
    if a["system"] == "openclaw":
        unit = a.get("unit_key") or ""
        opts = list(oc_models(unit))
        prim, fb = oc_entry_model(oid(a), unit)
        ts = [{"target": "agent", "label": "Model utama agent ini", "current": prim or a["model"], "options": opts}]
        for i, t in enumerate(("fb1", "fb2")):
            ts.append({"target": t, "label": OC_FB_LABEL[t], "current": fb[i] if len(fb) > i else "",
                       "options": [{"id": "", "name": "Tanpa cadangan"}] + opts})
    else:
        if a["id"] != "default":
            raise Err("model profil ini belum bisa diatur dari dashboard")
        opts = [{"id": i, "name": n} for i, n in hermes_models()]
        ts = [{"target": t, "label": HERMES_KEYS[t][1], "current": hermes_get(HERMES_KEYS[t][0]),
               "options": list(opts)} for t in ("agent", "sub")]
        ts.append({"target": "fallback", "label": "Model cadangan agent ini (dipakai kalau model utama kena limit)",
                   "current": hm_fallback_model(), "options": [{"id": "", "name": "Tanpa cadangan"}] + list(opts)})
    for t in ts:
        if t["current"] and t["current"] not in [o["id"] for o in t["options"]]:
            t["options"].append({"id": t["current"], "name": t["current"]})
    return ts


def op_model(req):
    return {"targets": model_targets(find(req))}


def hm_fallback_chain():
    """Rantai cadangan agent utama Hermes (fallback_providers paling atas), dibaca langsung dari config.yaml."""
    try:
        c = yaml.safe_load(read_file("hermes", HM_CONF) or "") or {}
    except (yaml.YAMLError, Err):
        raise Err("pengaturan Hermes tidak terbaca")
    fb = c.get("fallback_providers") if isinstance(c, dict) else None
    return [f for f in fb if isinstance(f, dict)] if isinstance(fb, list) else []


def hm_fallback_model():
    chain = hm_fallback_chain()
    m = str(chain[0].get("model") or "") if chain else ""
    return m if MODEL_RE.match(m) else ""


def op_model_set(req):
    a = find(req)
    model, target = req.get("model"), req.get("target")
    if not isinstance(model, str) or not (MODEL_RE.match(model) or (target in ("fallback", "fb1", "fb2") and model == "")):
        raise Err("model tidak sah")
    cur = [t for t in model_targets(a) if t["target"] == target]
    if not cur or model not in [o["id"] for o in cur[0]["options"]]:
        raise Err("model tidak ada di daftar")
    with wlock:
        if target == "fallback":
            # Hermes membaca ulang fallback_providers dari disk pada giliran berikutnya; tidak perlu restart.
            if model and model == hermes_get("model.default"):
                raise Err("model cadangan harus berbeda dari model utama")
            chain = [{"provider": hermes_provider(model), "model": model}] if model else []
            r = hm_cli("hermes config set fallback_providers %s" % shlex.quote(json.dumps(chain)), timeout=60)
            if r.returncode == 0 and hm_fallback_model() != model:
                raise Err("pengaturan Hermes tidak berubah seperti yang diminta")
        elif a["system"] == "openclaw":
            # Bentuk objek {primary, fallbacks} supaya cadangan milik agent ini ikut tersimpan
            # (OpenClaw: agents.entries.<id>.model.fallbacks; [] = tanpa cadangan).
            unit = a.get("unit_key") or ""
            # Model utama dibaca dari berkas, bukan dari daftar agent yang bisa basi: kalau tidak,
            # mengganti cadangan sesudah mengganti model utama menulis ulang model utama yang lama.
            prim, fb = oc_entry_model(oid(a), unit)
            prim = prim or a["model"]
            if target == "agent":
                prim = model
            else:
                if model and model == prim:
                    raise Err("model cadangan harus berbeda dari model utama")
                fb = (fb + ["", ""])[:2]
                fb[0 if target == "fb1" else 1] = model
            clean = []
            for m in fb:
                if m and m != prim and m not in clean:
                    clean.append(m)
            patch = json.dumps({"agents": {"entries": {oid(a): {"model": {"primary": prim, "fallbacks": clean}}}}})
            r = oc_cli("openclaw config patch --stdin", patch.encode("utf-8"), 120, unit=unit)
        else:
            mkey, _, pkey = HERMES_KEYS[target]
            old_prov = hm_cli("hermes config get " + pkey, timeout=40).stdout.decode("utf-8", "replace").strip().splitlines()
            old_prov = old_prov[-1].strip().strip('"') if old_prov else ""
            r = hm_cli("hermes config set %s %s" % (pkey, hermes_provider(model)), timeout=60)
            if r.returncode == 0:
                r = hm_cli("hermes config set %s %s" % (mkey, model), timeout=60)
                if r.returncode != 0 and re.match(r"^[a-z0-9-]{1,40}$", old_prov):
                    hm_cli("hermes config set %s %s" % (pkey, old_prov), timeout=60)
    if r.returncode != 0:
        print("galat ganti model:", (r.stdout + r.stderr).decode("utf-8", "replace")[-300:], flush=True)
        raise Err("model gagal diganti")
    print("model %s/%s (%s): %s -> %s" % (a["system"], a["id"], target, cur[0]["current"], model), flush=True)
    if a["system"] == "openclaw":
        get_agents(True)
    return {"targets": model_targets(find(req))}


# ---------- Tahap 3: membuat, mengganti nama, mengarsipkan, memulihkan sub-agent ----------
OC_HOME = "/home/openclaw/.openclaw"
OC_CONF = OC_HOME + "/openclaw.json"
ARCH = "/var/lib/server-dash/archive/openclaw"
ARCH_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}-\d{10}$")
# Alat yang dilarang untuk sub-agent baru, kecuali pemilik mengizinkan perintah server:
# menjalankan perintah (exec, process, code_execution), perangkat tersambung, terminal
# operator, serta pengaturan gateway, plugin, dan tugas terjadwal.
SAFE_DENY = ["group:runtime", "group:nodes", "terminal", "group:automation"]
NAME_MAX = 40


def oc_conf():
    try:
        return json.loads(read_file("openclaw", OC_CONF) or "{}")
    except (ValueError, Err):
        raise Err("pengaturan OpenClaw tidak terbaca")


def oc_entries():
    return (oc_conf().get("agents") or {}).get("entries") or {}


def oc_patch(obj, what):
    r = oc_cli("openclaw config patch --stdin", json.dumps(obj).encode("utf-8"), 120)
    if r.returncode != 0:
        print("galat patch (%s):" % what, (r.stdout + r.stderr).decode("utf-8", "replace")[-300:], flush=True)
        raise Err("pengaturan OpenClaw gagal diubah")


def oc_main_id():
    for a in get_agents():
        if a["system"] == "openclaw" and a["main"]:
            return a["id"]
    raise Err("agent utama OpenClaw tidak ditemukan")


def allow_list(entries, main):
    lst = ((entries.get(main) or {}).get("subagents") or {}).get("allowAgents") or []
    return [x for x in lst if isinstance(x, str)]


def clean_name(v):
    if not isinstance(v, str):
        raise Err("nama tidak sah")
    v = " ".join("".join(c for c in v if c.isprintable()).split())
    if not v or len(v) > NAME_MAX:
        raise Err("nama harus 1 sampai %d karakter" % NAME_MAX)
    return v


def clean_emoji(v):
    if v in (None, ""):
        return ""
    if not isinstance(v, str) or len(v) > 8 or any(c.isspace() or not c.isprintable() for c in v):
        raise Err("emoji tidak sah")
    return v


def make_id(name, taken):
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30].strip("-") or "agent"
    if not base[0].isalnum():
        base = "a" + base
    aid, n = base, 2
    while aid in taken or os.path.exists("%s/workspace-%s" % (OC_HOME, aid)) \
            or os.path.exists("%s/agents/%s" % (OC_HOME, aid)):
        aid = "%s-%d" % (base, n)
        n += 1
    if not ID_RE.match(aid):
        raise Err("nama tidak bisa dijadikan id")
    return aid


def chat_busy(a):
    j = job_public((a["system"], a["id"]))
    return bool(j and j["state"] == "running")


def oc_sub(req):
    a = find(req)
    if a["system"] != "openclaw":
        raise Err("hanya untuk agent OpenClaw")
    pusat_only(a)
    return a


def op_sub_create(req):
    name = clean_name(req.get("name"))
    emoji = clean_emoji(req.get("emoji"))
    model = req.get("model")
    if not isinstance(model, str) or model not in [m["id"] for m in oc_models()]:
        raise Err("model tidak ada di daftar")
    allow_exec = req.get("exec") is True
    with wlock:
        entries = oc_entries()
        aid = make_id(name, set(entries) | {"main", "default"})
        ws = "%s/workspace-%s" % (OC_HOME, aid)
        r = oc_cli("openclaw agents add %s --non-interactive --workspace %s --model %s --json" % (aid, ws, model),
                   timeout=180)
        if aid not in oc_entries():
            print("galat buat agent:", (r.stdout + r.stderr).decode("utf-8", "replace")[-400:], flush=True)
            raise Err("agent gagal dibuat")
        ent = {"identity": {"name": name}}
        if emoji:
            ent["identity"]["emoji"] = emoji
        if not allow_exec:
            ent["tools"] = {"deny": list(SAFE_DENY)}
        oc_patch({"agents": {"entries": {aid: ent}}}, "identitas agent baru")
    print("buat openclaw/%s (%s), perintah server %s" % (aid, model, "diizinkan" if allow_exec else "dilarang"),
          flush=True)
    get_agents(True)
    return {"system": "openclaw", "id": aid}


def op_sub_rename(req):
    a = oc_sub(req)
    name = clean_name(req.get("name"))
    emoji = clean_emoji(req.get("emoji"))
    with wlock:
        oc_patch({"agents": {"entries": {a["id"]: {"identity": {"name": name, "emoji": emoji or None}}}}},
                 "ganti nama")
    print("ganti nama openclaw/%s: %s -> %s" % (a["id"], a["name"], name), flush=True)
    get_agents(True)
    return {"ok": True}


def op_sub_archive(req):
    a = oc_sub(req)
    if a["main"]:
        raise Err("agent utama tidak bisa diarsipkan")
    if chat_busy(a):
        raise Err("agent masih mengerjakan pesan dari dashboard")
    with wlock:
        entries = oc_entries()
        ent = entries.get(a["id"])
        if not isinstance(ent, dict):
            raise Err("agent tidak ada di pengaturan")
        ws = str(ent.get("workspace") or "")
        state = "%s/agents/%s" % (OC_HOME, a["id"])
        pre = OC_HOME + "/workspace-"
        if not ws.startswith(pre) or not ID_RE.match(ws[len(pre):]):
            raise Err("letak workspace agent ini tidak dikenal; arsipkan manual")
        main = oc_main_id()
        ts = int(time.time())
        d = os.path.join(ARCH, "%s-%d" % (a["id"], ts))
        os.makedirs(d, mode=0o700)
        members = [p.lstrip("/") for p in (ws, state) if os.path.exists(p)]
        r = tar_as(SYSTEMS["openclaw"]["user"], ["-C", "/", "-czf", "-"] + members, os.path.join(d, "berkas.tar.gz"), True)
        if r.returncode not in (0, 1):  # 1: berkas berubah selagi dibaca (sqlite), arsip tetap jadi
            print("galat tar: kode", r.returncode, flush=True)
            raise Err("arsip gagal dibuat; agent tidak diubah")
        meta = {"id": a["id"], "name": a["name"], "emoji": a["emoji"], "model": a["model"],
                "entry": ent, "handoff": a["id"] in allow_list(entries, main), "main": main,
                "workspace": ws, "archived": ts}
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        # Hapus lewat perintah resmi. CLI-nya kadang kehabisan waktu menunggu gateway
        # walaupun penghapusan sudah terjadi, jadi hasilnya diperiksa dari pengaturan.
        oc_cli("openclaw agents delete %s --force --json" % a["id"], timeout=180)
        for _ in range(10):
            if a["id"] not in oc_entries():
                break
            time.sleep(2)
        else:
            raise Err("agent belum terhapus; arsip berkas tetap tersimpan di server")
        lst = allow_list(oc_entries(), main)
        if a["id"] in lst:
            oc_patch({"agents": {"entries": {main: {"subagents": {"allowAgents": [x for x in lst if x != a["id"]]}}}}},
                     "cabut serah-tugas")
        # Sisa folder state dipindah ke arsip supaya id yang sama bisa dibuat atau dipulihkan lagi.
        if os.path.exists(state):
            usr = SYSTEMS["openclaw"]["user"]
            r = tar_as(usr, ["-C", "/", "-czf", "-", state.lstrip("/")], os.path.join(d, "sisa-state.tar.gz"), True)
            if r.returncode not in (0, 1) or not rm_as(usr, state):
                print("arsip openclaw/%s: sisa folder %s tidak terpindah" % (a["id"], state), flush=True)
    print("arsip openclaw/%s -> %s" % (a["id"], d), flush=True)
    get_agents(True)
    return {"archive": os.path.basename(d)}


def archives():
    out = []
    try:
        names = sorted(os.listdir(ARCH), reverse=True)
    except OSError:
        return out
    for n in names:
        if not ARCH_RE.match(n):
            continue
        try:
            with open(os.path.join(ARCH, n, "meta.json"), encoding="utf-8") as f:
                m = json.load(f)
        except (OSError, ValueError):
            continue
        if m.get("restored"):
            continue
        out.append({"key": n, "id": m.get("id"), "name": m.get("name"), "emoji": m.get("emoji") or "",
                    "model": m.get("model") or "", "archived": m.get("archived")})
    return out


def op_archives(req):
    try:
        models = oc_models()
    except Err:
        models = []
    names = {x["id"]: x["name"] for x in get_agents() if x["system"] == "openclaw" and x["main"]}
    return {"archives": archives(), "models": models, "main_name": next(iter(names.values()), "agent utama")}


def op_sub_restore(req):
    key = req.get("key")
    if not isinstance(key, str) or not ARCH_RE.match(key):
        raise Err("arsip tidak dikenal")
    d = os.path.join(ARCH, key)
    try:
        with open(os.path.join(d, "meta.json"), encoding="utf-8") as f:
            m = json.load(f)
    except (OSError, ValueError):
        raise Err("arsip tidak dikenal")
    aid, ws = m.get("id"), m.get("workspace")
    if m.get("restored"):
        raise Err("arsip ini sudah dipulihkan")
    pre = OC_HOME + "/workspace-"
    if not isinstance(aid, str) or not ID_RE.match(aid) or not isinstance(ws, str) \
            or not ws.startswith(pre) or not ID_RE.match(ws[len(pre):]):
        raise Err("arsip tidak sah")
    with wlock:
        if aid in oc_entries():
            raise Err("sudah ada agent dengan id %s" % aid)
        if os.path.exists(ws) or os.path.exists("%s/agents/%s" % (OC_HOME, aid)):
            raise Err("folder agent %s masih ada di server; pulihkan manual" % aid)
        r = tar_as(SYSTEMS["openclaw"]["user"], ["-C", "/", "-xzf", "-", ws.lstrip("/")], os.path.join(d, "berkas.tar.gz"))
        if r.returncode != 0:
            raise Err("berkas arsip gagal dibuka")
        models = [x["id"] for x in oc_models()]
        model = m.get("model") if m.get("model") in models else models[0]
        oc_cli("openclaw agents add %s --non-interactive --workspace %s --model %s --json" % (aid, ws, model),
               timeout=180)
        if aid not in oc_entries():
            raise Err("agent gagal dipulihkan; berkas workspace sudah kembali di %s" % ws)
        ent = m.get("entry") or {}
        patch = {k: ent[k] for k in ("identity", "tools", "subagents", "description") if k in ent}
        patch["model"] = model
        entries = {aid: patch}
        main = m.get("main")
        if m.get("handoff") and isinstance(main, str) and main in oc_entries():
            lst = allow_list(oc_entries(), main)
            if aid not in lst:
                entries[main] = {"subagents": {"allowAgents": lst + [aid]}}
        oc_patch({"agents": {"entries": entries}}, "pulihkan agent")
        m["restored"] = int(time.time())
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(m, f, ensure_ascii=False, indent=1)
    print("pulihkan openclaw/%s dari %s" % (aid, key), flush=True)
    get_agents(True)
    return {"system": "openclaw", "id": aid}


# ---------- Tim sub-agent Flash (Hermes) ----------
# Sub-agent Flash bukan profil Hermes, tetapi anggota tim di pengaturan Hermes
# (delegation.backend: team, plugin ~/.hermes/plugins/delegation-team). Tiap anggota
# punya model sendiri di delegation.backends.team.members.<id> dan satu skill
# skills/creative/team-<id>[-peran]/SKILL.md yang ditempel agent Hermes ke tugasnya. Daftar
# anggota juga ditulis di bagian "## Roster" skill coreshare-team.
HM_HOME = os.environ.get("SD_HERMES_HOME", "/home/hermes/.hermes")  # lain dari bawaan hanya untuk uji
HM_ENV = "" if HM_HOME == "/home/hermes/.hermes" else "HERMES_HOME=%s " % shlex.quote(HM_HOME)
HM_CONF = HM_HOME + "/config.yaml"
TEAM_KEY = "delegation.backends.team.members"
TEAM_SKILLS = HM_HOME + "/skills/creative"
TEAM_ROSTER_SKILL = "coreshare-team"
TEAM_ARCH = os.environ.get("SD_TEAM_ARCH", "/var/lib/server-dash/archive/hermes-team")
TEAM_ARCH_RE = re.compile(r"^[a-z][a-z0-9]{0,19}-\d{10}$")
MEMBER_RE = re.compile(r"^[a-z][a-z0-9]{0,19}$")
TEAM_DESC_MAX = 160
TEAM_FALLBACK_MAX = 2


def team_conf():
    """(delegation.backend, delegation.model, anggota) dibaca langsung dari config.yaml."""
    try:
        c = yaml.safe_load(read_file("hermes", HM_CONF) or "") or {}
    except (yaml.YAMLError, Err):
        raise Err("pengaturan Hermes tidak terbaca")
    d = c.get("delegation") if isinstance(c, dict) else None
    d = d if isinstance(d, dict) else {}
    m = ((d.get("backends") or {}).get("team") or {}).get("members") or {}
    m = {k: v for k, v in m.items() if isinstance(k, str) and isinstance(v, dict)} if isinstance(m, dict) else {}
    return str(d.get("backend") or "default"), str(d.get("model") or ""), m


def member_id(req):
    mid = req.get("id")
    if not isinstance(mid, str) or not MEMBER_RE.match(mid):
        raise Err("nama anggota hanya huruf kecil dan angka, 1 sampai 20 karakter, diawali huruf")
    return mid


def member_skill(mid, dirs=None):
    for n in dirs if dirs is not None else lsjson("hermes", "lsdir", TEAM_SKILLS):
        if (n == "team-" + mid or n.startswith("team-%s-" % mid)) and ID_RE.match(n):
            return n
    return None


def skill_doc(name):
    """Agent semu supaya save() (dengan riwayat versi) bisa dipakai untuk berkas skill."""
    return {"system": "hermes", "id": "skill-" + name,
            "paths": {"SKILL.md": "%s/%s/SKILL.md" % (TEAM_SKILLS, name)}}


def hm_ok(r, what):
    if r.returncode != 0:
        print("galat %s:" % what, (r.stdout + r.stderr).decode("utf-8", "replace")[-300:], flush=True)
        raise Err("pengaturan Hermes gagal diubah")


def hm_set_member(mid, spec):
    r = hm_cli(HM_ENV + "hermes config set %s.%s %s" % (TEAM_KEY, mid, shlex.quote(json.dumps(spec, ensure_ascii=False))),
               timeout=60)
    hm_ok(r, "simpan anggota tim")
    got = team_conf()[2].get(mid) or {}
    if got.get("model") != spec.get("model") or got.get("description") != spec.get("description"):
        raise Err("pengaturan Hermes tidak berubah seperti yang diminta")


def team_models(members):
    hm = hermes_models()
    ids = [i for i, _ in hm]
    opts = [{"id": i, "name": n} for i, n in hm]
    for s in members.values():
        for m in [s.get("model")] + [f.get("model") for f in s.get("fallback_providers") or [] if isinstance(f, dict)]:
            if isinstance(m, str) and MODEL_RE.match(m) and m not in ids:
                ids.append(m)
                opts.append({"id": m, "name": m})
    return opts


def clean_desc(v):
    if not isinstance(v, str):
        raise Err("peran tidak sah")
    v = " ".join("".join(c for c in v if c.isprintable()).split())
    if not v or len(v) > TEAM_DESC_MAX:
        raise Err("peran harus 1 sampai %d karakter" % TEAM_DESC_MAX)
    return v


def roster_change(add=None, remove=None):
    """Tambah baris (add) atau buang baris yang menyebut skill `remove` di bagian
    "## Roster" skill coreshare-team. Mengembalikan baris yang dibuang. Harus
    dipanggil sambil memegang wlock. Bila bagian itu tidak ada, tidak ada yang diubah."""
    doc = skill_doc(TEAM_ROSTER_SKILL)
    text = read_file("hermes", doc["paths"]["SKILL.md"])
    lines = text.split("\n")
    try:
        start = next(i for i, x in enumerate(lines) if x.strip() == "## Roster")
    except StopIteration:
        return []
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    removed = []
    if remove:
        keep = []
        for i, x in enumerate(lines):
            if start < i < end and x.startswith("- ") and ("`%s`" % remove) in x:
                removed.append(x)
            else:
                keep.append(x)
        end -= len(removed)
        lines = keep
    if add:
        items = [i for i in range(start + 1, end) if lines[i].startswith("- ")]
        at = items[-1] + 1 if items else start + 1
        lines[at:at] = list(add)
    new = "\n".join(lines)
    if new != text:
        save_locked(doc, "SKILL.md", new, digest(text))
    return removed


def team_archives():
    out = []
    try:
        names = sorted(os.listdir(TEAM_ARCH), reverse=True)
    except OSError:
        return out
    for n in names:
        if not TEAM_ARCH_RE.match(n):
            continue
        try:
            with open(os.path.join(TEAM_ARCH, n, "meta.json"), encoding="utf-8") as f:
                m = json.load(f)
        except (OSError, ValueError):
            continue
        if m.get("restored"):
            continue
        s = m.get("spec") or {}
        out.append({"key": n, "id": m.get("id"), "description": str(s.get("description") or ""),
                    "model": str(s.get("model") or ""), "archived": m.get("archived")})
    return out


def op_team(req):
    backend, dmodel, members = team_conf()
    dirs = lsjson("hermes", "lsdir", TEAM_SKILLS)
    out = []
    for mid in sorted(members):
        if not MEMBER_RE.match(mid):
            continue
        s = members[mid]
        out.append({"id": mid, "description": str(s.get("description") or ""),
                    "model": str(s.get("model") or ""), "provider": str(s.get("provider") or ""),
                    "fallback": [str(f.get("model") or "") for f in s.get("fallback_providers") or []
                                 if isinstance(f, dict)],
                    "skill": member_skill(mid, dirs)})
    return {"backend": backend, "default_model": dmodel, "members": out, "models": team_models(members),
            "archives": team_archives(), "running": gateway_running("hermes")}


def op_team_save(req):
    create = req.get("create") is True
    mid = member_id(req)
    desc = clean_desc(req.get("description"))
    model, fb = req.get("model"), req.get("fallback")
    if not isinstance(fb, list) or len(fb) > TEAM_FALLBACK_MAX or not all(isinstance(x, str) for x in fb):
        raise Err("model cadangan tidak sah")
    instr = req.get("instructions") if create else None
    if create and (not isinstance(instr, str) or len(instr.encode("utf-8")) > MAX // 2):
        raise Err("instruksi tidak sah")
    with wlock:
        backend, _, members = team_conf()
        if backend != "team":
            raise Err("Agent Hermes tidak memakai tim sub-agent (delegation.backend bukan team)")
        old = members.get(mid)
        if create and old is not None:
            raise Err("sudah ada anggota bernama %s" % mid)
        if not create and old is None:
            raise Err("anggota tidak ada di pengaturan")
        old = old or {}
        ids = [o["id"] for o in team_models(members)]
        spec = dict(old)
        if model != old.get("model"):
            if not isinstance(model, str) or model not in ids:
                raise Err("model tidak ada di daftar")
            spec["provider"], spec["model"] = hermes_provider(model), model
        prev = {f.get("model"): f for f in old.get("fallback_providers") or [] if isinstance(f, dict)}
        chain = []
        for m in fb:
            if m == spec["model"] or m in [c["model"] for c in chain]:
                continue
            if m in prev:
                chain.append(dict(prev[m]))
            elif m in ids:
                chain.append({"provider": hermes_provider(m), "model": m})
            else:
                raise Err("model cadangan tidak ada di daftar")
        if chain:
            spec["fallback_providers"] = chain
        else:
            spec.pop("fallback_providers", None)
        spec["description"] = desc
        skill = "team-" + mid
        if create:
            if member_skill(mid) or os.path.exists(os.path.join(TEAM_SKILLS, skill)):
                raise Err("folder skill %s sudah ada; pakai nama lain" % skill)
        hm_set_member(mid, spec)
        if create:
            name = mid.capitalize()
            body = instr.replace("\r\n", "\n").strip()
            text = ("---\nname: %s\ndescription: %s\n---\n# %s: %s\nKamu adalah %s, %s di tim core share.\n\n%s\n"
                    % (skill, json.dumps("Use when the main Hermes agent dispatches %s (%s)." % (name, desc), ensure_ascii=False),
                       name, desc, name, desc, body or "(Instruksi belum diisi; isi lewat dashboard.)"))
            try:
                hm_ok(hm_cli("mkdir -m 775 %s" % shlex.quote(os.path.join(TEAM_SKILLS, skill)), timeout=20),
                      "buat folder skill")
                write_file("hermes", os.path.join(TEAM_SKILLS, skill, "SKILL.md"), text)
                roster_change(add=["- **%s**: %s (skill `%s`)" % (name, desc, skill)])
            except Err:
                raise Err("anggota sudah ada di pengaturan Hermes, tetapi skill atau daftar tim gagal ditulis")
    print("%s anggota tim hermes/%s: %s" % ("buat" if create else "ubah", mid, spec.get("model")), flush=True)
    return op_team({})


def op_team_file_get(req):
    mid = member_id(req)
    if mid not in team_conf()[2]:
        raise Err("anggota tidak ada di pengaturan")
    skill = member_skill(mid)
    if not skill:
        raise Err("skill anggota ini tidak ditemukan")
    doc = skill_doc(skill)
    text = read_file("hermes", doc["paths"]["SKILL.md"])
    return {"skill": skill, "content": text, "hash": digest(text)}


def op_team_file_put(req):
    mid = member_id(req)
    content, base = req.get("content"), req.get("base")
    if not isinstance(content, str) or not isinstance(base, str):
        raise Err("permintaan tidak sah")
    skill = member_skill(mid)
    if not skill or mid not in team_conf()[2]:
        raise Err("skill anggota ini tidak ditemukan")
    return {"hash": save(skill_doc(skill), "SKILL.md", content.replace("\r\n", "\n"), base)}


def op_team_archive(req):
    mid = member_id(req)
    with wlock:
        members = team_conf()[2]
        spec = members.get(mid)
        if spec is None:
            raise Err("anggota tidak ada di pengaturan")
        skill = member_skill(mid)
        ts = int(time.time())
        d = os.path.join(TEAM_ARCH, "%s-%d" % (mid, ts))
        os.makedirs(d, mode=0o700)
        if skill:
            r = tar_as("hermes", ["-C", TEAM_SKILLS, "-czf", "-", skill], os.path.join(d, "skill.tar.gz"), True)
            if r.returncode != 0:
                print("galat tar: kode", r.returncode, flush=True)
                raise Err("arsip gagal dibuat; anggota tidak diubah")
        meta = {"id": mid, "spec": spec, "skill": skill, "archived": ts}
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        try:
            hm_ok(hm_cli(HM_ENV + "hermes config unset %s.%s" % (TEAM_KEY, mid), timeout=60), "hapus anggota tim")
            if mid in team_conf()[2]:
                raise Err("anggota belum terhapus dari pengaturan Hermes")
        except Err:
            shutil.rmtree(d, ignore_errors=True)  # anggota tetap ada; jangan tinggalkan arsip yang bisa "dipulihkan"
            raise
        try:
            meta["roster"] = roster_change(remove=skill) if skill else []
        except Err as e:
            print("galat daftar tim saat arsip:", e, flush=True)
            meta["roster"] = []
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        if skill and not rm_as("hermes", os.path.join(TEAM_SKILLS, skill)):
            print("arsip tim: folder skill %s tidak terhapus" % skill, flush=True)
    print("arsip anggota tim hermes/%s -> %s" % (mid, d), flush=True)
    return op_team({})


def op_team_restore(req):
    key = req.get("key")
    if not isinstance(key, str) or not TEAM_ARCH_RE.match(key):
        raise Err("arsip tidak dikenal")
    d = os.path.join(TEAM_ARCH, key)
    try:
        with open(os.path.join(d, "meta.json"), encoding="utf-8") as f:
            m = json.load(f)
    except (OSError, ValueError):
        raise Err("arsip tidak dikenal")
    mid, spec, skill = m.get("id"), m.get("spec"), m.get("skill")
    if m.get("restored"):
        raise Err("arsip ini sudah dipulihkan")
    if not isinstance(mid, str) or not MEMBER_RE.match(mid) or not isinstance(spec, dict) \
            or (skill is not None and (not isinstance(skill, str) or not ID_RE.match(skill))):
        raise Err("arsip tidak sah")
    with wlock:
        backend, _, members = team_conf()
        if backend != "team":
            raise Err("Agent Hermes tidak memakai tim sub-agent (delegation.backend bukan team)")
        if mid in members:
            raise Err("sudah ada anggota bernama %s" % mid)
        if skill and os.path.exists(os.path.join(TEAM_SKILLS, skill)):
            raise Err("folder skill %s masih ada; pulihkan manual" % skill)
        if skill:
            r = tar_as("hermes", ["-C", TEAM_SKILLS, "-xzf", "-", skill], os.path.join(d, "skill.tar.gz"))
            if r.returncode != 0:
                raise Err("berkas arsip gagal dibuka")
        hm_set_member(mid, spec)
        lines = [x for x in m.get("roster") or [] if isinstance(x, str) and "\n" not in x]
        if lines:
            try:
                roster_change(add=lines)
            except Err as e:
                print("galat daftar tim saat pulihkan:", e, flush=True)
        m["restored"] = int(time.time())
        with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(m, f, ensure_ascii=False, indent=1)
    print("pulihkan anggota tim hermes/%s dari %s" % (mid, key), flush=True)
    return op_team({})


# ---------- Tahap 4: serah-tugas, pekerjaan berjalan, persetujuan izin, rem ----------
HERMES_ESTOP = "/home/hermes/.hermes/ESTOP"
APPROVAL_RE = re.compile(r"^[A-Za-z0-9._:-]{1,120}$")
DECISIONS = ("allow-once", "deny")
APPROVAL_MAX = 20000
ap_lengkap = {}  # id permintaan izin -> True bila isinya tampil utuh di dashboard
STOP_ONLY = os.environ.get("SD_STOP_ONLY", "")


def handoff_info(a):
    if a["system"] != "openclaw":
        return None
    entries = oc_entries()
    main = oc_main_id()
    lst = allow_list(entries, main)
    names = {x["id"]: x["name"] for x in oc_pusat_agents()}
    if a["main"]:
        return {"main": True, "allowed": [{"id": i, "name": names.get(i, i)} for i in lst]}
    return {"main": False, "main_name": names.get(main, main), "allowed": a["id"] in lst}


def op_handoff_set(req):
    a = oc_sub(req)
    if a["main"]:
        raise Err("agent utama tidak bisa diberi tugas oleh dirinya sendiri")
    allowed = req.get("allowed")
    if not isinstance(allowed, bool):
        raise Err("permintaan tidak sah")
    with wlock:
        main = oc_main_id()
        lst = allow_list(oc_entries(), main)
        new = [x for x in lst if x != a["id"]] + ([a["id"]] if allowed else [])
        if new != lst:
            oc_patch({"agents": {"entries": {main: {"subagents": {"allowAgents": new}}}}}, "serah-tugas")
    print("serah-tugas %s -> openclaw/%s: %s" % (main, a["id"], "boleh" if allowed else "tidak"), flush=True)
    return {"handoff": handoff_info(a)}


def oc_sessions(unit=""):
    r = oc_cli("openclaw gateway call sessions.list --json --timeout 30000 --params '{\"limit\":200}'", timeout=90,
               unit=unit)
    return first_json(r.stdout).get("sessions") or []


def sess_kind(key):
    parts = key.split(":")
    return {"main": "Percakapan utama", "subagent": "Tugas dari agent lain",
            "cron": "Tugas terjadwal"}.get(parts[2] if len(parts) > 2 else "", "Lainnya")


def hermes_paused():
    try:
        txt = read_file("hermes", HERMES_ESTOP)
    except Err:
        return None
    if not txt and not os.path.exists(HERMES_ESTOP):
        return None
    reason = ""
    try:
        reason = str(json.loads(txt).get("reason") or "")
    except (ValueError, AttributeError):
        reason = txt.strip()[:200]
    return {"reason": reason[:200]}


def op_work(req):
    return cached(vstate["work"], build_work, VIEW_TTL["work"], req)


def build_work():
    out = {"running": [], "handoffs": [], "approvals": [], "errors": []}
    insts = oc_insts()
    fns = []
    for i in insts:
        fns.append(lambda k=i["key"]: oc_sessions(k))
        fns.append(lambda k=i["key"]: oc_cli("openclaw approvals pending --json", timeout=60, unit=k))
    res = par(*fns)
    week = time.time() - 7 * 86400
    all_names = {}
    for n, inst in enumerate(insts):
        key_u = inst["key"]
        (ok_s, ss), (ok_a, ap) = res[2 * n], res[2 * n + 1]
        names = oc_names(key_u)
        all_names.update({oc_join(key_u, k): v for k, v in names.items()})
        where = "OpenClaw" + (" unit " + inst["label"] if key_u else "")
        if not ok_s:
            ss = []
            out["errors"].append("Daftar sesi %s tidak terbaca." % where)
        for s in ss:
            key = str(s.get("key", ""))
            if not key.startswith("agent:"):
                continue
            aid = key.split(":")[1]
            upd = s.get("updatedAt")
            upd = upd / 1000.0 if isinstance(upd, (int, float)) else None
            row = {"key": oc_join(key_u, key), "agent": names.get(aid, aid), "agent_id": oc_join(key_u, aid),
                   "kind": sess_kind(key), "label": str(s.get("displayName") or s.get("label") or "")[:200],
                   "updated": upd, "active": bool(s.get("hasActiveRun")), "status": str(s.get("status") or "")}
            if key_u:
                row["unit_label"] = inst["label"]
            if row["active"]:
                out["running"].append(row)
            if ":subagent:" in key and upd and upd >= week:
                out["handoffs"].append(row)
        try:
            if not ok_a:
                raise ap
            for p in first_json(ap.stdout).get("approvals") or []:
                if not isinstance(p, dict) or not APPROVAL_RE.match(str(p.get("id", ""))):
                    continue
                # Pemilik harus melihat permintaan seutuhnya. Yang terlalu panjang ditandai dan hanya bisa ditolak.
                detail, cut = {}, False
                for k, v in p.items():
                    if k == "id" or v is None:
                        continue
                    v = v if isinstance(v, (str, int, float, bool)) else json.dumps(v, ensure_ascii=False, indent=1)
                    if isinstance(v, str) and len(v) > APPROVAL_MAX:
                        v, cut = v[:APPROVAL_MAX] + "\n… (terpotong)", True
                    detail[str(k)[:60]] = v
                if key_u:
                    detail["unit"] = inst["label"]
                aid_ = oc_join(key_u, str(p["id"]))
                if len(ap_lengkap) > 2000:
                    ap_lengkap.clear()
                ap_lengkap[aid_] = not cut
                out["approvals"].append({"id": aid_, "detail": detail, "cut": cut})
        except Exception:
            out["errors"].append("Daftar permintaan izin %s tidak terbaca." % where)
    out["handoffs"] = sorted(out["handoffs"], key=lambda r: -(r["updated"] or 0))[:15]
    active = {r["key"] for r in out["running"]}
    with jlock:
        for (system, aid), j in jobs.items():
            uk, native = oc_split(aid)
            if j["state"] == "running" and oc_join(uk or "", "agent:%s:%s" % (native, CHAT_KEY)) not in active:
                out["running"].append({"key": "", "agent": all_names.get(aid, aid), "agent_id": aid,
                                       "kind": "Pesan dari dashboard", "label": "", "updated": j["started"],
                                       "active": True, "status": "running"})
    out["hermes_paused"] = hermes_paused()
    out["hermes_running"] = gateway_running("hermes")
    return out


def op_approval_resolve(req):
    pid, dec = req.get("id"), req.get("decision")
    uk, native = oc_split(pid) if isinstance(pid, str) else (None, "")
    if uk is None or not APPROVAL_RE.match(native) or dec not in DECISIONS:
        raise Err("permintaan tidak sah")
    oc_inst(uk)
    if dec != "deny" and not ap_lengkap.get(pid):
        raise Err("permintaan ini tidak tampil utuh di dashboard, jadi hanya bisa ditolak (muat ulang bila baru masuk)")
    r = oc_cli("openclaw approvals resolve %s %s --json" % (native, dec), timeout=60, unit=uk)
    print("izin %s: %s (kode %d)" % (pid, dec, r.returncode), flush=True)
    if r.returncode != 0:
        raise Err("keputusan gagal dikirim; mungkin permintaannya sudah kedaluwarsa")
    return {"ok": True}


def op_stop_all(req):
    """Hentikan semua giliran yang sedang berjalan, di OpenClaw pusat dan semua unit."""
    pause = req.get("hermes") is True
    stopped, failed = [], 0
    for inst in oc_insts():
        uk = inst["key"]
        try:
            ss = oc_sessions(uk)
        except Exception:
            ss = []
            failed += 1
        for s in ss:
            key = str(s.get("key", ""))
            if not s.get("hasActiveRun"):
                continue
            if STOP_ONLY and not oc_join(uk, key).startswith(STOP_ONLY):
                continue  # hanya dipakai salinan percobaan
            params = shlex.quote(json.dumps({"key": key, "clearQueued": True}))  # kunci sesi bisa berisi karakter apa pun
            try:
                r = oc_cli("openclaw gateway call sessions.abort --json --timeout 20000 --params " + params,
                           timeout=60, unit=uk)
                d = first_json(r.stdout)
                if d.get("ok"):
                    stopped.append(oc_join(uk, key))
                else:
                    failed += 1
            except Exception:
                failed += 1
    paused = False
    if pause:
        r = hm_cli("hermes pause --reason 'Dihentikan pemilik dari dashboard server'", timeout=60)
        paused = r.returncode == 0
        if not paused:
            failed += 1
    print("HENTIKAN SEMUA: %d sesi OpenClaw dihentikan, %d gagal, Hermes dijeda: %s"
          % (len(stopped), failed, paused), flush=True)
    return {"stopped": stopped, "failed": failed, "hermes_paused": paused}


def op_hermes_resume(req):
    r = hm_cli("hermes resume", timeout=60)
    print("Hermes dilanjutkan dari dashboard (kode %d)" % r.returncode, flush=True)
    if r.returncode != 0:
        raise Err("Hermes gagal dilanjutkan")
    return {"hermes_paused": hermes_paused()}


# ---------- OpenClaw Control lewat /openclaw/ ----------
OC_BASE = "/openclaw"


def op_oc_link(req):
    """Tautan login sekali pakai (10 menit) untuk OpenClaw Control. Token gateway
    tidak ikut; yang dikirim hanya bootstrap sekali pakai di bagian # alamat.
    gatewayUrl dibuang supaya browser menyambung lewat alamat dashboard ini."""
    r = oc_cli("openclaw dashboard --no-open --json", timeout=90)
    try:
        d = first_json(r.stdout)
        url = str(d.get("browserUrl") or "")
    except Exception:
        url = ""
    base, _, frag = url.partition("#")
    if not frag or not base.rstrip("/").endswith(OC_BASE):
        print("galat tautan OpenClaw Control (kode %d)" % r.returncode, flush=True)
        raise Err("tautan OpenClaw Control tidak bisa dibuat")
    parts = [p for p in frag.split("&") if p and not p.startswith("gatewayUrl=")]
    if not all(re.match(r"^[A-Za-z0-9_]{1,40}=[A-Za-z0-9._~%-]{0,600}$", p) for p in parts):
        raise Err("tautan OpenClaw Control tidak sah")
    print("tautan sekali pakai OpenClaw Control dibuat", flush=True)
    return {"url": OC_BASE + "/#" + "&".join(parts), "expires": d.get("browserBootstrapExpiresAtMs")}


# ---------- Tahap B: Sesi, Tugas terjadwal, Log, Skills + kanal (OpenClaw + Hermes) ----------
# Hermes dibaca dan diubah lewat API dashboard Hermes sendiri (127.0.0.1:9119), dengan
# token sesi: dari berkas token yang juga dipakai web.py (Hermes 1.0 ke atas tidak menanamnya lagi
# di halaman), atau dari halamannya untuk Hermes lama. Token tidak pernah keluar dari agentd.
HM_API = os.environ.get("SD_HERMES_API", "http://127.0.0.1:9119")
HM_TOKEN_FILE = os.environ.get("SD_HERMES_TOKEN", "/etc/server-dash-hermes-token")
hm_tok = {"v": None, "t": 0}
hm_tok_lock = threading.Lock()
TZ = "Asia/Jakarta"
TZ_OFF = "+07:00"
OC_KEY_RE = re.compile(r"^agent:[a-z0-9][a-z0-9_-]{0,40}:[A-Za-z0-9:._-]{1,200}$")
HM_SID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
JOB_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
SKILL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
SCHED_RE = {"cron": re.compile(r"^[0-9A-Za-z*/,?#-]+( [0-9A-Za-z*/,?#-]+){4,5}$"),
            "every": re.compile(r"^[1-9][0-9]{0,3}[mhd]$"),
            "at": re.compile(r"^20[0-9]{2}-[01][0-9]-[0-3][0-9]T[0-2][0-9]:[0-5][0-9]$")}
JOB_MSG_MAX = 8000
LOG_SOURCES = {"openclaw": "OpenClaw gateway", "hermes-agent": "Hermes agent",
               "hermes-errors": "Hermes galat", "hermes-gateway": "Hermes gateway",
               "dashboard": "Dashboard server"}
LOG_MSG_MAX = 2000


def hm_token(force=False):
    with hm_tok_lock:
        if force or not hm_tok["v"] or time.time() - hm_tok["t"] > 600:
            import urllib.request
            try:
                with open(HM_TOKEN_FILE, encoding="utf-8") as f:
                    v = f.read(4096).strip()
            except (OSError, UnicodeDecodeError):
                v = ""
            if v:
                hm_tok["v"], hm_tok["t"] = v, time.time()
                return v
            try:
                with urllib.request.urlopen(HM_API + "/", timeout=15) as r:
                    html = r.read(2 * 1024 * 1024).decode("utf-8", "replace")
            except Exception:
                raise Err("Dashboard Hermes tidak menjawab (layanan hermes-dashboard)")
            m = re.search(r'__HERMES_SESSION_TOKEN__\s*=\s*"([^"]{10,200})"', html)
            if not m:
                raise Err("Dashboard Hermes tidak bisa dipakai dari sini")
            hm_tok["v"], hm_tok["t"] = m.group(1), time.time()
        return hm_tok["v"]


def hm_api(method, path, body=None, timeout=40, retry=True):
    import urllib.error
    import urllib.request
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(HM_API + path, data=data, method=method)
    req.add_header("X-Hermes-Session-Token", hm_token())
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(8 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        if e.code == 401 and retry:
            hm_token(True)
            return hm_api(method, path, body, timeout, False)
        try:
            detail = json.loads(e.read(65536).decode("utf-8", "replace")).get("detail")
        except Exception:
            detail = None
        print("galat API Hermes %s %s: %d %s" % (method, path.split("?")[0], e.code, str(detail)[:200]), flush=True)
        raise Err("Hermes menolak: %s" % (str(detail)[:200] if isinstance(detail, str) else "kode %d" % e.code))
    except Err:
        raise
    except Exception:
        raise Err("Dashboard Hermes tidak menjawab (layanan hermes-dashboard)")
    return json.loads(raw.decode("utf-8") or "null")


def q(v):
    import shlex
    return shlex.quote(v)


def oc_json(script, timeout=90, unit=""):
    r = oc_cli(script, timeout=timeout, unit=unit)
    try:
        return first_json(r.stdout)
    except ValueError:
        print("galat OpenClaw:", (r.stdout + r.stderr).decode("utf-8", "replace")[-300:], flush=True)
        raise Err("OpenClaw tidak menjawab")


def oc_names(unit=""):
    """{id asli: nama} agent satu OpenClaw (pusat bila unit kosong)."""
    return {oid(x): x["name"] for x in get_agents()
            if x["system"] == "openclaw" and (x.get("unit_key") or "") == unit}


def oc_pusat_agents():
    return [a for a in get_agents() if a["system"] == "openclaw" and not a.get("unit_key")]


def owner_chat():
    """Id Telegram pemilik (bukan rahasia): dari pengaturan root (SD_TG_CHAT). Hanya bila itu kosong, dari
    allowFrom OpenClaw, yang bisa diubah agent-nya."""
    if re.match(r"^[0-9]{3,20}$", papan.TG_CHAT):
        return papan.TG_CHAT
    try:
        lst = ((oc_conf().get("channels") or {}).get("telegram") or {}).get("allowFrom") or []
    except Err:
        return None
    lst = [str(x) for x in lst]
    return lst[0] if len(lst) == 1 and re.match(r"^[0-9]{3,20}$", lst[0]) else None


def ms(v):
    return v / 1000.0 if isinstance(v, (int, float)) else None


def iso_ts(v):
    if not isinstance(v, str) or not v:
        return None
    from datetime import datetime
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# --- Sesi ---
def oc_session_rows(unit=""):
    d = oc_json("openclaw gateway call sessions.list --json --timeout 60000 --params "
                "'{\"limit\":300,\"archived\":\"all\",\"includeDerivedTitles\":true}'", 120, unit=unit)
    if d.get("ok") is False:
        raise Err("daftar sesi OpenClaw tidak terbaca")
    names = oc_names(unit)
    label = oc_inst(unit)["label"] if unit else ""
    out = []
    for s in d.get("sessions") or []:
        key = str(s.get("key", ""))
        if not OC_KEY_RE.match(key):
            continue
        aid = key.split(":")[1]
        main = key == "agent:%s:main" % aid
        active = bool(s.get("hasActiveRun"))
        title = s.get("label") or s.get("displayName") or s.get("derivedTitle") or s.get("title") or ""
        out.append({"system": "openclaw", "id": oc_join(unit, key), "agent": names.get(aid, aid), "kind": sess_kind(key),
                    "unit_label": label,
                    "title": str(title)[:200], "updated": ms(s.get("updatedAt")),
                    "count": s.get("totalTokens"), "count_label": "token",
                    "archived": bool(s.get("archived") or s.get("archivedAt")),
                    "active": active, "protected": main,
                    "why": "Percakapan utama %s" % names.get(aid, aid) if main else "",
                    "_sid": str(s.get("sessionId") or "")})
    return out


HM_SRC = {"telegram": "Telegram", "tui": "Terminal (chat dashboard)", "cli": "Terminal", "oneshot": "Sekali jalan",
          "cron": "Tugas terjadwal", "subagent": "Sub-agent", "api": "API"}


def hm_session_rows():
    d = hm_api("GET", "/api/sessions?limit=100&offset=0&order=recent&archived=include")
    out = []
    for s in d.get("sessions") or []:
        sid = str(s.get("id", ""))
        if not HM_SID_RE.match(sid):
            continue
        src = str(s.get("source") or "")
        live_tg = src == "telegram" and not s.get("ended_at")
        out.append({"system": "hermes", "id": sid, "agent": HERMES_DEFAULT_NAME if (s.get("profile") or "default") == "default"
                    else str(s.get("profile")), "kind": HM_SRC.get(src, src or "Lainnya"),
                    "title": str(s.get("title") or s.get("preview") or "")[:200],
                    "updated": s.get("last_active") if isinstance(s.get("last_active"), (int, float)) else None,
                    "count": s.get("message_count"), "count_label": "pesan",
                    "archived": bool(s.get("archived")), "active": bool(s.get("is_active")),
                    "protected": live_tg, "why": "Percakapan Telegram %s yang sedang dipakai" % HERMES_DEFAULT_NAME if live_tg else "",
                    "_rev": s.get("runtime_revision"), "_gen": s.get("runtime_generation")})
    return out


def strip_private(rows):
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]


def op_sessions(req):
    return cached(vstate["sessions"], build_sessions, VIEW_TTL["sessions"], req)


def build_sessions():
    out, errors = [], []
    insts = oc_insts()
    labels = ["OpenClaw" + (" unit " + i["label"] if i["key"] else "") for i in insts] + ["Hermes"]
    fns = [(lambda k=i["key"]: oc_session_rows(k)) for i in insts] + [hm_session_rows]
    for label, (ok, v) in zip(labels, par(*fns)):
        if ok:
            out += v
        else:
            e = v
            print("galat sesi %s: %r" % (label, e), flush=True)
            errors.append("Sesi %s tidak terbaca%s." % (label, ": " + str(e) if isinstance(e, Err) else ""))
    out.sort(key=lambda r: -(r["updated"] or 0))
    return {"sessions": strip_private(out), "errors": errors}


def op_session_archive(req):
    system, sid, arch = req.get("system"), req.get("id"), req.get("archived")
    if system not in SYSTEMS or not isinstance(sid, str) or not isinstance(arch, bool):
        raise Err("permintaan tidak sah")
    uk, native = oc_split(sid)
    if uk is None or (uk and system != "openclaw"):
        raise Err("permintaan tidak sah")
    rows = oc_session_rows(uk) if system == "openclaw" else hm_session_rows()
    row = next((r for r in rows if r["id"] == sid), None)
    if not row:
        raise Err("sesi tidak ditemukan")
    if arch and row["protected"]:
        raise Err("sesi ini dilindungi: " + row["why"])
    if arch and row["active"]:
        raise Err("sesi ini sedang berjalan; tunggu sampai selesai")
    if system == "openclaw":
        if not OC_KEY_RE.match(native):
            raise Err("permintaan tidak sah")
        p = {"key": native, "archived": arch}
        if re.match(r"^[A-Za-z0-9_.:-]{1,120}$", row["_sid"]):
            p["expectedSessionId"] = row["_sid"]
        d = oc_json("openclaw gateway call sessions.patch --json --timeout 30000 --params '%s'" % json.dumps(p), 90,
                    unit=uk)
        if not d.get("ok"):
            print("galat arsip sesi:", json.dumps(d)[:300], flush=True)
            raise Err("OpenClaw menolak mengubah sesi ini")
    else:
        if not HM_SID_RE.match(sid):
            raise Err("permintaan tidak sah")
        import uuid
        body = {"archived": arch, "request_id": uuid.uuid4().hex}
        for k, f in (("expected_revision", "_rev"), ("expected_generation", "_gen")):
            if isinstance(row[f], int):
                body[k] = row[f]
        hm_api("PATCH", "/api/sessions/" + sid, body)
    print("sesi %s %s: %s" % (system, sid, "diarsipkan" if arch else "dikembalikan"), flush=True)
    return {"ok": True}


# --- Tugas terjadwal ---
def oc_sched_text(s):
    k = s.get("kind")
    if k == "cron":
        return {"kind": "cron", "value": str(s.get("expr") or ""), "tz": str(s.get("tz") or "")}
    if k == "every":
        v = s.get("every") or s.get("duration")
        if not v and isinstance(s.get("everyMs"), (int, float)):
            m = int(s["everyMs"] // 60000)
            v = "%dd" % (m // 1440) if m % 1440 == 0 else "%dh" % (m // 60) if m % 60 == 0 else "%dm" % m
        return {"kind": "every", "value": str(v or ""), "tz": ""}
    if k == "at":
        return {"kind": "at", "value": str(s.get("at") or ""), "tz": ""}
    return {"kind": str(k or ""), "value": json.dumps(s)[:120], "tz": ""}


def oc_jobs(unit=""):
    d = oc_json("openclaw cron list --all --json", 90, unit=unit)
    names = oc_names(unit)
    label = oc_inst(unit)["label"] if unit else ""
    out = []
    for j in d.get("jobs") or []:
        jid = str(j.get("id", ""))
        if not JOB_RE.match(jid):
            continue
        st = j.get("state") or {}
        pay = j.get("payload") or {}
        dl = j.get("delivery") or {}
        managed = str(j.get("description") or "").startswith("[managed-by=")
        aid = str(j.get("effectiveAgentId") or j.get("agentId") or "")
        out.append({"system": "openclaw", "id": oc_join(unit, jid), "agent": names.get(aid, aid),
                    "agent_id": oc_join(unit, aid), "unit_label": label, "_jid": jid,
                    "name": str(j.get("displayName") or j.get("name") or jid)[:200],
                    "description": str(j.get("description") or "")[:500],
                    "schedule": oc_sched_text(j.get("schedule") or {}),
                    "kind": "Pesan ke agent" if pay.get("kind") == "agentTurn" else "Perintah/skrip (%s)" % pay.get("kind"),
                    "message": str(pay.get("message") or "")[:JOB_MSG_MAX] if pay.get("kind") == "agentTurn" else "",
                    "deliver": "telegram" if dl.get("mode") == "announce" and dl.get("channel") == "telegram" else
                               ("none" if dl.get("mode") in (None, "none") else str(dl.get("mode"))),
                    "enabled": bool(j.get("enabled")), "status": str(j.get("status") or ""),
                    "last_run": ms(st.get("lastRunAtMs")), "last_status": str(st.get("lastRunStatus") or ""),
                    "next_run": ms(j.get("nextRunAtMs") or st.get("nextRunAtMs")),
                    "editable": pay.get("kind") == "agentTurn" and not managed,
                    "deletable": not managed, "managed": managed,
                    "once_delete": bool(j.get("deleteAfterRun"))})
    return out


def hm_jobs():
    lst = hm_api("GET", "/api/cron/jobs?profile=default")
    out = []
    for j in lst if isinstance(lst, list) else []:
        jid = str(j.get("id", ""))
        if not JOB_RE.match(jid):
            continue
        s = j.get("schedule") or {}
        k = s.get("kind")
        if k == "cron":
            sch = {"kind": "cron", "value": str(s.get("expr") or ""), "tz": str(j.get("timezone") or "")}
        elif k == "once":
            sch = {"kind": "at", "value": str(s.get("run_at") or ""), "tz": ""}
        elif k == "interval":
            m = int(s.get("minutes") or 0)
            sch = {"kind": "every", "value": "%dd" % (m // 1440) if m and m % 1440 == 0 else "%dh" % (m // 60) if m and m % 60 == 0 else "%dm" % m, "tz": ""}
        else:
            sch = {"kind": str(k or ""), "value": str(j.get("schedule_display") or ""), "tz": ""}
        sch["display"] = str(j.get("schedule_display") or "")
        dv = str(j.get("deliver") or "")
        no_agent = bool(j.get("no_agent"))
        out.append({"system": "hermes", "id": jid, "agent": HERMES_DEFAULT_NAME, "agent_id": "default",
                    "name": str(j.get("name") or jid)[:200], "description": "",
                    "schedule": sch,
                    "kind": "Skrip %s (hasilnya dikirim apa adanya)" % j.get("script") if no_agent else
                            ("Pesan ke agent" + (" + skrip %s" % j.get("script") if j.get("script") else "")),
                    "message": "" if no_agent else str(j.get("prompt") or "")[:JOB_MSG_MAX],
                    "deliver": "telegram" if dv.startswith("telegram") or (dv == "origin" and (j.get("origin") or {}).get("platform") == "telegram")
                               else ("none" if dv in ("local", "") else dv),
                    "enabled": bool(j.get("enabled")) and j.get("state") != "paused",
                    "status": str(j.get("state") or ""), "last_run": iso_ts(j.get("last_run_at")),
                    "last_status": str(j.get("last_status") or ""), "next_run": iso_ts(j.get("next_run_at")),
                    "editable": True, "prompt_editable": not no_agent, "deletable": True, "managed": False,
                    "once_delete": False, "error": str(j.get("last_error") or "")[:300]})
    return out


def op_cron(req):
    return cached(vstate["cron"], build_cron, VIEW_TTL["cron"], req)


def build_cron():
    jobs, errors = [], []
    insts = oc_insts()
    labels = ["OpenClaw" + (" unit " + i["label"] if i["key"] else "") for i in insts] + ["Hermes"]
    fns = [(lambda k=i["key"]: oc_jobs(k)) for i in insts] + [hm_jobs]
    for label, (ok, v) in zip(labels, par(*fns)):
        if ok:
            jobs += strip_private(v)
        else:
            e = v
            print("galat tugas terjadwal %s: %r" % (label, e), flush=True)
            errors.append("Tugas terjadwal %s tidak terbaca%s." % (label, ": " + str(e) if isinstance(e, Err) else ""))
    agents = [{"system": a["system"], "id": a["id"], "name": a["name"], "unit_label": a.get("unit_label") or ""}
              for a in get_agents() if a["system"] == "openclaw" or a["id"] == "default"]
    return {"jobs": jobs, "errors": errors, "agents": agents, "telegram": owner_chat() or "", "tz": TZ}


def find_job(system, jid):
    if system not in SYSTEMS or not isinstance(jid, str):
        raise Err("permintaan tidak sah")
    uk, native = oc_split(jid)
    if uk is None or not JOB_RE.match(native) or (uk and system != "openclaw"):
        raise Err("permintaan tidak sah")
    j = next((x for x in (oc_jobs(uk) if system == "openclaw" else hm_jobs()) if x["id"] == jid), None)
    if not j:
        raise Err("tugas tidak ditemukan")
    return j


def op_cron_action(req):
    system, act = req.get("system"), req.get("action")
    if act not in ("run", "enable", "disable", "delete"):
        raise Err("permintaan tidak sah")
    j = find_job(system, req.get("id"))
    jid = j.get("_jid") or j["id"]
    uk = oc_split(j["id"])[0] if system == "openclaw" else ""
    if act == "delete" and not j["deletable"]:
        raise Err("tugas ini dikelola plugin OpenClaw dan tidak bisa dihapus dari sini; matikan saja")
    with wlock:
        if system == "openclaw":
            cmd = {"run": "run", "enable": "enable", "disable": "disable", "delete": "rm"}[act]
            r = oc_cli("openclaw cron %s %s --json" % (cmd, jid), timeout=90, unit=uk)
            if r.returncode != 0:
                print("galat cron %s:" % cmd, (r.stdout + r.stderr).decode("utf-8", "replace")[-300:], flush=True)
                raise Err("OpenClaw menolak permintaan ini")
        elif act == "run":
            r = hm_cli("hermes cron run %s" % jid, timeout=60)
            if r.returncode != 0:
                print("galat hermes cron run:", (r.stdout + r.stderr).decode("utf-8", "replace")[-300:], flush=True)
                raise Err("Hermes menolak permintaan ini")
        elif act == "delete":
            hm_api("DELETE", "/api/cron/jobs/%s?profile=default" % jid)
        else:
            hm_api("POST", "/api/cron/jobs/%s/%s?profile=default" % (jid, "resume" if act == "enable" else "pause"))
    print("tugas terjadwal %s/%s (%s): %s" % (system, jid, j["name"][:60], act), flush=True)
    return {"ok": True}


def clean_job(req):
    name = req.get("name")
    if not isinstance(name, str):
        raise Err("nama tidak sah")
    name = " ".join("".join(c for c in name if c.isprintable()).split())
    if not name or len(name) > 80:
        raise Err("nama harus 1 sampai 80 karakter")
    sk, sv = req.get("sched_kind"), req.get("sched_value")
    if sk not in SCHED_RE or not isinstance(sv, str):
        raise Err("jadwal tidak sah")
    sv = " ".join(sv.split())
    if not SCHED_RE[sk].match(sv):
        raise Err({"cron": "ekspresi cron harus 5 bagian, misalnya 0 9 * * 1",
                   "every": "selang harus angka dan m/h/d, misalnya 30m, 2h, 1d",
                   "at": "waktu harus tanggal dan jam"}[sk])
    msg = req.get("message")
    if msg is not None:
        if not isinstance(msg, str) or not msg.strip():
            raise Err("pesan untuk agent tidak boleh kosong")
        msg = msg.replace("\r\n", "\n").strip()
        if len(msg) > JOB_MSG_MAX:
            raise Err("pesan terlalu panjang (maksimal %d karakter)" % JOB_MSG_MAX)
    deliver = req.get("deliver")
    if deliver not in ("telegram", "none"):
        raise Err("tujuan hasil tidak sah")
    return name, sk, sv, msg, deliver


def op_cron_save(req):
    system, jid = req.get("system"), req.get("id")
    old = find_job(system, jid) if jid else None
    if old and not old["editable"]:
        raise Err("tugas ini tidak bisa diubah dari dashboard")
    keep_msg = old is not None and (system == "hermes" and not old.get("prompt_editable"))
    if keep_msg:
        req = dict(req, message=None)
    elif req.get("message") is None:
        raise Err("pesan untuk agent tidak boleh kosong")
    name, sk, sv, msg, deliver = clean_job(req)
    uk = ""
    if system == "openclaw":
        uk = oc_split(old["id"] if old else req.get("agent") or "")[0]
        if uk is None:
            raise Err("agent tidak dikenal")
        if uk and deliver == "telegram":
            raise Err("hasil tugas agent unit tidak dikirim ke Telegram pemilik; biarkan agent unit yang melapor")
    chat = owner_chat()
    if deliver == "telegram" and not chat:
        raise Err("id Telegram pemilik tidak ditemukan di pengaturan OpenClaw")
    with wlock:
        if system == "openclaw":
            if old:
                aid = oc_split(old["agent_id"])[1]
                jid = old["_jid"]
            else:
                aid = oc_split(req.get("agent"))[1]
                if not isinstance(aid, str) or aid not in oc_names(uk):
                    raise Err("agent tidak dikenal")
            when = {"cron": "--cron %s --tz %s" % (q(sv), TZ), "every": "--every %s" % q(sv),
                    "at": "--at %s" % q(sv + ":00" + TZ_OFF)}[sk]
            dl = "--announce --channel telegram --to %s" % q("telegram:" + chat) if deliver == "telegram" else "--no-deliver"
            if old:
                script = "openclaw cron edit %s --name %s %s --message %s %s --json" % (jid, q(name), when, q(msg), dl)
            else:
                script = ("openclaw cron add --name %s --agent %s %s --message %s --session isolated %s --json"
                          % (q(name), aid, when, q(msg), dl))
            r = oc_cli(script, timeout=90, unit=uk)
            if r.returncode != 0:
                tail = (r.stdout + r.stderr).decode("utf-8", "replace")[-400:]
                print("galat simpan cron OpenClaw:", tail, flush=True)
                m = re.search(r"(?:Error|error)[:\s]+([^\n]{1,200})", tail)
                raise Err("OpenClaw menolak: " + (m.group(1) if m else "lihat catatan server"))
            try:
                newid = str(first_json(r.stdout).get("id") or (first_json(r.stdout).get("job") or {}).get("id") or jid or "")
            except ValueError:
                newid = jid or ""
            newid = oc_join(uk, newid) if newid else newid
        else:
            if not old and req.get("agent") != "default":
                raise Err("agent tidak dikenal")
            sched = {"cron": sv, "every": "every " + sv, "at": sv + ":00" + TZ_OFF}[sk]
            body = {"name": name, "schedule": sched, "deliver": "telegram:" + chat if deliver == "telegram" else "local"}
            if msg is not None:
                body["prompt"] = msg
            if old:
                if deliver == "telegram" and old["deliver"] == "telegram":
                    body.pop("deliver")  # jangan ganti "origin" yang sudah benar
                d = hm_api("PUT", "/api/cron/jobs/%s?profile=default" % jid, {"updates": body})
            else:
                body["timezone"] = TZ
                d = hm_api("POST", "/api/cron/jobs?profile=default", body)
            newid = str((d or {}).get("id") or jid or "")
    print("tugas terjadwal %s/%s %s: %s, jadwal %s %s, hasil ke %s" % (system, newid, "diubah" if old else "dibuat",
                                                                         name[:60], sk, sv, deliver), flush=True)
    return {"id": newid}


# --- Log ---
def lvl(v):
    v = str(v or "").lower()
    return {"warning": "warn", "critical": "error", "fatal": "error", "err": "error", "trace": "debug"}.get(v, v or "info")


def cut(t):
    t = str(t or "")
    return t if len(t) <= LOG_MSG_MAX else t[:LOG_MSG_MAX] + " …[dipotong]"


HM_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:,\d+)? (\w+) ([^:]{1,80}): (.*)$", re.S)


def op_logs(req):
    src = req.get("source")
    try:
        n = int(req.get("lines") or 200)
    except (TypeError, ValueError):
        n = 200
    n = max(20, min(n, 1000))
    if src not in log_sources():
        raise Err("sumber log tidak dikenal")
    return cached(keyed_state("logs", (src, n)), lambda: build_logs(src, n), VIEW_TTL["logs"], req)


def log_sources():
    """Sumber log: bawaan + satu sumber per unit OpenClaw ("openclaw~yhc")."""
    d = dict(LOG_SOURCES)
    for u in oc_units():
        d["openclaw" + UNIT_SEP + u["key"]] = \
            "OpenClaw unit " + u["label"]
    return d


def build_logs(src, n):
    rows = []
    if src == "openclaw" or src.startswith("openclaw" + UNIT_SEP):
        uk = src.partition(UNIT_SEP)[2]
        r = oc_cli("openclaw logs --json --plain --limit %d" % n, timeout=60, unit=uk)
        for line in r.stdout.decode("utf-8", "replace").splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") != "log":
                continue
            rows.append({"ts": iso_ts(d.get("time")), "level": lvl(d.get("level")),
                         "part": str(d.get("subsystem") or "")[:60], "msg": cut(d.get("message"))})
    elif src == "dashboard":
        r = subprocess.run(["journalctl", "-u", "server-dash-agentd", "-u", "server-dash-web", "-n", str(n),
                            "-o", "json", "--no-pager"], capture_output=True, timeout=30)
        for line in r.stdout.decode("utf-8", "replace").splitlines():
            try:
                d = json.loads(line)
            except ValueError:
                continue
            p = int(d.get("PRIORITY") or 6)
            msg = d.get("MESSAGE")
            if isinstance(msg, list):
                msg = bytes(msg).decode("utf-8", "replace")
            rows.append({"ts": int(d.get("__REALTIME_TIMESTAMP") or 0) / 1e6,
                         "level": "error" if p <= 3 else "warn" if p == 4 else "info",
                         "part": str(d.get("_SYSTEMD_UNIT") or "").replace("server-dash-", "").replace(".service", ""),
                         "msg": cut(msg)})
    else:
        from datetime import datetime, timezone
        d = hm_api("GET", "/api/logs?file=%s&lines=%d" % (src.split("-", 1)[1], n))
        cur = None
        for line in (d or {}).get("lines") or []:
            line = str(line).rstrip("\n")
            m = HM_LINE.match(line)
            if m:
                try:
                    ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
                except ValueError:
                    ts = None
                cur = {"ts": ts, "level": lvl(m.group(2)), "part": m.group(3)[:60], "msg": cut(m.group(4))}
                rows.append(cur)
            elif cur is not None:
                cur["msg"] = cut(cur["msg"] + "\n" + line)  # lanjutan baris (traceback)
            elif line.strip():
                rows.append({"ts": None, "level": "info", "part": "", "msg": cut(line)})
    return {"source": src, "label": log_sources().get(src, src), "rows": rows[-n:],
            "sources": [{"id": k, "name": v} for k, v in log_sources().items()]}


# --- Skills dan kanal ---
def oc_skills():
    d = oc_json("openclaw skills list --json --agent %s" % oc_main_id(), 120)
    out = []
    for s in d.get("skills") or []:
        nm = str(s.get("name") or "")
        if not SKILL_RE.match(nm):
            continue
        miss = s.get("missing") or {}
        need = []
        for k, lab in (("bins", "program"), ("anyBins", "salah satu program"), ("env", "variabel"),
                       ("config", "pengaturan"), ("os", "sistem")):
            if miss.get(k):
                need.append("%s %s" % (lab, ", ".join(str(x) for x in miss[k][:4])))
        out.append({"name": nm, "emoji": str(s.get("emoji") or ""), "desc": str(s.get("description") or "")[:300],
                    "enabled": not s.get("disabled"), "usable": bool(s.get("eligible")),
                    "source": str(s.get("source") or ""), "need": "; ".join(need)[:200], "locked": False})
    return out


def hm_skills():
    lst = hm_api("GET", "/api/skills")
    out = []
    for s in lst if isinstance(lst, list) else []:
        nm = str(s.get("name") or "")
        if not SKILL_RE.match(nm):
            continue
        out.append({"name": nm, "emoji": "", "desc": str(s.get("description") or "")[:300],
                    "enabled": bool(s.get("enabled")), "usable": True, "source": str(s.get("provenance") or ""),
                    "category": str(s.get("category") or ""), "need": "", "locked": bool(s.get("locked"))})
    return out


def channels():
    out, errors = [], []
    try:
        d = oc_json("openclaw channels status --json", 90)
        labels = d.get("channelLabels") or {}
        for cid, c in (d.get("channels") or {}).items():
            ok = bool(c.get("running") and c.get("connected"))
            out.append({"system": "OpenClaw", "name": str(labels.get(cid) or cid), "ok": ok,
                        "state": "Tersambung" if ok else ("Jalan, belum tersambung" if c.get("running") else "Berhenti"),
                        "detail": "mode %s" % c.get("mode") if c.get("mode") else "",
                        "error": str(c.get("lastError") or "")[:200], "since": ms(c.get("lastConnectedAt"))})
    except Exception as e:
        errors.append("Kanal OpenClaw tidak terbaca.")
        print("galat kanal OpenClaw: %r" % e, flush=True)
    try:
        d = hm_api("GET", "/api/messaging/platforms")
        for p in (d or {}).get("platforms") or []:
            if not p.get("configured") and not p.get("enabled"):
                continue
            ok = p.get("state") == "connected"
            out.append({"system": "Hermes", "name": str(p.get("name") or p.get("id")), "ok": ok,
                        "state": "Tersambung" if ok else str(p.get("state") or "tidak aktif"),
                        "detail": "" if p.get("gateway_running") else "gateway Hermes berhenti",
                        "error": str(p.get("error_message") or "")[:200], "since": iso_ts(p.get("updated_at"))})
    except Exception as e:
        errors.append("Kanal Hermes tidak terbaca.")
        print("galat kanal Hermes: %r" % e, flush=True)
    return out, errors


def op_skills(req):
    st = vstate["skills"]
    # Skill yang baru dipasang lewat halaman Pemasangan harus langsung tampil.
    j = last_job()
    if j and j.get("ended") and j["ended"] > st["t"] and st["data"] is not None:
        st["dirty"] = True
    return cached(st, build_skills, VIEW_TTL["skills"], req)


def build_skills():
    res, errors = {}, []
    r_oc, r_hm, r_ch = par(oc_skills, hm_skills, channels)
    for key, label, (ok, v) in (("openclaw", "OpenClaw", r_oc), ("hermes", "Hermes", r_hm)):
        if ok:
            res[key] = v
        else:
            e = v
            print("galat skills %s: %r" % (label, e), flush=True)
            res[key] = []
            errors.append("Skills %s tidak terbaca%s." % (label, ": " + str(e) if isinstance(e, Err) else ""))
    ch, e2 = r_ch[1] if r_ch[0] else ([], ["Kanal tidak terbaca."])
    return {"openclaw": res["openclaw"], "hermes": res["hermes"], "channels": ch, "errors": errors + e2}


def op_skill_set(req):
    system, name, en = req.get("system"), req.get("name"), req.get("enabled")
    if system not in SYSTEMS or not isinstance(name, str) or not SKILL_RE.match(name) or not isinstance(en, bool):
        raise Err("permintaan tidak sah")
    lst = oc_skills() if system == "openclaw" else hm_skills()
    s = next((x for x in lst if x["name"] == name), None)
    if not s:
        raise Err("skill tidak ditemukan")
    if s["locked"]:
        raise Err("skill ini dikunci Hermes")
    note = ""
    with wlock:
        if system == "openclaw":
            ent = ((oc_conf().get("skills") or {}).get("entries") or {}).get(name)
            if en and isinstance(ent, dict) and set(ent) <= {"enabled"}:
                val = None  # hapus entri: kembali ke bawaan (menyala)
            else:
                val = {"enabled": en}
            r = oc_cli("openclaw config patch --stdin", json.dumps({"skills": {"entries": {name: val}}}).encode("utf-8"), 120)
            out = (r.stdout + r.stderr).decode("utf-8", "replace")
            if r.returncode != 0:
                print("galat skill OpenClaw:", out[-300:], flush=True)
                raise Err("pengaturan OpenClaw gagal diubah")
            if "restart the gateway" in out.lower() and "no gateway restart needed" not in out.lower():
                note = "OpenClaw meminta gateway dimulai ulang agar perubahan ini berlaku."
                print("PERHATIAN skill %s: OpenClaw meminta restart gateway" % name, flush=True)
        else:
            hm_api("PUT", "/api/skills/toggle", {"name": name, "enabled": en})
    print("skill %s/%s: %s" % (system, name, "nyala" if en else "mati"), flush=True)
    return {"ok": True, "note": note}


# ---------- Pemasangan alat server dan skill agent ----------
# agentd dikurung ProtectSystem=strict, jadi tidak memasang apa pun sendiri: ia menulis
# permintaan ke installer.DIR lalu menyalakan server-dash-install@<id>.service.
INST_UNIT = "server-dash-install@%s.service"
INST_KEEP = 30
inst_lock = threading.Lock()
QUERY_RE = re.compile(r"^[\w .+#-]{1,60}$")
_arch = []


def server_arch():
    if not _arch:
        try:
            _arch.append(subprocess.run(["dpkg", "--print-architecture"], capture_output=True,
                                        timeout=10).stdout.decode().strip())
        except Exception:
            _arch.append("")
    return _arch[0]


def first_line(cmd, timeout=20, user="nobody"):
    """Baris pertama keluaran perintah cek versi. Tidak pernah sebagai root, dan HOME bukan folder yang
    bisa diisi agent: /tmp layanan ini dipakai bersama proses agent, dan Python, npm, dan git membaca
    pengaturan (bahkan kode) dari HOME. Untuk nobody, HOME = folder baru yang dihapus lagi."""
    home = None
    try:
        pw = pwd.getpwnam(user)
        if user == "nobody":
            home = tempfile.mkdtemp(prefix="sd-versi-")
            os.chown(home, pw.pw_uid, pw.pw_gid)
        r = papan.jalankan(["bash", "-c", cmd], maks=1 << 20,
                           timeout=timeout, cwd="/", user=pw.pw_uid, group=pw.pw_gid, extra_groups=[],
                           env={"PATH": "/usr/local/bin:/usr/bin:/bin", "PYTHONNOUSERSITE": "1",
                                "HOME": home or pw.pw_dir})
    except Exception:
        return ""
    finally:
        if home:
            shutil.rmtree(home, ignore_errors=True)
    out = r.stdout.decode("utf-8", "replace").strip().splitlines()
    return out[0][:120] if r.returncode == 0 and out else ""


def has_cmd(c):
    return bool(shutil.which(c, path="/usr/local/bin:/usr/bin:/bin"))


def missing_pkgs(pkgs):
    try:
        r = subprocess.run(["dpkg-query", "-W", "-f=${Package} ${db:Status-Status}\n"] + list(pkgs),
                           capture_output=True, timeout=20)
    except Exception:
        return list(pkgs)
    ok = {ln.split()[0] for ln in r.stdout.decode().splitlines() if ln.endswith(" installed")}
    return [p for p in pkgs if p not in ok]


def tool_installed(t):
    if "path" in t:
        return os.path.exists(t["path"])
    if "pkgs" in t:
        return not missing_pkgs(t["pkgs"])
    return all(has_cmd(c) for c in t["cmds"])


def tool_version(t):
    if "ver_file" in t:
        try:  # berkas milik user agent: dibaca sebagai user itu, dengan batas ukuran dan waktu
            return str(json.loads(read_file(t["ver_user"], t["ver_file"])).get("displayVersion") or "")[:40]
        except (Err, OSError, KeyError, ValueError, AttributeError, subprocess.TimeoutExpired):
            return ""
    return first_line(t["ver"], user=t.get("ver_user", "nobody"))


def tool_state(t):
    d = {k: t.get(k) for k in ("id", "name", "desc", "group")}
    d["next"] = t.get("next", [])
    d["installed"] = tool_installed(t)
    # Sebagian: beberapa perintahnya sudah ada (misalnya python3 ada tapi pip3 belum).
    if d["installed"] or "path" in t:
        d["lacking"] = []
    elif "pkgs" in t:
        d["lacking"] = missing_pkgs(t["pkgs"])
    else:
        d["lacking"] = [c for c in t["cmds"] if not has_cmd(c)]
    if len(d["lacking"]) == len(t.get("cmds") or t.get("pkgs") or []):
        d["lacking"] = []
    d["available"] = not t.get("arch") or t["arch"] == server_arch()
    d["version"] = tool_version(t) if d["installed"] or d["lacking"] else ""
    d["missing"] = ([installer.TOOL[r]["name"] for r in t.get("requires", [])
                     if not tool_installed(installer.TOOL[r])]
                    + ["%s (dari Alat dasar)" % c for c in t.get("needs", []) if not has_cmd(c)])
    d["can_update"] = bool(t.get("update")) and d["installed"]
    d["checks_latest"] = bool(t.get("latest"))
    d["latest"] = latest_version(t) if d["can_update"] and d["checks_latest"] else ""
    d["outdated"] = bool(d["latest"]) and ver_tuple(d["latest"]) > ver_tuple(d["version"])
    return d


VER_RE = re.compile(r"\d+(?:\.\d+)+")


def ver_tuple(s):
    m = VER_RE.search(s or "")
    return tuple(int(x) for x in m.group(0).split(".")) if m else ()


def latest_version(t):
    """Versi terbaru di registry (npm view butuh 1-3 detik), disimpan satu jam. Kunjungan
    pertama tidak menunggu: hasilnya dicari di latar dan tampil saat halaman dimuat ulang."""
    st = keyed_state("latest", t["id"])

    def build():
        v = first_line(t["latest"], timeout=30)
        return {"v": v if VER_RE.fullmatch(v or "") else ""}
    if st["data"] is None:
        if not st["busy"]:
            st["busy"] = True

            def bg():
                try:
                    swr(st, build, 3600)
                except Exception:
                    pass
                finally:
                    st["busy"] = False
            threading.Thread(target=bg, daemon=True).start()
        return ""
    try:
        return swr(st, build, 3600)["v"]
    except Exception:
        return ""


def inst_path(job, ext):
    return os.path.join(installer.DIR, job + ext)


def inst_jobs():
    try:
        return sorted(f[:-5] for f in os.listdir(installer.DIR)
                      if f.endswith(".json") and installer.JOB_RE.match(f[:-5]))
    except OSError:
        return []


def job_info(job, tail=300):
    try:
        with open(inst_path(job, ".json")) as f:
            req = json.load(f)
    except (OSError, ValueError):
        return None
    try:
        with open(inst_path(job, ".log"), encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()[-tail:] if tail else []
    except OSError:
        lines = []
    d = {"id": job, "label": req.get("label", ""), "kind": req.get("kind"), "tool": req.get("tool"),
         "ref": req.get("ref"), "system": req.get("system"),
         "started": int(job) / 1000.0, "log": lines}
    try:
        with open(inst_path(job, ".result")) as f:
            res = json.load(f)
        d["state"] = "ok" if res.get("rc") == 0 else "failed"
        d["ended"] = res.get("ended")
    except (OSError, ValueError):
        r = subprocess.run(["systemctl", "is-active", INST_UNIT % job], capture_output=True, timeout=10)
        d["state"] = "running" if r.stdout.decode().strip() in ("active", "activating") else "stopped"
    return d


def last_job():
    jobs_ = inst_jobs()
    return job_info(jobs_[-1]) if jobs_ else None


def op_install_status(req):
    out = [None] * len(installer.TOOLS)

    def one(i, t):
        out[i] = tool_state(t)
    ts = [threading.Thread(target=one, args=(i, t)) for i, t in enumerate(installer.TOOLS)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    oc = [{"id": a["id"], "name": a["name"]} for a in oc_pusat_agents()]
    return {"tools": out, "groups": installer.GROUPS, "job": last_job(), "history": history(),
            "oc_agents": oc}


def history(n=10):
    """Ringkasan pemasangan sebelumnya (tanpa log), terbaru dulu, tidak termasuk yang terakhir."""
    out = []
    for j in reversed(inst_jobs()[:-1][-n:]):
        d = job_info(j, tail=0)
        if d:
            d.pop("log", None)
            out.append(d)
    return out


def op_install_job(req):
    jid = req.get("id")
    if jid is None:
        return {"job": last_job()}
    if not isinstance(jid, str) or not installer.JOB_RE.match(jid) or jid not in inst_jobs():
        raise Err("pemasangan tidak dikenal")
    return {"job": job_info(jid)}


DASH_REPO_FILE = os.environ.get("SD_REPO_FILE", "/etc/server-dash/repo")
dverstate = new_state()


def milik_root(path):
    """True bila path dan semua folder di atasnya milik root dan tidak bisa ditulis user lain."""
    p = os.path.realpath(path)
    while True:
        try:
            st = os.stat(p)
        except OSError:
            return False
        if st.st_uid != 0 or st.st_mode & 0o022:
            return False
        if p == "/":
            return True
        p = os.path.dirname(p)


def git_ro(repo, *args, timeout=20):
    env = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_TERMINAL_PROMPT": "0", "LANG": "C.UTF-8"}
    r = subprocess.run(["git", "-C", repo] + list(args), capture_output=True,
                       timeout=timeout, env=env, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise Err("git: " + r.stderr.decode("utf-8", "replace").strip()[-200:])
    return r.stdout.decode("utf-8", "replace").strip()


def dash_repo():
    try:
        with open(DASH_REPO_FILE) as f:
            repo = f.readline().strip()
    except OSError:
        return None
    if not repo.startswith("/") or not os.path.isdir(os.path.join(repo, ".git")):
        return None
    if not (milik_root(os.path.join(repo, ".git")) and milik_root(os.path.join(repo, ".git/config"))):
        # git menjalankan perintah dari .git/config; sebagai root hanya untuk repo yang tidak bisa diubah user lain
        print("dashboard: repo %s bukan milik root sepenuhnya, pembaruan lewat dashboard dimatikan" % repo, flush=True)
        return None
    return repo


def build_dash_ver():
    repo = dash_repo()
    if not repo:
        return {"repo": None}
    out = {"repo": repo}
    head = git_ro(repo, "log", "-1", "--format=%H%x1f%ct%x1f%s")
    h, t, subj = head.split("\x1f", 2)
    branch = git_ro(repo, "rev-parse", "--abbrev-ref", "HEAD")
    url = git_ro(repo, "remote", "get-url", "origin")
    dirty = bool(git_ro(repo, "status", "--porcelain", "--untracked-files=no"))
    out.update(local=h, local_time=int(t), local_title=subj, branch=branch, url=re.sub(r"//[^/@]*@", "//", url),
               dirty=dirty, latest=None, commits=[], behind=None, error="")
    try:
        ls = git_ro(repo, "ls-remote", "origin", "refs/heads/" + branch, timeout=30)
        latest = ls.split()[0] if ls else None
        out["latest"] = latest
        if latest and latest != h:
            m = re.match(r"^(?:https://github\.com/|git@github\.com:)([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", url)
            if m:
                import urllib.request
                api = "https://api.github.com/repos/%s/%s/compare/%s...%s" % (m.group(1), m.group(2), h, latest)
                rq = urllib.request.Request(api, headers={"Accept": "application/vnd.github+json",
                                                          "User-Agent": "server-dashboard"})
                with urllib.request.urlopen(rq, timeout=20) as r:
                    cmp_ = json.loads(r.read(4 * 1024 * 1024).decode("utf-8"))
                out["behind"] = cmp_.get("ahead_by")
                out["commits"] = [{"sha": c["sha"][:7], "title": (c["commit"]["message"].split("\n")[0])[:200],
                                   "date": c["commit"]["committer"]["date"]}
                                  for c in reversed(cmp_.get("commits") or [])][:60]
        elif latest == h:
            out["behind"] = 0
    except Exception as e:
        out["error"] = "versi terbaru tidak bisa diperiksa: %s" % str(e)[:200]
    return out


def op_dash_ver(req):
    return cached(dverstate, build_dash_ver, 600, req)


def op_install_start(req):
    kind = req.get("kind")
    if kind == "dashboard":
        if not dash_repo():
            raise Err("dashboard ini dipasang tanpa repo git yang tercatat; perbarui manual (INSTALL.md bagian 10)")
        job_req = {"kind": "dashboard", "label": "Perbarui dashboard"}
        dverstate["dirty"] = True
    elif kind == "tool":
        t = installer.TOOL.get(req.get("tool"))
        if not t:
            raise Err("alat tidak dikenal")
        st = tool_state(t)
        if st["installed"]:
            raise Err("alat ini sudah terpasang")
        if not st["available"]:
            raise Err("alat ini tidak tersedia untuk server ini")
        if st["missing"]:
            raise Err("pasang dulu: " + ", ".join(st["missing"]))
        job_req = {"kind": "tool", "tool": t["id"], "label": "Pasang " + t["name"]}
    elif kind == "update":
        t = installer.TOOL.get(req.get("tool"))
        if not t or not t.get("update"):
            raise Err("alat ini tidak bisa diperbarui dari dashboard")
        if not tool_installed(t):
            raise Err("alat ini belum terpasang")
        job_req = {"kind": "update", "tool": t["id"], "label": "Perbarui " + t["name"]}
        keyed_state("latest", t["id"])["dirty"] = True
    elif kind == "skill":
        system, ref, target = req.get("system"), req.get("ref"), req.get("target")
        if system == "openclaw":
            if not tool_installed(installer.TOOL["openclaw"]):
                raise Err("OpenClaw belum terpasang")
            if target != "global":
                names = {a["id"]: a["name"] for a in oc_pusat_agents()}
                if target not in names:
                    raise Err("agent tidak dikenal")
                where = "agent " + names[target]
            else:
                where = "semua agent OpenClaw"
        elif system == "hermes":
            if not tool_installed(installer.TOOL["hermes"]):
                raise Err("Hermes belum terpasang")
            target, where = None, HERMES_DEFAULT_NAME + " (Hermes)"
        else:
            raise Err("sistem tidak dikenal")
        job_req = {"kind": "skill", "system": system, "ref": ref, "target": target,
                   "label": "Pasang skill %s untuk %s" % (ref, where)}
    elif kind == "plugin":
        pid, action = req.get("plugin"), req.get("action")
        pl = installer.HM_PLUGINS.get(pid)
        if not pl or action not in ("install", "remove"):
            raise Err("plugin tidak dikenal")
        if not tool_installed(installer.TOOL["hermes"]):
            raise Err("Hermes belum terpasang")
        inst, _ = gemini_plugin_state()
        if action == "install":
            if inst:
                raise Err("plugin ini sudah terpasang")
            if req.get("ack") is not True:
                raise Err("setujui dulu peringatannya")
            if not os.path.exists(AGY_BIN):
                raise Err("CLI Antigravity (agy) belum ada di akun hermes")
            print("pemilik menyetujui peringatan ToS untuk plugin %s" % pid, flush=True)
        else:
            if not inst:
                raise Err("plugin ini belum terpasang")
            used = [k for k in ("model.provider", "delegation.provider") if hermes_get(k) == pid]
            if used:
                raise Err("Agent Hermes masih memakai model dari plugin ini; ganti dulu model agent Hermes (dan sub-agentnya) di tab Agent")
        job_req = {"kind": "plugin", "plugin": pid, "action": action,
                   "label": ("Pasang " if action == "install" else "Copot ") + pl["name"]}
        gstate["dirty"] = True
    else:
        raise Err("permintaan tidak sah")
    if not installer.plan(job_req):
        raise Err("nama skill tidak sah")
    with inst_lock:
        cur = last_job()
        if cur and cur["state"] == "running":
            raise Err("masih ada pemasangan yang berjalan: " + cur["label"])
        os.makedirs(installer.DIR, mode=0o700, exist_ok=True)
        job = str(int(time.time() * 1000))
        with open(inst_path(job, ".json"), "w") as f:
            json.dump(job_req, f)
        r = subprocess.run(["systemctl", "start", "--no-block", INST_UNIT % job], capture_output=True, timeout=30)
        if r.returncode != 0:
            with open(inst_path(job, ".result"), "w") as f:
                json.dump({"rc": -1, "ended": time.time()}, f)
            print("galat menyalakan pemasang:", r.stderr.decode("utf-8", "replace")[-300:], flush=True)
            raise Err("layanan pemasang tidak bisa dinyalakan")
        for old in inst_jobs()[:-INST_KEEP]:
            for ext in (".json", ".log", ".result"):
                try:
                    os.unlink(inst_path(old, ext))
                except OSError:
                    pass
    print("pasang dimulai (%s): %s" % (job, job_req["label"]), flush=True)
    return {"job": job_info(job)}


def op_skill_search(req):
    system, q = req.get("system"), req.get("q")
    if not isinstance(q, str) or not QUERY_RE.match(q.strip()):
        raise Err("kata pencarian tidak sah (huruf, angka, spasi; maks. 60)")
    q = shlex.quote(q.strip())
    out = []
    if system == "openclaw":
        if not tool_installed(installer.TOOL["openclaw"]):
            raise Err("OpenClaw belum terpasang")
        r = oc_cli("openclaw skills search %s --json --limit 25" % q, timeout=90)
        try:
            d = first_json(r.stdout)
        except ValueError:
            raise Err("pencarian ClawHub gagal")
        for x in d.get("results") or []:
            ref = str(x.get("installRef") or "")
            sk = (x.get("native") or {}).get("skill") or {}
            pub = x.get("publisher") or {}
            reg, canon = str(x.get("registry") or ""), str(x.get("canonicalUrl") or "")
            out.append({"ref": ref, "ok": bool(installer.OC_REF_RE.match(ref)),
                        "name": str(x.get("displayName") or x.get("slug") or ref)[:80],
                        "desc": str(x.get("summary") or "")[:500],
                        "by": str(pub.get("displayName") or x.get("ownerHandle") or "")[:60],
                        "official": bool(x.get("official")), "suspicious": bool(sk.get("isSuspicious")),
                        "downloads": int(x.get("downloads") or 0),
                        "installable": ((x.get("trust") or {}).get("installability") or "installable") == "installable",
                        "url": reg + canon if reg.startswith("https://") and canon.startswith("/") else ""})
    elif system == "hermes":
        if not tool_installed(installer.TOOL["hermes"]):
            raise Err("Hermes belum terpasang")
        r = hm_cli("hermes skills search %s --json --limit 25" % q, timeout=120)
        txt = r.stdout.decode("utf-8", "replace")
        try:
            lst = json.loads(txt[txt.index("["):])
        except ValueError:
            raise Err("pencarian skill Hermes gagal")
        for x in lst:
            ref = str(x.get("identifier") or "")
            out.append({"ref": ref, "ok": bool(installer.HM_REF_RE.match(ref)),
                        "name": str(x.get("name") or ref)[:80], "desc": str(x.get("description") or "")[:500],
                        "by": str(x.get("source") or "")[:60], "trust": str(x.get("trust_level") or "")[:30],
                        "installable": True, "official": x.get("trust_level") in ("official", "builtin"),
                        "suspicious": False, "downloads": 0, "url": ""})
    else:
        raise Err("sistem tidak dikenal")
    return {"results": out}



# ---------- Koneksi: penyedia model AI dan server MCP ----------
# Semua login lewat perintah resmi Hermes/OpenClaw yang dijalankan di terminal semu (pty)
# sebagai user agentnya. Dashboard hanya meneruskan tampilan terminal dan jawaban pemilik
# (kode, key) ke prompt perintah itu; key tidak pernah masuk argumen perintah atau log.
import fcntl  # noqa: E402
import pty  # noqa: E402
import select  # noqa: E402
import signal  # noqa: E402
import struct  # noqa: E402
import termios  # noqa: E402
import urllib.error  # noqa: E402
import urllib.parse  # noqa: E402
import urllib.request  # noqa: E402

LOGIN_TTL = 600
LOGIN_OUT_MAX = 40000
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>]")
login_lock = threading.Lock()
login = {"s": None}       # satu sesi login pada satu waktu
CONN_TTL = 120
cstate = new_state()
vstate["conn"] = cstate   # ikut ditandai basi oleh invalidate() setelah perubahan
MCP_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
CUSTOM_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
URL_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+(/[A-Za-z0-9._~%!$&'()*+,;=:@/?#-]*)?$")
KEY_RE = re.compile(r"^[\x21-\x7e]{8,600}$")

# Penyedia model. hm/oc: cara login per sistem -> id penyedia di sistem itu.
PROVIDERS = [
    {"id": "claude", "name": "Claude", "icon": "claude",
     "desc": "Model Claude (Opus, Sonnet, Haiku, Fable). Dipakai agent Hermes dan OpenClaw.",
     "hm": {"oauth": "anthropic", "api": "anthropic"}, "oc": {"api": "anthropic"},
     "oauth_label": "Langganan Claude (Pro/Max)", "api_label": "API key Anthropic (console.anthropic.com)",
     "oc_oauth_note": "Di OpenClaw, Claude langganan memakai login Claude CLI yang sudah ada di server; dari sini hanya API key."},
    {"id": "openai", "name": "OpenAI / ChatGPT", "icon": "openai",
     "desc": "Model GPT lewat langganan ChatGPT (Codex) atau API key OpenAI.",
     "hm": {"oauth": "openai-codex", "api": "openai-api"}, "oc": {"oauth": ("openai", "device-code"), "api": "openai"},
     "oauth_label": "Langganan ChatGPT (Plus/Pro)", "api_label": "API key OpenAI (platform.openai.com)"},
    {"id": "nous", "name": "Nous Portal", "icon": "nous",
     "desc": "Portal bawaan Hermes: model Nous dan Tool Gateway. Model yang gratis ($0) untuk akun ini otomatis muncul di pilihan model agent Hermes.",
     "hm": {"oauth": "nous"}, "oc": {}, "oauth_label": "Akun Nous"},
    {"id": "gemini", "name": "Google Gemini", "icon": "gemini",
     "desc": "Model Gemini lewat API key Google AI Studio.",
     "hm": {"api": "gemini"}, "oc": {"api": "google"}, "api_label": "API key Google AI Studio (aistudio.google.com/apikey)",
     "oauth_label": "Akun Google (plugin tidak resmi)",
     "no_oauth": "Login akun Google untuk Gemini butuh plugin tidak resmi. Pasang dulu lewat bagian Plugin OAuth di atas.",
     "oc_oauth_note": "OpenClaw sudah mencabut login akun Google untuk Gemini; di OpenClaw hanya API key.",
     "plugin": GEMINI_PLUGIN},
    {"id": "openrouter", "name": "OpenRouter", "icon": "openrouter",
     "desc": "Satu key untuk ratusan model dari banyak penyedia; bayar per pemakaian.",
     "hm": {"api": "openrouter"}, "oc": {"oauth": ("openrouter", "oauth"), "api": "openrouter"},
     "oauth_label": "Akun OpenRouter (hanya OpenClaw)", "api_label": "API key OpenRouter (openrouter.ai/keys)"},
    {"id": "longcat", "name": "LongCat", "icon": "longcat",
     "desc": "Model LongCat-2.0 dari Meituan (konteks 1 juta token) lewat LongCat API Platform; bayar per pemakaian.",
     "hm": {"api": "custom"}, "oc": {"api": "longcat"},
     "hm_custom": {"name": "longcat", "url": "https://api.longcat.chat/openai/v1"},
     "api_label": "API key LongCat (longcat.chat/platform/api_keys)",
     "no_oauth": "LongCat hanya memakai API key.",
     "oc_oauth_note": "LongCat hanya memakai API key (plugin resmi @openclaw/longcat-provider)."},
    {"id": "opencode", "name": "OpenCode Zen", "icon": "opencode",
     "desc": "Gateway model dari tim OpenCode (opencode.ai/zen): Claude, GPT, Gemini, Kimi, GLM, dll. bayar per pemakaian, "
             "plus beberapa model gratis. Model gratis Zen otomatis muncul di pilihan model agent Hermes setelah key disimpan. "
             "Catatan: selama masa gratis, data percakapan model gratis bisa dipakai penyedianya untuk melatih model.",
     "hm": {"api": OPENCODE_HM}, "oc": {"api": "opencode"},
     "api_label": "API key OpenCode Zen (opencode.ai/auth)",
     "no_oauth": "OpenCode Zen hanya memakai API key.",
     "oc_oauth_note": "OpenCode Zen hanya memakai API key (plugin resmi @openclaw/opencode-provider)."},
    {"id": "nvidia", "name": "NVIDIA NIM", "icon": "nvidia",
     "desc": "Model dari build.nvidia.com (Kimi, GLM, Mistral Large, Nemotron, dll.), gratis untuk anggota NVIDIA Developer "
             "Program (sekitar 40 permintaan/menit, verifikasi nomor HP). Model chat NIM otomatis muncul di pilihan model agent Hermes "
             "setelah key disimpan. Catatan: sebagian sumber menyebut ini kredit uji coba, bukan gratis selamanya.",
     "hm": {"api": NVIDIA_HM}, "oc": {"api": "nvidia"},
     "api_label": "API key NVIDIA (build.nvidia.com, menu API Keys; diawali nvapi-)",
     "no_oauth": "NVIDIA NIM hanya memakai API key.",
     "oc_oauth_note": "NVIDIA NIM hanya memakai API key (plugin bawaan OpenClaw)."},
    {"id": "groq", "name": "Groq", "icon": "groq",
     "desc": "Inferensi sangat cepat. Free tier tanpa kartu (sekitar 30 permintaan/menit, 1.000/hari untuk sebagian model). "
             "Setelah key disimpan, GPT-OSS 120B dan 20B muncul di pilihan model agent Hermes.",
     "hm": {"api": "custom"}, "oc": {"api": "groq"},
     "hm_custom": {"name": "groq", "url": "https://api.groq.com/openai/v1"},
     "api_label": "API key Groq (console.groq.com/keys; diawali gsk_)",
     "no_oauth": "Groq hanya memakai API key.",
     "oc_oauth_note": "Groq hanya memakai API key (plugin resmi @openclaw/groq-provider)."},
    {"id": "deepseek", "name": "DeepSeek", "icon": "deepseek",
     "desc": "Model DeepSeek (chat dan reasoner), murah untuk tugas panjang.",
     "hm": {"api": "deepseek"}, "oc": {"api": "deepseek"}, "api_label": "API key DeepSeek (platform.deepseek.com)"},
]
PROV = {p["id"]: p for p in PROVIDERS}
HM_PROV_TILE = {"anthropic": "claude", "openai-codex": "openai", "openai-api": "openai", "nous": "nous",
                "gemini": "gemini", "openrouter": "openrouter", "deepseek": "deepseek", GEMINI_PLUGIN: "gemini",
                OPENCODE_HM: "opencode", NVIDIA_HM: "nvidia"}
# Peringatan yang wajib disetujui pemilik sebelum plugin OAuth Gemini dipasang.
GEMINI_PLUGIN_WARN = [
    "Plugin ini TIDAK RESMI. Buatan komunitas (neerazz/hermes-antigravity-oauth), bukan dari Google dan bukan dari Nous.",
    "Plugin ini memakai login akun Google di CLI Antigravity (agy) supaya agent Hermes bisa memakai model Gemini dari langganan "
    "akun itu. Ketentuan layanan (ToS) Google untuk Gemini dan Antigravity melarang login akun dipakai aplikasi pihak "
    "ketiga seperti Hermes. Jadi memakai plugin ini MELANGGAR ToS Google.",
    "Akibatnya akun Google bisa dibatasi atau diblokir kapan saja tanpa pemberitahuan, termasuk akses Gemini, "
    "Antigravity, dan langganan berbayarnya. Risikonya ditanggung pemilik akun.",
    "Plugin bisa berhenti bekerja kapan saja kalau Google mengubah sistemnya. Pemakaian mengurangi kuota langganan akun itu.",
    "Jalur resmi dan aman: API key Google AI Studio (pilih cara login API key di bawah).",
]
OC_PROV_TILE = {"longcat": "longcat", "opencode": "opencode", "nvidia": "nvidia", "groq": "groq","anthropic": "claude", "claude-cli": "claude", "openai": "openai", "google": "gemini",
                "openrouter": "openrouter", "deepseek": "deepseek"}

# Katalog MCP bawaan Hermes dihapus dari Hermes (commit a789234d31), jadi daftarnya disimpan di sini: (nama, login, alamat,
# keterangan). Alamat dicek 2 Jan 2027. Tidak ikut: asana (client harus didaftarkan manual), wolfram (server menjawab 503),
# n8n dan unreal-engine (alamatnya milik pemasang).
MCP_HERMES = [
    ("airtable", "oauth", "https://mcp.airtable.com/mcp",
     "Bases, tables, and records from your Airtable workspace."),
    ("algolia", "oauth", "https://mcp.algolia.com/mcp",
     "Algolia search: indices, analytics, and settings (read-only)."),
    ("alltrails", "none", "https://www.alltrails.com/mcp",
     "AllTrails: find hikes and trails with reviews and ratings."),
    ("amplitude", "oauth", "https://mcp.amplitude.com/mcp",
     "Amplitude analytics: charts, dashboards, experiments, flags."),
    ("atlassian", "oauth", "https://mcp.atlassian.com/v1/mcp/authv2",
     "Jira issues and Confluence pages via Atlassian's hosted remote MCP."),
    ("attio", "oauth", "https://mcp.attio.com/mcp",
     "CRM records, lists, and notes in Attio."),
    ("aws-knowledge", "none", "https://knowledge-mcp.global.api.aws",
     "Authoritative AWS docs, API references, and best practices."),
    ("betterstack", "oauth", "https://mcp.betterstack.com",
     "Better Stack: logs, uptime monitors, incidents, and status pages."),
    ("buildkite", "oauth", "https://mcp.buildkite.com/mcp",
     "CI/CD pipelines, builds, and test results from Buildkite."),
    ("calendly", "oauth", "https://mcp.calendly.com",
     "Scheduling links, events, and invitees from Calendly."),
    ("canva", "oauth", "https://mcp.canva.com/mcp",
     "Create, search, and manage Canva designs."),
    ("circleci", "oauth", "https://mcp.circleci.com/v1/mcp",
     "CircleCI: diagnose build failures, read logs, rerun workflows."),
    ("clickup", "oauth", "https://mcp.clickup.com/mcp",
     "Tasks, docs, and workspaces in ClickUp."),
    ("close", "oauth", "https://mcp.close.com/mcp",
     "Sales CRM: leads, opportunities, calls, and emails."),
    ("cloudflare", "oauth", "https://mcp.cloudflare.com/mcp?codemode=false",
     "Full Cloudflare API access via the official remote MCP."),
    ("cloudinary", "oauth", "https://asset-management.mcp.cloudinary.com/mcp",
     "Upload, search, and transform media assets in Cloudinary."),
    ("comfy-cloud", "oauth", "https://cloud.comfy.org/mcp",
     "Generate images, video, audio, and 3D on Comfy Cloud."),
    ("context7", "none", "https://mcp.context7.com/mcp",
     "Up-to-date, version-specific library docs and code examples."),
    ("craft", "oauth", "https://mcp.craft.do/my/mcp",
     "Craft: structured docs, tasks, and personal knowledge base."),
    ("datadog", "oauth", "https://mcp.datadoghq.com/api/unstable/mcp-server/mcp",
     "Logs, monitors, dashboards, and incidents from Datadog."),
    ("deepwiki", "none", "https://mcp.deepwiki.com/mcp",
     "Ask questions about any public GitHub repo (Devin's DeepWiki)."),
    ("dropbox", "oauth", "https://mcp.dropbox.com/mcp",
     "Search, read, and manage files in Dropbox."),
    ("figma", "oauth", "https://mcp.figma.com/mcp",
     "Official Figma remote MCP — design context, Code Connect, and write-to-canvas via https://mcp.figma.com/mcp (OAuth)."),
    ("fireflies", "oauth", "https://api.fireflies.ai/mcp",
     "Meeting transcripts, summaries, and action items."),
    ("gamma", "oauth", "https://mcp.gamma.app/mcp",
     "Gamma: generate and edit AI presentations, docs, and sites."),
    ("gitlab", "oauth", "https://gitlab.com/api/v4/mcp",
     "GitLab: issues, merge requests, pipelines, and repo context."),
    ("globalping", "oauth", "https://mcp.globalping.dev/mcp",
     "Ping, traceroute, DNS, and HTTP tests from global probes."),
    ("grafana", "oauth", "https://mcp.grafana.com/mcp",
     "Query metrics, logs, dashboards, alerts, and incidents from Grafana Cloud."),
    ("hugging_face", "oauth", "https://huggingface.co/mcp",
     "Models, datasets, Spaces, and papers from the Hugging Face Hub."),
    ("indeed", "oauth", "https://mcp.indeed.com/claude/mcp",
     "Search jobs and listings on Indeed."),
    ("intercom", "oauth", "https://mcp.intercom.com/mcp",
     "Conversations, tickets, and customer data from Intercom."),
    ("kiwi", "none", "https://mcp.kiwi.com",
     "Kiwi.com flight search: itineraries with direct booking links."),
    ("klaviyo", "oauth", "https://mcp.klaviyo.com/mcp?core-tools-only=true&disable-tools-with-user-generated-content=true",
     "Klaviyo marketing: campaigns, flows, segments, and reporting."),
    ("linear", "oauth", "https://mcp.linear.app/mcp",
     "Find, create, and update Linear issues, projects, and comments."),
    ("microsoft-learn", "none", "https://learn.microsoft.com/api/mcp",
     "Official Microsoft, Azure, and .NET docs and code samples."),
    ("miro", "oauth", "https://mcp.miro.com/",
     "Read and edit Miro boards, diagrams, and frames."),
    ("mixpanel", "oauth", "https://mcp.mixpanel.com/mcp",
     "Mixpanel analytics: events, funnels, retention, dashboards."),
    ("monday", "oauth", "https://mcp.monday.com/mcp",
     "Boards, items, docs, and workflows in monday.com."),
    ("motherduck", "oauth", "https://api.motherduck.com/mcp",
     "MotherDuck: query DuckDB cloud warehouses with SQL."),
    ("neon", "oauth", "https://mcp.neon.tech/mcp",
     "Neon serverless Postgres: projects, branches, and SQL."),
    ("netlify", "oauth", "https://netlify-mcp.netlify.app/mcp",
     "Sites, deploys, and env vars via Netlify's hosted MCP."),
    ("notion", "oauth", "https://mcp.notion.com/mcp",
     "Pages and databases from your Notion workspace."),
    ("paypal", "oauth", "https://mcp.paypal.com/sse",
     "Payments, invoices, and subscriptions via PayPal's hosted MCP."),
    ("plaid", "oauth", "https://api.dashboard.plaid.com/mcp/",
     "Plaid dashboard: integrations, Items, and usage debugging."),
    ("postman", "oauth", "https://mcp.postman.com/minimal",
     "Postman workspaces, collections, environments, and APIs."),
    ("prisma-postgres", "oauth", "https://mcp.prisma.io/mcp",
     "Create and manage Prisma Postgres databases."),
    ("railway", "oauth", "https://mcp.railway.com",
     "Railway: projects, services, deployments, and environments."),
    ("rentahuman", "oauth", "https://rentahuman.ai/api/mcp",
     "Find people and manage real-world work through RentAHuman."),
    ("robinhood", "oauth", "https://agent.robinhood.com/mcp/trading",
     "Robinhood agentic trading: portfolio, balances, and orders."),
    ("semgrep", "oauth", "https://mcp.semgrep.ai/mcp",
     "Scan code for security vulnerabilities with Semgrep."),
    ("sentry", "oauth", "https://mcp.sentry.dev/mcp",
     "Issues, stack traces, and error context from Sentry."),
    ("square", "oauth", "https://mcp.squareup.com/sse",
     "Catalog, orders, and payments via Square's hosted MCP."),
    ("strava", "oauth", "https://mcp.strava.com/mcp",
     "Strava: activities, fitness trends, training load (read-only)."),
    ("stripe", "oauth", "https://mcp.stripe.com",
     "Payments, customers, and invoices via Stripe's hosted MCP."),
    ("supabase", "oauth", "https://mcp.supabase.com/mcp",
     "Database, auth, and storage from your Supabase projects."),
    ("todoist", "oauth", "https://ai.todoist.net/mcp",
     "Manage Todoist tasks and projects."),
    ("trivago", "none", "https://mcp.trivago.com/mcp",
     "trivago hotel search: compare prices by city and dates."),
    ("twelve-data", "oauth", "https://mcp.twelvedata.com/mcp",
     "Stocks, forex, and crypto market data from Twelve Data."),
    ("twilio-docs", "none", "https://mcp.twilio.com/docs",
     "Twilio developer docs search (public beta, read-only)."),
    ("vercel", "oauth", "https://mcp.vercel.com",
     "Deployments, logs, and projects via Vercel's hosted MCP."),
    ("webflow", "oauth", "https://mcp.webflow.com/mcp",
     "Sites, CMS collections, and pages via Webflow's hosted MCP."),
    ("wordpress-com", "oauth", "https://public-api.wordpress.com/wpcom/v2/mcp/v1",
     "WordPress.com: posts, pages, drafts, stats, and comments."),
]
# MCP tambahan di luar katalog Hermes (dicek dari sumber resmi masing-masing, 28 Nov 2026).
MCP_EXTRA = [
    {"name": "higgsfield", "title": "Higgsfield", "desc": "Generate video dan gambar AI di akun Higgsfield (butuh langganan berbayar).",
     "url": "https://mcp.higgsfield.ai/mcp", "auth": "oauth", "group": "Desain dan video"},
    # ElevenLabs hanya menerima client lewat dokumen metadata (CIMD), tanpa pendaftaran otomatis. Hermes punya dokumen
    # itu, OpenClaw 2026.12.24 tidak.
    {"name": "elevenlabs", "title": "ElevenLabs", "desc": "Buat suara, gambar, dan video AI di akun ElevenLabs (server resmi). "
     "Pemakaian memotong kredit akun. Di halaman izin, setujui yang diperlukan saja.",
     "url": "https://api.elevenlabs.io/v1/mcp", "auth": "oauth", "hm_only": True, "group": "Desain dan video"},
    {"name": "playwright", "title": "Playwright", "desc": "Kendalikan browser: buka halaman, klik, isi formulir, tangkapan layar. Butuh Node dan Chrome.",
     "command": "npx", "args": ["-y", "@playwright/mcp@latest", "--headless"], "group": "Riset dan web"},
    {"name": "fetch", "title": "Fetch", "desc": "Ambil isi satu halaman web sebagai teks (server resmi modelcontextprotocol). Butuh uv.",
     "command": "uvx", "args": ["mcp-server-fetch"], "group": "Riset dan web"},
    {"name": "brave-search", "title": "Brave Search", "desc": "Pencarian web dan berita lewat Brave Search API (server resmi Brave).",
     "command": "npx", "args": ["-y", "@brave/brave-search-mcp-server", "--transport", "stdio"], "env_key": "BRAVE_API_KEY",
     "group": "Riset dan web"},
    {"name": "firecrawl", "title": "Firecrawl", "desc": "Ambil isi situs (termasuk banyak halaman) jadi teks bersih (server resmi Firecrawl).",
     "command": "npx", "args": ["-y", "firecrawl-mcp"], "env_key": "FIRECRAWL_API_KEY", "group": "Riset dan web"},
]
# MCP resmi yang tidak ada di katalog Hermes tetapi sudah dipakai di server.
MCP_KNOWN = {"capcut": {"title": "CapCut", "desc": "MCP resmi CapCut (rilis baru): susun dan edit proyek CapCut dari agent."}}
MCP_GROUP = {"canva": "Desain dan video", "capcut": "Desain dan video", "figma": "Desain dan video", "gamma": "Desain dan video",
             "cloudinary": "Desain dan video", "comfy-cloud": "Desain dan video", "miro": "Desain dan video",
             "notion": "Produktivitas", "airtable": "Produktivitas", "asana": "Produktivitas", "clickup": "Produktivitas",
             "todoist": "Produktivitas", "monday": "Produktivitas", "dropbox": "Produktivitas", "calendly": "Produktivitas",
             "craft": "Produktivitas", "linear": "Produktivitas", "atlassian": "Produktivitas", "fireflies": "Produktivitas",
             "wordpress-com": "Produktivitas", "webflow": "Produktivitas",
             "context7": "Riset dan web", "deepwiki": "Riset dan web", "wolfram": "Riset dan web", "hugging_face": "Riset dan web",
             "microsoft-learn": "Riset dan web", "twelve-data": "Riset dan web"}


# ---- terminal semu untuk login ----
def clean_out(t):
    t = ANSI_RE.sub("", t).replace("\r\n", "\n")
    out = []
    for line in t.split("\n"):
        if "\r" in line:          # bilah progres menimpa barisnya sendiri
            line = line.split("\r")[-1]
        out.append(line)
    return "\n".join(out)


def login_public(s):
    if not s:
        return None
    return {"id": s["id"], "label": s["label"], "out": s["out"][-LOGIN_OUT_MAX:], "done": s["done"],
            "rc": s["rc"], "started": s["started"], "secret_prompt": s["secret"]}


def login_reader(s):
    fd = s["fd"]
    try:
        while True:
            if time.time() - s["started"] > LOGIN_TTL:
                os.kill(s["pid"], signal.SIGTERM)
                s["out"] += "\n[Waktu login habis (10 menit); dihentikan.]\n"
                break
            r, _, _ = select.select([fd], [], [], 1.0)
            if not r:
                continue
            try:
                data = os.read(fd, 4096)
            except OSError:
                break
            if not data:
                break
            txt = clean_out(data.decode("utf-8", "replace"))
            s["out"] = (s["out"] + txt)[-LOGIN_OUT_MAX * 2:]
            tail = s["out"][-300:].lower()
            s["secret"] = bool(re.search(r"(api key|token|secret|password|kata sandi)[^\n]*:\s*\**\s*$", tail))
    finally:
        try:
            _, st = os.waitpid(s["pid"], 0)
            s["rc"] = os.waitstatus_to_exitcode(st)
        except ChildProcessError:
            s["rc"] = s["rc"] if s["rc"] is not None else -1
        try:
            os.close(fd)
        except OSError:
            pass
        if s["relay"] and s["rc"] == 0 and not s["batal"]:
            # Perintahnya sudah selesai, tetapi gateway masih menunggu alamat hasil persetujuan (op_login_callback).
            s["out"] += ("\n[Setelah menyetujui di browser, salin alamat lengkap http://127.0.0.1:… dari bilah browser dan "
                         "tempel di kolom Alamat dari browser.]\n")
            s["rc"], s["tunggu"] = None, True
            while s["tunggu"] and not s["batal"] and time.time() - s["started"] < LOGIN_TTL:
                time.sleep(0.5)
            if s["rc"] is None:
                s["rc"] = 1
                s["out"] += "\n[Login %s.]\n" % ("dibatalkan" if s["batal"] else "habis waktunya (10 menit)")
            s["tunggu"] = False
        s["done"] = True
        invalidate(["conn"])
        print("login %s selesai (kode %s)" % (s["label"], s["rc"]), flush=True)


def login_start(user, script, label, relay=None):
    """Jalankan perintah login tetap sebagai `user` di pty. `script` hanya berisi teks tetap
    dan nilai yang sudah lolos regex; jawaban pemilik dikirim lewat login_input.
    relay: fungsi tanpa argumen -> bool, untuk perintah yang selesai sebelum pemilik menyetujui di browser
    (login MCP OpenClaw lewat gateway). Dipanggil setelah alamatnya diteruskan untuk memastikan login tersimpan."""
    with login_lock:
        cur = login["s"]
        if cur and not cur["done"]:
            raise Err("masih ada login yang berjalan: " + cur["label"])
        pw = pwd.getpwnam(user)
        pid, fd = pty.fork()
        if pid == 0:  # anak: langsung exec, tanpa menyentuh state thread lain
            try:
                os.execve("/usr/sbin/runuser", ["runuser", "-l", user, "-c", script],
                          {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                           "TERM": "dumb", "LANG": "C.UTF-8", "COLUMNS": "400", "NO_COLOR": "1"})
            finally:
                os._exit(127)
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 400, 0, 0))
        except OSError:
            pass
        s = {"id": str(int(time.time() * 1000)), "label": label, "pid": pid, "fd": fd, "out": "", "done": False,
             "rc": None, "started": time.time(), "secret": False, "user": pw.pw_name,
             "relay": relay, "tunggu": False, "batal": False}
        login["s"] = s
    threading.Thread(target=login_reader, args=(s,), daemon=True).start()
    print("login dimulai: %s" % label, flush=True)
    return login_public(s)


def cur_login(req):
    s = login["s"]
    if not s or req.get("sid") != s["id"]:
        raise Err("sesi login tidak dikenal; mulai lagi")
    return s


def op_login_poll(req):
    return {"login": login_public(cur_login(req))}


def op_login_input(req):
    s = cur_login(req)
    text = req.get("text")
    if s["done"]:
        raise Err("login sudah selesai")
    if not isinstance(text, str) or len(text) > 4096 or any(c in text for c in "\r\n\x03\x04"):
        raise Err("isian tidak sah")
    if s["tunggu"]:
        raise Err("tempel alamatnya di kolom Alamat dari browser")
    os.write(s["fd"], text.encode("utf-8") + b"\r")
    # Isian tidak dicatat. Yang tampil di layar hanya yang ditampilkan perintahnya sendiri
    # (prompt key menutupinya dengan bintang).
    s["out"] += "\n" if s["secret"] else ""
    return {"login": login_public(s)}


def op_login_callback(req):
    """Teruskan alamat localhost hasil login di browser pemilik ke pendengar callback perintah login."""
    s = cur_login(req)
    url = req.get("url")
    if s["done"]:
        raise Err("login sudah selesai")
    if not isinstance(url, str) or len(url) > 4000:
        raise Err("alamat tidak sah")
    u = urllib.parse.urlsplit(url.strip())
    if u.scheme != "http" or u.hostname not in ("localhost", "127.0.0.1", "::1") or not u.port:
        raise Err("tempel alamat lengkap yang diawali http://localhost:… atau http://127.0.0.1:…")
    target = urllib.parse.urlunsplit(("http", "127.0.0.1:%d" % u.port, u.path or "/", u.query, ""))
    try:
        with urllib.request.urlopen(target, timeout=20) as r:
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception:
        raise Err("perintah login tidak sedang menunggu di alamat itu (mungkin sudah habis waktunya)")
    s["out"] += "\n[Alamat dari browser diteruskan ke perintah login (jawaban %s).]\n" % code
    if s["tunggu"]:
        for _ in range(3):   # penukaran kode bisa selesai sesaat setelah halaman dijawab
            tersimpan = code < 400 and s["relay"]()
            if tersimpan or code >= 400:
                break
            time.sleep(2)
        if not tersimpan:
            raise Err("login belum tersimpan (jawaban %s); alamatnya mungkin salah atau kedaluwarsa. Batalkan lalu login lagi" % code)
        s["out"] += "\n[Login tersimpan.]\n"
        s["rc"], s["tunggu"] = 0, False
    return {"login": login_public(s)}


def op_login_cancel(req):
    s = cur_login(req)
    if s["tunggu"] or s["done"]:
        s["batal"] = True
    else:
        s["batal"] = True
        try:
            os.killpg(os.getpgid(s["pid"]), signal.SIGTERM)
        except OSError:
            try:
                os.kill(s["pid"], signal.SIGTERM)
            except OSError:
                pass
    return {"ok": True}


# ---- status penyedia model ----
HM_AUTH_HEAD = re.compile(r"^(\S+) \((\d+) credentials?\):\s*$")
HM_AUTH_ROW = re.compile(r"^\s+#(\d+)\s+(.*\S)\s+(\S+)\s+id=([A-Za-z0-9]+)")


def hm_auth_list():
    r = hm_cli("hermes auth list", timeout=60)
    out, cur = [], None
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        m = HM_AUTH_HEAD.match(line)
        if m:
            cur = m.group(1)
            continue
        m = HM_AUTH_ROW.match(line)
        if m and cur:
            out.append({"provider": cur, "label": m.group(2).strip()[:80], "type": m.group(3), "id": m.group(4)})
    if r.returncode != 0:
        raise Err("daftar login Hermes tidak terbaca")
    return out


def oc_status(aid):
    d = first_json(oc_cli("openclaw models status --json --agent %s" % aid, timeout=120).stdout)
    a = d.get("auth") or {}
    rows = []
    st = {p.get("provider"): p.get("status") for p in ((a.get("oauth") or {}).get("providers") or [])}
    for p in a.get("providers") or []:
        prov = p.get("provider")
        prof = p.get("profiles") or {}
        eff = p.get("effective") or {}
        if eff.get("kind") == "synthetic":
            rows.append({"provider": prov, "label": str(eff.get("detail") or "")[:80], "type": "cli", "status": "ok"})
            continue
        for lb in prof.get("labels") or []:
            rows.append({"provider": prov, "label": str(lb)[:100], "type": "profile", "status": st.get(prov) or "ok"})
    return rows


def hm_conf_full():
    try:
        c = yaml.safe_load(read_file("hermes", HM_CONF) or "") or {}
    except (yaml.YAMLError, Err):
        raise Err("pengaturan Hermes tidak terbaca")
    return c if isinstance(c, dict) else {}


def build_conn():
    oc_agents = oc_pusat_agents()
    fns = ([hm_auth_list, hm_conf_full, oc_conf] + [(lambda aid=a["id"]: oc_status(aid)) for a in oc_agents]
           + [gemini_plugin_info])
    res = par(*fns)
    errors = []
    hm_rows = res[0][1] if res[0][0] else []
    if not res[0][0]:
        errors.append("Login Hermes tidak terbaca.")
    hc = res[1][1] if res[1][0] else {}
    oc = res[2][1] if res[2][0] else {}
    tiles = {p["id"]: {"hermes": [], "openclaw": []} for p in PROVIDERS}
    tiles["custom"] = {"hermes": [], "openclaw": []}
    for r in hm_rows:
        t = HM_PROV_TILE.get(r["provider"])
        if t:
            tiles[t]["hermes"].append(dict(r, status="ok"))
    gp = res[-1][1] if res[-1][0] else {"installed": False, "enabled": False, "login": None}
    if gp["login"] and not any(r["provider"] == GEMINI_PLUGIN for r in tiles["gemini"]["hermes"]):
        tiles["gemini"]["hermes"].append({"provider": GEMINI_PLUGIN, "label": "Akun Google lewat agy (tidak resmi)",
                                          "type": "oauth", "id": None, "status": "ok"})
    for i, a in enumerate(oc_agents):
        ok, rows = res[3 + i]
        if not ok:
            errors.append("Login OpenClaw agent %s tidak terbaca." % a["name"])
            continue
        for r in rows:
            t = OC_PROV_TILE.get(r["provider"])
            if t:
                tiles[t]["openclaw"].append(dict(r, agent=a["name"], agent_id=a["id"]))
    preset = {p["hm_custom"]["name"]: p["id"] for p in PROVIDERS if p.get("hm_custom")}
    for name, v in (hc.get("providers") or {}).items():
        if isinstance(v, dict) and name in preset:
            tiles[preset[name]]["hermes"].append({"provider": name, "label": "API key di " + str(v.get("key_env") or "-"),
                                                  "type": "api_key", "id": None, "custom": name, "status": "ok"})
    custom = custom_conns(hc, oc) if res[1][0] and res[2][0] else []
    if not res[2][0]:
        errors.append("Pengaturan OpenClaw tidak terbaca.")
    provs = []
    for p in PROVIDERS:
        d = {k: p.get(k) for k in ("id", "name", "icon", "desc", "oauth_label", "api_label", "no_oauth", "oc_oauth_note",
                                   "hm_custom")}
        d["methods"] = {"hermes": sorted(p["hm"]), "openclaw": sorted(p["oc"])}
        if p.get("plugin"):
            d["plugin"] = dict(gp, id=p["plugin"], warn=GEMINI_PLUGIN_WARN, agy=os.path.exists(AGY_BIN),
                               repo="https://github.com/neerazz/hermes-antigravity-oauth")
            if gp["enabled"]:
                d["methods"]["hermes"] = sorted(d["methods"]["hermes"] + ["oauth"])
        d["accounts"] = tiles[p["id"]]
        provs.append(d)
    if bool(tiles["opencode"]["hermes"]) != bool(ozstate["data"]):
        ozstate["dirty"] = True   # key OpenCode baru disimpan/dihapus: daftar model gratis dibaca ulang
    if bool(tiles["nvidia"]["hermes"]) != bool(nvstate["data"]):
        nvstate["dirty"] = True
    if bool(tiles["openrouter"]["hermes"]) != bool(orstate["data"]):
        orstate["dirty"] = True
    mcp = build_mcp()
    errors += mcp.pop("errors")
    return {"providers": provs, "custom": custom, "oc_agents": [{"id": a["id"], "name": a["name"], "main": a["main"]} for a in oc_agents],
            "mcp": mcp, "errors": errors}


def gemini_plugin_info():
    inst, en = gemini_plugin_state()
    login_ok = None
    if en:
        # Hermes tidak menyimpan token untuk plugin ini; statusnya dicek langsung lewat agy.
        r = hm_cli("hermes auth status %s" % GEMINI_PLUGIN, timeout=90)
        login_ok = ("%s: logged in" % GEMINI_PLUGIN) in r.stdout.decode("utf-8", "replace")
    return {"installed": inst, "enabled": en, "login": login_ok}


def op_conn(req):
    j = last_job()
    if j and j.get("kind") == "plugin" and j["state"] != "running" and (j.get("ended") or 0) > cstate["t"]:
        cstate["dirty"] = True    # plugin baru dipasang/dicopot: status Koneksi dibaca ulang
        gstate["dirty"] = True
    out = dict(cached(cstate, build_conn, CONN_TTL, req))
    out["custom"] = [dict(c, test=ctest.get(c["name"])) for c in out.get("custom") or []]
    s = login["s"]
    out["login"] = login_public(s) if s and not s["done"] else None
    return out


def oc_main_agent(req):
    aid = req.get("agent")
    for a in oc_pusat_agents():
        if a["id"] == aid or (aid is None and a["main"]):
            return a
    raise Err("agent OpenClaw tidak dikenal")


def op_conn_login(req):
    p = PROV.get(req.get("provider"))
    system, method = req.get("system"), req.get("method")
    if not p or system not in SYSTEMS or method not in ("oauth", "api"):
        raise Err("permintaan tidak sah")
    if system == "hermes":
        hid = p["hm"].get(method)
        if p.get("hm_custom"):
            raise Err("untuk Hermes, key %s diisi di kolom API key lalu Simpan" % p["name"])
        if p.get("plugin") and method == "oauth":
            if not gemini_plugin_state()[1]:
                raise Err("pasang dan nyalakan dulu plugin OAuth Gemini")
            hid = p["plugin"]
        if not hid:
            raise Err("cara login ini tidak tersedia untuk Hermes")
        # --label: tanpa ini Hermes bertanya "Label (optional…)" setelah key ditempel, dan login
        # menggantung sampai waktu habis bila pemilik tidak tahu harus menjawab lagi.
        script = "hermes auth add %s --type %s" % (hid, "oauth --no-browser" if method == "oauth" else "api-key --label dashboard")
        if hid == GEMINI_PLUGIN:
            script = "hermes auth add %s --no-browser" % hid
        label = "%s untuk Hermes (%s)" % (p["name"], "OAuth" if method == "oauth" else "API key")
        return {"login": login_start("hermes", script, label)}
    x = p["oc"].get(method)
    if not x:
        raise Err("cara login ini tidak tersedia untuk OpenClaw")
    a = oc_main_agent(req)
    if method == "api":
        script = "openclaw models auth paste-api-key --provider %s --agent %s" % (x, a["id"])
    else:
        script = "openclaw models auth login --provider %s --method %s --agent %s" % (x[0], x[1], a["id"])
    label = "%s untuk OpenClaw %s (%s)" % (p["name"], a["name"], "OAuth" if method == "oauth" else "API key")
    return {"login": login_start("openclaw", script, label)}


def op_conn_remove(req):
    """Putuskan satu login Hermes. Login OpenClaw hanya bisa dihapus saat gateway mati,
    jadi diarahkan ke halaman Models di OpenClaw Control."""
    prov, cid = req.get("provider"), req.get("id")
    if prov not in HM_PROV_TILE or not isinstance(cid, str) or not re.match(r"^[A-Za-z0-9]{3,40}$", cid):
        raise Err("permintaan tidak sah")
    if not any(r["provider"] == prov and r["id"] == cid for r in hm_auth_list()):
        raise Err("login itu tidak ada")
    with wlock:
        r = hm_cli("hermes auth remove %s %s" % (prov, cid), timeout=60)
    hm_ok(r, "hapus login")
    print("hapus login hermes %s %s" % (prov, cid), flush=True)
    return {"ok": True}


def env_name(name):
    return re.sub(r"[^A-Z0-9]", "_", name.upper()) + "_API_KEY"


OC_ENV = OC_HOME + "/.env"


def set_env_line(key, value, user="hermes", unit=""):
    """Tulis/ganti satu baris KEY=value di ~/.hermes/.env (atau ~/.openclaw/.env untuk user
    openclaw; `unit` = OpenClaw unit). value None = hapus barisnya. Berkas dijaga 600 (hanya pemiliknya)."""
    path = HM_HOME + "/.env" if user == "hermes" else OC_ENV
    run = hm_cli if user == "hermes" else oc_cli
    if unit:
        inst = oc_inst(unit)
        user, path = inst["user"], inst["home"] + "/.env"
        run = functools.partial(oc_cli, unit=unit)
    r = run("umask 077; touch %s; chmod 600 %s" % (path, path), timeout=20)
    if r.returncode != 0:
        raise Err("berkas .env tidak bisa disiapkan")
    lines = [ln for ln in read_file(user, path).split("\n") if not ln.startswith(key + "=")]
    while lines and lines[-1] == "":
        lines.pop()
    if value is not None:
        lines.append("%s=%s" % (key, value))
    write_file(user, path, "\n".join(lines) + "\n")


def op_conn_custom(req):
    name, url, key = req.get("name"), req.get("url"), req.get("key")
    if not isinstance(name, str) or not CUSTOM_RE.match(name):
        raise Err("nama: huruf kecil, angka, dan tanda hubung, 2-31 karakter")
    if not isinstance(url, str) or not URL_RE.match(url.strip()):
        raise Err("alamat harus diawali http:// atau https://")
    if key not in (None, "") and (not isinstance(key, str) or not KEY_RE.match(key.strip())):
        raise Err("key tidak sah")
    if name in HM_PROV_TILE or name in ("custom", "providers"):
        raise Err("nama itu dipakai penyedia bawaan")
    spec = {"api": url.strip()}
    with wlock:
        if key:
            ev = env_name(name)
            set_env_line(ev, key.strip())
            spec["key_env"] = ev
        r = hm_cli(HM_ENV + "hermes config set providers.%s %s" % (name, shlex.quote(json.dumps(spec))), timeout=60)
    hm_ok(r, "simpan endpoint")
    print("endpoint hermes %s -> %s%s" % (name, spec["api"], " (dengan key)" if key else ""), flush=True)
    return {"ok": True}


def hm_custom_unset(name, v):
    r = hm_cli(HM_ENV + "hermes config unset providers.%s" % name, timeout=60)
    hm_ok(r, "hapus endpoint")
    ev = v.get("key_env") if isinstance(v, dict) else None
    if isinstance(ev, str) and ev == env_name(name):
        set_env_line(ev, None)


def op_conn_custom_remove(req):
    """Hapus koneksi model custom dari Hermes dan/atau OpenClaw (system kosong = keduanya),
    beserta key-nya di berkas .env agent."""
    name, system = req.get("name"), req.get("system")
    if not isinstance(name, str) or not CUSTOM_RE.match(name) or system not in (None, "hermes", "openclaw"):
        raise Err("nama tidak sah")
    hc, oc = hm_conf_full(), oc_conf()
    hv = (hc.get("providers") or {}).get(name)
    ocv = ((oc.get("models") or {}).get("providers") or {}).get(name)
    off = custom_off()
    done = []
    with wlock:
        if system in (None, "hermes") and isinstance(hv, dict):
            hm_custom_unset(name, hv)
            done.append("Hermes")
        if system in (None, "openclaw") and (isinstance(ocv, dict) or name in off):
            if isinstance(ocv, dict):
                oc_custom_unset(name)
            if name in off:
                off.pop(name)
                save_custom_off(off)
            set_env_line(env_name(name), None, "openclaw")
            done.append("OpenClaw")
    if not done:
        raise Err("koneksi itu tidak ada")
    ctest.pop(name, None)
    mstate["dirty"] = mstate["data"] is not None
    print("hapus koneksi model %s dari %s" % (name, ", ".join(done)), flush=True)
    return {"ok": True, "done": done}


# ---- Koneksi model custom: endpoint kompatibel OpenAI atau Anthropic, untuk Hermes dan OpenClaw ----
# Hermes: providers.<nama> di config.yaml (api, transport, models, key_env, enabled).
# OpenClaw: models.providers.<nama> di openclaw.json (baseUrl, api, models, apiKey dari .env).
# OpenClaw tidak punya saklar mati untuk provider, jadi provider yang dimatikan dipindah ke
# CUSTOM_OFF (tanpa key; key tetap di ~/.openclaw/.env) dan dikembalikan saat dinyalakan.
CUSTOM_OFF = "/var/lib/server-dash/custom-off.json"
CUSTOM_API = {"openai": ("chat_completions", "openai-completions"),
              "anthropic": ("anthropic_messages", "anthropic-messages")}
CUSTOM_MODELS_MAX = 40
ctest = {}    # nama -> hasil tes terakhir {ok, ms, error, t}


def custom_off():
    try:
        with open(CUSTOM_OFF, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_custom_off(d):
    tmp = CUSTOM_OFF + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CUSTOM_OFF)


def custom_reserved():
    return (set(HM_PROV_TILE) | set(OC_PROV_TILE) | {"custom", "providers"}
            | {p["hm_custom"]["name"] for p in PROVIDERS if p.get("hm_custom")})


def model_ids(ms):
    if isinstance(ms, dict):
        ms = list(ms)
    out = []
    for m in ms if isinstance(ms, list) else []:
        i = m.get("id") if isinstance(m, dict) else m
        if isinstance(i, str) and i.strip() and not i.startswith("__") and i.strip() not in out:
            out.append(i.strip()[:80])
    return out[:CUSTOM_MODELS_MAX]


def custom_conns(hc, oc):
    """Satu baris per nama koneksi custom, dengan status di tiap sistem."""
    preset = {p["hm_custom"]["name"] for p in PROVIDERS if p.get("hm_custom")}
    rows = {}

    def row(name, url, api, models):
        r = rows.setdefault(name, {"name": name, "url": url, "api": api, "models": models,
                                   "hermes": None, "openclaw": None})
        r["models"] = r["models"] or models
        return r
    for name, v in (hc.get("providers") or {}).items():
        if isinstance(name, str) and isinstance(v, dict) and name not in preset:
            tr = str(v.get("transport") or v.get("api_mode") or "")
            r = row(name, str(v.get("api") or v.get("url") or v.get("base_url") or "")[:200],
                    "anthropic" if "anthropic" in tr else "openai",
                    model_ids(v.get("models")) or model_ids([v.get("default_model")]))
            r["hermes"] = {"enabled": v.get("enabled", True) not in (False, "false"), "key": bool(v.get("key_env")),
                           "url": r["url"], "api": r["api"]}
    ocp = ((oc.get("models") or {}).get("providers") or {})
    items = [(n, v, True) for n, v in ocp.items()] + [(n, v, False) for n, v in custom_off().items() if n not in ocp]
    for name, v, on in items:
        if isinstance(name, str) and isinstance(v, dict):
            url, api = str(v.get("baseUrl") or "")[:200], "anthropic" if str(v.get("api") or "").startswith("anthropic") else "openai"
            r = row(name, url, api, model_ids(v.get("models")))
            r["openclaw"] = {"enabled": on, "key": bool(v.get("apiKey")), "url": url, "api": api}
            r["beda"] = bool(r["hermes"]) and r["hermes"]["url"].rstrip("/") != url.rstrip("/")
    return sorted(rows.values(), key=lambda r: r["name"])


def env_get(key, user):
    path = HM_HOME + "/.env" if user == "hermes" else OC_ENV
    for ln in read_file(user, path).split("\n"):
        if ln.startswith(key + "="):
            return ln[len(key) + 1:].strip() or None
    return None


def asal(url):
    """(skema, host, port) sebuah alamat; None bila tidak terbaca."""
    import urllib.parse
    try:
        u = urllib.parse.urlsplit(url.strip())
        return (u.scheme.lower(), u.hostname, u.port or {"http": 80, "https": 443}.get(u.scheme.lower())) if u.hostname else None
    except ValueError:
        return None


def custom_key(cur, name, system, url):
    """Key tersimpan koneksi custom di satu sistem, hanya bila alamatnya menuju server yang sama dengan yang
    tersimpan di sistem itu. Tiap agent bisa mengubah alamat di pengaturannya sendiri, jadi key milik satu
    sistem tidak boleh terkirim ke alamat dari sistem lain."""
    x = (cur or {}).get(system)
    if not x or not x["key"]:
        return None
    if asal(url) is None or asal(url) != asal(x["url"]):
        raise Err("alamatnya berbeda dari yang tersimpan di %s; isi API key-nya lagi" % SYSTEMS[system]["label"])
    return env_get(env_name(name), system)


def oc_custom_unset(name):
    r = oc_cli("openclaw config unset models.providers.%s" % name, timeout=120)
    if r.returncode != 0:
        oc_patch({"models": {"providers": {name: None}}}, "hapus provider custom")


def custom_req(req):
    name, url, api, key = req.get("name"), req.get("url"), req.get("api") or "openai", req.get("key")
    if not isinstance(name, str) or not CUSTOM_RE.match(name):
        raise Err("nama: huruf kecil, angka, dan tanda hubung, 2-31 karakter")
    if not isinstance(url, str) or not URL_RE.match(url.strip()):
        raise Err("alamat harus diawali http:// atau https://")
    if api not in CUSTOM_API:
        raise Err("jenis tidak sah")
    if key not in (None, "") and (not isinstance(key, str) or not KEY_RE.match(key.strip())):
        raise Err("key tidak sah")
    models = req.get("models") or []
    if not isinstance(models, list) or len(models) > CUSTOM_MODELS_MAX \
            or any(not isinstance(m, str) or not MODEL_RE.match(m.strip()) for m in models):
        raise Err("nama model tidak sah (maks. %d model)" % CUSTOM_MODELS_MAX)
    targets = req.get("targets")
    if not isinstance(targets, list) or not targets or any(t not in SYSTEMS for t in targets):
        raise Err("pilih minimal satu: Hermes atau OpenClaw")
    return name, url.strip().rstrip("/"), api, (key or "").strip() or None, list(dict.fromkeys(m.strip() for m in models)), targets


def oc_custom_spec(url, api, models, has_key, ev):
    spec = {"baseUrl": url, "api": CUSTOM_API[api][1], "models": [{"id": m, "name": m} for m in models]}
    if has_key:
        spec["apiKey"] = "${%s}" % ev   # dibaca dari ~/.openclaw/.env (cara di dokumentasi OpenClaw)
    return spec


def op_conn_custom_save(req):
    """Tambah (new=true) atau ubah koneksi model custom. Key kosong saat mengubah = key lama dipakai."""
    name, url, api, key, models, targets = custom_req(req)
    if name in custom_reserved():
        raise Err("nama itu dipakai penyedia bawaan")
    if not models:
        # Tanpa nama model, koneksi tersimpan tapi tidak ada model yang muncul di pilihan agent.
        raise Err("isi minimal satu nama model (klik Tes untuk melihat model yang tersedia)")
    hc, oc = hm_conf_full(), oc_conf()
    cur = next((c for c in custom_conns(hc, oc) if c["name"] == name), None)
    if req.get("new") and cur:
        raise Err("nama itu sudah dipakai koneksi lain")
    if not req.get("new") and not cur:
        raise Err("koneksi itu tidak ada")
    ev = env_name(name)
    keys = {t: key or custom_key(cur, name, t, url) for t in targets}
    for t in targets:  # sistem yang baru ditambahkan memakai key sistem yang sudah ada
        if not keys[t] and cur and not cur[t]:
            keys[t] = next((k for k in (custom_key(cur, name, o, url) for o in SYSTEMS if o != t) if k), None)
    done = []
    with wlock:
        if "hermes" in targets:
            spec = {"api": url, "transport": CUSTOM_API[api][0]}
            if models:
                spec["models"], spec["default_model"] = models, models[0]
            if keys["hermes"]:
                set_env_line(ev, keys["hermes"])
                spec["key_env"] = ev
            if cur and cur["hermes"] and not cur["hermes"]["enabled"]:
                spec["enabled"] = False
            r = hm_cli(HM_ENV + "hermes config set providers.%s %s" % (name, shlex.quote(json.dumps(spec))), timeout=60)
            hm_ok(r, "simpan koneksi")
            done.append("Hermes")
        elif cur and cur["hermes"]:
            hm_custom_unset(name, (hc.get("providers") or {}).get(name))
        if "openclaw" in targets:
            if keys["openclaw"]:
                set_env_line(ev, keys["openclaw"], "openclaw")
            spec = oc_custom_spec(url, api, models, bool(keys["openclaw"]), ev)
            if cur and cur["openclaw"] and not cur["openclaw"]["enabled"]:
                off = custom_off()
                off[name] = spec
                save_custom_off(off)
            else:
                if cur and cur["openclaw"]:
                    oc_custom_unset(name)   # ganti utuh: model yang dibuang ikut hilang
                oc_patch({"models": {"mode": "merge", "providers": {name: spec}}}, "simpan provider custom")
            done.append("OpenClaw")
        elif cur and cur["openclaw"]:
            if cur["openclaw"]["enabled"]:
                oc_custom_unset(name)
            off = custom_off()
            if off.pop(name, None) is not None:
                save_custom_off(off)
            set_env_line(ev, None, "openclaw")
    mstate["dirty"] = mstate["data"] is not None
    print("koneksi model %s -> %s (%s, %d model%s) di %s" % (name, url, api, len(models), ", dengan key" if any(keys.values()) else "",
                                                             ", ".join(done)), flush=True)
    return {"ok": True, "done": done}


def op_conn_custom_toggle(req):
    name, en = req.get("name"), req.get("enabled")
    if not isinstance(name, str) or not CUSTOM_RE.match(name) or not isinstance(en, bool):
        raise Err("permintaan tidak sah")
    hc, oc = hm_conf_full(), oc_conf()
    cur = next((c for c in custom_conns(hc, oc) if c["name"] == name), None)
    if not cur:
        raise Err("koneksi itu tidak ada")
    with wlock:
        if cur["hermes"] and cur["hermes"]["enabled"] != en:
            r = hm_cli(HM_ENV + "hermes config set providers.%s.enabled %s" % (name, "true" if en else "false"), timeout=60)
            hm_ok(r, "nyala/mati koneksi")
        if cur["openclaw"] and cur["openclaw"]["enabled"] != en:
            off = custom_off()
            if en:
                oc_patch({"models": {"mode": "merge", "providers": {name: off[name]}}}, "nyalakan provider custom")
                off.pop(name)
            else:
                off[name] = ((oc.get("models") or {}).get("providers") or {})[name]
                save_custom_off(off)   # simpan dulu, baru hapus dari OpenClaw
                oc_custom_unset(name)
            save_custom_off(off)
    mstate["dirty"] = mstate["data"] is not None
    print("koneksi model %s %s" % (name, "nyala" if en else "mati"), flush=True)
    return {"ok": True}


def custom_uji(url, api, key):
    import urllib.error
    import urllib.request
    hd = {"User-Agent": "server-dash", "Accept": "application/json"}
    if key and api == "anthropic":
        hd.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
    elif key:
        hd["Authorization"] = "Bearer " + key
    t0 = time.time()
    res = {"ok": False, "models": []}
    try:
        with urllib.request.urlopen(urllib.request.Request(url.strip().rstrip("/") + "/models", headers=hd), timeout=20) as r:
            body = r.read(4 * 1024 * 1024)
        d = json.loads(body.decode("utf-8", "replace"))
        lst = (d.get("data") or d.get("models") or []) if isinstance(d, dict) else d if isinstance(d, list) else []
        ids = []
        for m in lst[:400] if isinstance(lst, list) else []:
            i = m.get("id") if isinstance(m, dict) else m
            if isinstance(i, str) and MODEL_RE.match(i) and i not in ids:
                ids.append(i)
        res.update(ok=True, models=ids, total=len(lst) if isinstance(lst, list) else 0)
    except urllib.error.HTTPError as e:
        res["error"] = "HTTP %d%s" % (e.code, " (key salah atau belum diisi)" if e.code in (401, 403) else
                                      " (alamat /models tidak ada; endpoint mungkin tetap bisa dipakai)" if e.code == 404 else "")
    except ValueError:
        res["error"] = "jawaban bukan JSON; periksa alamat (biasanya diakhiri /v1)"
    except Exception as e:
        reason = getattr(e, "reason", e)
        res["error"] = "tidak tersambung: %s" % str(reason)[:160]
    res["ms"] = int((time.time() - t0) * 1000)
    return res


def op_conn_custom_test(req):
    """Tes endpoint lewat GET <base>/models. Dipakai untuk koneksi tersimpan (name saja) atau
    isian formulir (url, api, key) sebelum disimpan; key kosong = key tersimpan dipakai."""
    name, url, api, key = req.get("name"), req.get("url"), req.get("api") or "openai", req.get("key")
    if name is not None and (not isinstance(name, str) or not CUSTOM_RE.match(name)):
        raise Err("nama tidak sah")
    cur = None
    if name:
        cur = next((c for c in custom_conns(hm_conf_full(), oc_conf()) if c["name"] == name), None)
    if key not in (None, "") and (not isinstance(key, str) or not KEY_RE.match(key.strip())):
        raise Err("key tidak sah")
    key = (key or "").strip() or None
    if not url and cur:  # koneksi tersimpan: tiap sistem diuji dengan alamat dan key miliknya sendiri
        uji = {}
        for x in SYSTEMS:
            if cur[x]:
                uji.setdefault((cur[x]["url"], cur[x]["api"], key or custom_key(cur, name, x, cur[x]["url"])), []).append(SYSTEMS[x]["label"])
    else:
        if api not in CUSTOM_API:
            raise Err("jenis tidak sah")
        if not isinstance(url, str) or not URL_RE.match(url.strip()):
            raise Err("alamat harus diawali http:// atau https://")
        if not key and cur:
            beda = None
            for x in SYSTEMS:
                try:
                    key = key or custom_key(cur, name, x, url)
                except Err as e:
                    beda = e
            if not key and beda:
                raise beda
        uji = {(url, api, key): []}
    hasil = []
    for (u, a, k), di in uji.items():
        r = custom_uji(u, a, k) if URL_RE.match(u.strip()) else {"ok": False, "models": [], "ms": 0, "error": "alamat tidak sah"}
        if not r["ok"] and len(uji) > 1:
            r["error"] = "%s: %s" % (" & ".join(di), r.get("error"))
        hasil.append(r)
    res = next((r for r in hasil if not r["ok"]), hasil[0])
    if cur:
        ctest[name] = {"ok": res["ok"], "ms": res["ms"], "error": res.get("error"), "t": int(time.time())}
    return res


# ---- MCP ----
def mcp_catalog():
    out = [{"name": n, "title": n.replace("_", " ").replace("-", " ").title(), "desc": desc, "auth": auth, "url": url,
            "official": True, "group": MCP_GROUP.get(n, "Lainnya")} for n, auth, url, desc in MCP_HERMES]
    for x in MCP_EXTRA:
        e = dict(x, official=True)
        e.setdefault("auth", "env" if x.get("env_key") else "none")
        out.append(e)
    return out


def mcp_targets():
    """Agent utama yang bisa diberi MCP. id: hermes, openclaw (pusat), atau openclaw~<unit>."""
    nama = {}
    for c in (papan.CFG.get("ruang") or {}).values():
        if c.get("system") == "hermes":
            nama.setdefault("hermes", c.get("main"))
        elif c.get("system") == "openclaw":
            uk = oc_split(c.get("agent") or "")[0]
            if uk is not None:
                nama.setdefault("openclaw" + (UNIT_SEP + uk if uk else ""), c.get("main"))
    out = [{"id": "hermes", "system": "hermes", "name": nama.get("hermes") or "Hermes", "label": "Hermes"}]
    for i in oc_insts():
        tid = "openclaw" + (UNIT_SEP + i["key"] if i["key"] else "")
        out.append({"id": tid, "system": "openclaw", "name": nama.get(tid) or ("OpenClaw " + i["label"]),
                    "label": "OpenClaw " + i["label"]})
    return out


def mcp_target(tid):
    """Id tujuan dari permintaan -> (sistem, kunci unit). Hanya tujuan yang terdaftar."""
    if not isinstance(tid, str) or tid not in [t["id"] for t in mcp_targets()]:
        raise Err("agent tujuan tidak dikenal")
    system, _, uk = tid.partition(UNIT_SEP)
    return system, uk


def mcp_conf(tid):
    """Server MCP yang tersimpan di satu tujuan."""
    system, uk = mcp_target(tid)
    if system == "hermes":
        d = hm_conf_full().get("mcp_servers")
    elif not uk:
        d = (oc_conf().get("mcp") or {}).get("servers")
    else:
        inst = oc_inst(uk)
        try:
            c = json.loads(read_file(inst["user"], inst["home"] + "/openclaw.json") or "{}")
        except (ValueError, Err):
            raise Err("pengaturan OpenClaw %s tidak terbaca" % inst["label"])
        d = (c.get("mcp") or {}).get("servers")
    return d if isinstance(d, dict) else {}


def build_mcp():
    targets, servers, errors = mcp_targets(), {}, []
    for t in targets:
        try:
            conf = mcp_conf(t["id"])
        except Exception as e:
            print("MCP %s: %r" % (t["id"], e), flush=True)
            errors.append("Daftar MCP %s tidak terbaca." % t["name"])
            t["galat"] = True
            continue
        for name, v in conf.items():
            if isinstance(v, dict) and isinstance(name, str):
                servers.setdefault(name, {"name": name, "di": {}})["di"][t["id"]] = {
                    "url": str(v.get("url") or "")[:200], "command": str(v.get("command") or "")[:80],
                    "auth": str(v.get("auth") or ("header" if v.get("headers") else "")),
                    "enabled": v.get("enabled", True) is not False}
    cat = mcp_catalog()
    byname = {c["name"]: c for c in cat}
    for s in servers.values():
        c = byname.get(s["name"]) or MCP_KNOWN.get(s["name"])
        s["title"] = c["title"] if c else s["name"]
        s["desc"] = c["desc"] if c else ""
        s["official"] = bool(c)
        s["hm_only"] = bool(c and c.get("hm_only"))
    return {"targets": targets, "servers": sorted(servers.values(), key=lambda s: s["name"]),
            "catalog": [c for c in cat if c["name"] not in servers], "errors": errors}


def mcp_spec(req):
    """Definisi server dari katalog atau dari isian pemilik: (nama, spec umum, env_key)."""
    name = req.get("name")
    if not isinstance(name, str) or not MCP_NAME_RE.match(name):
        raise Err("nama: huruf kecil, angka, - dan _, diawali huruf, maks. 40")
    c = next((x for x in mcp_catalog() if x["name"] == name), None) if req.get("catalog") else None
    if req.get("catalog"):
        if not c:
            raise Err("tidak ada di katalog")
        return name, c, c.get("env_key")
    url, cmd, auth = req.get("url"), req.get("command"), req.get("auth")
    if url:
        if not isinstance(url, str) or not URL_RE.match(url.strip()) or not url.startswith("https://"):
            raise Err("alamat MCP harus diawali https://")
        if auth not in ("none", "oauth", "header"):
            raise Err("cara login tidak sah")
        return name, {"name": name, "url": url.strip(), "auth": auth}, None
    if isinstance(cmd, str) and cmd.strip():
        parts = shlex.split(cmd.strip())
        if not parts or parts[0] not in ("npx", "uvx", "node", "python3", "bunx") or len(cmd) > 300 \
                or any(re.search(r"[;&|`$<>\\]", p) for p in parts):
            raise Err("perintah harus diawali npx, uvx, bunx, node, atau python3, tanpa karakter shell")
        return name, {"name": name, "command": parts[0], "args": parts[1:], "auth": "none"}, None
    raise Err("isi alamat atau perintah")


def op_mcp_add(req):
    name, spec, env_key = mcp_spec(req)
    targets = req.get("targets")
    if not isinstance(targets, list) or not targets or len(targets) > 20:
        raise Err("pilih minimal satu agent")
    nama = {t["id"]: t["name"] for t in mcp_targets()}
    tuju = [(t,) + mcp_target(t) for t in dict.fromkeys(x if isinstance(x, str) else "" for x in targets)]
    hm_only = spec.get("hm_only") or any(x.get("hm_only") and x["url"] == spec.get("url") for x in MCP_EXTRA if x.get("url"))
    if hm_only and any(system != "hermes" for _, system, _ in tuju):
        raise Err("server ini hanya tersedia untuk Hermes")
    secret = req.get("secret")
    if (env_key or spec.get("auth") == "header") and (not isinstance(secret, str) or not KEY_RE.match(secret.strip())):
        raise Err("key/token wajib diisi")
    secret = secret.strip() if isinstance(secret, str) else None
    done = []
    with wlock:
        if "hermes" in nama and "hermes" in targets:
            cfg = {"enabled": True}
            if spec.get("url"):
                cfg["url"] = spec["url"]
                if spec.get("auth") == "oauth":
                    cfg["auth"] = "oauth"
                elif spec.get("auth") == "header":
                    ev = env_name("mcp-" + name)
                    set_env_line(ev, secret)
                    cfg["headers"] = {"Authorization": "Bearer ${%s}" % ev}
            else:
                cfg["command"], cfg["args"] = spec["command"], spec["args"]
                if env_key:
                    set_env_line(env_key, secret)
                    cfg["env"] = {env_key: "${%s}" % env_key}
            r = hm_cli(HM_ENV + "hermes config set mcp_servers.%s %s" % (name, shlex.quote(json.dumps(cfg))),
                       timeout=60)
            hm_ok(r, "tambah MCP Hermes")
            done.append(nama["hermes"])
        for tid, system, uk in tuju:
            if system != "openclaw":
                continue
            cfg = {}
            if spec.get("url"):
                cfg = {"url": spec["url"], "transport": "streamable-http"}
                if spec.get("auth") == "oauth":
                    cfg["auth"] = "oauth"
                elif spec.get("auth") == "header":
                    ev = env_name("mcp-" + name)
                    set_env_line(ev, secret, "openclaw", uk)
                    cfg["headers"] = {"Authorization": "Bearer ${%s}" % ev}
            else:
                cfg = {"command": spec["command"], "args": spec["args"]}
                if env_key:
                    set_env_line(env_key, secret, "openclaw", uk)
                    cfg["env"] = {env_key: "${%s}" % env_key}
            r = oc_cli("openclaw mcp set %s %s" % (name, shlex.quote(json.dumps(cfg))), timeout=120, unit=uk)
            if r.returncode != 0:
                print("galat MCP OpenClaw:", (r.stdout + r.stderr).decode("utf-8", "replace")[-300:], flush=True)
                raise Err("MCP gagal ditambahkan ke %s" % nama[tid] + (" (%s sudah)" % ", ".join(done) if done else ""))
            done.append(nama[tid])
    print("MCP %s ditambahkan ke %s" % (name, ", ".join(done)), flush=True)
    return {"ok": True, "oauth": spec.get("auth") == "oauth", "done": done}


def mcp_existing(req):
    """(nama MCP, sistem, kunci unit, nama agent) untuk MCP yang memang terpasang di tujuan itu."""
    name, tid = req.get("name"), req.get("system")
    if not isinstance(name, str) or not MCP_NAME_RE.match(name):
        raise Err("permintaan tidak sah")
    system, uk = mcp_target(tid)
    agent = next(t["name"] for t in mcp_targets() if t["id"] == tid)
    if name not in mcp_conf(tid):
        raise Err("MCP itu tidak ada di %s" % agent)
    return name, system, uk, agent


def op_mcp_login(req):
    name, system, uk, agent = mcp_existing(req)
    label = "Login MCP %s untuk %s" % (name, agent)
    if system == "hermes":
        return {"login": login_start("hermes", "hermes mcp login %s" % name, label)}
    return {"login": login_start(oc_inst(uk)["user"], "openclaw mcp login %s" % name, label,
                                 relay=lambda: oc_mcp_auth(name, uk) == "authorized")}


def oc_mcp_auth(name, uk):
    """Status login satu MCP OpenClaw ("" bila tanpa OAuth, None bila tidak terbaca). Jalan juga saat gateway hidup."""
    r = oc_cli("openclaw mcp status --json 2>/dev/null", timeout=120, unit=uk)
    try:
        rows = first_json(r.stdout)["servers"]
        x = next(x for x in rows if x["name"] == name)
        a = x.get("authStatus") or {}
        return ("authorized" if a.get("hasTokens") else str(a.get("state") or "unauthenticated")) if x.get("auth") == "oauth" else ""
    except (ValueError, KeyError, TypeError, StopIteration, AttributeError, Err):
        return None


def op_mcp_test(req):
    name, system, uk, agent = mcp_existing(req)
    if system == "hermes":
        r = hm_cli("hermes mcp test %s" % name, timeout=120)
    else:
        r = oc_cli("openclaw mcp probe %s" % name, timeout=120, unit=uk)
    out = clean_out((r.stdout + r.stderr).decode("utf-8", "replace"))
    if system == "openclaw" and r.returncode != 0 and "offline" in out:
        # OpenClaw menolak menguji sambungan selama gateway-nya hidup; yang bisa dibaca hanya status login.
        a = oc_mcp_auth(name, uk)
        teks = {"authorized": "Login tersimpan.", "": "Terpasang, tanpa login OAuth.",
                None: "Status tidak terbaca."}.get(a, "Terpasang, tetapi belum login. Klik Login.")
        return {"ok": a in ("authorized", ""), "out": teks + "\nSambungannya tidak bisa diuji selama gateway %s berjalan; "
                "coba minta %s memakainya." % (agent, agent)}
    out = "\n".join(x for x in out.splitlines() if "DEP_" not in x and "trace-deprecation" not in x)
    return {"ok": r.returncode == 0, "out": out[-6000:]}


def op_mcp_toggle(req):
    name, system, uk, agent = mcp_existing(req)
    en = req.get("enabled")
    if not isinstance(en, bool):
        raise Err("permintaan tidak sah")
    with wlock:
        if system == "hermes":
            r = hm_cli(HM_ENV + "hermes config set mcp_servers.%s.enabled %s" % (name, "true" if en else "false"), timeout=60)
            hm_ok(r, "nyala/mati MCP")
        else:
            r = oc_cli("openclaw mcp configure %s --%s" % (name, "enable" if en else "disable"), timeout=120, unit=uk)
            if r.returncode != 0:
                cur = mcp_conf(req["system"]).get(name) or {}
                cur = dict(cur, enabled=en)
                r = oc_cli("openclaw mcp set %s %s" % (name, shlex.quote(json.dumps(cur))), timeout=120, unit=uk)
                if r.returncode != 0:
                    raise Err("MCP di %s gagal diubah" % agent)
    print("MCP %s/%s %s" % (agent, name, "nyala" if en else "mati"), flush=True)
    return {"ok": True}


def op_mcp_remove(req):
    name, system, uk, agent = mcp_existing(req)
    with wlock:
        if system == "hermes":
            r = hm_cli("hermes mcp remove %s" % name, timeout=60)
            if r.returncode != 0:
                r = hm_cli(HM_ENV + "hermes config unset mcp_servers.%s" % name, timeout=60)
            hm_ok(r, "hapus MCP")
        else:
            r = oc_cli("openclaw mcp unset %s" % name, timeout=120, unit=uk)
            if r.returncode != 0:
                raise Err("MCP di %s gagal dihapus" % agent)
    print("MCP %s/%s dihapus" % (agent, name), flush=True)
    return {"ok": True}


OPS = {"oc_link": op_oc_link, "agents": op_agents, "agent": op_agent, "file_get": op_file_get,
       "file_put": op_file_put, "card_put": op_card_put, "version_get": op_version_get,
       "chat": op_chat, "chat_status": op_chat_status, "chat_send": op_chat_send,
       "usage": op_usage, "model": op_model, "model_set": op_model_set,
       "sub_create": op_sub_create, "sub_rename": op_sub_rename, "sub_archive": op_sub_archive,
       "archives": op_archives, "sub_restore": op_sub_restore, "handoff_set": op_handoff_set,
       "work": op_work, "approval_resolve": op_approval_resolve, "stop_all": op_stop_all,
       "hermes_resume": op_hermes_resume,
       "sessions": op_sessions, "session_archive": op_session_archive, "cron": op_cron,
       "cron_action": op_cron_action, "cron_save": op_cron_save, "logs": op_logs,
       "skills": op_skills, "skill_set": op_skill_set,
       "install_status": op_install_status, "install_job": op_install_job,
       "install_start": op_install_start, "skill_search": op_skill_search,
       "team": op_team, "team_save": op_team_save, "team_file_get": op_team_file_get,
       "team_file_put": op_team_file_put, "team_archive": op_team_archive, "team_restore": op_team_restore,
       "conn": op_conn, "conn_login": op_conn_login, "conn_remove": op_conn_remove, "conn_custom": op_conn_custom,
       "conn_custom_remove": op_conn_custom_remove, "conn_custom_save": op_conn_custom_save,
       "conn_custom_toggle": op_conn_custom_toggle, "conn_custom_test": op_conn_custom_test, "login_poll": op_login_poll, "login_input": op_login_input,
       "login_callback": op_login_callback, "login_cancel": op_login_cancel, "mcp_add": op_mcp_add,
       "mcp_login": op_mcp_login, "mcp_test": op_mcp_test, "mcp_toggle": op_mcp_toggle, "mcp_remove": op_mcp_remove}

# ---------------------------------------------------------------- agent lain: Claude Code
# Claude Code berjalan sebagai user `claude`; sesi Telegram-nya di layanan claude-telegram (tmux).
# Kabar Papan Tugas untuk Claude menunggu di kotak masuknya (`papan kotak`); pemilik diberi tahu di Telegram.
CLAUDE_USER = os.environ.get("SD_CLAUDE_USER", "claude")
CLAUDE_UNIT = "claude-telegram"
claude_state = {"t": 0, "data": None}


def claude_run(pw, args, timeout=25):
    return papan.jalankan(args, user=pw.pw_uid, group=pw.pw_gid,
                          extra_groups=[], cwd="/", timeout=timeout,
                          env={"PATH": pw.pw_dir + "/.local/bin:/usr/bin:/bin", "HOME": pw.pw_dir})


def claude_build():
    try:
        pw = pwd.getpwnam(CLAUDE_USER)
    except KeyError:
        return {"installed": False}
    exe = os.path.join(pw.pw_dir, ".local/bin/claude")
    d = {"installed": os.path.exists(exe), "user": CLAUDE_USER, "version": "", "login": None}
    if d["installed"]:
        try:
            r = claude_run(pw, [exe, "--version"])
            d["version"] = (r.stdout.decode("utf-8", "replace").split() or [""])[0]
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            a = json.loads(claude_run(pw, [exe, "auth", "status"]).stdout.decode("utf-8", "replace"))
            # email sengaja tidak diteruskan ke halaman
            d["login"] = {"ok": bool(a.get("loggedIn")), "method": str(a.get("authMethod") or ""),
                          "until": str(a.get("loginExpiresAt") or "")}
        except (OSError, ValueError, subprocess.TimeoutExpired):
            d["login"] = {"ok": os.path.exists(os.path.join(pw.pw_dir, ".claude/.credentials.json")),
                          "method": "", "until": ""}
    r = subprocess.run(["systemctl", "is-active", CLAUDE_UNIT], capture_output=True)
    d["telegram"] = r.stdout.decode().strip() or "unknown"
    with papan.lock:
        b = papan.load()
        d["inbox"] = len(b.get("inbox", {}).get("claude", []))
        d["open"] = sum(1 for t in b["tickets"] if not t["archived"] and t["status"] not in ("selesai", "batal")
                        and (t["ws"] == "claude" or t.get("origin") == "claude"))
    d["t"] = time.time()
    return d


def op_agent_rt(req):
    if req.get("fresh") or not claude_state["data"] or time.time() - claude_state["t"] > 60:
        claude_state["data"], claude_state["t"] = claude_build(), time.time()
    return {"claude": claude_state["data"]}


def op_agent_rt_restart(req):
    if req.get("id") != "claude":
        raise Err("agent tidak dikenal")
    r = subprocess.run(["systemctl", "restart", CLAUDE_UNIT], capture_output=True, timeout=60)
    print("restart %s kode %d" % (CLAUDE_UNIT, r.returncode), flush=True)
    if r.returncode != 0:
        raise Err("gagal memulai ulang: " + r.stderr.decode("utf-8", "replace")[-300:])
    claude_state["t"] = 0
    return {"ok": True}


# ---- akun Claude Code per user Linux (koordinator, OpenClaw pusat, unit) ----
# OpenClaw memakai login Claude Code milik user-nya untuk model Claude (runtime claude-cli).
# Login bisa diganti dari Pemasangan -> Agent -> Claude Code. Login koordinator (user claude)
# tidak bisa ditulis agentd (home-nya di luar ReadWritePaths), jadi hanya ditampilkan.
claude_acct_state = {"t": 0, "data": None}


def mask_email(e):
    if not isinstance(e, str) or "@" not in e:
        return ""
    n, _, d = e.partition("@")
    return (n[:2] + "•" * max(1, min(6, len(n) - 2)) + "@" + d)[:80]


def claude_acct(user, who):
    pw = pwd.getpwnam(user)
    exe = os.path.join(pw.pw_dir, ".local/bin/claude")
    d = {"user": user, "who": who, "ok": False, "method": "", "plan": "", "email": "", "until": "",
         "self": user == CLAUDE_USER}
    try:
        a = json.loads(claude_run(pw, [exe, "auth", "status"]).stdout.decode("utf-8", "replace"))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        d["error"] = "status login tidak terbaca"
        return d
    d.update(ok=bool(a.get("loggedIn")), method=str(a.get("authMethod") or "")[:40],
             plan=str(a.get("subscriptionType") or "")[:20], email=mask_email(a.get("email")),
             until=str(a.get("loginExpiresAt") or "")[:40])
    return d


def op_claude_accts(req):
    if req.get("fresh") or claude_acct_state["data"] is None or time.time() - claude_acct_state["t"] > 60:
        insts = {i["user"]: i for i in oc_insts()}
        logins = claude_logins()
        res = par(*[(lambda u=u, w=w: claude_acct(u, w)) for u, w in logins])
        out = []
        for (u, w), (ok, v) in zip(logins, res):
            if not ok:
                v = {"user": u, "who": w, "ok": False, "error": "status login tidak terbaca", "self": u == CLAUDE_USER}
            if u in insts:
                v["gw"] = insts[u]["label"]
            if req.get("fresh") and u != CLAUDE_USER:
                _cu_cache.pop(u, None)   # kartu batas langganan di Anggaran ikut membaca akun baru
            out.append(v)
        claude_acct_state.update(data=out, t=time.time())
    s = login["s"]
    return {"accounts": claude_acct_state["data"], "login": login_public(s) if s and not s["done"] else None}


def claude_acct_user(req):
    u = req.get("user")
    for user, who in claude_logins():
        if user == u:
            if user == CLAUDE_USER:
                raise Err("login Claude koordinator diganti lewat Terminal Claude: claude auth login")
            return user, who
    raise Err("user tidak dikenal")


def op_claude_acct_login(req):
    user, who = claude_acct_user(req)
    claude_acct_state["t"] = 0
    return {"login": login_start(user, "cd ~ && ~/.local/bin/claude auth login --claudeai",
                                 "Login Claude untuk " + who)}


def op_claude_acct_restart(req):
    user, who = claude_acct_user(req)
    i = next((x for x in oc_insts() if x["user"] == user), None)
    if not i:
        raise Err("tidak ada gateway OpenClaw untuk user ini")
    uid = pwd.getpwnam(user).pw_uid
    r = subprocess.run(["runuser", "-u", user, "--", "env", "XDG_RUNTIME_DIR=/run/user/%d" % uid,
                        "systemctl", "--user", "restart", i["unit"]], capture_output=True, timeout=120,
                       stdin=subprocess.DEVNULL)
    print("restart gateway %s (%s) kode %d" % (i["unit"], user, r.returncode), flush=True)
    if r.returncode != 0:
        raise Err("gagal memulai ulang: " + r.stderr.decode("utf-8", "replace")[-300:])
    return {"ok": True}



# ---------------------------------------------------------------- agent CLI tambahan (Codex, Gemini, OpenCode)
# Daftar resep di installer.AGENT_CLI. Pengaturan per agent (peran, batasan, model, ruang kerja papan)
# di AGENTS_REG. Semua perintah agent dijalankan SEBAGAI user agent itu, di ~/kerja.
AGENTS_REG = os.environ.get("SD_AGENTS", "/var/lib/server-dash/agents.json")
CLI_TIMEOUT = 20 * 60
CLI_OUT_MAX = 6000
cli_busy = {}  # id -> waktu mulai (satu tugas per agent pada satu waktu)
cli_lock = threading.Lock()
PAPAN_GUIDE = """
## Papan Tugas (Dashboard Server)
Tugasmu datang dari Papan Tugas. Pemilik server adalah %(owner)s; koordinatormu Claude.
- `papan daftar` dan `papan lihat NOMOR`: tiket di ruang kerjamu.
- `papan catat NOMOR "teks"`: laporan singkat; `papan lampir NOMOR /path/berkas`: lampirkan hasil.
- `papan minta NOMOR "pertanyaan"`: minta persetujuan %(owner)s; `papan selesai NOMOR "ringkasan"`: tutup tiket.
Kalau perintah `papan` tidak bisa dipakai, cukup tulis hasil akhirmu dengan jelas: dashboard
menyalinnya ke tiket sebagai catatan. Jangan meminta atau menyimpan password, token, atau API key.
"""


def reg_load():
    try:
        with open(AGENTS_REG) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def reg_save(d):
    tmp = AGENTS_REG + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, AGENTS_REG)


def cli_def(aid):
    a = installer.AGENT_CLI.get(aid)
    if not a:
        raise Err("agent tidak dikenal")
    return a


def cli_installed(a):
    return os.path.exists(installer.agent_bin(a))


def cli_writable(a):
    """agentd baru bisa menulis ke home agent setelah drop-in ReadWritePaths berlaku."""
    return os.access("/home/" + a["user"], os.W_OK)


def cli_env_path(a):
    return "/home/%s/.config/papan-agent.env" % a["user"]


def cli_login_state(aid, a):
    if not cli_installed(a):
        return {"ok": False, "how": ""}
    if aid == "opencode":
        return {"ok": True, "how": "model gratis OpenCode Zen"}
    if aid == "antigravity":
        r = subprocess.run(["runuser", "-u", a["user"], "--", "test", "-s",
                            "/home/%s/.gemini/antigravity-cli/antigravity-oauth-token" % a["user"]], capture_output=True)
        return {"ok": r.returncode == 0, "how": "akun Google" if r.returncode == 0 else ""}
    env = read_file(a["user"], cli_env_path(a))
    if aid == "gemini":
        ok = "GEMINI_API_KEY=" in env
        return {"ok": ok, "how": "API key" if ok else ""}
    r = papan.jalankan(["runuser", "-l", a["user"], "-c", "codex login status"], timeout=30)
    txt = (r.stdout + r.stderr).decode("utf-8", "replace").strip()
    return {"ok": r.returncode == 0 and "not logged" not in txt.lower(), "how": txt.splitlines()[0][:80] if txt else ""}


def cli_shell(aid, a, cfg, msgfile, outfile):
    """Perintah satu-kali (mode perintah) untuk agent ini. Pesan dibaca dari berkas, bukan argumen."""
    model = cfg.get("model") or ""
    if model and not re.match(r"^[A-Za-z0-9._:/@-]{1,80}$", model):
        model = ""
    free = cfg.get("mode") == "bebas"
    pre = 'set -a; [ -f ~/.config/papan-agent.env ] && . ~/.config/papan-agent.env; set +a; cd ~/kerja || exit 90; '
    if aid == "codex":
        net = " -c sandbox_workspace_write.network_access=true" if cfg.get("net") else ""
        sb = "workspace-write" if not free else "danger-full-access"
        cmd = ("codex exec --skip-git-repo-check --color never -s %s%s%s -o %s - < %s > /dev/null" %
               (sb, net, " -m " + shlex.quote(model) if model else "", outfile, msgfile))
    elif aid == "gemini":
        cmd = ("gemini -p '' -o text --skip-trust --approval-mode %s%s < %s > %s" %
               ("yolo" if free else "auto_edit", " -m " + shlex.quote(model) if model else "", msgfile, outfile))
    elif aid == "antigravity":
        cmd = ('agy -p "$(cat %s)" %s%s > %s 2>&1' %
               (msgfile, "--dangerously-skip-permissions" if free else "--mode accept-edits",
                " --model " + shlex.quote(model) if model else "", outfile))
    else:
        cmd = ('opencode run -m %s%s "$(cat %s)" > %s' %
               (shlex.quote(model or "opencode/big-pickle"), " --auto" if free else "", msgfile, outfile))
    return pre + cmd


def cli_run(aid, prompt, timeout=CLI_TIMEOUT):
    """Jalankan satu tugas sebagai user agent. Kembalikan (kode, jawaban)."""
    a = cli_def(aid)
    cfg = reg_load().get(aid, {})
    with cli_lock:
        if aid in cli_busy:
            raise Err("%s masih mengerjakan tugas lain" % a["main"])
        cli_busy[aid] = time.time()
    tag = "%d-%d" % (os.getpid(), int(time.time() * 1000))
    msgfile, outfile = "~/.papan-in-%s.txt" % tag, "~/.papan-out-%s.txt" % tag
    try:
        r = papan.jalankan(["runuser", "-l", a["user"], "-c", "umask 077; cat > %s" % msgfile],
                           input=prompt.encode("utf-8"), timeout=30)
        if r.returncode != 0:
            raise Err("tidak bisa menulis pesan untuk %s" % a["main"])
        script = cli_shell(aid, a, cfg, msgfile, outfile) + "; rc=$?; cat %s 2>/dev/null; rm -f %s %s; exit $rc" % (
            outfile, msgfile, outfile)
        try:
            r = papan.jalankan(["runuser", "-l", a["user"], "-c", script], timeout=timeout)
            out = r.stdout.decode("utf-8", "replace")
            if r.returncode != 0 and not out.strip():
                out = r.stderr.decode("utf-8", "replace")
            return r.returncode, clean_out(out).strip()[-CLI_OUT_MAX:]
        except subprocess.TimeoutExpired:
            subprocess.run(["pkill", "-u", a["user"], "-f", a["bin"]], capture_output=True)
            return 124, "(waktu habis setelah %d menit)" % (timeout // 60)
    finally:
        with cli_lock:
            cli_busy.pop(aid, None)


def cli_deliver(ws, msg, lines):
    """Pengantar papan untuk agent CLI: jalankan tugasnya, salin jawabannya ke tiket terkait."""
    ids = sorted(set(re.findall(r"\b([A-Z]-[0-9]{1,6})\b", "\n".join(lines))))
    def work():
        try:
            rc, out = cli_run(ws, msg)
        except Err as e:
            rc, out = 1, str(e)
        print("papan: %s selesai kode %s" % (ws, rc), flush=True)
        with papan.lock:
            for tid in ids:
                try:
                    t = papan.find(tid, ws)
                except Err:
                    continue
                papan.log(t, papan.WS[ws]["main"], ("Jawaban: " if rc == 0 else "Gagal (kode %s): " % rc) +
                          (out[-3000:] or "(kosong)"), "note")
            papan.save()
    threading.Thread(target=work, daemon=True).start()


def cli_ws_register():
    """Daftarkan ruang kerja papan untuk agent CLI yang memintanya."""
    reg = reg_load()
    for aid, a in installer.AGENT_CLI.items():
        if reg.get(aid, {}).get("ws") and cli_installed(a):
            papan.WS[aid] = {"label": a["main"], "icon": a["icon"], "system": "cli", "user": a["user"],
                             "agent": None, "main": a["main"], "prefix": a["prefix"], "orgs": ["UMUM"],
                             "team": "", "flow": []}
        elif papan.WS.get(aid, {}).get("system") == "cli":
            papan.WS.pop(aid, None)


def op_agent_cli(req):
    reg = reg_load()
    out = {}
    for aid, a in installer.AGENT_CLI.items():
        inst = cli_installed(a)
        d = {"id": aid, "name": a["name"], "main": a["main"], "desc": a["desc"], "logins": a["logins"],
             "net_ok": a["net"], "installed": inst, "ready": inst and cli_writable(a),
             "version": tool_version(installer.TOOL["agent-" + aid]) if inst else "",
             "cfg": reg.get(aid, {}), "busy": aid in cli_busy}
        try:
            d["login"] = cli_login_state(aid, a) if d["ready"] else {"ok": False, "how": ""}
        except (OSError, subprocess.TimeoutExpired):
            d["login"] = {"ok": False, "how": "tidak bisa diperiksa"}
        if d["ready"]:
            d["role"] = read_file(a["user"], "/home/%s/kerja/PERAN.md" % a["user"])
        out[aid] = d
    return {"agents": out}


def op_agent_cli_login(req):
    aid = req.get("id")
    a = cli_def(aid)
    if not cli_installed(a) or not cli_writable(a):
        raise Err("pasang dulu %s" % a["name"])
    method = req.get("method")
    if method not in a["logins"] or method == "free":
        raise Err("cara login ini tidak tersedia")
    if method == "google":  # Antigravity: tautan Google, lalu tempel kode (agy menunggu 60 detik)
        return {"login": login_start(a["user"], 'cd ~/kerja && agy -p "Balas satu kalimat: login Antigravity berhasil."',
                                     "Login Google untuk Antigravity")}
    if method == "oauth":  # hanya Codex: login langganan ChatGPT dengan kode perangkat
        return {"login": login_start(a["user"], "codex login --device-auth", "Login ChatGPT untuk Codex")}
    key = req.get("key")
    if not isinstance(key, str) or not re.match(r"^[A-Za-z0-9_.\-]{20,300}$", key.strip()):
        raise Err("API key tidak sah")
    key = key.strip()
    if aid == "codex":
        r = papan.jalankan(["runuser", "-l", a["user"], "-c", "codex login --with-api-key"],
                           input=key.encode(), timeout=60)
        if r.returncode != 0:
            raise Err("login gagal: " + r.stderr.decode("utf-8", "replace")[-200:])
    else:
        env = read_file(a["user"], cli_env_path(a))
        lines = [ln for ln in env.splitlines() if not ln.startswith("GEMINI_API_KEY=")]
        lines.append("GEMINI_API_KEY=" + key)
        write_file(a["user"], cli_env_path(a), "\n".join(lines) + "\n")
        subprocess.run(["runuser", "-u", a["user"], "--", "chmod", "600", cli_env_path(a)], capture_output=True)
    print("login %s dengan API key disimpan" % aid, flush=True)
    return {"ok": True}


def op_agent_cli_save(req):
    aid = req.get("id")
    a = cli_def(aid)
    if not cli_installed(a) or not cli_writable(a):
        raise Err("pasang dulu %s" % a["name"])
    reg = reg_load()
    cfg = dict(reg.get(aid, {}))
    if "role" in req:
        role = req.get("role")
        if not isinstance(role, str) or len(role) > 20000:
            raise Err("peran tidak sah")
        role = role.replace("\r\n", "\n").strip()
        write_file(a["user"], "/home/%s/kerja/PERAN.md" % a["user"], role + "\n")
        body = "# %s\n\n%s\n%s" % (a["main"], role, PAPAN_GUIDE % {"owner": papan.OWNER})
        if aid in papan.WS:
            with papan.lock:
                body = apply_struct_block(body, papan.struct_text(aid))
        # Codex dan OpenCode membaca AGENTS.md, Gemini CLI membaca GEMINI.md
        for name in ("AGENTS.md", "GEMINI.md"):
            write_file(a["user"], "/home/%s/kerja/%s" % (a["user"], name), body)
    for k in ("ws", "net"):
        if k in req:
            cfg[k] = bool(req[k]) and (k != "net" or a["net"])
    if "mode" in req:
        if req["mode"] not in ("aman", "bebas"):
            raise Err("batasan tidak sah")
        cfg["mode"] = req["mode"]
    if "model" in req:
        m = req.get("model") or ""
        if m and not re.match(r"^[A-Za-z0-9._:/@-]{1,80}$", m):
            raise Err("nama model tidak sah")
        cfg["model"] = m
    cfg.setdefault("mode", "aman")
    cfg["updated"] = time.time()
    reg[aid] = cfg
    reg_save(reg)
    with papan.lock:
        cli_ws_register()
    return {"ok": True, "cfg": cfg}


def op_agent_cli_test(req):
    aid = req.get("id")
    a = cli_def(aid)
    if not cli_installed(a) or not cli_writable(a):
        raise Err("pasang dulu %s" % a["name"])
    rc, out = cli_run(aid, "Ini uji dari Dashboard Server. Jawab dalam satu kalimat bahasa Indonesia: "
                           "siapa namamu (lihat AGENTS.md atau GEMINI.md) dan model apa yang kamu pakai. "
                           "Jangan menjalankan perintah apa pun.", timeout=200)
    return {"rc": rc, "out": out}


# ---------- Organisasi dan anggaran kuota ----------
# Kuota token per agent (per hari, minggu, atau bulan) dengan perkiraan rupiah dari biaya yang
# dicatat OpenClaw dan Hermes sendiri. Di ambang (bawaan 80%) pemilik mendapat kartu "minta
# tambahan kuota" di dashboard dan kabar Telegram. Di 100%, bila diatur "tahan": tugas terjadwal
# agent itu dimatikan sementara dan kiriman Papan Tugas untuknya disimpan dulu; tugas yang sedang
# berjalan dibiarkan selesai, chat langsung pemilik tetap jalan. Semua dibuka lagi saat kuota
# ditambah, batas dinaikkan, atau periode berganti. Pemakaian model cadangan juga dikabarkan.
import datetime  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

ANG_DATA = os.environ.get("SD_ANGGARAN", "/var/lib/server-dash/anggaran.json")
ANG_TTL = 600          # data halaman Anggaran/Organisasi
ANG_LOOP = 900         # pemeriksaan kuota di latar
ANG_EVENTS = 200
ANG_TOKEN_MAX = 10 ** 12
ANG_FB_GAP = 6 * 3600  # kabar model cadangan yang sama paling sering sekali per 6 jam
PERIODS = {"hari": "hari ini", "minggu": "minggu ini", "bulan": "bulan ini"}
ANG_ACTIONS = ("tahan", "kabar")
CLAUDE_PROJ = os.path.join("/home", CLAUDE_USER, ".claude", "projects")
ang_lock = threading.RLock()
ang = {"d": None}
angstate = new_state()
orgstate = new_state()

HERMES_ANG_PY = r'''
import json, os, sqlite3, sys
c = sqlite3.connect("file:%s?mode=ro" % os.path.expanduser("~/.hermes/state.db"), uri=True, timeout=10)
q = ("select s.id, coalesce(s.profile_name, 'default'), coalesce(s.model, ''), s.parent_session_id is not null, "
     "coalesce(s.title, ''), u.model, u.task, u.billing_mode, "
     "u.input_tokens + u.output_tokens + u.cache_read_tokens + u.cache_write_tokens, "
     "coalesce(u.estimated_cost_usd, 0), u.last_seen from session_model_usage u "
     "join sessions s on s.id = u.session_id where u.last_seen >= ?")
print(json.dumps([list(r) for r in c.execute(q, (float(sys.argv[1]),))]))
'''


def ang_get():
    if ang["d"] is None:
        try:
            with open(ANG_DATA) as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        d = d if isinstance(d, dict) else {}
        s = d.setdefault("settings", {})
        s.setdefault("kurs", 16500)
        s.setdefault("ambang", 80)
        for k in ("pos", "state", "seen"):
            d.setdefault(k, {})
        d.setdefault("events", [])
        ang["d"] = d
    return ang["d"]


def ang_save():
    tmp = ANG_DATA + ".tmp"
    with open(tmp, "w") as f:
        json.dump(ang["d"], f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, ANG_DATA)


def ang_event(kind, key, text):
    ev = ang_get()["events"]
    ev.append({"t": time.time(), "k": kind, "pos": key, "text": text[:500]})
    del ev[:-ANG_EVENTS]
    print("anggaran: %s" % text[:300], flush=True)


def ang_tell_owner(text, ev="kuota"):
    try:
        papan.notify(ev, text + ("\n\n%s/#anggaran" % papan.URL if papan.URL else ""))
    except Exception as e:
        print("anggaran: kabar gagal: %r" % e, flush=True)


def period(kind, now=None):
    d = datetime.datetime.fromtimestamp(now or time.time(), ZoneInfo(TZ)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    if kind == "hari":
        s, e, pid = d, d + datetime.timedelta(days=1), d.strftime("%Y-%m-%d")
    elif kind == "minggu":
        s = d - datetime.timedelta(days=d.weekday())
        e, pid = s + datetime.timedelta(days=7), s.strftime("%G-W%V")
    else:
        s = d.replace(day=1)
        e, pid = (s + datetime.timedelta(days=32)).replace(day=1), s.strftime("%Y-%m")
    return {"kind": kind, "id": pid, "start": s.timestamp(), "end": e.timestamp(), "date": s.strftime("%Y-%m-%d")}


def local_date(ts):
    return datetime.datetime.fromtimestamp(ts, ZoneInfo(TZ)).strftime("%Y-%m-%d")


def rupiah(usd, kurs):
    return int(round(usd * kurs))


def fmt_tok(n):
    if n >= 10 ** 6:
        return ("%.2f jt" % (n / 1e6)).replace(".", ",")
    if n >= 10 ** 3:
        return ("%.1f rb" % (n / 1e3)).replace(".", ",")
    return str(n)


# ----- pemegang kuota
def ang_positions(agents=None):
    """Semua agent yang bisa diberi kuota: Claude, agent OpenClaw, profil Hermes, agent CLI terpasang."""
    out = []
    try:
        pwd.getpwnam(CLAUDE_USER)
        if "claude" in papan.WS:
            out.append({"key": "claude", "name": "Claude", "system": "claude", "id": "claude", "main": True,
                        "ws": None, "measure": True, "runtime": "Claude Code"})
    except KeyError:
        pass
    for a in agents if agents is not None else get_agents():
        ws = None
        for k, w in papan.WS.items():
            if w["system"] == a["system"] and (w.get("agent") == a["id"] if a["system"] == "openclaw"
                                               else a["id"] == "default"):
                ws = k
        out.append({"key": "%s:%s" % (a["system"], a["id"]), "name": a["name"], "system": a["system"],
                    "id": a["id"], "main": a["main"], "ws": ws, "measure": True,
                    "runtime": SYSTEMS[a["system"]]["label"], "model": a.get("model") or ""})
    for aid, a in installer.AGENT_CLI.items():
        if cli_installed(a):
            out.append({"key": "cli:" + aid, "name": a["main"], "system": "cli", "id": aid, "main": True,
                        "ws": aid if aid in papan.WS else None, "measure": False, "runtime": a["name"]})
    return out


# ----- pembacaan pemakaian: baris {date, model, tokens, usd, sub}
def ang_oc_rows(aid, start_date):
    end = datetime.datetime.now(ZoneInfo(TZ)).strftime("%Y-%m-%d")
    uk, native = oc_split(aid)
    params = json.dumps({"agentId": native, "startDate": start_date, "endDate": end, "limit": 1})
    r = oc_cli("openclaw gateway call sessions.usage --json --timeout 120000 --params '%s'" % params, timeout=180,
               unit=uk or "")
    md = (first_json(r.stdout).get("aggregates") or {}).get("modelDaily")
    if not isinstance(md, list):
        raise Err("pemakaian OpenClaw tidak terbaca")
    return [{"date": str(x.get("date")), "model": str(x.get("model") or ""), "tokens": int(x.get("tokens") or 0),
             "usd": float(x.get("cost") or 0), "sub": False} for x in md if int(x.get("tokens") or 0) > 0]


def ang_hm_raw(cut):
    pw = pwd.getpwnam("hermes")
    r = papan.jalankan([sys.executable, "-c", HERMES_ANG_PY, str(cut)],
                       user=pw.pw_uid, group=pw.pw_gid, extra_groups=[], cwd="/",
                       env={"PATH": "/usr/bin:/bin", "HOME": pw.pw_dir}, timeout=60)
    rows = json.loads(r.stdout.decode() or "null")
    if not isinstance(rows, list):
        raise Err("pemakaian Hermes tidak terbaca")
    # Isi basis data ditulis agent: satu baris rusak tidak boleh menghentikan pemeriksaan kuota semua agent.
    out = []
    for r in rows:
        try:
            r = list(r)
            r[8], r[9], r[10] = int(r[8] or 0), float(r[9] or 0), float(r[10])
            local_date(r[10])
            if len(r) == 11 and r[8] >= 0 and 0 <= r[9] < 1e9:
                out.append(r)
        except (TypeError, ValueError, IndexError, OverflowError, OSError):
            continue
    if len(out) != len(rows):
        print("anggaran: %d baris pemakaian Hermes tidak sah, dilewati" % (len(rows) - len(out)), flush=True)
    return out


def ang_hm_rows(raw):
    out = {}
    for sid, prof, smodel, child, title, model, task, mode, tokens, usd, last in raw:
        out.setdefault("hermes:" + str(prof), []).append(
            {"date": local_date(float(last)), "model": str(model), "tokens": int(tokens or 0),
             "usd": float(usd or 0), "sub": "subscription" in str(mode or "")})
    return out


CLAUDE_ANG_PY = r'''
import datetime, json, os, resource, stat, sys
from zoneinfo import ZoneInfo
resource.setrlimit(resource.RLIMIT_AS, (400 << 20, 400 << 20))
proj, cut, tz, maks = sys.argv[1], float(sys.argv[2]), ZoneInfo(sys.argv[3]), 8 << 20
best = {}
def baris(f):
    while True:
        ln = f.readline(maks)
        if not ln:
            return
        if len(ln) == maks and not ln.endswith(b"\n"):  # terlalu panjang: lewati sampai akhir baris
            while ln and not ln.endswith(b"\n"):
                ln = f.readline(maks)
            continue
        yield ln
for root, _dirs, files in os.walk(proj):
    for fn in files:
        if not fn.endswith(".jsonl"):
            continue
        try:
            fd = os.open(os.path.join(root, fn), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            continue
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_mtime < cut:
                continue
            for line in baris(f):
                if b'"usage"' not in line:
                    continue
                try:
                    e = json.loads(line)
                    m = e["message"]
                    u = m["usage"]
                    ts = datetime.datetime.fromisoformat(str(e["timestamp"]).replace("Z", "+00:00")).timestamp()
                    if ts < cut:
                        continue
                    t = sum(int(u.get(k) or 0) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                                         "cache_creation_input_tokens"))
                    mid = str(m.get("id") or e.get("uuid"))[:100]
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
                if t > best.get(mid, (0,))[0]:
                    best[mid] = (t, datetime.datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d"), str(m.get("model") or "")[:100])
agg = {}
for t, d, m in best.values():
    agg[(d, m)] = agg.get((d, m), 0) + t
print(json.dumps([[d, m, t] for (d, m), t in agg.items()]))
'''


def ang_claude_rows(cut):
    """Pemakaian Claude Code dari transkrip sesinya (satu baris per pesan; pesan yang sama bisa
    tertulis beberapa kali saat streaming, jadi diambil yang terbesar per id). Dibaca sebagai user
    pemiliknya, hanya berkas biasa, dengan batas memori dan waktu."""
    pw = pwd.getpwnam(CLAUDE_USER)
    r = papan.jalankan([sys.executable, "-I", "-c", CLAUDE_ANG_PY, CLAUDE_PROJ, str(cut), TZ], timeout=120,
                       user=pw.pw_uid, group=pw.pw_gid, extra_groups=[], cwd="/",
                       env={"PATH": "/usr/bin:/bin", "HOME": pw.pw_dir})
    if r.returncode != 0:
        raise Err("pemakaian Claude tidak terbaca")
    return [{"date": str(d), "model": str(m), "tokens": int(t), "usd": 0.0, "sub": True}
            for d, m, t in json.loads(r.stdout.decode())]


# ----- model cadangan
def oc_chain(aid):
    """(model utama, [model cadangan]) agent OpenClaw, dari openclaw.json (pusat atau unitnya)."""
    try:
        uk, aid = oc_split(aid)
        inst = oc_inst(uk or "")
        c = json.loads(read_file(inst["user"], inst["home"] + "/openclaw.json") or "{}")
    except (ValueError, Err):
        return "", []
    ag = c.get("agents") if isinstance(c, dict) else {}
    ag = ag if isinstance(ag, dict) else {}
    dm = (ag.get("defaults") or {}).get("model")
    ent = ((ag.get("entries") or {}).get(aid) or {}) if isinstance(ag.get("entries"), dict) else {}
    m = ent.get("model") if isinstance(ent, dict) else None
    prim, fbs = "", []
    for x in (dm, m):
        if isinstance(x, str):
            prim = x
        elif isinstance(x, dict):
            prim = str(x.get("primary") or prim)
            if isinstance(x.get("fallbacks"), list):
                fbs = [str(f) for f in x["fallbacks"]]
    return prim, fbs


def hm_fallbacks():
    """Semua model cadangan Hermes: agent utama dan tiap anggota tim."""
    try:
        c = yaml.safe_load(read_file("hermes", HM_CONF) or "") or {}
    except (yaml.YAMLError, Err):
        return set()
    out = set()
    for f in c.get("fallback_providers") or []:
        if isinstance(f, dict) and f.get("model"):
            out.add(str(f["model"]))
    try:
        for v in team_conf()[2].values():
            for f in v.get("fallback_providers") or []:
                if isinstance(f, dict) and f.get("model"):
                    out.add(str(f["model"]))
    except Err:
        pass
    return out


def short_model(m):
    return str(m).split("/")[-1]


def ang_fallbacks(d, hm_raw, oc_rows, names):
    """Cari pemakaian model cadangan yang baru. Hermes: sesi yang mulai dengan satu model lalu
    memakai model cadangan (agent utama atau anggota tim). OpenClaw: model cadangan agent itu
    muncul di pemakaian harian."""
    seen = d["seen"]
    now = time.time()
    found = []
    fb = hm_fallbacks() if hm_raw else set()
    mark = float(seen.get("hm_mark") or (now - 3600))
    top = mark
    for sid, prof, smodel, child, title, model, task, mode, tokens, usd, last in hm_raw or []:
        last = float(last or 0)
        top = max(top, last)
        if last <= mark or task or not tokens or model == smodel or model not in fb or not smodel:
            continue
        key = "hermes:%s" % prof
        who = names.get(key, prof)
        if child:
            who = "Tim %s (%s)" % (who, title.replace("Subagent: ", "")[:60])
        found.append((key, model, "%s pindah dari %s ke model cadangan %s." % (who, short_model(smodel), short_model(model))))
    seen["hm_mark"] = top
    for key, rows in oc_rows.items():
        prim, fbs = oc_chain(key.split(":", 1)[1])
        if not fbs:
            continue
        for r in rows:
            k = "oc|%s|%s|%s" % (key, r["date"], r["model"])
            if r["model"] in [short_model(f) for f in fbs] + fbs and k not in seen:
                seen[k] = now
                found.append((key, r["model"], "%s memakai model cadangan %s pada %s (model utama %s)." %
                              (names.get(key, key), short_model(r["model"]), r["date"], short_model(prim))))
    for k in [k for k, v in seen.items() if k.startswith("oc|") and now - float(v) > 40 * 86400]:
        del seen[k]
    for key, model, text in found:
        k = "fb|%s|%s" % (key, model)
        ang_event("cadangan", key, text)
        if now - float(seen.get(k) or 0) > ANG_FB_GAP:
            ang_tell_owner("🔁 Model cadangan · " + text + " Biasanya karena model utama kena limit atau gagal.", "cadangan")
        seen[k] = now


# ----- tahan dan lepas
def ang_hold(p, st):
    held = []
    with wlock:
        try:
            if p["system"] == "openclaw":
                uk = oc_split(p["id"])[0] or ""
                for j in oc_jobs(uk):
                    if j["agent_id"] == p["id"] and j["enabled"]:
                        if oc_cli("openclaw cron disable %s --json" % j["_jid"], timeout=90, unit=uk).returncode == 0:
                            held.append(j["id"])
            elif p["system"] == "hermes" and p["id"] == "default":
                for j in hm_jobs():
                    if j["enabled"]:
                        hm_api("POST", "/api/cron/jobs/%s/pause?profile=default" % j["id"])
                        held.append(j["id"])
        except Exception as e:
            print("anggaran: tugas terjadwal %s gagal dimatikan: %r" % (p["key"], e), flush=True)
    st.update({"held": True, "held_ts": time.time(), "held_jobs": st.get("held_jobs", []) + held, "ws": p.get("ws")})
    for s in ("cron", "work"):
        vstate[s]["dirty"] = True
    return len(held)


def ang_release(key, st, why):
    sysname, aid = (key.split(":", 1) + [""])[:2]
    back = 0
    with wlock:
        for jid in st.get("held_jobs") or []:
            try:
                if sysname == "openclaw":
                    uk, native = oc_split(jid)
                    if uk is not None and JOB_RE.match(native):
                        back += oc_cli("openclaw cron enable %s --json" % native, timeout=90,
                                       unit=uk).returncode == 0
                elif sysname == "hermes":
                    hm_api("POST", "/api/cron/jobs/%s/resume?profile=default" % jid)
                    back += 1
            except Exception as e:
                print("anggaran: tugas terjadwal %s gagal dinyalakan: %r" % (jid, e), flush=True)
    ws = st.get("ws")
    st.update({"held": False, "held_jobs": [], "held_ts": None})
    n = papan.release(ws) if ws else 0
    for s in ("cron", "work"):
        vstate[s]["dirty"] = True
    return back, n


def ang_held_ws(ws):
    with ang_lock:
        return any(st.get("held") and st.get("ws") == ws for st in ang_get()["state"].values())


# ----- perhitungan
def ang_sum(p, rows, cfg, st, per, kurs, now):
    rows = [r for r in rows if r["date"] >= per["date"]]
    models = {}
    for r in rows:
        m = models.setdefault(r["model"], {"model": r["model"], "tokens": 0, "usd": 0.0, "sub": r["sub"]})
        m["tokens"] += r["tokens"]
        m["usd"] += r["usd"]
        m["sub"] = m["sub"] and r["sub"]
    tokens = sum(r["tokens"] for r in rows)
    usd = sum(r["usd"] for r in rows)
    sub = sum(r["tokens"] for r in rows if r["sub"])
    limit = int(cfg.get("limit") or 0)
    bonus = int(st.get("bonus") or 0) if st.get("pid") == per["id"] else 0
    cap = limit + bonus if limit else 0
    frac = max((now - per["start"]) / (per["end"] - per["start"]), 0.02)
    return {"tokens": tokens, "usd": round(usd, 4), "rp": rupiah(usd, kurs), "sub_tokens": sub,
            "limit": limit, "bonus": bonus, "cap": cap, "pct": round(tokens * 100.0 / cap, 1) if cap else None,
            "proj": int(tokens / frac), "models": sorted(models.values(), key=lambda m: -m["tokens"])}


def ang_evaluate(p, u, st, per, cfg, amb):
    """Ambang dan 100% untuk satu agent. Dipanggil dengan ang_lock."""
    key, name = p["key"], p["name"]
    if st.get("pid") != per["id"]:
        if st.get("held"):
            back, n = ang_release(key, st, "periode baru")
            ang_event("lepas", key, "%s dibuka lagi: periode baru dimulai (%d tugas terjadwal, %d kabar papan)." % (name, back, n))
            ang_tell_owner("🟢 Anggaran · %s jalan lagi: kuota %s mulai dari nol." % (name, PERIODS[per["kind"]]))
        for k in ("warned", "full", "request", "bonus"):
            st.pop(k, None)
        st["pid"] = per["id"]
    if not u["cap"]:
        if st.get("held"):
            back, n = ang_release(key, st, "tanpa batas")
            ang_event("lepas", key, "%s dibuka lagi: kuota tidak dibatasi." % name)
        return
    pct = u["pct"]
    req = st.get("request") or {}
    if pct < amb:
        st["warned"] = False
        if req.get("status") == "menunggu":
            req["status"] = "lewat"
    if pct < 100:
        st["full"] = False
        if st.get("held"):
            back, n = ang_release(key, st, "kuota cukup")
            ang_event("lepas", key, "%s dibuka lagi (%d tugas terjadwal, %d kabar papan dikirim)." % (name, back, n))
            ang_tell_owner("🟢 Anggaran · %s jalan lagi. Pemakaian sekarang %s%%." % (name, ("%.0f" % pct)))
    usage = "%s dari %s token" % (fmt_tok(u["tokens"]), fmt_tok(u["cap"]))
    if pct >= amb and not st.get("warned"):
        st["warned"] = True
        step = max(int(round(u["cap"] * 0.25, -3)), 1000)
        st["request"] = {"t": time.time(), "pct": pct, "status": "menunggu", "suggest": step}
        ang_event("ambang", key, "%s sudah %.0f%% kuota %s (%s). Minta tambahan %s token." %
                  (name, pct, PERIODS[per["kind"]], usage, fmt_tok(step)))
        ang_tell_owner("🟡 Anggaran · %s sudah %.0f%% kuota %s (%s). Usul tambahan %s token: setujui atau tolak "
                       "di dashboard, menu Anggaran." % (name, pct, PERIODS[per["kind"]], usage, fmt_tok(step)))
        if p.get("ws") and papan.WS.get(p["ws"], {}).get("system") in ("openclaw", "hermes", "cli"):
            papan.queue("agent", p["ws"], "• Kuota token %s sudah %.0f%% (%s). Hemat token: kerjakan yang perlu "
                        "saja dan tanyakan %s dulu sebelum tugas besar." % (PERIODS[per["kind"]], pct, usage, papan.OWNER))
    if pct >= 100 and not st.get("full"):
        st["full"] = True
        if cfg.get("action", "tahan") == "tahan" and p["system"] in ("openclaw", "hermes", "cli"):
            n = ang_hold(p, st)
            ang_event("tahan", key, "%s mencapai 100%% (%s). Tugas baru ditahan: %d tugas terjadwal dimatikan "
                      "sementara, kiriman papan disimpan." % (name, usage, n))
            ang_tell_owner("🔴 Anggaran · %s mencapai 100%% kuota %s (%s). Tugas baru ditahan sampai kuota ditambah "
                           "atau periode berganti. Tugas yang sedang jalan tetap diselesaikan." % (name, PERIODS[per["kind"]], usage))
        else:
            ang_event("penuh", key, "%s mencapai 100%% (%s)." % (name, usage))
            ang_tell_owner("🔴 Anggaran · %s mencapai 100%% kuota %s (%s). Agent tetap jalan (diatur: hanya beri tahu)." %
                           (name, PERIODS[per["kind"]], usage))


HM_LIMIT_RE = re.compile(r"^Current (session|week):\s*(\d+)% remaining \((\d+)% used\)\s*(?:•\s*resets in ([^(]+?)\s*(?:\((.*?)\))?)?$")


def ang_providers():
    """Batas langganan dari penyedia: OpenAI (dibaca OpenClaw) dan Anthropic (dibaca Hermes). Hanya informasi."""
    out = []

    def oc(unit=None):
        # Tiap unit punya login ChatGPT sendiri, jadi dibaca terpisah dari OpenClaw pusat.
        d = first_json(oc_cli("openclaw status --usage --json", timeout=120, unit=unit["key"] if unit else "").stdout)
        for p in (d.get("usage") or {}).get("providers") or []:
            if unit and p.get("provider") == "anthropic":
                continue   # login Claude unit sudah dibaca anth()
            ws = [{"label": {"5h": "Jendela 5 jam", "Week": "Mingguan"}.get(str(w.get("label")), str(w.get("label"))),
                   "used": int(w.get("usedPercent") or 0),
                   "reset": (int(w["resetAt"]) // 1000) if isinstance(w.get("resetAt"), (int, float)) else None}
                  for w in p.get("windows") or []]
            if not ws:
                continue
            via = "dibaca lewat OpenClaw"
            if unit:
                via = "dipakai %s dan tim" % (oc_lead_names().get(unit["user"]) or "unit " + unit["label"])
                if p.get("accountEmail"):
                    via += " · " + str(p["accountEmail"])[:80]
            out.append({"name": "%s (%s)" % (p.get("displayName") or p.get("provider"), p.get("plan") or "langganan"),
                        "via": via, "windows": ws})

    def hm():
        r = hm_cli("hermes usage", timeout=60)
        prov, ws = "", []
        for line in r.stdout.decode("utf-8", "replace").splitlines():
            line = line.strip()
            if line.startswith("Provider:"):
                prov = line.split(":", 1)[1].strip()
            m = HM_LIMIT_RE.match(line)
            if m:
                ws.append({"label": "Jendela 5 jam" if m.group(1) == "session" else "Mingguan", "used": int(m.group(3)),
                           "reset_text": ("dalam " + re.sub(r"(\d+)([dhm])", lambda x: x.group(1) + {"d": " hari", "h": " jam", "m": " menit"}[x.group(2)],
                                                    m.group(4).strip()) if m.group(4) else "")[:60]})
        if ws:
            out.append({"name": "%s (langganan)" % (prov.capitalize() or "Anthropic"), "via": "dibaca lewat Hermes",
                        "windows": ws})
    def anth():
        # Batas tiap login Claude Code (koordinator, OpenClaw pusat, unit), lewat perintah resmi
        # `claude -p /usage` milik user itu. Login yang sama (jendela dan waktu reset identik) digabung.
        cards = {}
        for user, who in claude_logins():
            try:
                ws = claude_usage(user)
            except Exception as e:
                print("anggaran: batas Claude user %s tidak terbaca: %s" % (user, e), flush=True)
                continue
            if ws:
                key = tuple((w["label"], w["reset_text"]) for w in ws)
                cards.setdefault(key, {"ws": ws, "who": []})["who"].append(who)
        for c in cards.values():
            out.append({"name": "Anthropic · Claude (langganan)", "via": "dipakai " + ", ".join(c["who"]),
                        "windows": c["ws"]})
    for ok, e in par(oc, hm, anth, *[(lambda u=u: oc(u)) for u in oc_units()]):
        if not ok:
            print("anggaran: batas penyedia tidak terbaca: %r" % (e,), flush=True)
    return out


CLAUDE_USAGE_RE = re.compile(r"^Current (session|week \(all models\)|week \(([A-Za-z]+)\)):\s*(\d+)% used(?:\s*·\s*resets (.+))?$")


def oc_lead_names():
    """User Linux -> nama agent utama OpenClaw-nya (pusat dan tiap unit)."""
    names = {}
    try:
        for a in get_agents():
            if a["system"] == "openclaw" and (a.get("main") or a.get("unit_main")):
                names[agent_user(a)] = a["name"]
    except Exception:
        pass
    return names


def claude_logins():
    """User Linux yang memakai Claude Code: koordinator (claude), OpenClaw pusat, dan tiap unit."""
    names = oc_lead_names()
    out = [("claude", "Claude (koordinator)"), ("openclaw", names.get("openclaw") or "OpenClaw pusat")]
    out += [(u["user"], names.get(u["user"]) or "unit " + u["label"]) for u in oc_units()]
    res = []
    for u, w in out:
        try:
            home = pwd.getpwnam(u).pw_dir
        except KeyError:
            continue
        if os.path.exists(os.path.join(home, ".local/bin/claude")):
            res.append((u, w))
    return res


_cu_cache = {}


def claude_usage(user):
    """Hasil disimpan 10 menit per user (tiap panggilan menyalakan satu proses claude).
    `claude -p /usage` sebagai user itu: tidak memanggil model. Plugin dimatikan supaya plugin
    seperti Telegram tidak ikut menyala dan merebut bot dari sesi yang sedang berjalan. Dijalankan di /
    dan hanya dengan pengaturan user: /tmp dipakai bersama proses agent lain, yang bisa menaruh
    .claude/settings.json berisi hook di sana."""
    script = ("cd / && exec ~/.local/bin/claude -p /usage --setting-sources user --settings '{\"enabledPlugins\":{}}' "
              "--strict-mcp-config --mcp-config '{\"mcpServers\":{}}'")
    c = _cu_cache.get(user)
    if c and time.time() - c[0] < 600:
        return c[1]
    r = papan.jalankan(["runuser", "-l", user, "-c", script], timeout=90)
    ws = []
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        m = CLAUDE_USAGE_RE.match(line.strip())
        if not m:
            continue
        label = "Jendela 5 jam" if m.group(1) == "session" else ("Mingguan" if not m.group(2) else "Mingguan " + m.group(2))
        ws.append({"label": label, "used": int(m.group(3)), "reset_text": ("reset " + m.group(4).strip())[:80] if m.group(4) else ""})
    if not ws and r.returncode != 0:
        raise Err("kode %d" % r.returncode)
    _cu_cache[user] = (time.time(), ws)
    return ws


def build_anggaran():
    agents = get_agents()
    poss = ang_positions(agents)
    names = {p["key"]: p["name"] for p in poss}
    now = time.time()
    pers = {k: period(k, now) for k in PERIODS}
    cut = min(x["start"] for x in pers.values())
    cut_date = local_date(cut)
    oc = [p for p in poss if p["system"] == "openclaw"]
    fns = [(lambda aid=p["id"]: ang_oc_rows(aid, cut_date)) for p in oc]
    fns += [lambda: ang_hm_raw(cut) if any(p["system"] == "hermes" for p in poss) else [],
            lambda: ang_claude_rows(cut) if any(p["system"] == "claude" for p in poss) else [],
            ang_providers]
    res = par(*fns)
    rows, errors = {}, []
    oc_rows = {}
    for p, (ok, v) in zip(oc, res[:len(oc)]):
        if ok:
            rows[p["key"]] = oc_rows[p["key"]] = v
        else:
            errors.append(p["key"])
            print("anggaran: pemakaian %s tidak terbaca: %r" % (p["key"], v), flush=True)
    ok_h, hm_raw = res[len(oc)]
    if ok_h:
        rows.update(ang_hm_rows(hm_raw))
    else:
        hm_raw = None
        errors += [p["key"] for p in poss if p["system"] == "hermes"]
        print("anggaran: pemakaian Hermes tidak terbaca: %r" % (res[len(oc)][1],), flush=True)
    ok_p, provs = res[len(oc) + 2]
    ok_c, cv = res[len(oc) + 1]
    if ok_c:
        rows["claude"] = cv
    else:
        errors.append("claude")
    out = []
    with ang_lock:
        d = ang_get()
        kurs, amb = float(d["settings"]["kurs"]), int(d["settings"]["ambang"])
        dper = d["settings"].get("periode", "bulan")
        dact = d["settings"].get("aksi", "tahan")
        for p in poss:
            cfg = dict(d["pos"].get(p["key"], {}))
            cfg.setdefault("action", dact)
            per = pers[cfg.get("period") if cfg.get("period") in PERIODS else dper]
            st = d["state"].setdefault(p["key"], {})
            row = dict(p, period=per["kind"], period_id=per["id"], action=cfg.get("action", "tahan"),
                       reset=per["end"])
            if not p["measure"]:
                row["unmeasured"] = True
            elif p["key"] in errors:
                row["error"] = True
            else:
                u = ang_sum(p, rows.get(p["key"], []), cfg, st, per, kurs, now)
                row.update(u)
                ang_evaluate(p, u, st, per, cfg, amb)
            row["held"] = bool(st.get("held"))
            row["held_jobs"] = len(st.get("held_jobs") or [])
            row["request"] = st.get("request") if (st.get("request") or {}).get("status") == "menunggu" else None
            out.append(row)
        try:
            ang_fallbacks(d, hm_raw, oc_rows, names)
        except Exception as e:
            print("anggaran: pemeriksaan model cadangan gagal: %r" % e, flush=True)
        ang_save()
        events = list(reversed(d["events"][-60:]))
        settings = dict(d["settings"])
    return {"ts": now, "rows": out, "events": events, "settings": settings,
            "providers": provs if ok_p else [],
            "periods": {k: {"id": v["id"], "start": v["start"], "end": v["end"]} for k, v in pers.items()},
            "unread": errors}


def op_anggaran(req):
    return cached(angstate, build_anggaran, ANG_TTL, req)


def ang_find(key):
    if not isinstance(key, str) or not re.match(r"^[a-z]+(:([a-z][a-z0-9]{0,15}~)?[a-z0-9_-]{1,40})?$", key):
        raise Err("agent tidak dikenal")
    p = next((x for x in ang_positions() if x["key"] == key), None)
    if not p:
        raise Err("agent tidak dikenal")
    return p


def op_ang_set(req):
    p = ang_find(req.get("pos"))
    limit, per, act = req.get("limit"), req.get("period"), req.get("action")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 0 <= limit <= ANG_TOKEN_MAX:
        raise Err("kuota harus angka token 0 sampai 10^12 (0 = tanpa batas)")
    if per not in PERIODS or act not in ANG_ACTIONS:
        raise Err("pilihan tidak sah")
    with ang_lock:
        d = ang_get()
        old = d["pos"].get(p["key"], {})
        d["pos"][p["key"]] = {"limit": limit, "period": per, "action": act}
        st = d["state"].setdefault(p["key"], {})
        if old.get("period") != per:
            st.pop("pid", None)  # periode lain: hitung ulang dari awal periode itu
        st.pop("warned", None)
        st.pop("full", None)
        if (st.get("request") or {}).get("status") == "menunggu":
            st["request"]["status"] = "lewat"
        ang_event("atur", p["key"], "Kuota %s diatur: %s token per %s, di 100%%: %s." %
                  (p["name"], fmt_tok(limit) if limit else "tanpa batas", per,
                   "tahan tugas baru" if act == "tahan" else "hanya beri tahu"))
        ang_save()
    angstate["dirty"] = True
    return {"ok": True}


def op_ang_decide(req):
    p = ang_find(req.get("pos"))
    dec, amount = req.get("decision"), req.get("amount")
    if dec not in ("setuju", "tolak"):
        raise Err("keputusan tidak sah")
    with ang_lock:
        d = ang_get()
        st = d["state"].setdefault(p["key"], {})
        rq = st.get("request") or {}
        if rq.get("status") != "menunggu":
            raise Err("permintaan ini sudah diputuskan atau tidak ada lagi")
        if dec == "setuju":
            if not isinstance(amount, int) or isinstance(amount, bool) or not 1000 <= amount <= ANG_TOKEN_MAX:
                raise Err("tambahan harus angka token, minimal 1000")
            st["bonus"] = int(st.get("bonus") or 0) + amount
            rq.update({"status": "setuju", "amount": amount, "decided": time.time()})
            st["full"] = False
            ang_event("setuju", p["key"], "%s mendapat tambahan %s token untuk periode ini." % (p["name"], fmt_tok(amount)))
            if p.get("ws") and papan.WS.get(p["ws"], {}).get("system") in ("openclaw", "hermes", "cli"):
                papan.queue("agent", p["ws"], "• %s menyetujui tambahan kuota %s token untuk periode ini." %
                            (papan.OWNER, fmt_tok(amount)))
        else:
            rq.update({"status": "tolak", "decided": time.time()})
            ang_event("tolak", p["key"], "Permintaan tambahan kuota %s ditolak." % p["name"])
        ang_save()
    angstate["dirty"] = True
    return {"ok": True}


def op_ang_release(req):
    """Pemilik membuka tahanan sendiri tanpa menambah kuota (sampai periode berganti tidak ditahan lagi)."""
    p = ang_find(req.get("pos"))
    with ang_lock:
        st = ang_get()["state"].setdefault(p["key"], {})
        if not st.get("held"):
            raise Err("agent ini tidak sedang ditahan")
        back, n = ang_release(p["key"], st, "dibuka pemilik")
        st["full"] = True  # jangan langsung ditahan lagi di pemeriksaan berikut
        ang_event("lepas", p["key"], "%s dibuka pemilik (%d tugas terjadwal, %d kabar papan dikirim)." % (p["name"], back, n))
        ang_save()
    angstate["dirty"] = True
    return {"ok": True}


def op_ang_settings(req):
    kurs, amb = req.get("kurs"), req.get("ambang")
    dper, dact = req.get("periode", "bulan"), req.get("aksi", "tahan")
    if dper not in PERIODS or dact not in ANG_ACTIONS:
        raise Err("pilihan tidak sah")
    if not isinstance(kurs, (int, float)) or isinstance(kurs, bool) or not 1000 <= kurs <= 100000:
        raise Err("kurs harus angka rupiah per dolar, 1.000 sampai 100.000")
    if not isinstance(amb, int) or isinstance(amb, bool) or not 50 <= amb <= 95:
        raise Err("ambang harus 50 sampai 95 persen")
    with ang_lock:
        d = ang_get()
        d["settings"].update({"kurs": kurs, "ambang": amb, "periode": dper, "aksi": dact})
        ang_event("atur", "", "Pengaturan anggaran: kurs Rp %s per dolar, ambang %d%%, periode bawaan %s, di 100%%: %s." %
                  (format(int(kurs), ",").replace(",", "."), amb, dper,
                   "tahan tugas baru" if dact == "tahan" else "hanya beri tahu"))
        ang_save()
    angstate["dirty"] = True
    return {"ok": True}


def ang_loop():
    time.sleep(120)
    gagal = 0
    while True:
        try:
            d = swr(angstate, build_anggaran, 60, force=True)
            print("anggaran: diperiksa, %d agent, %d terbatas, %d ditahan%s" % (
                len(d["rows"]), sum(1 for r in d["rows"] if r.get("cap")), sum(1 for r in d["rows"] if r["held"]),
                ", tidak terbaca: " + ", ".join(d["unread"]) if d["unread"] else ""), flush=True)
            gagal = 0
        except Exception as e:
            print("anggaran: pemeriksaan gagal: %r" % e, flush=True)
            gagal += 1
            if gagal == 3:
                papan.notify("kuota", "🔴 Pemeriksaan kuota agent gagal 3 kali berturut-turut, jadi batas kuota sedang tidak "
                                      "ditegakkan. Lihat Log dashboard.")
        time.sleep(ANG_LOOP)


# ----- organisasi
def build_org():
    agents = op_agents({})["agents"]
    team = {}
    try:
        _b, _m, members = team_conf()
        team = members
    except Err:
        pass
    with papan.lock:
        b = papan.load()
        open_by_ws = {}
        for t in b["tickets"]:
            if not t["archived"] and t["status"] not in ("selesai", "batal"):
                open_by_ws[t["ws"]] = open_by_ws.get(t["ws"], 0) + 1
    poss = {p["key"]: p for p in ang_positions([a for a in get_agents()])}

    def ws_info(key):
        ws = (poss.get(key) or {}).get("ws")
        w = papan.WS.get(ws) if ws else None
        return {"ws": ws, "ws_label": w["label"] if w else "", "prefix": w["prefix"] if w else "",
                "open": open_by_ws.get(ws, 0) if ws else 0}

    out = {"owner": {"name": papan.OWNER, "role": "Pemilik · satu-satunya penyetuju"}, "coordinator": None,
           "groups": [], "pending": []}
    if "claude" in poss:
        r = subprocess.run(["systemctl", "is-active", CLAUDE_UNIT], capture_output=True)
        out["coordinator"] = dict(ws_info("claude"), key="claude", name="Claude", runtime="Claude Code",
                                  role="Koordinator: membagi tugas ke semua agent",
                                  running=r.stdout.decode().strip() == "active")
        out["coordinator"].update({"ws": "claude", "ws_label": papan.WS["claude"]["label"], "prefix": "K",
                                   "open": open_by_ws.get("claude", 0)})
    # Satu kelompok per OpenClaw (pusat lalu tiap unit) dan satu untuk Hermes.
    groups = [("openclaw", [a for a in agents if a["system"] == "openclaw" and not a.get("unit")], None)]
    for u in oc_units():
        groups.append(("openclaw", [a for a in agents if a.get("unit") == u["key"]], u))
    groups.append(("hermes", [a for a in agents if a["system"] == "hermes"], None))
    for sysname, lst, unit in groups:
        if not lst:
            continue
        if unit:
            mains = [a for a in lst if a.get("unit_main")] or lst[:1]
        else:
            mains = [a for a in lst if a["main"]] or lst[:1]
        for m in mains:
            key = "%s:%s" % (sysname, m["id"])
            model = m["model"]
            if sysname == "hermes" and m["id"] == "default" and not model:
                try:
                    model = hermes_get("model.default")
                except Exception:
                    model = ""
            node = dict(ws_info(key), key=key, name=m["name"], runtime=SYSTEMS[sysname]["label"], model=model,
                        role=m.get("tugas") or "", running=m["running"], team=[])
            if unit:
                node.update(unit=unit["key"], unit_label=unit["label"],
                            runtime="%s · unit %s" % (SYSTEMS[sysname]["label"], unit["label"]))
            for a in lst:
                if a is m or a["main"]:
                    continue
                node["team"].append({"key": "%s:%s" % (sysname, a["id"]), "name": a["name"], "role": a.get("tugas") or "",
                                     "model": a["model"], "kind": "agent"})
            if sysname == "hermes" and m["id"] == "default":
                for mid, v in sorted(team.items()):
                    node["team"].append({"key": "", "name": mid.capitalize(), "role": str(v.get("description") or "")[:160],
                                         "model": str(v.get("model") or ""), "kind": "anggota tim"})
            out["groups"].append(node)
    for aid, a in installer.AGENT_CLI.items():
        if cli_installed(a):
            key = "cli:" + aid
            out["groups"].append(dict(ws_info(key), key=key, name=a["main"], runtime=a["name"], model="",
                                      role=a["desc"], running=True, team=[]))
        else:
            out["pending"].append({"name": a["main"], "role": "belum dipasang", "prefix": a["prefix"]})
    out["pending"].append({"name": "Muse", "role": "menunggu rilis resmi", "prefix": ""})
    return out


def op_org(req):
    return cached(orgstate, build_org, 120, req)


# ---------- Struktur organisasi di berkas aturan agent ----------
S_START_PREFIX = "<!-- STRUKTUR:MULAI"
S_START = "<!-- STRUKTUR:MULAI (dikelola dashboard; ubah lewat menu Organisasi) -->"
S_END = "<!-- STRUKTUR:SELESAI -->"


def apply_struct_block(text, body):
    block = "\n".join([S_START, "## Posisi di organisasi", "", body, S_END])
    i = text.find(S_START_PREFIX)
    j = text.find(S_END, i) if i >= 0 else -1
    if i >= 0 and j >= 0:
        return text[:i] + block + text[j + len(S_END):]
    return text.rstrip("\n") + "\n\n" + block + "\n"


def struct_write(texts):
    """Tulis bagian "Posisi di organisasi" ke berkas aturan agent (OpenClaw AGENTS.md agent utama,
    Hermes SOUL.md, agent CLI AGENTS.md/GEMINI.md). Claude membacanya lewat `papan struktur`."""
    agents = get_agents()
    for ws, body in texts.items():
        w = papan.WS.get(ws)
        if not w:
            continue
        try:
            if w["system"] in ("openclaw", "hermes"):
                aid = w.get("agent") if w["system"] == "openclaw" else "default"
                a = next((x for x in agents if x["system"] == w["system"] and x["id"] == aid), None)
                if not a:
                    continue
                sy = SYSTEMS[a["system"]]
                old = read_file(agent_user(a), a["paths"][sy["card"]])
                save(a, sy["card"], apply_struct_block(old, body), digest(old))
            elif w["system"] == "cli":
                for name in ("AGENTS.md", "GEMINI.md"):
                    path = "/home/%s/kerja/%s" % (w["user"], name)
                    old = read_file(w["user"], path)
                    if old:
                        write_file(w["user"], path, apply_struct_block(old, body))
            else:
                continue
            with papan.lock:
                papan.load().setdefault("struktur_tertulis", {})[ws] = digest(body)
                papan.save()
            print("struktur ditulis ke berkas aturan %s" % ws, flush=True)
        except Exception as e:
            print("struktur %s gagal ditulis: %r" % (ws, e), flush=True)


def struct_sync():
    """Saat agentd mulai: tulis struktur ke agent yang berkas aturannya belum memuat versi terbaru."""
    with papan.lock:
        done = dict(papan.load().get("struktur_tertulis", {}))
        texts = {k: papan.struct_text(k) for k in papan.WS}
    struct_write({k: v for k, v in texts.items() if done.get(k) != digest(v)})


papan.STRUCT_CHANGED = struct_write


def agents_for_ws():
    """Runtime yang bisa diberi ruang kerja papan (untuk menu Pengaturan)."""
    ags = get_agents()
    out = {"openclaw": [a["id"] for a in ags if a["system"] == "openclaw"],
           "oc_dirs": {a["id"]: a.get("workspace") or "" for a in ags if a["system"] == "openclaw"},
           "oc_nama": {a["id"]: a["name"] for a in ags if a["system"] == "openclaw" and not a.get("remote")},
           "oc_main": next((a["id"] for a in ags if a["system"] == "openclaw" and a["main"]), ""),
           "hermes": any(a["system"] == "hermes" for a in ags), "claude": False}
    try:
        pwd.getpwnam(CLAUDE_USER)
        out["claude"] = True
    except KeyError:
        pass
    return out


STARTED = {"v": False}


def setelan_changed(cfg):
    """Pengaturan dimuat atau diubah: zona waktu, nama pemilik di berkas aturan agent."""
    global TZ, TZ_OFF, HERMES_DEFAULT_NAME
    TZ = cfg["umum"]["tz"]
    for c in cfg["ruang"].values():
        if c.get("system") == "hermes" and c.get("main"):
            HERMES_DEFAULT_NAME = c["main"]  # daftar agent ikut berganti saat tembolok 60 detik habis
    off = datetime.datetime.now(ZoneInfo(TZ)).utcoffset() or datetime.timedelta(0)
    m = int(off.total_seconds() // 60)
    TZ_OFF = "%s%02d:%02d" % ("+" if m >= 0 else "-", abs(m) // 60, abs(m) % 60)
    if STARTED["v"]:
        threading.Thread(target=struct_sync, daemon=True).start()


papan.AGENTS_FOR_WS = agents_for_ws


def periksa_hasil(aid, sesi, pesan):
    """Pemeriksaan hasil tiket: satu giliran agent pemeriksa di sesi tersendiri. Mengembalikan teks jawabannya."""
    uk, native = oc_split(aid)
    if uk is None or not ID_RE.match(native) or not ID_RE.match(sesi):
        raise Err("pemeriksa tidak dikenal")
    script = ('f=$(mktemp) || exit 97; cat > "$f"; openclaw agent --agent %s --session-key %s --message-file "$f" '
              '--json --timeout 600; rc=$?; rm -f "$f"; exit $rc' % (native, sesi))
    try:
        with send_sem:
            r = oc_cli(script, pesan.encode("utf-8"), 660, unit=uk)
    except subprocess.TimeoutExpired:
        raise Err("pemeriksa tidak menjawab dalam 10 menit")
    try:
        d = first_json(r.stdout)
    except ValueError:
        raise Err("agent pemeriksa tidak menjawab (kode %d)" % r.returncode)
    if d.get("status") != "ok":
        raise Err(str(d.get("summary") or d.get("error") or "agent pemeriksa gagal")[:200])
    out = (d.get("result") or {}).get("payloads") or []
    return "\n".join(str(p.get("text") or "") for p in out if isinstance(p, dict))


papan.PERIKSA = periksa_hasil
papan.LOCAL_TIME = lambda: datetime.datetime.now(ZoneInfo(TZ))


def mem_used_pct():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            info[k] = int(v.split()[0])
    return 100.0 * (info["MemTotal"] - info.get("MemAvailable", info["MemFree"])) / info["MemTotal"]


def kabar_loop():
    """Tiap menit: peringatan disk/RAM (paling sering tiap 6 jam per jenis) dan ringkasan harian."""
    sent = {"disk": 0, "ram": 0, "harian": ""}
    while True:
        time.sleep(60)
        try:
            k = papan.kcfg()
            amb, now = k["server_ambang"], time.time()
            du = shutil.disk_usage("/")
            checks = {"disk": (100.0 * du.used / du.total, "Disk / terpakai %.0f%% (sisa %.1f GB)" % (
                100.0 * du.used / du.total, du.free / 1e9)), "ram": (mem_used_pct(), "RAM terpakai %.0f%%" % mem_used_pct())}
            for key, (pct, txt) in checks.items():
                if pct >= amb and now - sent[key] >= 6 * 3600:
                    sent[key] = now
                    papan.notify("server", "⚠️ Server · %s, di atas ambang %d%%." % (txt, amb))
            lt = datetime.datetime.now(ZoneInfo(TZ))
            today = lt.strftime("%Y-%m-%d")
            if lt.strftime("%H:%M") == k["harian_jam"] and sent["harian"] != today and k["matrix"].get("harian"):
                sent["harian"] = today
                papan.notify("harian", daily_summary())
        except Exception as e:
            print("kabar: galat pemeriksaan: %r" % (e,), flush=True)


def daily_summary():
    with papan.lock:
        ts = papan.load()["tickets"]
        day = time.time() - 86400
        wait = [t for t in ts if t["status"] == "tunggu" and not t["archived"]]
        done = [t for t in ts if t["status"] == "selesai" and t["updated"] >= day]
        run = [t for t in ts if t["status"] == "kerja" and not t["archived"]]
    lines = ["☀️ Ringkasan harian · %s" % papan.CFG["umum"]["nama"],
             "Menunggu Anda: %d%s" % (len(wait), "".join("\n• %s %s" % (t["id"], t["title"]) for t in wait[:8])),
             "Dikerjakan agent: %d" % len(run), "Selesai 24 jam terakhir: %d" % len(done)]
    try:
        amb = ang_get()["settings"]["ambang"]
        rows = (angstate.get("data") or {}).get("rows") or []
        hot = [r for r in rows if r.get("pct") is not None and r["pct"] >= amb]
        if hot:
            lines.append("Kuota ≥ %d%%: %s" % (amb, ", ".join("%s %.0f%%" % (r["name"], r["pct"]) for r in hot)))
    except Exception:
        pass
    disk = shutil.disk_usage("/")
    lines.append("Server: disk %.0f%%, RAM %.0f%%" % (100.0 * disk.used / disk.total, mem_used_pct()))
    if papan.URL:
        lines.append(papan.URL)
    return "\n".join(lines)
papan.SETELAN_CHANGED = setelan_changed


OPS.update(papan.DASH_OPS)
OPS.update({"agent_rt": op_agent_rt, "agent_rt_restart": op_agent_rt_restart})
OPS.update({"claude_accts": op_claude_accts, "claude_acct_login": op_claude_acct_login,
            "claude_acct_restart": op_claude_acct_restart})
OPS.update({"agent_cli": op_agent_cli, "agent_cli_login": op_agent_cli_login, "agent_cli_save": op_agent_cli_save,
            "agent_cli_test": op_agent_cli_test})
papan.CLI_DELIVER = cli_deliver
papan.HOLD = ang_held_ws
OPS.update({"anggaran": op_anggaran, "org": op_org, "ang_set": op_ang_set, "ang_decide": op_ang_decide,
            "ang_release": op_ang_release, "ang_settings": op_ang_settings})
READ_OPS = {"agents", "agent", "file_get", "version_get", "chat", "chat_status", "usage", "model",
            "archives", "work", "sessions", "cron", "logs", "skills", "install_status",
            "install_job", "skill_search", "team", "team_file_get", "conn", "login_poll", "mcp_test",
            "conn_custom_test", "agent_rt", "agent_cli", "anggaran", "org"} | papan.DASH_READ


# ---------- Keamanan: jejak audit, status login, backup ----------
# Jejak: satu baris JSON per tindakan (siapa, apa, kapan, hasilnya). Isi permintaan tidak pernah dicatat
# (bisa memuat password atau isi pesan); hanya nama perintah dan sasaran dari daftar kunci di bawah.
JEJAK = os.environ.get("SD_JEJAK", "/var/lib/server-dash/jejak.jsonl")
JEJAK_MAX = 5 * 1024 * 1024
# Kabar tiket (ditulis atas perintah agent) punya berkas sendiri, supaya tidak mendesak catatan pemilik dan login.
JEJAK_AGENT = os.environ.get("SD_JEJAK_AGENT", os.path.join(os.path.dirname(JEJAK), "jejak-agent.jsonl"))
JEJAK_KEEP = 4                      # berkas lama: jejak.jsonl.1 .. .4
JEJAK_KEYS = ("system", "id", "name", "n", "user", "provider", "pos", "period", "decision", "action",
              "role", "m", "f", "unit", "saluran", "jam")
# "key" berarti nama arsip atau kode gateway hanya di perintah ini; di perintah lain isinya API key.
JEJAK_KEY_OPS = {"sub_restore", "team_restore", "gw_save", "gw_remove", "gw_test"}
JEJAK_SKIP = {"kabar_baca", "login_input", "login_poll"}
JEJAK_TXT = {
    "file_put": "mengubah berkas agent", "card_put": "mengubah kartu agent", "chat_send": "mengirim chat ke agent",
    "model_set": "mengganti model", "sub_create": "membuat sub-agent", "sub_rename": "mengganti nama sub-agent",
    "sub_archive": "mengarsipkan sub-agent", "sub_restore": "mengembalikan sub-agent", "handoff_set": "mengatur serah-tugas",
    "approval_resolve": "memutuskan izin perintah", "stop_all": "menghentikan semua agent", "hermes_resume": "menjalankan lagi Hermes",
    "oc_link": "membuat tautan OpenClaw Control", "session_archive": "mengarsipkan sesi", "cron_action": "tindakan tugas terjadwal",
    "cron_save": "menyimpan tugas terjadwal", "skill_set": "mengatur skill", "install_start": "memasang atau memperbarui",
    "team_save": "menyimpan anggota tim", "team_file_put": "mengubah berkas tim", "team_archive": "mengarsipkan anggota tim",
    "team_restore": "mengembalikan anggota tim", "conn_login": "memulai login penyedia", "conn_remove": "memutus login penyedia",
    "conn_custom": "menambah koneksi custom", "conn_custom_remove": "menghapus koneksi custom", "conn_custom_save": "mengubah koneksi custom",
    "conn_custom_toggle": "menyalakan/mematikan koneksi custom", "login_callback": "menyelesaikan login", "login_cancel": "membatalkan login",
    "mcp_add": "menambah MCP", "mcp_login": "login MCP", "mcp_toggle": "menyalakan/mematikan MCP", "mcp_remove": "menghapus MCP",
    "gw_save": "menyimpan gateway", "gw_remove": "menghapus gateway", "papan_new": "membuat tiket", "papan_decide": "memutuskan tiket",
    "papan_note": "memberi catatan tiket", "papan_archive": "mengarsipkan tiket", "papan_archive_done": "mengarsipkan semua tiket selesai",
    "papan_fields": "mengubah isian tiket", "papan_upload": "mengunggah berkas tiket",
    "papan_kait": "mengubah kaitan tiket", "papan_cek_lewati": "melewati pemeriksaan tiket", "papan_tujuan": "mengubah tujuan", "agent_rt_restart": "memulai ulang agent",
    "claude_acct_login": "login akun Claude", "claude_acct_restart": "memulai ulang gateway", "agent_cli_login": "login agent CLI",
    "agent_cli_save": "menyimpan agent CLI", "struktur_set": "mengubah struktur organisasi", "setelan_umum": "mengubah pengaturan umum",
    "setelan_papan": "mengubah pengaturan papan", "ruang_set": "mengubah alur kerja", "ruang_hapus": "menghapus ruang kerja",
    "setelan_pulihkan": "memulihkan pengaturan", "setelan_kabar": "mengubah pengaturan kabar", "setelan_wizard": "menyelesaikan wizard",
    "ang_set": "mengatur kuota", "ang_decide": "memutuskan tambahan kuota", "ang_release": "membuka tahanan kuota",
    "ang_settings": "mengubah pengaturan anggaran", "modul_post": "tindakan modul", "bk_set": "mengubah pengaturan backup",
    "bk_run": "menjalankan backup", "bk_test": "menguji pemulihan backup", "lg_check": "memeriksa status login"}
jejak_lock = threading.Lock()


def jejak(who, act, obj="", res="ok", via="dashboard"):
    line = json.dumps({"t": round(time.time(), 1), "siapa": str(who)[:60], "aksi": str(act)[:300], "obj": str(obj)[:160],
                       "hasil": str(res)[:200], "via": via}, ensure_ascii=False)
    dst = JEJAK_AGENT if via == "papan" else JEJAK
    try:
        with jejak_lock:
            try:
                if os.path.getsize(dst) > JEJAK_MAX:
                    for i in range(JEJAK_KEEP, 0, -1):
                        src = dst if i == 1 else "%s.%d" % (dst, i - 1)
                        if os.path.exists(src):
                            os.replace(src, "%s.%d" % (dst, i))
            except FileNotFoundError:
                pass
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except OSError as e:
        print("jejak: gagal ditulis: %r" % (e,), flush=True)


def jejak_bersih():
    """Versi sebelum 2027-01-02 ikut mencatat API key dari formulir koneksi dan agent CLI; hapus dari berkas lama."""
    aksi = {JEJAK_TXT.get(o, o) for o in ("conn_custom", "conn_custom_save", "conn_custom_test", "agent_cli_login")}
    n = 0
    with jejak_lock:
        for p in [JEJAK] + ["%s.%d" % (JEJAK, i) for i in range(1, JEJAK_KEEP + 1)]:
            try:
                with open(p, encoding="utf-8") as f:
                    lines = f.readlines()
            except OSError:
                continue
            ganti = 0
            for i, ln in enumerate(lines):
                try:
                    d = json.loads(ln)
                    if d.get("aksi") not in aksi:
                        continue
                    obj = " · ".join("(disamarkan)" if re.match(r"^[!-~]{16,}$", x) else x for x in str(d["obj"]).split(" · "))
                except (ValueError, KeyError, AttributeError):
                    continue
                if obj != d["obj"]:
                    d["obj"] = obj
                    lines[i] = json.dumps(d, ensure_ascii=False) + "\n"
                    ganti += 1
            if ganti:
                fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.writelines(lines)
                os.replace(p + ".tmp", p)
                n += ganti
    print("jejak: %d baris lama disamarkan" % n, flush=True)


def jejak_req(req, res):
    """Catat satu permintaan POST dari dashboard (dipanggil Handler)."""
    op = req.get("op")
    if op in JEJAK_SKIP:
        return
    obj = " · ".join(str(req[k])[:60] for k in JEJAK_KEYS + (("key",) if op in JEJAK_KEY_OPS else ())
                     if isinstance(req.get(k), (str, int)) and not isinstance(req.get(k), bool) and req.get(k) != "")
    err = res.get("error") if isinstance(res, dict) else None
    jejak(papan.OWNER, JEJAK_TXT.get(op, op), obj, "gagal: %s" % err if err else "ok",
          "dashboard" + (" (%s)" % req["_ip"] if isinstance(req.get("_ip"), str) else ""))


def jejak_papan(t, by, msg, kind):
    jejak(by, "tiket: " + msg.replace("\n", " ")[:280], "%s · %s" % (t.get("id"), str(t.get("title") or "")[:80]), "ok", "papan")


papan.JEJAK = jejak_papan


def op_jejak_login(req):
    ok = bool(req.get("ok"))
    jejak(str(req.get("who") or "?"), "login %s" % ("berhasil" if ok else "gagal"), str(req.get("apa") or "dashboard"),
          "ok" if ok else "ditolak", "web (%s)" % str(req.get("ip") or "?")[:60])
    return {"ok": True}


def op_jejak(req):
    cari = str(req.get("cari") or "").lower()[:80]
    via = str(req.get("via") or "")

    def baris(dasar):
        for p in [dasar] + ["%s.%d" % (dasar, i) for i in range(1, JEJAK_KEEP + 1)]:
            try:
                with open(p, encoding="utf-8") as f:
                    lines = f.readlines()
            except OSError:
                continue
            for ln in reversed(lines):
                if cari and cari not in ln.lower():
                    continue
                try:
                    d = json.loads(ln)
                    d["t"] = float(d["t"])
                except (ValueError, KeyError, TypeError):
                    continue
                if not via or str(d.get("via", "")).startswith(via):
                    yield d
    out, more = [], False
    for d in heapq.merge(baris(JEJAK), baris(JEJAK_AGENT), key=lambda d: -d["t"]):
        if len(out) >= 300:
            more = True
            break
        out.append(d)
    return {"items": out, "more": more}


# ---- status login ----
LG_LOOP = 1800
LG_WARN = 3 * 86400
LG_BAD_RE = re.compile(r"expired|revoked|invalid_grant|sign.?in|log(ged)? ?(in|out)|unauthori[sz]ed|\b401\b|re-?auth", re.I)
LG_STATE = os.environ.get("SD_LOGIN", "/var/lib/server-dash/login.json")
lg = {"rows": None, "t": 0}
lg_lock = threading.Lock()


def user_sh(user, script, timeout=60, **kw):
    """Jalankan skrip bash tetap sebagai user itu, tanpa membaca profil shell-nya."""
    home = pwd.getpwnam(user).pw_dir
    args = ["runuser", "-u", user, "--", "env", "-i", "HOME=" + home, "LANG=C.UTF-8",
            "PATH=%s/.local/bin:/usr/local/bin:/usr/bin:/bin" % home, "bash", "-c", script]
    if "stdout" not in kw:
        return papan.jalankan(args, timeout=timeout, cwd="/", **kw)
    kw.setdefault("stdin", subprocess.DEVNULL)
    return subprocess.run(args, stderr=subprocess.PIPE, timeout=timeout, cwd="/", **kw)


def gog_users():
    """User OpenClaw yang punya alat Google Drive (gog): [(user, label)]."""
    out = []
    names = oc_lead_names()
    for i in oc_insts():
        try:
            if os.path.exists(os.path.join(pwd.getpwnam(i["user"]).pw_dir, ".local/bin/gog")):
                out.append((i["user"], names.get(i["user"]) or i["label"]))
        except KeyError:
            pass
    return out


# Login Google Drive milik Hermes: skrip di home-nya yang mencetak access token ("token"). Unggahan
# dilakukan sebagai user hermes; token tidak pernah keluar dari proses itu.
HD_TOKEN = os.environ.get("SD_HERMES_DRIVE", ".hermes/youtube/drive_auth.py")
HD_PY = r"""
import json, os, subprocess, sys, urllib.error, urllib.parse, urllib.request
tok = subprocess.run([sys.executable, os.path.expanduser("~/" + sys.argv[1]), "token"], capture_output=True, text=True)
if tok.returncode:
    sys.exit("token: login expired or revoked" if "refresh" in tok.stderr or "expires_in" in tok.stderr or "HTTP Error 4" in tok.stderr else "token: " + (tok.stderr.strip().split("\n") or [""])[-1][:150])
A = {"Authorization": "Bearer " + tok.stdout.strip()}
API = "https://www.googleapis.com/drive/v3/"
def call(method, url, body=None, head=None, raw=False):
    data = json.dumps(body).encode() if isinstance(body, dict) else body
    h = dict(A, **(head or {}))
    if isinstance(body, dict): h["Content-Type"] = "application/json; charset=UTF-8"
    try: r = urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h, method=method), timeout=600)
    except urllib.error.HTTPError as e:
        try: m = json.load(e)["error"]["message"]
        except Exception: m = ""
        sys.exit("Drive %d: %s" % (e.code, str(m)[:150]))
    except urllib.error.URLError as e: sys.exit("Drive tidak terjangkau: %s" % e.reason)
    return r if raw else json.loads(r.read() or b"{}")
op, a = sys.argv[2], sys.argv[3:]
if op == "about": out = call("GET", API + "about?fields=user(emailAddress)")["user"]
elif op == "mkdir": out = call("POST", API + "files?fields=id", {"name": a[0], "mimeType": "application/vnd.google-apps.folder"})
elif op == "upload":
    n = os.path.getsize(a[0])
    r = call("POST", "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&fields=id,size",
             {"name": os.path.basename(a[0]), "parents": [a[1]]}, {"X-Upload-Content-Length": str(n)}, True)
    with open(a[0], "rb") as f:
        out = call("PUT", r.headers["Location"], f, {"Content-Length": str(n), "Content-Type": "application/octet-stream"})
    if int(out.get("size", -1)) != n: sys.exit("ukuran di Drive tidak cocok")
elif op == "download":
    with call("GET", API + "files/" + a[0] + "?alt=media", raw=True) as r, open(a[1], "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b: break
            f.write(b)
    out = {}
elif op == "trash": out = call("PATCH", API + "files/" + a[0] + "?fields=id", {"trashed": True})
print(json.dumps(out))
"""


def hd_cmd(op, *args):
    return "python3 -I -c %s %s" % (shlex.quote(HD_PY), " ".join(shlex.quote(x) for x in (HD_TOKEN, op) + args))


def drive_users():
    """Semua login Google Drive yang bisa dipakai: Hermes (bila ada), lalu gog tiap OpenClaw."""
    out = []
    try:
        if os.path.exists(os.path.join(pwd.getpwnam("hermes").pw_dir, HD_TOKEN)):
            out.append(("hermes", next((a["name"] for a in get_agents() if a["system"] == "hermes"), "Hermes")))
    except KeyError:
        pass
    return out + gog_users()


def lg_row(key, name, who, st, detail="", until=0):
    return {"key": key, "nama": name, "who": who, "st": st, "detail": str(detail)[:200], "until": until}


def lg_claude():
    out = []
    for a in op_claude_accts({"fresh": False})["accounts"]:
        k, until = "claude:" + a["user"], 0
        if a.get("error"):
            out.append(lg_row(k, "Claude", a["who"], "unknown", a["error"]))
            continue
        try:
            until = datetime.datetime.fromisoformat(a.get("until", "").replace("Z", "+00:00")).timestamp()
        except (ValueError, AttributeError):
            pass
        st = "bad" if not a["ok"] else "warn" if until and until - time.time() < LG_WARN else "ok"
        out.append(lg_row(k, "Claude", a["who"], st, "belum login atau login berakhir" if st == "bad" else a.get("email", ""), until))
    return out


def lg_openclaw(i):
    names = oc_lead_names()
    who = names.get(i["user"]) or i["label"]
    d = first_json(oc_cli("openclaw status --usage --json", timeout=120, unit=i["key"]).stdout)
    out = []
    for p in (d.get("usage") or {}).get("providers") or []:
        if p.get("provider") == "anthropic":
            continue   # sudah lewat lg_claude
        err = str(p.get("error") or "")
        st = "ok" if not err else "bad" if LG_BAD_RE.search(err) else "unknown"
        nm = "ChatGPT" if p.get("provider") == "openai" else str(p.get("displayName") or p.get("provider"))
        out.append(lg_row("oc:%s:%s" % (i["user"], p.get("provider")), nm, who + " (OpenClaw)", st, err or mask_email(p.get("accountEmail"))))
    return out


def lg_hermes():
    out = []
    for prov in sorted({r["provider"] for r in hm_auth_list() if r["type"] == "oauth" and re.match(r"^[a-z0-9-]{1,40}$", r["provider"])}):
        r = hm_cli("hermes auth status " + prov, timeout=60)
        txt = r.stdout.decode("utf-8", "replace").strip()
        good = re.search(r":\s*logged in\b", txt)
        bad = re.search(r"not logged in|logged out|expired|revoked", txt, re.I)
        out.append(lg_row("hm:" + prov, {"openai-codex": "ChatGPT", "anthropic": "Claude"}.get(prov, prov), "Hermes",
                          "bad" if bad else "ok" if good else "unknown", "" if good and not bad else txt.split("\n")[0]))
    return out


def lg_drive(user, who):
    r = user_sh(user, "gog drive ls --max 1 --json --no-input" if user != "hermes" else hd_cmd("about"), timeout=60)
    err = (r.stderr + r.stdout).decode("utf-8", "replace") if r.returncode else ""
    st = "ok" if not r.returncode else "bad" if LG_BAD_RE.search(err) else "unknown"
    return [lg_row("drive:" + user, "Google Drive", who, st, err.strip().split("\n")[0])]


def lg_collect():
    fns = [lg_claude] + [(lambda i=i: lg_openclaw(i)) for i in oc_insts()] + [lg_hermes]
    fns += [(lambda u=u, w=w: lg_drive(u, w)) for u, w in drive_users()]
    rows = []
    for ok, v in par(*fns):
        if ok:
            rows += v
        else:
            print("login: sebagian tidak terbaca: %r" % (v,), flush=True)
    return rows


def jfile(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def jfile_save(path, d):
    tmp = path + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, path)


def lg_decide(rows, st, now):
    """Pilih kabar yang perlu dikirim. "bad" dikabari setelah dua pemeriksaan berturut-turut (satu
    kegagalan bisa hanya gangguan jaringan), diingatkan tiap 24 jam, dan sekali saat pulih."""
    msgs = []
    for r in rows:
        s = st.setdefault(r["key"], {"n": 0, "kabar": 0, "st": ""})
        label = "%s · %s" % (r["nama"], r["who"])
        if r["st"] == "unknown":
            continue
        if r["st"] == "ok":
            if s["kabar"] and s["st"] == "bad":
                msgs.append("🟢 Login %s sudah tersambung lagi." % label)
            s.update(n=0, kabar=0, st="ok")
            continue
        s["n"] = s["n"] + 1 if s["st"] == r["st"] else 1
        s["st"] = r["st"]
        if now - s["kabar"] < 86400 or (r["st"] == "bad" and s["n"] < 2):
            continue
        s["kabar"] = now
        if r["st"] == "bad":
            msgs.append("🔴 Login %s putus (%s). Perlu login ulang." % (label, r["detail"] or "tidak diketahui"))
        else:
            msgs.append("🟡 Login %s akan habis dalam %d jam." % (label, max(0, int((r["until"] - now) / 3600))))
    return msgs


def lg_run():
    with lg_lock:
        rows = lg_collect()
        st = jfile(LG_STATE)
        msgs = lg_decide(rows, st, time.time())
        jfile_save(LG_STATE, st)
        lg.update(rows=rows, t=time.time())
    if msgs:
        papan.notify("login", "\n".join(msgs) + ("\n\n%s/#keamanan" % papan.URL if papan.URL else ""))
    return rows


def op_lg_check(req):
    lg_run()
    return {"ok": True}


# ---- backup ----
# Arsip terenkripsi (gpg AES256, kata sandi milik pemilik) berisi config, aturan, memory, skill, dan
# tiket. Berkas tiap agent dibaca sebagai user agent itu sendiri, jadi symlink buatan agent tidak bisa
# menarik berkas root ke dalam arsip.
BK_DIR = os.environ.get("SD_BACKUP", "/var/lib/server-dash/backup")
BK_STATE = os.environ.get("SD_BACKUP_STATE", "/var/lib/server-dash/backup.json")
BK_PASS = os.environ.get("SD_BACKUP_PASS", "/var/lib/server-dash/backup-pass")
BK_FOLDER = "Backup Dashboard Server"
BK_LOCAL = 3
BK_WEEKS = 8
BK_DEFAULT = {"aktif": False, "tujuan": "", "jam": "02:30", "harian": 14, "riwayat": [], "folder": {}, "uji": None}
BK_NAME_RE = re.compile(r"^backup-(\d{8})-(\d{6})\.tar\.gpg$")
bk = {"busy": "", "last_try": "", "mulai": 0, "lapor": 0}
BK_MACET = 4 * 3600   # backup atau uji yang berjalan lebih lama dari ini dilaporkan
bk_lock = threading.Lock()

BK_SH = r'''
set -u
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
cd "$HOME"; mkdir "$T/db"
shopt -s nullglob
for f in %(dbs)s; do [ -f "$f" ] && [ ! -L "$f" ] && python3 -I -c '
import sqlite3,sys
s=sqlite3.connect("file:"+sys.argv[1]+"?mode=ro",uri=True); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close()' "$f" "$T/db/$(echo "$f"|tr / _)"; done
P=(); for p in %(paths)s; do [ -e "$p" ] && [ ! -L "$p" ] && P+=("$p"); done
: > "$T/list"
[ ${#P[@]} -gt 0 ] && find "${P[@]}" -type f -size -4096k -not -path '*/node_modules/*' -not -path '*/.stversions/*' \
  -not -path '*/__pycache__/*' -not -name '*.sebelum-*' -print0 > "$T/list"
tar -cf - --no-recursion --null --verbatim-files-from -T "$T/list" -C "$T" --no-null --recursion db
c=$?; [ $c -le 1 ]
'''


def bk_sources():
    """[(nama, user, pola path di home, basis data sqlite)]"""
    out = []
    for i in oc_insts():
        b = os.path.relpath(i["home"], pwd.getpwnam(i["user"]).pw_dir) if i.get("home") else ".openclaw"
        if not re.match(r"^[A-Za-z0-9._/-]{1,60}$", b):
            continue
        out.append(("openclaw-" + (i["key"] or "pusat"), i["user"],
                    " ".join("%s/%s" % (b, p) for p in ("openclaw.json", ".env", "skills", "wiki", "workspace*/*.md",
                                                        "workspace*/memory", "workspace*/skills")) + " .config/systemd/user",
                    b + "/state/openclaw.sqlite"))
    try:
        pwd.getpwnam("hermes")
        out.append(("hermes", "hermes", " ".join(".hermes/" + p for p in ("config.yaml", ".env", "SOUL.md", "memories", "skills",
                    "cron/jobs.json", "plugin-data")) + " .config/systemd/user", ".hermes/kanban.db .hermes/projects.db"))
    except KeyError:
        pass
    try:
        pwd.getpwnam(CLAUDE_USER)
        out.append(("claude", CLAUDE_USER, "Claude-Memory .claude/CLAUDE.md .claude/settings.json .claude/skills "
                    ".claude/projects/*/memory", ""))
    except KeyError:
        pass
    return out


def bk_cfg():
    d = json.loads(json.dumps(BK_DEFAULT))
    d.update(jfile(BK_STATE))
    return d


def sha_file(p):
    s = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            s.update(b)
    return s.hexdigest()


def bk_gpg(args, tmp):
    home = os.path.join(tmp, "gpg")
    os.makedirs(home, mode=0o700, exist_ok=True)
    try:
        r = subprocess.run(["gpg", "--homedir", home, "--batch", "--yes", "--quiet", "--no-symkey-cache", "--pinentry-mode", "loopback",
                            "--passphrase-file", BK_PASS] + args, capture_output=True, timeout=600, stdin=subprocess.DEVNULL)
    finally:
        subprocess.run(["gpgconf", "--homedir", home, "--kill", "all"], capture_output=True, timeout=30)
    if r.returncode:
        print("backup: gpg kode %d: %s" % (r.returncode, r.stderr.decode("utf-8", "replace")[-300:].strip()), flush=True)
        raise Err("backup tidak bisa dibuka: kata sandi berbeda atau berkas rusak" if "-d" in args else "enkripsi gagal")


def bk_root_part(path):
    """Data dashboard dan pengaturan sistemnya (milik root)."""
    import glob
    import tarfile
    skip = (BK_DIR, BK_PASS)
    pats = ["/var/lib/server-dash", "/etc/server-dash", "/etc/server-dash-hermes-token", "/opt/server-dash/modul",
            "/etc/systemd/system/server-dash*", "/etc/systemd/system/claude-*", "/etc/sudoers.d", "/usr/local/sbin/claude-root"]

    def flt(ti):
        p = "/" + ti.name
        if p in skip or p.startswith(BK_DIR + "/") or p.endswith(".tmp") or not (ti.isdir() or ti.isreg()) or ti.size > 32 << 20:
            return None
        return ti
    with tarfile.open(path, "w:gz") as t:
        for pat in pats:
            for p in sorted(glob.glob(pat)):
                t.add(p, filter=flt)


def bk_build(tmp):
    """Buat arsip terenkripsi; hasil (path, daftar bagian)."""
    import tarfile
    parts, files = [], []
    p = os.path.join(tmp, "dashboard.tar.gz")
    bk_root_part(p)
    files.append(("dashboard", p))
    for name, user, paths, dbs in bk_sources():
        p = os.path.join(tmp, name + ".tar.gz")
        raw = p[:-3]
        with open(raw, "wb") as f:
            r = user_sh(user, BK_SH % {"paths": paths, "dbs": dbs}, timeout=300, stdout=f)
        if r.returncode:
            raise Err("data %s gagal dibaca: %s" % (name, r.stderr.decode("utf-8", "replace")[-200:]))
        subprocess.run(["gzip", "-6", raw], check=True, timeout=300)
        files.append((name, p))
    for name, p in files:
        with tarfile.open(p) as t:
            n = sum(1 for m in t if m.isreg())
        if not n:
            raise Err("data %s kosong" % name)
        parts.append({"nama": name, "berkas": n, "ukuran": os.path.getsize(p), "sha256": sha_file(p)})
    man = os.path.join(tmp, "MANIFEST.json")
    with open(man, "w") as f:
        json.dump({"dibuat": time.time(), "bagian": parts}, f, indent=1)
    allp = os.path.join(tmp, "semua.tar")
    with tarfile.open(allp, "w") as t:
        t.add(man, arcname="MANIFEST.json")
        for name, p in files:
            t.add(p, arcname=os.path.basename(p))
            os.unlink(p)
    now = datetime.datetime.now(ZoneInfo(TZ))
    out = os.path.join(tmp, "backup-%s.tar.gpg" % now.strftime("%Y%m%d-%H%M%S"))
    bk_gpg(["--cipher-algo", "AES256", "--s2k-digest-algo", "SHA512", "--s2k-count", "65011712", "--compress-algo", "none",
            "-o", out, "-c", allp], tmp)
    os.unlink(allp)
    return out, parts


def gog_json(user, args, timeout=300):
    r = user_sh(user, "gog drive %s --json --no-input" % args, timeout=timeout)
    if r.returncode:
        raise Err((r.stderr + r.stdout).decode("utf-8", "replace").strip().split("\n")[0][:200] or "gog gagal")
    return json.loads(r.stdout.decode("utf-8", "replace") or "{}")


def gid(d):
    """ID berkas Drive dari keluaran gog (bentuknya berbeda antarperintah)."""
    for x in (d, d.get("file"), d.get("folder")):
        if isinstance(x, dict) and re.match(r"^[A-Za-z0-9_-]{10,100}$", str(x.get("id") or "")):
            return x["id"]
    raise Err("jawaban Google Drive tidak dikenali")


def drive_do(user, op, *args, timeout=900):
    """Satu operasi Drive sebagai user itu: mkdir nama | upload berkas folder | download id berkas | trash id."""
    if user != "hermes":
        qa = [shlex.quote(x) for x in args]
        return gog_json(user, {"mkdir": "mkdir %s", "upload": "upload %s --parent %s", "download": "download %s --out %s",
                               "trash": "delete %s --force"}[op] % tuple(qa), timeout)
    r = user_sh(user, hd_cmd(op, *args), timeout=timeout)
    if r.returncode:
        raise Err(r.stderr.decode("utf-8", "replace").strip().split("\n")[-1][:200] or "Google Drive gagal")
    return json.loads(r.stdout.decode("utf-8", "replace") or "{}")


def drive_live(want):
    """(user, email) login Google Drive tujuan backup. Hanya tujuan yang dipilih, tidak pindah diam-diam ke akun lain."""
    users = dict(drive_users())
    user = want or next(iter(users), "")
    if user not in users:
        raise Err("login Google Drive tujuan backup tidak ditemukan")
    try:
        if user == "hermes":
            return user, str(drive_do(user, "about", timeout=60).get("emailAddress") or "")
        gog_json(user, "ls --max 1", 60)
        return user, user_sh(user, "gog auth list", timeout=30).stdout.decode("utf-8", "replace").split("\t")[0].strip()
    except (Err, ValueError, subprocess.TimeoutExpired) as e:
        raise Err("login Google Drive %s tidak bisa dipakai (%s)" % (users[user], e if isinstance(e, Err) else "tidak menjawab"))


def bk_keep(rows, daily, weeks):
    """Baris yang disimpan: `daily` terbaru, ditambah satu per minggu untuk `weeks` minggu terakhir."""
    rows = sorted(rows, key=lambda r: -r["t"])
    keep = {r["nama"] for r in rows[:daily]}
    seen = []
    for r in rows:
        w = datetime.datetime.fromtimestamp(r["t"], ZoneInfo(TZ)).strftime("%G-%V")
        if w not in seen:
            seen.append(w)
            if len(seen) <= weeks:
                keep.add(r["nama"])
    return keep


def bk_upload(d, path):
    user, em = drive_live(d["tujuan"])
    fid = d["folder"].get(em)
    if not fid:
        fid = d["folder"][em] = gid(drive_do(user, "mkdir", BK_FOLDER))
        jfile_save(BK_STATE, d)
    pw = pwd.getpwnam(user)
    tmp = tempfile.mkdtemp(prefix="bkup-")
    try:
        f = os.path.join(tmp, os.path.basename(path))
        shutil.copyfile(path, f)
        os.chown(f, pw.pw_uid, pw.pw_gid)
        os.chown(tmp, pw.pw_uid, pw.pw_gid)
        return em, gid(drive_do(user, "upload", f, fid))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def bk_prune(d):
    """Buang salinan lama buatan sendiri: di server simpan BK_LOCAL, di Drive ikut aturan simpan."""
    loc = sorted((n for n in os.listdir(BK_DIR) if BK_NAME_RE.match(n)), reverse=True)
    for n in loc[BK_LOCAL:]:
        os.unlink(os.path.join(BK_DIR, n))
    live = [r for r in d["riwayat"] if r.get("drive")]
    keep = bk_keep(live, d["harian"], BK_WEEKS)
    old = [r for r in live if r["nama"] not in keep]
    if old:
        user, em = drive_live(d["tujuan"])
        for r in old:
            if r.get("akun") == em:
                drive_do(user, "trash", r["drive"], timeout=60)   # ke sampah Drive, bukan hapus permanen
                r["drive"] = ""
    d["riwayat"] = [r for r in d["riwayat"] if r.get("drive") or time.time() - r["t"] < 30 * 86400][-200:]


def bk_do():
    """Satu putaran backup penuh. Dipanggil dengan bk_lock dipegang."""
    d = bk_cfg()
    row = {"t": time.time(), "nama": "", "ukuran": 0, "drive": "", "akun": "", "err": "", "bagian": []}
    tmp = ""
    try:
        if not os.path.exists(BK_PASS):
            raise Err("kata sandi backup belum diisi")
        os.makedirs(BK_DIR, mode=0o700, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix=".kerja-", dir=BK_DIR)
        out, parts = bk_build(tmp)
        row.update(nama=os.path.basename(out), ukuran=os.path.getsize(out),
                   bagian=[{k: p[k] for k in ("nama", "berkas", "ukuran")} for p in parts])
        final = os.path.join(BK_DIR, row["nama"])
        os.replace(out, final)
        os.chmod(final, 0o600)
        row["akun"], row["drive"] = bk_upload(d, final)
    except Exception as e:
        row["err"] = str(e)[:300] if isinstance(e, Err) else "galat: %s" % type(e).__name__
        print("backup gagal: %r" % (e,), flush=True)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    cur = bk_cfg()   # pengaturan bisa berubah selama backup berjalan
    cur["folder"].update(d["folder"])
    cur["riwayat"].append(row)
    if not row["err"]:
        try:
            bk_prune(cur)
        except Exception as e:
            print("backup: salinan lama gagal dibersihkan: %r" % (e,), flush=True)
    jfile_save(BK_STATE, cur)
    jejak("Server", "backup", row["nama"], "gagal: " + row["err"] if row["err"] else "ok", "jadwal")
    if row["err"]:
        papan.notify("backup", "🔴 Backup gagal: %s.%s" % (row["err"], " Salinan terenkripsi tetap ada di server, tapi belum di Google Drive."
                                                           if row["nama"] else ""))
    else:
        print("backup selesai: %s, %d byte" % (row["nama"], row["ukuran"]), flush=True)
    return row


def bk_verify(path, tmp):
    """Buka arsip dan periksa isinya: checksum tiap bagian, JSON, dan basis data."""
    import sqlite3
    import tarfile
    plain = os.path.join(tmp, "isi.tar")
    bk_gpg(["-o", plain, "-d", path], tmp)
    n = 0
    with tarfile.open(plain) as t:
        man = json.load(t.extractfile("MANIFEST.json"))
        for p in man["bagian"]:
            fn = os.path.join(tmp, "bagian.tar.gz")
            with t.extractfile(p["nama"] + ".tar.gz") as a, open(fn, "wb") as b:
                shutil.copyfileobj(a, b)
            if sha_file(fn) != p["sha256"]:
                raise Err("bagian %s rusak" % p["nama"])
            with tarfile.open(fn) as pt:
                c = 0
                for m in pt:
                    if not m.isreg():
                        continue
                    c += 1
                    base = os.path.basename(m.name)
                    if base in ("openclaw.json", "pengaturan.json", "papan.json"):
                        json.load(pt.extractfile(m))
                    elif m.name.startswith("db/"):
                        dbf = os.path.join(tmp, "uji.db")
                        with open(dbf, "wb") as o:
                            shutil.copyfileobj(pt.extractfile(m), o)
                        con = sqlite3.connect(dbf)
                        try:
                            if con.execute("pragma quick_check").fetchone()[0] != "ok":
                                raise Err("basis data %s rusak" % base)
                        finally:
                            con.close()
                if c != p["berkas"]:
                    raise Err("jumlah berkas %s tidak cocok" % p["nama"])
                n += c
    return len(man["bagian"]), n


def bk_test():
    """Uji pemulihan: unduh salinan terbaru dari Drive, buka, periksa. Tidak menimpa apa pun."""
    d = bk_cfg()
    res = {"t": time.time(), "ok": False, "text": "", "nama": ""}
    tmp = ""
    try:
        row = next((r for r in reversed(d["riwayat"]) if r.get("drive")), None)
        if not row:
            raise Err("belum ada backup di Google Drive")
        res["nama"] = row["nama"]
        user, em = drive_live(d["tujuan"])
        if em != row["akun"]:
            raise Err("login Google Drive yang hidup bukan akun tempat backup disimpan")
        pw = pwd.getpwnam(user)
        os.makedirs(BK_DIR, mode=0o700, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix=".uji-", dir=BK_DIR)
        got = os.path.join(tmp, "unduh.gpg")
        dl = tempfile.mkdtemp(prefix="bkdl-")
        try:
            os.chown(dl, pw.pw_uid, pw.pw_gid)
            drive_do(user, "download", row["drive"], os.path.join(dl, "x.gpg"))
            fd = os.open(os.path.join(dl, "x.gpg"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)  # FIFO: jangan menunggu
            with os.fdopen(fd, "rb") as a, open(got, "wb") as b:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise Err("unduhan dari Google Drive bukan berkas biasa")
                sisa = int(row["ukuran"])
                while sisa >= 0:
                    x = a.read(min(1 << 20, sisa + 1))
                    if not x:
                        break
                    sisa -= len(x)
                    b.write(x)
            if sisa:
                raise Err("ukuran unduhan dari Google Drive tidak sama dengan backup-nya")
        finally:
            shutil.rmtree(dl, ignore_errors=True)
        k, n = bk_verify(got, tmp)
        res.update(ok=True, text="%d bagian, %d berkas: utuh dan bisa dibuka" % (k, n))
    except Exception as e:
        res["text"] = str(e)[:300] if isinstance(e, Err) else "galat: %s" % type(e).__name__
        print("uji pemulihan gagal: %r" % (e,), flush=True)
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)
    d = bk_cfg()
    d["uji"] = res
    jfile_save(BK_STATE, d)
    jejak("Server", "uji pemulihan backup", res["nama"], "ok" if res["ok"] else "gagal: " + res["text"], "server")
    if not res["ok"]:
        papan.notify("backup", "🔴 Uji pemulihan backup gagal: %s." % res["text"])
    return res


def bk_start(kind):
    """Jalankan di latar; satu pekerjaan saja pada satu waktu."""
    if not bk_lock.acquire(blocking=False):
        raise Err("backup atau uji pemulihan sedang berjalan")
    bk["busy"], bk["mulai"] = kind, time.time()

    def go():
        try:
            if kind == "backup":
                row = bk_do()
                u = bk_cfg().get("uji")
                if not row["err"] and (not u or not u["ok"] or time.time() - u["t"] > 7 * 86400):
                    bk["busy"] = "uji"
                    bk_test()   # uji otomatis setelah backup pertama, lalu tiap minggu
            else:
                bk_test()
        except Exception as e:
            print("backup: galat %r" % (e,), flush=True)
        finally:
            bk["busy"] = ""
            bk_lock.release()
    threading.Thread(target=go, daemon=True).start()


def op_bk_run(req):
    if not os.path.exists(BK_PASS):
        raise Err("isi dan simpan kata sandi backup dulu")
    bk_start("backup")
    return {"ok": True}


def op_bk_test(req):
    bk_start("uji")
    return {"ok": True}


def op_bk_set(req):
    jam, har, pw = req.get("jam"), req.get("harian"), req.get("sandi")
    if not isinstance(jam, str) or not papan.HHMM_RE.match(jam):
        raise Err("jam backup harus JJ:MM")
    if isinstance(har, bool) or not isinstance(har, int) or not 3 <= har <= 60:
        raise Err("jumlah backup harian yang disimpan harus 3 sampai 60")
    if pw:
        if not isinstance(pw, str) or not 12 <= len(pw) <= 200 or not pw.isprintable() or pw != pw.strip():
            raise Err("kata sandi backup harus 12 sampai 200 karakter, tanpa spasi di awal atau akhir")
        tmp = BK_PASS + ".tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            f.write(pw)
        os.replace(tmp, BK_PASS)
    tuj = req.get("tujuan") or ""
    if tuj and tuj not in dict(drive_users()):
        raise Err("tujuan backup tidak dikenal")
    if req.get("aktif") and not os.path.exists(BK_PASS):
        raise Err("isi kata sandi backup dulu")
    d = bk_cfg()
    d.update(jam=jam, harian=har, tujuan=tuj, aktif=bool(req.get("aktif")))
    jfile_save(BK_STATE, d)
    return {"ok": True}


def op_aman(req):
    d = bk_cfg()
    return {"login": lg["rows"], "login_t": lg["t"],
            "backup": {"aktif": d["aktif"], "jam": d["jam"], "harian": d["harian"], "sandi": os.path.exists(BK_PASS),
                       "uji": d["uji"], "riwayat": list(reversed(d["riwayat"]))[:20], "busy": bk["busy"],
                       "bagian": ["dashboard"] + [s[0] for s in bk_sources()], "folder": BK_FOLDER, "tujuan": d["tujuan"] or next(iter(dict(drive_users())), ""),
                       "tujuan_opsi": [[u, w] for u, w in drive_users()]}}


def bk_due(d, lt, last_try):
    """True bila backup hari ini belum dicoba dan jamnya sudah lewat (juga setelah server sempat mati)."""
    return bool(d["aktif"]) and lt.strftime("%H:%M") >= d["jam"] and last_try != lt.strftime("%Y-%m-%d") and not any(
        datetime.datetime.fromtimestamp(r["t"], lt.tzinfo).date() == lt.date() for r in d["riwayat"])


def aman_loop():
    time.sleep(150)
    nxt = 0
    while True:
        try:
            if time.time() >= nxt:
                nxt = time.time() + LG_LOOP
                rows = lg_run()
                print("login: diperiksa, %d login, %d putus" % (len(rows), sum(1 for r in rows if r["st"] == "bad")), flush=True)
            lt = datetime.datetime.now(ZoneInfo(TZ))
            if bk_due(bk_cfg(), lt, bk["last_try"]) and os.path.exists(BK_PASS):
                bk_start("backup")
                bk["last_try"] = lt.strftime("%Y-%m-%d")
        except Err:
            # sedang ada backup/uji lain: dicoba lagi semenit kemudian
            if bk["busy"] and time.time() - bk["mulai"] > BK_MACET and bk["lapor"] != bk["mulai"]:
                bk["lapor"] = bk["mulai"]
                papan.notify("backup", "🔴 Backup terjadwal tidak bisa dimulai: %s sebelumnya belum selesai sejak %d jam lalu. "
                                       "Periksa server." % (bk["busy"], (time.time() - bk["mulai"]) // 3600))
        except Exception as e:
            print("keamanan: galat pemeriksaan: %r" % (e,), flush=True)
        time.sleep(60)


OPS.update({"aman": op_aman, "jejak": op_jejak, "jejak_login": op_jejak_login, "lg_check": op_lg_check,
            "bk_run": op_bk_run, "bk_test": op_bk_test, "bk_set": op_bk_set})
READ_OPS |= {"aman", "jejak", "jejak_login", "lg_check", "bk_run", "bk_test"}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        req = {}
        try:
            raw = self.rfile.read(2 * 1024 * 1024)
            req = json.loads(raw.decode("utf-8"))
            fn = OPS.get(req.get("op"))
            if not fn:
                raise Err("perintah tidak dikenal")
            try:
                res = fn(req)
            finally:
                if req.get("op") not in READ_OPS:
                    invalidate()  # perubahan dari dashboard: tab lain memuat data baru
        except Err as e:
            res = {"error": str(e)}
        except Exception as e:
            print("galat:", repr(e), flush=True)
            res = {"error": "galat di server"}
        if req.get("_post"):
            jejak_req(req, res)
        try:
            self.wfile.write(json.dumps(res).encode("utf-8"))
        except OSError:
            pass


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


# ---------- Modul tambahan ----------
# Satu folder per modul di MODUL_DIR (dipasang pemilik sebagai root, misalnya dari repo PilotYHC).
# modul.json: {"nama": "...", "keterangan": "..."}; modul.js: tampilan (disisipkan layanan web);
# modul.py (opsional): OPS = {"nama": fungsi(req) -> dict} untuk GET/POST /api/modul,
# init(sd) dipanggil sekali dengan modul agentd ini, tick() dipanggil tiap menit.
# Hanya berkas milik root yang tidak bisa ditulis user lain yang dimuat: modul.py berjalan sebagai root.
MODUL_DIR = os.environ.get("SD_MODUL", "/opt/server-dash/modul")
MODUL_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
MODS = {}


def root_owned(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return st.st_uid == 0 and not st.st_mode & 0o022 and not os.path.islink(path)


def modul_load():
    import importlib.util
    if not root_owned(MODUL_DIR):
        return
    for name in sorted(os.listdir(MODUL_DIR)):
        d = os.path.join(MODUL_DIR, name)
        if not MODUL_RE.match(name) or not root_owned(d) or not root_owned(os.path.join(d, "modul.json")):
            continue
        try:
            with open(os.path.join(d, "modul.json"), encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            print("modul %s: modul.json tidak sah" % name, flush=True)
            continue
        m = {"name": name, "meta": meta if isinstance(meta, dict) else {}, "ops": {}, "tick": None}
        py = os.path.join(d, "modul.py")
        if os.path.exists(py):
            if not root_owned(py):
                print("modul %s: modul.py bukan milik root, dilewati" % name, flush=True)
                continue
            try:
                spec = importlib.util.spec_from_file_location("sdmodul_" + name.replace("-", "_"), py)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                if hasattr(mod, "init"):
                    mod.init(sys.modules[__name__])
                m["ops"] = {k: v for k, v in (getattr(mod, "OPS", None) or {}).items()
                            if isinstance(k, str) and MODUL_RE.match(k) and callable(v)}
                m["tick"] = getattr(mod, "tick", None)
            except Exception as e:
                print("modul %s gagal dimuat: %r" % (name, e), flush=True)
                continue
        MODS[name] = m
        print("modul %s dimuat (%d operasi)" % (name, len(m["ops"])), flush=True)


def modul_call(req, body):
    m = MODS.get(req.get("m")) if isinstance(req.get("m"), str) else None
    fn = m["ops"].get(req.get("f")) if m and isinstance(req.get("f"), str) else None
    if not fn:
        raise Err("operasi modul tidak dikenal")
    try:
        out = fn(body if isinstance(body, dict) else {})
    except Err:
        raise
    except Exception as e:
        print("galat modul %s/%s: %r" % (m["name"], req.get("f"), e), flush=True)
        raise Err("galat di modul " + m["name"])
    return out if isinstance(out, dict) else {"data": out}


def op_modul(req):
    return modul_call(req, dict(req.get("q") or {}, _method="GET"))


def op_modul_post(req):
    return modul_call(req, dict(req.get("body") or {}, _method="POST"))


def modul_loop():
    while True:
        time.sleep(60)
        for m in list(MODS.values()):
            if m["tick"]:
                try:
                    m["tick"]()
                except Exception as e:
                    print("galat tick modul %s: %r" % (m["name"], e), flush=True)


OPS.update({"modul": op_modul, "modul_post": op_modul_post})
OPS.update({"dash_ver": op_dash_ver})
OPS.update({"gw_list": sambung.op_list, "gw_save": sambung.op_save, "gw_remove": sambung.op_remove,
            "gw_test": sambung.op_test})


def main():
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    os.umask(0o007)
    srv = Server(SOCK, Handler)
    os.chmod(SOCK, 0o660)
    os.makedirs(VERS, mode=0o700, exist_ok=True)
    with papan.lock:
        papan.setelan_load()
        cli_ws_register()
    jejak_bersih()
    papan.start()
    STARTED["v"] = True
    threading.Thread(target=kabar_loop, daemon=True).start()
    # Panaskan data yang lambat dibuat supaya kunjungan pertama ke tab Agent tidak menunggu.
    def warm():
        for fn in (get_agents, oc_models, lambda: op_usage({}), lambda: op_work({}), lambda: op_conn({}),
                   lambda: op_sessions({}), lambda: op_cron({}), lambda: op_skills({}),
                   lambda: [latest_version(t) for t in installer.TOOLS if t.get("update")]):
            try:
                fn()
            except Exception as e:
                print("galat pemanasan:", repr(e), flush=True)
    threading.Thread(target=warm, daemon=True).start()
    threading.Thread(target=ang_loop, daemon=True).start()
    threading.Thread(target=struct_sync, daemon=True).start()
    threading.Thread(target=aman_loop, daemon=True).start()
    modul_load()
    threading.Thread(target=modul_loop, daemon=True).start()
    print("agentd siap", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
