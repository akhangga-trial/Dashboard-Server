#!/usr/bin/env python3
"""Pelayan kendali agent untuk dashboard. Jalan sebagai root, hanya menerima
perintah dari layanan web lewat soket lokal, dan hanya perintah di daftar OPS.

Semua baca/tulis berkas agent dilakukan sebagai user pemilik agent lewat fileop.py.
Sebelum menimpa berkas, versi lamanya disimpan di /var/lib/server-dash/versions.
"""
import hashlib
import json
import os
import pwd
import re
import shlex
import shutil
import socketserver
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import installer  # noqa: E402  daftar resep pemasangan

SOCK = os.environ.get("SD_SOCK", "/run/server-dash-ctl/ctl.sock")
FILEOP = "/opt/server-dash/fileop.py"
VERS = "/var/lib/server-dash/versions"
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
# Berkas aturan yang boleh dibuka dari dashboard. Berkas ingatan (MEMORY.md dan
# sejenisnya) sengaja tidak termasuk: agent sendiri sering menulisnya.
OC_FILES = ["AGENTS.md", "SOUL.md", "IDENTITY.md", "USER.md", "TOOLS.md", "HEARTBEAT.md"]
HERMES_FILES = ["SOUL.md"]
HERMES_DEFAULT_NAME = "Flash"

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


def run_as(user, args, data=None):
    pw = pwd.getpwnam(user)
    return subprocess.run([sys.executable, FILEOP] + args, input=data, capture_output=True,
                          user=pw.pw_uid, group=pw.pw_gid, extra_groups=[], cwd="/",
                          env={"PATH": "/usr/bin:/bin", "HOME": pw.pw_dir}, timeout=20)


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
    try:
        uid = pwd.getpwnam(s["user"]).pw_uid
        p = "/sys/fs/cgroup/user.slice/user-%d.slice/user@%d.service/app.slice/%s/cgroup.procs" % (uid, uid, s["unit"])
        with open(p) as f:
            return bool(f.read().strip())
    except (OSError, KeyError):
        return False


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


def discover():
    agents = []
    # OpenClaw: daftar resmi dari CLI-nya.
    try:
        r = subprocess.run(["runuser", "-l", "openclaw", "-c", "openclaw agents list --json"],
                           capture_output=True, timeout=90)
        txt = r.stdout.decode("utf-8", "replace")
        lst = json.loads(txt[txt.index("["):])
    except Exception:
        lst = None
    if lst is None:
        # CLI gagal sesaat: pakai daftar OpenClaw terakhir supaya agent tidak hilang dari dashboard.
        prev = [a for a in (astate["data"] or []) if a["system"] == "openclaw"]
        if prev:
            print("daftar agent OpenClaw gagal dibaca, memakai daftar terakhir", flush=True)
        agents.extend(prev)
        lst = []
    for a in lst:
        aid = str(a.get("id", ""))
        ws = str(a.get("workspace", ""))
        if not ID_RE.match(aid) or not ws.startswith("/home/openclaw/"):
            continue
        have = {f["name"] for f in lsjson("openclaw", "lsmd", ws)}
        files = [n for n in OC_FILES if n in have or n == "AGENTS.md"]
        agents.append({
            "system": "openclaw", "id": aid,
            "name": a.get("identityName") or a.get("name") or aid,
            "emoji": a.get("identityEmoji") or "",
            "model": a.get("model") or "",
            "channel": "Telegram" if a.get("bindings") else "Hanya dashboard",
            "main": bool(a.get("isDefault")),
            "paths": {n: os.path.join(ws, n) for n in files},
        })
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


def find(req):
    system, aid = req.get("system"), req.get("id")
    if system not in SYSTEMS or not isinstance(aid, str) or not ID_RE.match(aid):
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
    if len(new.encode("utf-8")) > MAX:
        raise Err("terlalu besar")
    user = SYSTEMS[agent["system"]]["user"]
    path = file_path(agent, name)
    with wlock:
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
    d["running"] = gateway_running(agent["system"])
    if card is not None:
        d["tugas"] = card["tugas"].split("\n")[0][:200]
    return d


def op_agents(req):
    agents = get_agents(bool(req.get("refresh")))
    cards = [None] * len(agents)

    def one(i, a):
        s = SYSTEMS[a["system"]]
        try:
            cards[i] = parse_card(read_file(s["user"], a["paths"][s["card"]]))
        except Exception:
            cards[i] = parse_card("")
    ts = [threading.Thread(target=one, args=(i, a)) for i, a in enumerate(agents)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return {"agents": [public(a, c) for a, c in zip(agents, cards)]}


def op_agent(req):
    a = find(req)
    s = SYSTEMS[a["system"]]
    text = read_file(s["user"], a["paths"][s["card"]])
    d = public(a)
    d.update({"card": parse_card(text), "card_file": s["card"], "card_hash": digest(text),
              "files": sorted(a["paths"].keys()), "chat": a["system"] == "openclaw",
              "manage": a["system"] == "openclaw"})
    if a["system"] == "openclaw":
        try:
            ent = oc_entries().get(a["id"]) or {}
            deny = [str(x) for x in ((ent.get("tools") or {}).get("deny") or [])]
            d["exec_blocked"] = any(x in ("group:runtime", "exec", "bash") for x in deny)
            d["handoff"] = handoff_info(a)
        except Exception as e:
            print("galat info agent:", repr(e), flush=True)
    return d


def oc_cli(script, data=None, timeout=60):
    """Jalankan perintah openclaw sebagai user openclaw. `script` hanya boleh
    berisi teks tetap dan nilai yang sudah lolos ID_RE; isi pesan lewat stdin."""
    kw = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
    return subprocess.run(["runuser", "-l", "openclaw", "-c", script],
                          capture_output=True, timeout=timeout, **kw)


def first_json(raw):
    txt = raw.decode("utf-8", "replace")
    return json.loads(txt[txt.index("{"):])


def chat_agent(req):
    a = find(req)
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
    params = json.dumps({"sessionKey": "agent:%s:%s" % (a["id"], CHAT_KEY), "limit": CHAT_HISTORY})
    try:
        with hist_lock:
            r = oc_cli("openclaw gateway call chat.history --json --timeout 30000 --params '%s'" % params,
                       timeout=90)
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
    script = ('f=$(mktemp) || exit 97; cat > "$f"; '
              'openclaw agent --agent %s --session-key %s --message-file "$f" --json --timeout %d; '
              'rc=$?; rm -f "$f"; exit $rc' % (a["id"], CHAT_KEY, CHAT_TIMEOUT))
    try:
        with send_sem:
            r = oc_cli(script, text.encode("utf-8"), CHAT_TIMEOUT + 60)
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
    if not gateway_running(a["system"]):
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
    a = find(req)
    name = req.get("name")
    text = read_file(SYSTEMS[a["system"]]["user"], file_path(a, name))
    return {"content": text, "hash": digest(text), "versions": versions(a, name)}


def op_file_put(req):
    a = find(req)
    content = req.get("content")
    if not isinstance(content, str) or not isinstance(req.get("base"), str):
        raise Err("permintaan tidak sah")
    content = content.replace("\r\n", "\n")
    return {"hash": save(a, req.get("name"), content, req["base"])}


def op_card_put(req):
    a = find(req)
    s = SYSTEMS[a["system"]]
    card = req.get("card")
    if not isinstance(card, dict) or not isinstance(req.get("base"), str):
        raise Err("permintaan tidak sah")
    text = read_file(s["user"], a["paths"][s["card"]])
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
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,80}$")
# Hermes memakai id model tanpa awalan penyedia.
HERMES_MODELS = [("claude-opus-5-5", "Opus 5.5"), ("claude-sonnet-5-5", "Sonnet 5.5"),
                 ("claude-haiku-5-5", "Haiku 5.5"), ("claude-fable-5-2", "Fable 5.2"),
                 ("gpt-6.1-sol", "ChatGPT 6.1 Sol"), ("gpt-6.1-terra", "ChatGPT 6.1 Terra"),
                 ("gpt-6-sol", "ChatGPT 6 Sol"), ("gpt-6-luna", "ChatGPT 6 Luna"),
                 ("gpt-6-astra", "ChatGPT 6 Astra"), ("gpt-5.6-sol", "ChatGPT 5.6 Sol"),
                 ("gpt-5.6-terra", "ChatGPT 5.6 Terra"), ("gpt-5.6-luna", "ChatGPT 5.6 Luna")]
# Penyedia ikut diganti bersama model: gpt-* lewat langganan ChatGPT, sisanya Claude.
def hermes_provider(model):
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
    return subprocess.run(["runuser", "-l", "hermes", "-c", script], stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=timeout)


def tok(t):
    t = t or {}
    return {"input": int(t.get("input") or 0), "output": int(t.get("output") or 0),
            "cacheRead": int(t.get("cacheRead") or 0), "cacheWrite": int(t.get("cacheWrite") or 0),
            "total": int(t.get("totalTokens") or 0)}


def oc_usage(aid, start, end):
    params = json.dumps({"agentId": aid, "startDate": start, "endDate": end, "limit": 1000})
    r = oc_cli("openclaw gateway call sessions.usage --json --timeout 120000 --params '%s'" % params,
               timeout=180)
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
    r = subprocess.run([sys.executable, "-c", HERMES_USAGE_PY, str(USAGE_DAYS)], capture_output=True,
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

    jobs_ = [threading.Thread(target=one, args=(("openclaw", a["id"]), oc_usage, a["id"], start, end))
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


def build_models():
    try:
        d = first_json(oc_cli("openclaw models list --json", timeout=90).stdout)
        lst = [{"id": m["key"], "name": str(m.get("name") or m["key"])} for m in d.get("models") or []
               if m.get("available") and isinstance(m.get("key"), str) and MODEL_RE.match(m["key"])]
    except Exception:
        lst = []
    if not lst:
        raise Err("daftar model tidak terbaca")
    return lst


def oc_models():
    return swr(mstate, build_models, 3600)


def model_targets(a):
    if a["system"] == "openclaw":
        ts = [{"target": "agent", "label": "Model agent ini", "current": a["model"],
               "options": list(oc_models())}]
    else:
        if a["id"] != "default":
            raise Err("model profil ini belum bisa diatur dari dashboard")
        opts = [{"id": i, "name": n} for i, n in HERMES_MODELS]
        ts = [{"target": t, "label": HERMES_KEYS[t][1], "current": hermes_get(HERMES_KEYS[t][0]),
               "options": list(opts)} for t in ("agent", "sub")]
    for t in ts:
        if t["current"] and t["current"] not in [o["id"] for o in t["options"]]:
            t["options"].append({"id": t["current"], "name": t["current"]})
    return ts


def op_model(req):
    return {"targets": model_targets(find(req))}


def op_model_set(req):
    a = find(req)
    model, target = req.get("model"), req.get("target")
    if not isinstance(model, str) or not MODEL_RE.match(model):
        raise Err("model tidak sah")
    cur = [t for t in model_targets(a) if t["target"] == target]
    if not cur or model not in [o["id"] for o in cur[0]["options"]]:
        raise Err("model tidak ada di daftar")
    with wlock:
        if a["system"] == "openclaw":
            patch = json.dumps({"agents": {"entries": {a["id"]: {"model": model}}}})
            r = oc_cli("openclaw config patch --stdin", patch.encode("utf-8"), 120)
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
        r = subprocess.run(["tar", "-C", "/", "-czf", os.path.join(d, "berkas.tar.gz")] + members,
                           capture_output=True, timeout=300)
        if r.returncode not in (0, 1):  # 1: berkas berubah selagi dibaca (sqlite), arsip tetap jadi
            print("galat tar:", r.stderr.decode("utf-8", "replace")[-300:], flush=True)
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
            shutil.move(state, os.path.join(d, "sisa-state"))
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
        r = subprocess.run(["tar", "-C", "/", "-xzf", os.path.join(d, "berkas.tar.gz"), ws.lstrip("/")],
                           capture_output=True, timeout=300)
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


# ---------- Tahap 4: serah-tugas, pekerjaan berjalan, persetujuan izin, rem ----------
HERMES_ESTOP = "/home/hermes/.hermes/ESTOP"
APPROVAL_RE = re.compile(r"^[A-Za-z0-9._:-]{1,120}$")
DECISIONS = ("allow-once", "deny")
STOP_ONLY = os.environ.get("SD_STOP_ONLY", "")


def handoff_info(a):
    if a["system"] != "openclaw":
        return None
    entries = oc_entries()
    main = oc_main_id()
    lst = allow_list(entries, main)
    names = {x["id"]: x["name"] for x in get_agents() if x["system"] == "openclaw"}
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


def oc_sessions():
    r = oc_cli("openclaw gateway call sessions.list --json --timeout 30000 --params '{\"limit\":200}'", timeout=90)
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
    names = {x["id"]: x["name"] for x in get_agents() if x["system"] == "openclaw"}
    out = {"running": [], "handoffs": [], "approvals": [], "errors": []}
    (ok_s, ss), (ok_a, ap) = par(oc_sessions, lambda: oc_cli("openclaw approvals pending --json", timeout=60))
    if not ok_s:
        ss = []
        out["errors"].append("Daftar sesi OpenClaw tidak terbaca.")
    week = time.time() - 7 * 86400
    for s in ss:
        key = str(s.get("key", ""))
        if not key.startswith("agent:"):
            continue
        aid = key.split(":")[1]
        upd = s.get("updatedAt")
        upd = upd / 1000.0 if isinstance(upd, (int, float)) else None
        row = {"key": key, "agent": names.get(aid, aid), "agent_id": aid, "kind": sess_kind(key),
               "label": str(s.get("displayName") or s.get("label") or "")[:200],
               "updated": upd, "active": bool(s.get("hasActiveRun")), "status": str(s.get("status") or "")}
        if row["active"]:
            out["running"].append(row)
        if ":subagent:" in key and upd and upd >= week:
            out["handoffs"].append(row)
    out["handoffs"] = sorted(out["handoffs"], key=lambda r: -(r["updated"] or 0))[:15]
    active = {r["key"] for r in out["running"]}
    with jlock:
        for (system, aid), j in jobs.items():
            if j["state"] == "running" and "agent:%s:%s" % (aid, CHAT_KEY) not in active:
                out["running"].append({"key": "", "agent": names.get(aid, aid), "agent_id": aid,
                                       "kind": "Pesan dari dashboard", "label": "", "updated": j["started"],
                                       "active": True, "status": "running"})
    try:
        if not ok_a:
            raise ap
        for p in first_json(ap.stdout).get("approvals") or []:
            if not isinstance(p, dict) or not APPROVAL_RE.match(str(p.get("id", ""))):
                continue
            detail = {k: p[k] for k in p if k != "id" and isinstance(p[k], (str, int, float, bool))}
            for k in ("command", "request", "summary"):
                if isinstance(p.get(k), (dict, list)):
                    detail[k] = json.dumps(p[k], ensure_ascii=False)[:1000]
            out["approvals"].append({"id": str(p["id"]), "detail": detail})
    except Exception:
        out["errors"].append("Daftar permintaan izin OpenClaw tidak terbaca.")
    out["hermes_paused"] = hermes_paused()
    out["hermes_running"] = gateway_running("hermes")
    return out


def op_approval_resolve(req):
    pid, dec = req.get("id"), req.get("decision")
    if not isinstance(pid, str) or not APPROVAL_RE.match(pid) or dec not in DECISIONS:
        raise Err("permintaan tidak sah")
    r = oc_cli("openclaw approvals resolve %s %s --json" % (pid, dec), timeout=60)
    print("izin %s: %s (kode %d)" % (pid, dec, r.returncode), flush=True)
    if r.returncode != 0:
        raise Err("keputusan gagal dikirim; mungkin permintaannya sudah kedaluwarsa")
    return {"ok": True}


def op_stop_all(req):
    pause = req.get("hermes") is True
    stopped, failed = [], 0
    try:
        ss = oc_sessions()
    except Exception:
        ss = []
        failed += 1
    for s in ss:
        key = str(s.get("key", ""))
        if not s.get("hasActiveRun") or not re.match(r"^agent:[a-z0-9_:.-]{1,200}$", key):
            continue
        if STOP_ONLY and not key.startswith(STOP_ONLY):
            continue  # hanya dipakai salinan percobaan
        params = json.dumps({"key": key, "clearQueued": True})
        try:
            r = oc_cli("openclaw gateway call sessions.abort --json --timeout 20000 --params '%s'" % params, timeout=60)
            d = first_json(r.stdout)
            if d.get("ok"):
                stopped.append(key)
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
# token sesi yang ditanam dashboard itu di halamannya. Token tidak pernah keluar dari agentd.
HM_API = os.environ.get("SD_HERMES_API", "http://127.0.0.1:9119")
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


def oc_json(script, timeout=90):
    r = oc_cli(script, timeout=timeout)
    try:
        return first_json(r.stdout)
    except ValueError:
        print("galat OpenClaw:", (r.stdout + r.stderr).decode("utf-8", "replace")[-300:], flush=True)
        raise Err("OpenClaw tidak menjawab")


def oc_names():
    return {x["id"]: x["name"] for x in get_agents() if x["system"] == "openclaw"}


def owner_chat():
    """Id Telegram pemilik: satu-satunya id di allowFrom OpenClaw (bukan rahasia)."""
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
def oc_session_rows():
    d = oc_json("openclaw gateway call sessions.list --json --timeout 60000 --params "
                "'{\"limit\":300,\"archived\":\"all\",\"includeDerivedTitles\":true}'", 120)
    if d.get("ok") is False:
        raise Err("daftar sesi OpenClaw tidak terbaca")
    names = oc_names()
    out = []
    for s in d.get("sessions") or []:
        key = str(s.get("key", ""))
        if not OC_KEY_RE.match(key):
            continue
        aid = key.split(":")[1]
        main = key == "agent:%s:main" % aid
        active = bool(s.get("hasActiveRun"))
        title = s.get("label") or s.get("displayName") or s.get("derivedTitle") or s.get("title") or ""
        out.append({"system": "openclaw", "id": key, "agent": names.get(aid, aid), "kind": sess_kind(key),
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
    for label, (ok, v) in zip(("OpenClaw", "Hermes"), par(oc_session_rows, hm_session_rows)):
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
    rows = oc_session_rows() if system == "openclaw" else hm_session_rows()
    row = next((r for r in rows if r["id"] == sid), None)
    if not row:
        raise Err("sesi tidak ditemukan")
    if arch and row["protected"]:
        raise Err("sesi ini dilindungi: " + row["why"])
    if arch and row["active"]:
        raise Err("sesi ini sedang berjalan; tunggu sampai selesai")
    if system == "openclaw":
        if not OC_KEY_RE.match(sid):
            raise Err("permintaan tidak sah")
        p = {"key": sid, "archived": arch}
        if re.match(r"^[A-Za-z0-9_.:-]{1,120}$", row["_sid"]):
            p["expectedSessionId"] = row["_sid"]
        d = oc_json("openclaw gateway call sessions.patch --json --timeout 30000 --params '%s'" % json.dumps(p), 90)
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


def oc_jobs():
    d = oc_json("openclaw cron list --all --json", 90)
    names = oc_names()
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
        out.append({"system": "openclaw", "id": jid, "agent": names.get(aid, aid), "agent_id": aid,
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
    for label, (ok, v) in zip(("OpenClaw", "Hermes"), par(oc_jobs, hm_jobs)):
        if ok:
            jobs += v
        else:
            e = v
            print("galat tugas terjadwal %s: %r" % (label, e), flush=True)
            errors.append("Tugas terjadwal %s tidak terbaca%s." % (label, ": " + str(e) if isinstance(e, Err) else ""))
    agents = [{"system": a["system"], "id": a["id"], "name": a["name"]} for a in get_agents()
              if a["system"] == "openclaw" or a["id"] == "default"]
    return {"jobs": jobs, "errors": errors, "agents": agents, "telegram": bool(owner_chat()), "tz": TZ}


def find_job(system, jid):
    if system not in SYSTEMS or not isinstance(jid, str) or not JOB_RE.match(jid):
        raise Err("permintaan tidak sah")
    j = next((x for x in (oc_jobs() if system == "openclaw" else hm_jobs()) if x["id"] == jid), None)
    if not j:
        raise Err("tugas tidak ditemukan")
    return j


def op_cron_action(req):
    system, act = req.get("system"), req.get("action")
    if act not in ("run", "enable", "disable", "delete"):
        raise Err("permintaan tidak sah")
    j = find_job(system, req.get("id"))
    jid = j["id"]
    if act == "delete" and not j["deletable"]:
        raise Err("tugas ini dikelola plugin OpenClaw dan tidak bisa dihapus dari sini; matikan saja")
    with wlock:
        if system == "openclaw":
            cmd = {"run": "run", "enable": "enable", "disable": "disable", "delete": "rm"}[act]
            r = oc_cli("openclaw cron %s %s --json" % (cmd, jid), timeout=90)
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
    chat = owner_chat()
    if deliver == "telegram" and not chat:
        raise Err("id Telegram pemilik tidak ditemukan di pengaturan OpenClaw")
    with wlock:
        if system == "openclaw":
            if old:
                aid = old["agent_id"]
            else:
                aid = req.get("agent")
                if not isinstance(aid, str) or aid not in oc_names():
                    raise Err("agent tidak dikenal")
            when = {"cron": "--cron %s --tz %s" % (q(sv), TZ), "every": "--every %s" % q(sv),
                    "at": "--at %s" % q(sv + ":00" + TZ_OFF)}[sk]
            dl = "--announce --channel telegram --to %s" % q("telegram:" + chat) if deliver == "telegram" else "--no-deliver"
            if old:
                script = "openclaw cron edit %s --name %s %s --message %s %s --json" % (jid, q(name), when, q(msg), dl)
            else:
                script = ("openclaw cron add --name %s --agent %s %s --message %s --session isolated %s --json"
                          % (q(name), aid, when, q(msg), dl))
            r = oc_cli(script, timeout=90)
            if r.returncode != 0:
                tail = (r.stdout + r.stderr).decode("utf-8", "replace")[-400:]
                print("galat simpan cron OpenClaw:", tail, flush=True)
                m = re.search(r"(?:Error|error)[:\s]+([^\n]{1,200})", tail)
                raise Err("OpenClaw menolak: " + (m.group(1) if m else "lihat catatan server"))
            try:
                newid = str(first_json(r.stdout).get("id") or (first_json(r.stdout).get("job") or {}).get("id") or jid or "")
            except ValueError:
                newid = jid or ""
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
    if src not in LOG_SOURCES:
        raise Err("sumber log tidak dikenal")
    return cached(keyed_state("logs", (src, n)), lambda: build_logs(src, n), VIEW_TTL["logs"], req)


def build_logs(src, n):
    rows = []
    if src == "openclaw":
        r = oc_cli("openclaw logs --json --plain --limit %d" % n, timeout=60)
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
    return {"source": src, "label": LOG_SOURCES[src], "rows": rows[-n:],
            "sources": [{"id": k, "name": v} for k, v in LOG_SOURCES.items()]}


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


def first_line(cmd, timeout=20):
    try:
        r = subprocess.run(["bash", "-c", cmd], stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=timeout, env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp"})
    except Exception:
        return ""
    out = r.stdout.decode("utf-8", "replace").strip().splitlines()
    return out[0][:120] if r.returncode == 0 and out else ""


def has_cmd(c):
    return bool(shutil.which(c, path="/usr/local/bin:/usr/bin:/bin"))


def tool_installed(t):
    if "path" in t:
        return os.path.exists(t["path"])
    return all(has_cmd(c) for c in t["cmds"])


def tool_version(t):
    if "ver_file" in t:
        try:
            with open(t["ver_file"], encoding="utf-8") as f:
                return str(json.load(f).get("displayVersion") or "")[:40]
        except (OSError, ValueError, AttributeError):
            return ""
    return first_line(t["ver"])


def tool_state(t):
    d = {k: t.get(k) for k in ("id", "name", "desc")}
    d["next"] = t.get("next", [])
    d["installed"] = tool_installed(t)
    # Sebagian: beberapa perintahnya sudah ada (misalnya python3 ada tapi pip3 belum).
    d["lacking"] = [] if d["installed"] or "path" in t else [c for c in t["cmds"] if not has_cmd(c)]
    if len(d["lacking"]) == len(t.get("cmds", [])):
        d["lacking"] = []
    d["available"] = not t.get("arch") or t["arch"] == server_arch()
    d["version"] = tool_version(t) if d["installed"] or d["lacking"] else ""
    d["missing"] = ([installer.TOOL[r]["name"] for r in t.get("requires", [])
                     if not tool_installed(installer.TOOL[r])]
                    + ["%s (dari Alat dasar)" % c for c in t.get("needs", []) if not has_cmd(c)])
    d["can_update"] = bool(t.get("update")) and d["installed"]
    d["latest"] = latest_version(t) if d["can_update"] else ""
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
            lines = f.read().splitlines()[-tail:]
    except OSError:
        lines = []
    d = {"id": job, "label": req.get("label", ""), "kind": req.get("kind"), "tool": req.get("tool"),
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
    oc = [{"id": a["id"], "name": a["name"]} for a in get_agents() if a["system"] == "openclaw"]
    return {"tools": out, "job": last_job(), "oc_agents": oc}


def op_install_job(req):
    return {"job": last_job()}


def op_install_start(req):
    kind = req.get("kind")
    if kind == "tool":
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
                names = {a["id"]: a["name"] for a in get_agents() if a["system"] == "openclaw"}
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
       "install_start": op_install_start, "skill_search": op_skill_search}
READ_OPS = {"agents", "agent", "file_get", "version_get", "chat", "chat_status", "usage", "model",
            "archives", "work", "sessions", "cron", "logs", "skills", "install_status",
            "install_job", "skill_search"}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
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
        try:
            self.wfile.write(json.dumps(res).encode("utf-8"))
        except OSError:
            pass


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def main():
    if os.path.exists(SOCK):
        os.unlink(SOCK)
    os.umask(0o007)
    srv = Server(SOCK, Handler)
    os.chmod(SOCK, 0o660)
    os.makedirs(VERS, mode=0o700, exist_ok=True)
    # Panaskan data yang lambat dibuat supaya kunjungan pertama ke tab Agent tidak menunggu.
    def warm():
        for fn in (get_agents, oc_models, lambda: op_usage({}), lambda: op_work({}),
                   lambda: op_sessions({}), lambda: op_cron({}), lambda: op_skills({}),
                   lambda: [latest_version(t) for t in installer.TOOLS if t.get("update")]):
            try:
                fn()
            except Exception as e:
                print("galat pemanasan:", repr(e), flush=True)
    threading.Thread(target=warm, daemon=True).start()
    print("agentd siap", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
