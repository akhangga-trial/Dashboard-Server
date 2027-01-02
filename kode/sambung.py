# Gateway tersambung: Hermes (API server) dan OpenClaw (gateway) yang sudah terpasang di user lain
# atau di server lain, disambungkan ke dashboard cukup dengan alamat + token/API key.
#
# Berkas daftar: GW_FILE (milik root, 0600, berisi token). Token tidak pernah dikirim ke browser.
# Di dashboard, agent gateway tersambung memakai id "<kunci>@<id asli>", misalnya "kantor@main",
# dengan sistem "openclaw" atau "hermes". Fungsi dashboard lain (model, MCP, skill, sub-agent, ...)
# tetap menolak id ini; yang didukung didaftarkan satu per satu di agentd lewat find(..., remote=True).
#
# OpenClaw: perintah resmi `openclaw gateway call <metode>` dengan OPENCLAW_GATEWAY_URL/TOKEN di
#   lingkungan proses (bukan di argumen), dijalankan sebagai user nobody.
# Hermes: HTTP ke API server gateway Hermes (platform api_server) dengan Authorization: Bearer.
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import papan  # jalankan(): keluaran perintah dibatasi

GW_FILE = os.environ.get("SD_GATEWAYS", "/var/lib/server-dash/gateways.json")
OC_HOME = os.environ.get("SD_GW_HOME", "/var/lib/server-dash/sambung")
RUN_AS = os.environ.get("SD_GW_USER", "nobody")
SEP = "@"
KEY_RE = re.compile(r"^[a-z][a-z0-9]{0,15}$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,40}\.md$")
KINDS = {"openclaw": "OpenClaw", "hermes": "Hermes"}
HM_SESSION = "server-dash-chat"   # sesi Hermes tetap untuk chat dari dashboard
TTL = 60

Err = Exception          # diganti agentd lewat init()
_lock = threading.Lock()
_cache = {"mtime": None, "list": []}
_disc = {}               # kunci -> {"t": waktu, "agents": [...], "ok": bool, "error": str}
_dlock = threading.Lock()
_oc_sem = threading.BoundedSemaphore(2)   # proses CLI OpenClaw ~200 MB; agentd dibatasi 512 MB


def _owner_ok(st):
    return st.st_uid == 0 and not st.st_mode & 0o077


def init(err_cls):
    global Err
    Err = err_cls


# ------------------------------------------------------------------ daftar gateway

def load():
    try:
        st = os.stat(GW_FILE)
    except OSError:
        return []
    if not _owner_ok(st):
        print("sambung: %s diabaikan (harus milik root, mode 600)" % GW_FILE, flush=True)
        return []
    with _lock:
        if _cache["mtime"] == st.st_mtime:
            return list(_cache["list"])
        try:
            with open(GW_FILE, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            raw = []
        out = [g for g in raw if isinstance(g, dict) and KEY_RE.match(str(g.get("key", "")))
               and g.get("kind") in KINDS and isinstance(g.get("url"), str)]
        _cache.update(mtime=st.st_mtime, list=out)
        return list(out)


def _write(lst):
    d = os.path.dirname(GW_FILE)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".gateways.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(lst, f, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, GW_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    with _lock:
        _cache["mtime"] = None


def get(key):
    g = next((x for x in load() if x["key"] == key), None)
    if not g:
        raise Err("gateway tersambung tidak dikenal")
    return g


def public_gw(g):
    s = _disc.get(g["key"]) or {}
    return {"key": g["key"], "kind": g["kind"], "kind_label": KINDS[g["kind"]], "label": g.get("label") or g["key"],
            "url": g["url"], "token_set": bool(g.get("token")), "added": g.get("added"),
            "ok": s.get("ok"), "error": s.get("error", ""), "checked": s.get("t"),
            "agents": len(s.get("agents") or [])}


def check_url(kind, url):
    if not isinstance(url, str) or len(url) > 300 or any(c.isspace() for c in url):
        raise Err("alamat tidak sah")
    p = urllib.parse.urlsplit(url)
    ok = ("ws", "wss") if kind == "openclaw" else ("http", "https")
    if p.scheme not in ok or not p.hostname or p.username or p.password:
        raise Err("alamat %s harus diawali %s://" % (KINDS[kind], " atau ".join(ok)))
    if kind == "hermes" and p.path not in ("", "/"):
        raise Err("alamat Hermes cukup sampai port, misalnya http://127.0.0.1:8642")
    return url.rstrip("/") if kind == "hermes" else url


def op_list(req):
    return {"gateways": [public_gw(g) for g in load()], "kinds": KINDS}


def asal(url):
    u = urllib.parse.urlsplit(url)
    return u.scheme, u.hostname, u.port or {"http": 80, "ws": 80, "https": 443, "wss": 443}.get(u.scheme)


def op_save(req):
    """Tambah atau ubah satu gateway. Token kosong saat mengubah = token lama dipakai."""
    kind, label = req.get("kind"), str(req.get("label") or "").strip()
    key, token = str(req.get("key") or "").strip().lower(), req.get("token")
    if kind not in KINDS:
        raise Err("jenis gateway tidak dikenal")
    if not label or len(label) > 40:
        raise Err("isi nama (maksimal 40 karakter)")
    if not KEY_RE.match(key):
        raise Err("kode harus huruf kecil/angka, diawali huruf, maksimal 16 karakter")
    if token is not None and (not isinstance(token, str) or len(token) > 500 or "\n" in token):
        raise Err("token tidak sah")
    url = check_url(kind, req.get("url"))
    lst = load()
    old = next((x for x in lst if x["key"] == key), None)
    if old is None and req.get("new") is not True:
        raise Err("gateway tidak ditemukan")
    if old is not None and req.get("new") is True:
        raise Err("kode %s sudah dipakai" % key)
    if old is not None and old["kind"] != kind:
        raise Err("jenis gateway tidak bisa diubah; hapus lalu tambah lagi")
    g = dict(old or {"key": key, "added": time.time()}, kind=kind, label=label, url=url)
    if token:
        g["token"] = token.strip()
    elif old is not None and asal(old["url"]) != asal(url):
        raise Err("alamatnya berubah; isi lagi token / API key untuk alamat baru itu")
    if not g.get("token"):
        raise Err("isi token / API key")
    if req.get("test", True):
        test(g)
    lst = [x for x in lst if x["key"] != key] + [g]
    _write(lst)
    with _dlock:
        _disc.pop(key, None)
    print("sambung: gateway %s (%s) %s" % (key, kind, "ditambah" if old is None else "diubah"), flush=True)
    return {"gateway": public_gw(g)}


def op_remove(req):
    key = str(req.get("key") or "")
    lst = load()
    if not any(x["key"] == key for x in lst):
        raise Err("gateway tidak ditemukan")
    _write([x for x in lst if x["key"] != key])
    with _dlock:
        _disc.pop(key, None)
    print("sambung: gateway %s dihapus" % key, flush=True)
    return {"ok": True}


def op_test(req):
    key = str(req.get("key") or "")
    if key:
        g = get(key)
    else:  # uji sebelum disimpan
        kind = req.get("kind")
        if kind not in KINDS:
            raise Err("jenis gateway tidak dikenal")
        g = {"key": "uji", "kind": kind, "url": check_url(kind, req.get("url")), "token": str(req.get("token") or "")}
    return test(g)


# ------------------------------------------------------------------ transport

OC_STDIN = ('const a=JSON.parse(require("fs").readFileSync(0,"utf8")),p=process.argv[1];'
            'process.argv=[process.execPath,p,...a];import(require("url").pathToFileURL(p))')


def oc_call(g, method, params=None, timeout=30):
    """Satu panggilan metode gateway OpenClaw. Token lewat lingkungan proses, bukan argumen."""
    if not re.match(r"^[a-z][a-zA-Z.]{1,60}$", method):
        raise Err("metode tidak sah")
    os.makedirs(OC_HOME, mode=0o700, exist_ok=True)
    try:
        import pwd
        pw = pwd.getpwnam(RUN_AS)
        if os.geteuid() == 0 and os.stat(OC_HOME).st_uid != pw.pw_uid:
            os.chown(OC_HOME, pw.pw_uid, pw.pw_gid)
        kw = {"user": pw.pw_uid, "group": pw.pw_gid} if os.geteuid() == 0 else {}
    except KeyError:
        kw = {}
    env = {"HOME": OC_HOME, "PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
           "OPENCLAW_GATEWAY_URL": g["url"], "OPENCLAW_GATEWAY_TOKEN": g.get("token") or "",
           "NO_COLOR": "1"}
    args = ["gateway", "call", method, "--json", "--timeout", str(int(timeout * 1000)), "--params", json.dumps(params or {})]
    # Isi chat dan berkas ada di params. Argumen proses terlihat semua user lokal, jadi bila openclaw berupa
    # skrip Node, argumennya dikirim lewat stdin dan baru dipasang di dalam prosesnya.
    prog = os.path.realpath(shutil.which("openclaw", path=env["PATH"]) or "openclaw")
    if prog.endswith((".mjs", ".js")):
        cmd, data = ["node", "-e", OC_STDIN, prog], json.dumps(args).encode("utf-8")
        env["OPENCLAW_NO_RESPAWN"] = "1"
    else:
        cmd, data = ["openclaw"] + args, None
    try:
        with _oc_sem:
            r = papan.jalankan(cmd, input=data, env=env, cwd=OC_HOME, timeout=timeout + 45, **kw)
    except subprocess.TimeoutExpired:
        raise Err("gateway %s tidak menjawab" % (g.get("label") or g["key"]))
    except FileNotFoundError:
        raise Err("perintah openclaw belum terpasang di server dashboard (dibutuhkan untuk menyambung ke OpenClaw)")
    txt = r.stdout.decode("utf-8", "replace")
    try:
        d = json.loads(txt[txt.index("{"):])
    except ValueError:
        tail = (txt + r.stderr.decode("utf-8", "replace")).strip()[-200:]
        print("sambung: %s %s gagal: %s" % (g["key"], method, tail), flush=True)
        raise Err("gateway %s tidak menjawab" % (g.get("label") or g["key"]))
    if isinstance(d, dict) and d.get("ok") is False and isinstance(d.get("error"), dict):
        e = d["error"]
        code = (e.get("details") or {}).get("code") or e.get("code") or ""
        if "conflict" in str((e.get("details") or {}).get("type") or ""):
            raise Err("conflict")
        if code in ("AUTH_TOKEN_MISMATCH",) or "unauthorized" in str(e.get("message", "")):
            raise Err("token ditolak gateway %s" % (g.get("label") or g["key"]))
        if e.get("type") == "gateway_transport_error":
            raise Err("gateway %s tidak bisa dihubungi" % (g.get("label") or g["key"]))
        raise Err("OpenClaw menolak: %s" % str(e.get("message") or code)[:200])
    return d


def hx_api(g, method, path, body=None, timeout=30):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(g["url"] + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + (g.get("token") or ""))
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(8 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise Err("API key ditolak oleh %s" % (g.get("label") or g["key"]))
        try:
            j = json.loads(e.read(65536).decode("utf-8", "replace"))
            msg = (j.get("error") or {}).get("message") if isinstance(j.get("error"), dict) else j.get("error")
        except Exception:
            msg = None
        err = Err("Hermes menolak: %s" % str(msg or "kode %d" % e.code)[:200])
        err.code = e.code
        raise err
    except Exception:
        raise Err("%s tidak bisa dihubungi" % (g.get("label") or g["key"]))
    return json.loads(raw.decode("utf-8") or "null")


# ------------------------------------------------------------------ penemuan agent

def test(g):
    if g["kind"] == "openclaw":
        oc_call(g, "health", timeout=20)
        n = len(oc_call(g, "agents.list", timeout=20).get("agents") or [])
        return {"ok": True, "info": "tersambung, %d agent" % n}
    d = hx_api(g, "GET", "/health/detailed", timeout=15)
    return {"ok": True, "info": "tersambung, Hermes %s" % (d.get("version") or "")}


def _model_name(m):
    if isinstance(m, str):
        return m
    if isinstance(m, dict):
        return str(m.get("primary") or m.get("id") or "")
    return ""


def _discover(g):
    key, label = g["key"], g.get("label") or g["key"]
    base = {"channel": "Gateway tersambung", "main": False, "remote": key, "remote_label": label,
            "remote_kind": g["kind"], "paths": {}}
    out = []
    if g["kind"] == "openclaw":
        d = oc_call(g, "agents.list", timeout=30)
        for a in d.get("agents") or []:
            aid = str(a.get("id") or "")
            if not ID_RE.match(aid) or a.get("kind") == "system":
                continue
            ident = a.get("identity") or {}
            out.append(dict(base, system="openclaw", id=key + SEP + aid, oid=aid,
                            name=ident.get("name") or a.get("name") or aid, emoji=ident.get("emoji") or "",
                            model=_model_name(a.get("model")), remote_main=aid == d.get("defaultId")))
    else:
        model = ""
        try:
            ms = hx_api(g, "GET", "/v1/models", timeout=15).get("data") or []
            model = str(ms[0].get("id") or "") if ms else ""
        except Exception:
            pass
        hx_api(g, "GET", "/health/detailed", timeout=15)
        out.append(dict(base, system="hermes", id=key + SEP + "default", oid="default", name=label,
                        emoji="", model=model, remote_main=True))
    return out


def discover(g, force=False):
    key = g["key"]
    with _dlock:
        s = _disc.get(key)
        if s and not force and time.time() - s["t"] < TTL:
            return s
    try:
        agents, ok, err = _discover(g), True, ""
    except Exception as e:
        prev = (s or {}).get("agents") or []
        agents, ok, err = prev, False, str(e)[:200]
    s = {"t": time.time(), "agents": agents, "ok": ok, "error": err}
    with _dlock:
        _disc[key] = s
    return s


def all_agents(force=False):
    gws = load()
    res = [None] * len(gws)

    def one(i, g):
        res[i] = discover(g, force)
    ts = [threading.Thread(target=one, args=(i, g), daemon=True) for i, g in enumerate(gws)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(90)
    return [a for s in res if s for a in s["agents"]]


def split(aid):
    if not isinstance(aid, str) or SEP not in aid:
        return None
    key, native = aid.split(SEP, 1)
    if not KEY_RE.match(key) or not ID_RE.match(native):
        return None
    return key, native


def find(system, aid):
    """Agent gateway tersambung untuk id "<kunci>@<id>", atau None bila id itu bukan milik gateway."""
    sp = split(aid)
    if not sp:
        return None
    g = get(sp[0])
    s = discover(g)
    for a in s["agents"]:
        if a["system"] == system and a["id"] == aid:
            return a
    raise Err("agent tidak dikenal")


def running(a):
    s = _disc.get(a["remote"]) or {}
    return bool(s.get("ok"))


def public(a):
    return {"system": a["system"], "id": a["id"], "name": a["name"], "emoji": a["emoji"], "model": a["model"],
            "channel": a["channel"], "main": False, "running": running(a), "remote": a["remote"],
            "remote_label": a["remote_label"], "remote_main": a.get("remote_main", False),
            "system_label": "%s · %s (tersambung)" % (KINDS[a["system"]], a["remote_label"])}


# ------------------------------------------------------------------ berkas aturan (OpenClaw)

def files(a):
    if a["system"] != "openclaw":
        return []
    d = oc_call(get(a["remote"]), "agents.files.list", {"agentId": a["oid"]})
    return sorted(f["name"] for f in d.get("files") or []
                  if isinstance(f, dict) and not f.get("missing") and NAME_RE.match(str(f.get("name", ""))))


def file_get(a, name):
    if a["system"] != "openclaw":
        raise Err("berkas aturan Hermes tersambung tidak bisa dibuka dari dashboard")
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise Err("berkas tidak diizinkan")
    d = oc_call(get(a["remote"]), "agents.files.get", {"agentId": a["oid"], "name": name})
    f = d.get("file") or {}
    if f.get("missing"):
        return "", ""
    return str(f.get("content") or ""), str(f.get("hash") or "")


def file_put(a, name, content, base):
    if a["system"] != "openclaw":
        raise Err("berkas aturan Hermes tersambung tidak bisa diubah dari dashboard")
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise Err("berkas tidak diizinkan")
    if len(content.encode("utf-8")) > 2 * 1024 * 1024:
        raise Err("berkas terlalu besar")
    if base and not re.match(r"^[a-f0-9]{64}$", base):
        raise Err("conflict")
    p = {"agentId": a["oid"], "name": name, "content": content}
    if base:
        p["expectedHash"] = base
    else:
        p["expectedMissing"] = True
    try:
        d = oc_call(get(a["remote"]), "agents.files.set", p)
    except Exception as e:
        if "conflict" in str(e).lower():
            raise Err("conflict")
        raise
    print("sambung: ubah %s %s (%d byte)" % (a["id"], name, len(content.encode("utf-8"))), flush=True)
    return str((d.get("file") or {}).get("hash") or d.get("hash") or "")


# ------------------------------------------------------------------ chat

def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n\n".join(x.get("text", "") for x in content
                           if isinstance(x, dict) and x.get("type") == "text" and x.get("text"))
    return ""


def chat_history(a, chat_key, limit, text_max):
    g = get(a["remote"])
    out, more = [], False
    if a["system"] == "openclaw":
        d = oc_call(g, "chat.history", {"sessionKey": "agent:%s:%s" % (a["oid"], chat_key), "limit": limit})
        msgs, more = d.get("messages") or [], bool(d.get("hasMore"))
        scale = 1000.0
    else:
        try:
            d = hx_api(g, "GET", "/api/sessions/%s/messages?order=latest&limit=%d" % (HM_SESSION, limit))
        except Exception as e:
            if getattr(e, "code", None) == 404:
                return {"messages": [], "more": False}
            raise
        msgs = d.get("data") or []
        scale = 1.0
    for m in msgs:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        text = _text(m.get("content")).strip()
        if not text:
            continue
        if len(text) > text_max:
            text = text[:text_max] + "\n\n[dipotong]"
        ts = m.get("timestamp")
        out.append({"role": role, "text": text, "ts": ts / scale if isinstance(ts, (int, float)) else None})
    return {"messages": out, "more": more}


def chat_send(a, text, chat_key, timeout):
    """Satu giliran chat. OpenClaw: kirim lalu tunggu sampai jawaban masuk riwayat.
    Hermes: satu permintaan yang menunggu jawaban."""
    g = get(a["remote"])
    if a["system"] == "openclaw":
        sk = "agent:%s:%s" % (a["oid"], chat_key)
        before = len(oc_call(g, "chat.history", {"sessionKey": sk, "limit": 200}).get("messages") or [])
        oc_call(g, "chat.send", {"sessionKey": sk, "message": text, "idempotencyKey": "sd-" + uuid.uuid4().hex,
                                 "timeoutMs": timeout * 1000}, timeout=60)
        end = time.time() + timeout
        while time.time() < end:
            time.sleep(4)
            ms = oc_call(g, "chat.history", {"sessionKey": sk, "limit": 200}).get("messages") or []
            if len(ms) > before and ms[-1].get("role") == "assistant" and ms[-1].get("stopReason"):
                return
        raise TimeoutError
    try:
        hx_api(g, "GET", "/api/sessions/" + HM_SESSION, timeout=30)
    except Exception as e:
        if getattr(e, "code", None) != 404:
            raise
        hx_api(g, "POST", "/api/sessions", {"id": HM_SESSION, "title": "Server Dashboard"}, timeout=30)
    d = hx_api(g, "POST", "/api/sessions/%s/chat" % HM_SESSION, {"message": text}, timeout=timeout)
    if isinstance(d, dict) and d.get("status") not in (None, "completed", "ok"):
        raise Err("Hermes: %s" % str(d.get("status"))[:100])
