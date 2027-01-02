#!/usr/bin/env python3
# Dashboard Server · dibuat oleh Aboe-BZ32 (https://github.com/akhangga-trial/Dashboard-Server)
"""Layanan web dashboard server: HTTPS + login (password + kode sekali pakai).
Jalan sebagai user srvdash, tanpa hak khusus.

Status server dibaca dari /run/server-dash/status.json. Kendali agent diteruskan
ke agentd lewat soket lokal; layanan ini sendiri tidak bisa menyentuh berkas agent.
"""
import base64
import hashlib
import mimetypes
import hmac
import http.server
import json
import os
import pwd
import re
import secrets
import select
import socket
import ssl
import struct
import threading
import time
import urllib.parse
import zlib

PORT = int(os.environ.get("SD_PORT", "8443"))
BIND = os.environ.get("SD_BIND", "0.0.0.0")
BASE = "/opt/server-dash"
CONF = os.environ.get("SD_CONF", "/etc/server-dash")
STATUS = "/run/server-dash/status.json"
CTL_SOCK = os.environ.get("SD_SOCK", "/run/server-dash-ctl/ctl.sock")
SESSION_TTL = 7 * 24 * 3600
MAX_FAILS = 5
MAX_FAILS_SEMUA = 50          # dari semua alamat sekaligus, untuk perangkat yang belum dikenal
ALAT_TTL = 180 * 24 * 3600    # lama perangkat diingat setelah login berhasil
LOCK_WINDOW = 15 * 60
MAX_JSON = 700 * 1024
# Papan Tugas: lampiran dibaca langsung dari sini (root:srvdash, hanya baca); unggahan ditulis
# ke UPLOAD lalu dipindahkan agentd ke lampiran tiket.
PAPAN_FILES = os.environ.get("SD_PAPAN_FILES", "/var/lib/server-dash-papan/files")
PAPAN_UPLOAD = os.environ.get("SD_PAPAN_UPLOAD", "/var/lib/server-dash-papan/upload")
UPLOAD_MAX = 500 * 1024 * 1024
PAPAN_ID = re.compile(r"^[A-Z]-[0-9]{1,6}$")

# Dashboard bawaan Hermes dan OpenClaw Control (keduanya hanya di 127.0.0.1)
# diteruskan di bawah /hermes/ dan /openclaw/, hanya untuk sesi yang masuk dengan
# kode HP. Hermes tidak tahu awalannya (dibuang, diberi tahu lewat
# X-Forwarded-Prefix); OpenClaw diatur dengan gateway.controlUi.basePath=/openclaw,
# jadi alamatnya diteruskan utuh dan tanpa header X-Forwarded-* apa pun.
# Tanda (bukan rahasia) yang ditaruh di halaman Hermes sebagai pengganti token sesi.
HERMES_FAKE_TOKEN = "lewat-proxy-dashboard"
PROXIES = {
    "/hermes": {"addr": ("127.0.0.1", int(os.environ.get("SD_HERMES_PORT", "9119"))),
                "strip": True, "name": "Dashboard Hermes", "unit": "hermes-dashboard", "user": "hermes",
                "frame": "SAMEORIGIN",
                # Hermes >= 1.0 tidak lagi memberi token sesi lewat halaman; token tetap
                # (HERMES_DASHBOARD_SESSION_TOKEN=file:...) disisipkan di sini, tidak ke browser.
                "token_file": os.environ.get("SD_HERMES_TOKEN", "/etc/server-dash-hermes-token")},
    "/openclaw": {"addr": ("127.0.0.1", int(os.environ.get("SD_OPENCLAW_PORT", "18789"))),
                  "strip": False, "name": "OpenClaw Control", "unit": "openclaw-gateway", "user": "openclaw",
                  "frame": None},
    # Terminal sesi Claude Code (ttyd -> tmux "telegram"), lewat soket Unix yang hanya bisa dicapai
    # user claude dan srvdash. Butuh login kedua (lihat TERM_* di bawah).
    "/claude-term": {"unix": os.environ.get("SD_TERM_SOCK", "/run/claude-term/ttyd.sock"),
                     "strip": False, "name": "Terminal Claude", "unit": "claude-term",
                     "frame": "DENY", "term": True},
    # Terminal SSH (ttyd -> "login as:" -> ssh 127.0.0.1). Tanpa login kedua: SSH sendiri
    # yang meminta user dan password.
    "/ssh-term": {"unix": os.environ.get("SD_SSH_TERM_SOCK", "/run/ssh-term/ttyd.sock"),
                  "strip": False, "name": "Terminal SSH", "unit": "ssh-term", "frame": "DENY"},
}
# Login kedua untuk Terminal Claude: akun terdaftar (nama, password, kode autentikator sendiri),
# dibuat root dengan `claude-term-user add NAMA`. Sesi terminal terikat ke sesi dashboard.
TERM_USERS = os.path.join(CONF, "claude-term.json")
TERM_TTL = 4 * 3600
term_sessions = {}  # token -> (kedaluwarsa, nama, token sesi dashboard, sidik akun)
term_last_step = {}  # nama -> langkah TOTP terakhir yang dipakai
PROXY_MAX_BODY = 64 * 1024 * 1024
# Header yang tidak diteruskan ke Hermes (diganti atau memang per-sambungan).
DROP_REQ = {"host", "connection", "keep-alive", "proxy-authorization", "proxy-connection", "te",
            "trailer", "transfer-encoding", "upgrade", "origin", "referer", "cookie", "forwarded",
            "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-prefix",
            "x-real-ip", "expect", "x-hermes-session-token"}
DROP_RES = {"connection", "keep-alive", "strict-transport-security", "x-content-type-options",
            "referrer-policy"}

sessions = {}  # token -> (kedaluwarsa, boleh_kendali)
fails = {}
last_step = [0]
lock = threading.Lock()

SEC_HEADERS = [
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "same-origin"),
    ("Cache-Control", "no-store"),
    ("Strict-Transport-Security", "max-age=31536000"),
    ("Content-Security-Policy",
     "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
     "connect-src 'self'; img-src data: 'self'; manifest-src 'self'; worker-src 'self'; media-src 'self'; frame-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
]


# Lampiran tiket berasal dari agent: jenis yang boleh tampil langsung, dan CSP tanpa skrip apa pun.
INLINE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp",
                "text/plain", "application/pdf"}
FILE_CSP = ("default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")

# --- Pasang sebagai aplikasi di HP (PWA) ---
# Ikon digambar dengan Python murni (tanpa berkas biner di repo), disimpan di memori.
PWA_MANIFEST = json.dumps({
    "name": "Dashboard Server", "short_name": "Dashboard",
    "start_url": "/", "scope": "/", "display": "standalone",
    "background_color": "#041c1c", "theme_color": "#041c1c", "lang": "id",
    "icons": [
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}).encode()
# Service worker sengaja tidak menyimpan cache apa pun: data dashboard selalu diambil langsung dari server.
PWA_SW = (b"self.addEventListener('install',()=>self.skipWaiting());"
          b"self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));"
          b"self.addEventListener('fetch',()=>{});")
_icons = {}


def _rrect_cov(x, y, x0, y0, x1, y1, r):
    """Cakupan (0..1) piksel di (x, y) untuk persegi panjang bersudut bulat, antialias analitik."""
    cx = min(max(x, x0 + r), x1 - r)
    cy = min(max(y, y0 + r), y1 - r)
    d = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5 - r
    return min(1.0, max(0.0, 0.5 - d))


def pwa_icon(size):
    if size in _icons:
        return _icons[size]
    bg, ink, good, warn = (4, 28, 28), (255, 230, 203), (61, 220, 132), (255, 189, 56)
    u = size / 100.0
    # Tiga rak server di zona aman ikon maskable (tengah 60%).
    shapes = []
    for i, dot in enumerate((good, good, warn)):
        y0 = (27 + i * 16) * u
        shapes.append(((24 * u, y0, 76 * u, y0 + 12 * u, 3 * u), ink))
        shapes.append(((29 * u, y0 + 4 * u, 33 * u, y0 + 8 * u, 2 * u), dot))
        shapes.append(((38 * u, y0 + 5 * u, 56 * u, y0 + 7 * u, 1 * u), bg))
    rows = []
    for py in range(size):
        row = bytearray(b"\x00")
        y = py + 0.5
        for px in range(size):
            x = px + 0.5
            c = bg
            for (x0, y0, x1, y1, r), col in shapes:
                if x0 - 1 <= x <= x1 + 1 and y0 - 1 <= y <= y1 + 1:
                    a = _rrect_cov(x, y, x0, y0, x1, y1, r)
                    if a:
                        c = tuple(round(c[k] + (col[k] - c[k]) * a) for k in range(3))
            row += bytes(c)
        rows.append(bytes(row))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))
    _icons[size] = png
    return png


MODUL_DIR = os.environ.get("SD_MODUL", "/opt/server-dash/modul")
MODUL_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")


def root_owned(path):
    """Hanya berkas/folder milik root yang tidak bisa ditulis grup atau user lain yang dipercaya."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return st.st_uid == 0 and not st.st_mode & 0o022 and not os.path.islink(path)


def modul_scripts():
    """Gabungan modul.js semua modul terpasang, untuk disisipkan di akhir halaman (CSP hanya
    mengizinkan skrip di dalam halaman)."""
    if not root_owned(MODUL_DIR):
        return b""
    out = []
    for name in sorted(os.listdir(MODUL_DIR)):
        d = os.path.join(MODUL_DIR, name)
        f = os.path.join(d, "modul.js")
        if not MODUL_RE.match(name) or not root_owned(d) or not root_owned(f):
            continue
        js = read_file(f) or b""
        if b"</script" in js.lower() or len(js) > 512 * 1024:
            print("modul %s dilewati: modul.js tidak sah" % name, flush=True)
            continue
        out.append(b"<script>/* modul " + name.encode() + b" */\n" + js + b"\n</script>")
    return b"\n".join(out)


def read_file(path, mode="rb"):
    try:
        with open(path, mode) as f:
            return f.read()
    except OSError:
        return None


def check_password(pw):
    rec = read_file(os.path.join(CONF, "passwd"), "r")
    if not rec:
        return None  # belum dibuat
    try:
        algo, iters, salt, digest = rec.strip().split("$")
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(iters))
        return algo == "pbkdf2_sha256" and hmac.compare_digest(calc.hex(), digest)
    except Exception:
        return False


def sidik():
    """Sidik password + kode HP yang berlaku. Disimpan di tiap sesi: begitu salah satunya diganti atau
    dimatikan, semua sesi lama berakhir."""
    return hashlib.sha256(b"\0".join(read_file(os.path.join(CONF, f)) or b"" for f in ("passwd", "totp"))).hexdigest()


def sidik_term(name):
    """Sidik data akun Terminal Claude; None bila akunnya tidak ada."""
    try:
        with open(TERM_USERS) as f:
            u = json.load(f).get("users", {}).get(name)
    except (OSError, ValueError, AttributeError):
        return None
    return hashlib.sha256(json.dumps(u, sort_keys=True).encode()).hexdigest() if u else None


def totp_secret():
    rec = read_file(os.path.join(CONF, "totp"), "r")
    return rec.strip() if rec and rec.strip() else None


def totp_code(secret, step):
    key = base64.b32decode(secret, casefold=True)
    h = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = h[-1] & 15
    return "%06d" % ((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 1000000)


def check_totp(secret, code, now):
    code = "".join(c for c in code if c.isdigit())
    if len(code) != 6:
        return False
    step = int(now) // 30
    try:
        for s in (step - 1, step, step + 1):
            if hmac.compare_digest(totp_code(secret, s), code):
                with lock:
                    if s <= last_step[0]:
                        return False  # kode yang sama tidak bisa dipakai dua kali
                    last_step[0] = s
                return True
    except Exception:
        return False
    return False


def term_check(name, pw, code, now):
    """Periksa akun Terminal Claude. Kembalikan nama akun bila cocok."""
    try:
        with open(TERM_USERS) as f:
            users = json.load(f).get("users", {})
    except (OSError, ValueError):
        return None
    u = users.get(name) if isinstance(name, str) else None
    if not u:
        hashlib.pbkdf2_hmac("sha256", b"x", b"saltsaltsaltsalt", 300000)  # samakan waktu jawab
        return None
    try:
        algo, iters, salt, digest = u["pw"].split("$")
        calc = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(iters))
        if algo != "pbkdf2_sha256" or not hmac.compare_digest(calc.hex(), digest):
            return None
        code = "".join(c for c in code if c.isdigit())
        step = int(now) // 30
        for st in (step - 1, step, step + 1):
            if len(code) == 6 and hmac.compare_digest(totp_code(u["totp"], st), code):
                with lock:
                    if st <= term_last_step.get(name, 0):
                        return None
                    term_last_step[name] = st
                return name
    except Exception:
        return None
    return None


TERM_LOGIN = """<!DOCTYPE html><html lang="id"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Terminal Claude</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#041c1c;color:#ffe6cb;
font:15px system-ui,-apple-system,"Segoe UI",sans-serif}form{width:min(340px,90vw);background:rgba(6,38,38,.9);border:1px solid #2c4a4a;
border-radius:12px;padding:22px}h1{font-size:18px;margin:0 0 6px}p{font-size:13px;color:#c9b8a5;margin:0 0 14px;line-height:1.45}
label{display:block;font-size:12px;margin:10px 0 4px;color:#c9b8a5}input{width:100%;box-sizing:border-box;padding:10px;border-radius:8px;
border:1px solid #2c4a4a;background:#021212;color:#ffe6cb;font-size:15px}button{margin-top:16px;width:100%;padding:11px;border:0;border-radius:8px;
background:#ffe6cb;color:#041c1c;font-weight:700;font-size:15px}.e{color:#ff6b6b;font-size:13px;margin-top:10px}a{color:#c9b8a5;font-size:13px}</style></head>
<body><form method="post" action="/claude-term-login"><h1>Terminal Claude</h1>
<p>Login kedua, khusus akun yang terdaftar. Siapa pun yang masuk bisa memberi perintah ke Claude di server.</p>
<label for="n">Nama</label><input id="n" name="name" autocomplete="username" required autofocus>
<label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required>
<label for="c">Kode autentikator (Terminal Claude)</label><input id="c" name="code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" required>
<button type="submit">Masuk</button>__MSG__<p style="margin-top:14px"><a href="/">← kembali ke dashboard</a></p></form></body></html>"""
TERM_MSG = {"1": "Nama, password, atau kode salah.", "2": "Terlalu banyak percobaan. Tunggu 15 menit.",
            "3": "Belum ada akun terdaftar. Root perlu menjalankan: claude-term-user add NAMA"}


def coba(key, now, semua=False):
    """Pesan satu percobaan login SEBELUM password diperiksa, supaya permintaan bersamaan tidak lolos dari
    batas. False bila batasnya sudah habis. Percobaan yang berhasil dihapus lagi dengan berhasil()."""
    with lock:
        for k in [k for k, v in fails.items() if not v or now - v[-1] >= LOCK_WINDOW]:
            del fails[k]
        for k, maks in ((key, MAX_FAILS),) + ((("semua", MAX_FAILS_SEMUA),) if semua else ()):
            fails[k] = [t for t in fails.get(k, []) if now - t < LOCK_WINDOW]
            if len(fails[k]) >= maks:
                return False
        fails[key].append(now)
        if semua:
            fails["semua"].append(now)
        return True


def berhasil(key, now):
    """Dipanggil dengan `lock` dipegang."""
    fails.pop(key, None)
    if now in fails.get("semua", []):
        fails["semua"].remove(now)


def alat_tanda(isi):
    return hmac.new(sidik().encode(), b"alat:" + isi.encode(), hashlib.sha256).hexdigest()


def alat_baru(now):
    """Tanda perangkat yang pernah login. Ia tidak memberi akses apa pun: hanya memberi hitungan percobaan
    sendiri, supaya orang lain di alamat yang sama (proxy, terowongan SSH) tidak bisa mengunci pemilik.
    Ditandatangani dengan data password + kode HP, jadi batal sendiri begitu salah satunya diganti."""
    isi = "%d.%s" % (now + ALAT_TTL, secrets.token_hex(12))
    return isi + "." + alat_tanda(isi)


def alat_cek(v, now):
    isi, _, tanda = (v or "").rpartition(".")
    exp, _, rid = isi.partition(".")
    if not re.match(r"^[0-9]{1,12}$", exp) or not rid or not tanda.isascii() or not hmac.compare_digest(tanda, alat_tanda(isi)):
        return None
    return rid if int(exp) > now else None


def ctl(req):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(240)  # hitung pemakaian token bisa lebih dari satu menit
    try:
        s.connect(CTL_SOCK)
        s.sendall(json.dumps(req).encode("utf-8"))
        s.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
        return json.loads(b"".join(chunks).decode("utf-8"))
    except Exception:
        return {"error": "layanan kendali agent tidak menjawab"}
    finally:
        s.close()


def note_login(ip, ok, who="Pemilik", what="dashboard"):
    """Catat login ke jejak audit tanpa menahan jawaban ke browser."""
    threading.Thread(target=ctl, args=({"op": "jejak_login", "ip": ip, "ok": ok, "who": who, "apa": what},), daemon=True).start()


def swr_flags(q):
    """refresh=1: buat data baru; fresh=1: tunggu data yang tidak basi (lihat cached() di agentd)."""
    return {"refresh": q.get("refresh") == "1", "fresh": q.get("fresh") == "1"}


# Halaman Hermes meminta sebagian berkas statisnya dari akar alamat, tanpa awalan /hermes.
HERMES_STATIC = ("/assets/", "/ds-assets/", "/fonts/", "/fonts-terminal/")


def proxy_prefix(path):
    if path.startswith(HERMES_STATIC):
        return "/hermes"
    for p in PROXIES:
        if path == p or path.startswith(p + "/") or path.startswith(p + "?"):
            return p
    return None


CEK_SESI = 5  # detik antara pemeriksaan ulang sesi selama sambungan panjang terbuka


def pump(src, dst, masih):
    """Salin byte dari src ke dst sampai src menutup atau sesinya berakhir."""
    cek = time.monotonic()
    try:
        while True:
            b = src.recv(65536)
            if time.monotonic() - cek >= CEK_SESI:
                cek = time.monotonic()
                if not masih():
                    break
            if not b:
                break
            dst.sendall(b)
    except OSError:
        pass


def listener_ok(port, user):
    """True bila semua pendengar di port ini milik `user`. Tanpa ini, user lain di server bisa
    mengambil port yang sedang kosong dan halamannya tampil sebagai bagian dashboard."""
    try:
        want = pwd.getpwnam(user).pw_uid
    except KeyError:
        return False
    uids = set()
    for fn in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(fn) as f:
                next(f, None)
                for line in f:
                    c = line.split()
                    if c[3] == "0A" and int(c[1].rpartition(":")[2], 16) == port:
                        uids.add(int(c[7]))
        except (OSError, ValueError, IndexError):
            continue
    return uids == {want}


def tunnel(client, back, masih):
    """Salin dua arah (WebSocket) dalam satu thread; client adalah soket TLS. Diputus begitu sesinya
    berakhir (keluar, kedaluwarsa, akun dihapus, atau password/kode diganti)."""
    cek = aktif = time.monotonic()
    try:
        while True:
            now = time.monotonic()
            if now - cek >= CEK_SESI:
                cek = now
                if not masih():
                    break
            if client.pending():
                ready = [client]
            else:
                ready = select.select([client, back], [], [], CEK_SESI)[0]
                if not ready:
                    if now - aktif > 3600:
                        break
                    continue
            aktif = now
            if client in ready:
                b = client.recv(65536)
                if not b:
                    break
                back.sendall(b)
            if back in ready:
                b = back.recv(65536)
                if not b:
                    break
                client.sendall(b)
    except (OSError, ValueError):
        pass


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "srv"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 20

    def log_message(self, fmt, *args):
        pass

    def send_body(self, code, body, ctype="text/html; charset=utf-8", extra=()):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in SEC_HEADERS:
            self.send_header(k, v)
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code, obj):
        self.send_body(code, json.dumps(obj), "application/json")

    def redirect(self, where, extra=()):
        self.send_body(303, b"", extra=[("Location", where)] + list(extra))

    def cookie(self, nama):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == nama:
                return v
        return None

    def token(self):
        return self.cookie("sd_session")

    def handle_one_request(self):
        c = getattr(self.server, "conns", {}).get(self.client_address)
        if c:
            c["t"] = time.monotonic()
        super().handle_one_request()

    def session(self):
        s = self.cek_session()
        c = getattr(self.server, "conns", {}).get(self.client_address)
        if c:
            c["auth"] = bool(s)  # sambungan tanpa login dibatasi jumlah dan waktunya (lihat Server)
        return s

    def cek_session(self):
        tok = self.token()
        if not tok:
            return None
        now, sd = time.time(), sidik()
        with lock:
            s = sessions.get(tok)
            if s and s[0] > now and s[2] == sd:
                return s
            sessions.pop(tok, None)
        return None

    def term_token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "sd_term":
                return v
        return None

    def term_session(self):
        """Sesi Terminal Claude yang masih berlaku dan milik sesi dashboard yang sama."""
        tok, dash = self.term_token(), self.token()
        if not tok or not dash:
            return None
        now = time.time()
        with lock:
            t = term_sessions.get(tok)
            if t and t[0] > now and hmac.compare_digest(t[2], dash):
                pass
            else:
                term_sessions.pop(tok, None)
                return None
        if t[3] and sidik_term(t[1]) == t[3]:  # akun dihapus atau dibuat ulang: aksesnya langsung berakhir
            return t
        with lock:
            term_sessions.pop(tok, None)
        return None

    def same_origin(self):
        site = self.headers.get("Sec-Fetch-Site")
        if site:
            return site in ("same-origin", "none")
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return urllib.parse.urlsplit(origin).netloc == self.headers.get("Host", "")

    def need_ctl(self):
        s = self.session()
        if not s:
            self.send_json(401, {"error": "login"})
            return False
        if not s[1]:
            self.send_json(403, {"error": "2fa"})
            return False
        return True

    def ctl_reply(self, req):
        res = ctl(req)
        self.send_json(400 if "error" in res else 200, res)

    def papan_file(self, q):
        """Kirim lampiran tiket (mendukung Range supaya video bisa diputar dan digeser di HP)."""
        tid, name = q.get("id", ""), q.get("f", "")
        if not PAPAN_ID.match(tid) or not name or "/" in name or name.startswith("."):
            return self.send_body(404, b"Tidak ditemukan", "text/plain; charset=utf-8")
        path = os.path.join(PAPAN_FILES, tid, name)
        try:
            f = open(path, "rb")
        except OSError:
            return self.send_body(404, b"Tidak ditemukan", "text/plain; charset=utf-8")
        with f:
            size = os.fstat(f.fileno()).st_size
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            # Hanya jenis yang tidak bisa memuat skrip yang dibuka di browser. SVG, HTML, dan XML selalu
            # diunduh: kalau dibuka di alamat ini, skripnya berjalan dengan sesi pemilik.
            inline = ctype in INLINE_TYPES or ctype.split("/")[0] in ("audio", "video")
            if ctype.startswith("text/"):
                ctype += "; charset=utf-8"
            start, end, code = 0, size - 1, 200
            m = re.match(r"^bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
            if m and size and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:
                    start = max(size - int(m.group(2)), 0)
                if start > end or start >= size:
                    return self.send_body(416, b"", extra=[("Content-Range", "bytes */%d" % size)])
                code = 206
            disp = "%s; filename*=UTF-8''%s" % ("inline" if inline and q.get("dl") != "1" else "attachment",
                                                urllib.parse.quote(name))
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(end - start + 1 if size else 0))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Disposition", disp)
            if code == 206:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            for k, v in SEC_HEADERS:
                self.send_header(k, "private, max-age=300" if k == "Cache-Control" else
                                 (FILE_CSP if inline else FILE_CSP + "; sandbox") if k == "Content-Security-Policy" else v)
            self.end_headers()
            f.seek(start)
            left = end - start + 1 if size else 0
            try:
                while left > 0:
                    b = f.read(min(1 << 20, left))
                    if not b:
                        break
                    self.wfile.write(b)
                    left -= len(b)
            except OSError:
                self.close_connection = True

    def papan_upload(self):
        """Terima satu berkas (isi mentah, nama di query) untuk tiket, lalu serahkan ke agentd."""
        self.close_connection = True
        q = {k: v[0] for k, v in urllib.parse.parse_qs(self.path.partition("?")[2]).items()}
        try:
            n = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            n = -1
        if (n < 1 or n > UPLOAD_MAX or not self.same_origin() or self.headers.get("X-Dash") != "1"
                or not PAPAN_ID.match(q.get("id", "")) or not q.get("name")):
            return self.send_json(400, {"error": "unggahan ditolak (maks 500 MB)"})
        if not self.need_ctl():
            return
        tmp = secrets.token_urlsafe(24)
        path = os.path.join(PAPAN_UPLOAD, tmp)
        try:
            with open(path, "xb") as out:
                os.fchmod(out.fileno(), 0o600)
                left = n
                while left > 0:
                    b = self.rfile.read(min(1 << 20, left))
                    if not b:
                        raise OSError("terputus")
                    out.write(b)
                    left -= len(b)
        except OSError:
            try:
                os.unlink(path)
            except OSError:
                pass
            return self.send_json(400, {"error": "unggahan terputus"})
        res = ctl({"op": "papan_upload", "_post": True, "_ip": self.client_address[0], "id": q["id"], "name": q["name"][:200], "tmp": tmp})
        if os.path.exists(path):
            os.unlink(path)
        self.send_json(400 if "error" in res else 200, res)

    def proxy(self, prefix):
        """Teruskan satu permintaan ke dashboard di belakang `prefix`, lalu tutup sambungan."""
        cfg = PROXIES[prefix]
        host = "localhost" if "unix" in cfg else "%s:%d" % cfg["addr"]
        self.close_connection = True
        path = self.path.split("?", 1)[0]
        s = self.session()
        if not s:
            if self.command == "GET" and self.headers.get("Sec-Fetch-Mode", "navigate") == "navigate":
                return self.redirect("/login")
            return self.send_json(401, {"error": "login"})
        if not s[1]:
            return self.send_body(403, cfg["name"] + " hanya untuk login dengan kode HP. "
                                  "Pasang kode HP dengan server-dash-2fa, lalu keluar dan masuk lagi.",
                                  "text/plain; charset=utf-8")
        if cfg.get("term") and not self.term_session():
            if self.command == "GET" and self.headers.get("Sec-Fetch-Mode", "navigate") == "navigate":
                return self.redirect("/claude-term-login")
            return self.send_json(401, {"error": "login terminal"})
        upgrade = self.headers.get("Upgrade", "").lower() == "websocket"
        if path == prefix and not upgrade:
            return self.redirect(prefix + "/" + ("?" + self.path.split("?", 1)[1] if "?" in self.path else ""))
        if (upgrade or self.command not in ("GET", "HEAD")) and not self.same_origin():
            return self.send_body(400, b"Permintaan ditolak", "text/plain; charset=utf-8")
        if self.headers.get("Transfer-Encoding"):
            return self.send_body(411, b"Perlu Content-Length", "text/plain; charset=utf-8")
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n < 0 or n > PROXY_MAX_BODY:
            return self.send_body(413, b"Kiriman terlalu besar", "text/plain; charset=utf-8")

        target = (self.path[len(prefix):] or "/") if cfg["strip"] and self.path.startswith(prefix) else self.path
        tok = ""
        if cfg.get("token_file"):
            # Browser hanya memegang tanda HERMES_FAKE_TOKEN; token asli tetap di server.
            try:
                with open(cfg["token_file"], encoding="utf-8") as tf:
                    tok = tf.read().strip()
            except OSError:
                tok = ""
            if not tok or any(c in tok for c in "\r\n &?#"):
                tok = ""
            if tok:
                target = target.replace("token=" + HERMES_FAKE_TOKEN, "token=" + tok)
        lines = ["%s %s HTTP/1.1" % (self.command, target), "Host: " + host]
        if cfg["strip"]:
            lines.append("X-Forwarded-Prefix: " + prefix)
        if tok:
            lines.append("X-Hermes-Session-Token: " + tok)
        # Halaman HTML disisipi tanda token di bawah, jadi harus diminta tanpa kompresi.
        plain = bool(tok) and self.command == "GET" and "text/html" in self.headers.get("Accept", "")
        if plain:
            lines.append("Accept-Encoding: identity")
        for k, v in self.headers.items():
            if plain and k.lower() == "accept-encoding":
                continue
            if k.lower() not in DROP_REQ and "\r" not in v and "\n" not in v:
                lines.append("%s: %s" % (k, v))
        if self.headers.get("Origin"):
            lines.append("Origin: http://" + host)
        # Cookie sesi dashboard ini tidak ikut diteruskan.
        cookies = [c.strip() for c in self.headers.get("Cookie", "").split(";")
                   if c.strip() and c.strip().partition("=")[0] not in ("sd_session", "sd_term")]
        if cookies:
            lines.append("Cookie: " + "; ".join(cookies))
        lines.append("Connection: Upgrade" if upgrade else "Connection: close")
        if upgrade:
            lines.append("Upgrade: websocket")

        client = self.connection

        def masih():
            return bool(self.session()) and (not cfg.get("term") or bool(self.term_session()))
        try:
            if "unix" in cfg:
                back = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                back.settimeout(10)
                back.connect(cfg["unix"])
            else:
                back = socket.create_connection(cfg["addr"], timeout=10)
                if not listener_ok(cfg["addr"][1], cfg["user"]):
                    back.close()
                    print("proxy ditolak: port %d bukan milik user %s" % (cfg["addr"][1], cfg["user"]), flush=True)
                    return self.send_body(502, "%s ditolak: port %d tidak dijalankan oleh user %s." %
                                          (cfg["name"], cfg["addr"][1], cfg["user"]), "text/plain; charset=utf-8")
        except OSError:
            return self.send_body(502, "%s tidak menjawab. Periksa layanan %s." % (cfg["name"], cfg["unit"]),
                                  "text/plain; charset=utf-8")
        try:
            back.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            left = n
            while left > 0:
                b = self.rfile.read(min(left, 65536))
                if not b:
                    return
                back.sendall(b)
                left -= len(b)
            back.settimeout(600)
            head = b""
            while b"\r\n\r\n" not in head:
                b = back.recv(65536)
                if not b:
                    break
                head += b
                if len(head) > 256 * 1024:
                    break
            if b"\r\n\r\n" not in head:
                return self.send_body(502, b"Jawaban tidak sah", "text/plain; charset=utf-8")
            head, _, rest = head.partition(b"\r\n\r\n")
            hl = head.decode("latin-1").split("\r\n")
            switched = upgrade and hl[0].split(" ")[1:2] == ["101"]
            out = [hl[0]]
            framed = False
            for line in hl[1:]:
                name = line.partition(":")[0].strip().lower()
                if name not in DROP_RES:
                    out.append(line)
                    framed = framed or name == "x-frame-options"
            ctype = clen = cenc = None
            for line in out[1:]:
                k, _, v = line.partition(":")
                if k.strip().lower() == "content-type":
                    ctype = v.strip().lower()
                elif k.strip().lower() == "content-length":
                    clen = v.strip()
                elif k.strip().lower() == "content-encoding":
                    cenc = v.strip().lower()
            if (tok and not switched and self.command == "GET" and ctype and ctype.startswith("text/html")
                    and cenc in (None, "identity") and clen and clen.isdigit() and int(clen) <= 1024 * 1024):
                body = rest
                while len(body) < int(clen):
                    b = back.recv(65536)
                    if not b:
                        break
                    body += b
                tag = ('<script>window.__HERMES_SESSION_TOKEN__="%s";</script>' % HERMES_FAKE_TOKEN).encode()
                i = body.find(b"<head>")
                body = body[:i + 6] + tag + body[i + 6:] if i >= 0 else tag + body
                out = [l for l in out if l.partition(":")[0].strip().lower() != "content-length"]
                out.append("Content-Length: %d" % len(body))
                rest = body
            if cfg["frame"] and not framed and not switched:
                out.append("X-Frame-Options: " + cfg["frame"])  # boleh ditempel, hanya oleh halaman ini sendiri
            out += ["X-Content-Type-Options: nosniff", "Referrer-Policy: same-origin",
                    "Strict-Transport-Security: max-age=31536000",
                    "Connection: Upgrade" if switched else "Connection: close"]
            self.wfile.flush()
            client.settimeout(120)
            client.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            for opt, val in (("TCP_KEEPIDLE", 60), ("TCP_KEEPINTVL", 20), ("TCP_KEEPCNT", 3)):
                if hasattr(socket, opt):
                    client.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)
            client.sendall(("\r\n".join(out) + "\r\n\r\n").encode("latin-1") + rest)
            if switched:
                back.settimeout(120)
                tunnel(client, back, masih)
            else:
                pump(back, client, masih)
        except OSError:
            pass
        finally:
            back.close()

    def do_OTHER(self):
        if proxy_prefix(self.path):
            return self.proxy(proxy_prefix(self.path))
        self.close_connection = True
        self.send_body(405, b"Tidak didukung", "text/plain; charset=utf-8")

    do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_OTHER

    def do_GET(self):
        if proxy_prefix(self.path):
            return self.proxy(proxy_prefix(self.path))
        path, _, query = self.path.partition("?")
        q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
        if path == "/":
            if not self.session():
                return self.redirect("/login")
            page = read_file(os.path.join(BASE, "index.html"))
            if page:
                mods = modul_scripts()
                if mods:
                    i = page.rfind(b"</body>")
                    page = page[:i] + mods + b"\n" + page[i:] if i >= 0 else page + mods
            return self.send_body(200, page or b"index.html tidak ada")
        if path == "/manifest.webmanifest":
            return self.send_body(200, PWA_MANIFEST, "application/manifest+json")
        if path == "/sw.js":
            return self.send_body(200, PWA_SW, "text/javascript; charset=utf-8")
        if path in ("/icon-192.png", "/icon-512.png", "/apple-touch-icon.png"):
            return self.send_body(200, pwa_icon(180 if "apple" in path else int(path[6:9])), "image/png")
        if path == "/login":
            if self.session():
                return self.redirect("/")
            page = read_file(os.path.join(BASE, "login.html"))
            return self.send_body(200, page or b"login.html tidak ada")
        if path == "/claude-term-login":
            s = self.session()
            if not s:
                return self.redirect("/login")
            if not s[1]:
                return self.send_body(403, "Terminal Claude hanya untuk login dashboard dengan kode HP.",
                                      "text/plain; charset=utf-8")
            if self.term_session():
                return self.redirect("/claude-term/")
            msg = TERM_MSG.get(q.get("e", ""))
            return self.send_body(200, TERM_LOGIN.replace("__MSG__", '<div class="e">%s</div>' % msg if msg else ""))
        if path == "/api/status":
            if not self.session():
                return self.send_json(401, {"error": "login"})
            data = read_file(STATUS)
            if data is None:
                return self.send_json(503, {"error": "nodata"})
            return self.send_body(200, data, "application/json")
        if path == "/api/me":
            s = self.session()
            if not s:
                return self.send_json(401, {"error": "login"})
            return self.send_json(200, {"ctl": s[1]})
        if path == "/api/agents":
            if self.need_ctl():
                self.ctl_reply({"op": "agents", "refresh": q.get("refresh") == "1"})
            return
        if path == "/api/agent":
            if self.need_ctl():
                self.ctl_reply({"op": "agent", "system": q.get("s"), "id": q.get("id")})
            return
        if path == "/api/agent/file":
            if self.need_ctl():
                self.ctl_reply({"op": "file_get", "system": q.get("s"), "id": q.get("id"), "name": q.get("n")})
            return
        if path == "/api/agent/chat":
            if self.need_ctl():
                self.ctl_reply(dict({"op": "chat", "system": q.get("s"), "id": q.get("id")}, **swr_flags(q)))
            return
        if path == "/api/usage":
            if self.need_ctl():
                self.ctl_reply({"op": "usage", "refresh": q.get("refresh") == "1"})
            return
        if path == "/api/agent/model":
            if self.need_ctl():
                self.ctl_reply({"op": "model", "system": q.get("s"), "id": q.get("id")})
            return
        if path in ("/api/archives", "/api/work", "/api/sessions", "/api/cron", "/api/skills"):
            if self.need_ctl():
                self.ctl_reply(dict({"op": path[5:]}, **swr_flags(q)))
            return
        if path == "/api/conn":
            if self.need_ctl():
                self.ctl_reply(dict({"op": "conn"}, **swr_flags(q)))
            return
        if path == "/api/login":
            if self.need_ctl():
                self.ctl_reply({"op": "login_poll", "sid": q.get("sid")})
            return
        if path == "/api/team":
            if self.need_ctl():
                self.ctl_reply({"op": "team"})
            return
        if path == "/api/team/file":
            if self.need_ctl():
                self.ctl_reply({"op": "team_file_get", "id": q.get("id")})
            return
        if path == "/api/modul":
            if self.need_ctl():
                self.ctl_reply({"op": "modul", "m": q.get("m"), "f": q.get("f"),
                                "q": {k: v for k, v in q.items() if k not in ("m", "f")}})
            return
        if path == "/api/logs":
            if self.need_ctl():
                self.ctl_reply(dict({"op": "logs", "source": q.get("src"), "lines": q.get("n")}, **swr_flags(q)))
            return
        if path == "/api/install":
            if self.need_ctl():
                self.ctl_reply({"op": "install_status"})
            return
        if path == "/api/install/job":
            if self.need_ctl():
                self.ctl_reply({"op": "install_job", "id": q.get("id")})
            return
        if path == "/api/skill/search":
            if self.need_ctl():
                self.ctl_reply({"op": "skill_search", "system": q.get("s"), "q": q.get("q")})
            return
        if path == "/api/agent/chat/status":
            if self.need_ctl():
                self.ctl_reply({"op": "chat_status", "system": q.get("s"), "id": q.get("id")})
            return
        if path == "/api/papan":
            if self.need_ctl():
                self.ctl_reply({"op": "papan"})
            return
        if path == "/api/papan/ticket":
            if self.need_ctl():
                self.ctl_reply({"op": "papan_get", "id": q.get("id")})
            return
        if path == "/api/setelan":
            if self.need_ctl():
                self.ctl_reply({"op": "setelan"})
            return
        if path == "/api/kabar":
            if self.need_ctl():
                self.ctl_reply({"op": "kabar"})
            return
        if path == "/api/aman":
            if self.need_ctl():
                self.ctl_reply({"op": "aman"})
            return
        if path == "/api/jejak":
            if self.need_ctl():
                self.ctl_reply({"op": "jejak", "cari": q.get("cari"), "via": q.get("via")})
            return
        if path == "/api/struktur":
            if self.need_ctl():
                self.ctl_reply({"op": "struktur"})
            return
        if path in ("/api/anggaran", "/api/org"):
            if self.need_ctl():
                self.ctl_reply(dict({"op": path[5:]}, **swr_flags(q)))
            return
        if path == "/api/dashboard-versi":
            if self.need_ctl():
                self.ctl_reply(dict({"op": "dash_ver"}, **swr_flags(q)))
            return
        if path == "/api/gateway":
            if self.need_ctl():
                self.ctl_reply({"op": "gw_list"})
            return
        if path == "/api/agent-cli":
            if self.need_ctl():
                self.ctl_reply({"op": "agent_cli"})
            return
        if path == "/api/agent-rt":
            if self.need_ctl():
                self.ctl_reply({"op": "agent_rt", "fresh": q.get("fresh") == "1"})
            return
        if path == "/api/claude-accts":
            if self.need_ctl():
                self.ctl_reply({"op": "claude_accts", "fresh": q.get("fresh") == "1"})
            return
        if path == "/api/papan/file":
            if self.need_ctl():
                self.papan_file(q)
            return
        if path == "/api/agent/version":
            if self.need_ctl():
                self.ctl_reply({"op": "version_get", "system": q.get("s"), "id": q.get("id"),
                                "name": q.get("n"), "ts": q.get("ts")})
            return
        self.send_body(404, b"Tidak ditemukan", "text/plain; charset=utf-8")

    def do_POST(self):
        if proxy_prefix(self.path):
            return self.proxy(proxy_prefix(self.path))
        path = self.path.split("?", 1)[0]
        if path == "/api/papan/upload":
            return self.papan_upload()
        is_api = path.startswith("/api/")
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = -1
        if n < 0 or n > (MAX_JSON if is_api else 4096) or not self.same_origin():
            self.close_connection = True
            return self.send_body(400, b"Permintaan ditolak", "text/plain; charset=utf-8")
        if is_api and not (self.headers.get("X-Dash") == "1" and (self.session() or (0, 0))[1]):
            # Belum login penuh: isi yang besar tidak dibaca; yang kecil dibuang supaya jawabannya sampai.
            if n > 65536:
                self.close_connection = True
            else:
                self.rfile.read(n)
            if self.headers.get("X-Dash") != "1":
                return self.send_json(400, {"error": "permintaan ditolak"})
            self.need_ctl()
            return
        body = self.rfile.read(n).decode("utf-8", "replace")
        ip = self.client_address[0]
        now = time.time()

        if is_api:
            try:
                req = json.loads(body)
                if not isinstance(req, dict):
                    raise ValueError
            except ValueError:
                return self.send_json(400, {"error": "permintaan tidak sah"})
            ops = {"/api/agent/file": "file_put", "/api/agent/card": "card_put",
                   "/api/agent/chat": "chat_send", "/api/agent/model": "model_set",
                   "/api/sub/create": "sub_create", "/api/sub/rename": "sub_rename",
                   "/api/sub/archive": "sub_archive", "/api/sub/restore": "sub_restore",
                   "/api/agent/handoff": "handoff_set", "/api/approval": "approval_resolve",
                   "/api/stop-all": "stop_all", "/api/hermes/resume": "hermes_resume",
                   "/api/openclaw/link": "oc_link", "/api/session/archive": "session_archive",
                   "/api/cron/action": "cron_action", "/api/cron/save": "cron_save",
                   "/api/skill": "skill_set", "/api/install": "install_start",
                   "/api/team/save": "team_save", "/api/team/file": "team_file_put",
                   "/api/team/archive": "team_archive", "/api/team/restore": "team_restore",
                   "/api/conn/login": "conn_login", "/api/conn/remove": "conn_remove",
                   "/api/conn/custom": "conn_custom", "/api/conn/custom/remove": "conn_custom_remove",
                   "/api/conn/custom/save": "conn_custom_save", "/api/conn/custom/toggle": "conn_custom_toggle",
                   "/api/conn/custom/test": "conn_custom_test",
                   "/api/login/input": "login_input", "/api/login/callback": "login_callback",
                   "/api/login/cancel": "login_cancel", "/api/mcp/add": "mcp_add", "/api/mcp/login": "mcp_login",
                   "/api/modul": "modul_post",
                   "/api/gateway/save": "gw_save", "/api/gateway/remove": "gw_remove",
                   "/api/gateway/test": "gw_test",
                   "/api/papan/new": "papan_new", "/api/papan/decide": "papan_decide",
                   "/api/papan/note": "papan_note", "/api/papan/archive": "papan_archive", "/api/papan/kait": "papan_kait",
                   "/api/papan/cek-lewati": "papan_cek_lewati", "/api/papan/tujuan": "papan_tujuan", "/api/papan/archive-done": "papan_archive_done",
                   "/api/agent-rt/restart": "agent_rt_restart",
                   "/api/claude-accts/login": "claude_acct_login", "/api/claude-accts/restart": "claude_acct_restart",
                   "/api/agent-cli/login": "agent_cli_login", "/api/agent-cli/save": "agent_cli_save",
                   "/api/agent-cli/test": "agent_cli_test",
                   "/api/struktur/set": "struktur_set", "/api/papan/fields": "papan_fields",
                   "/api/setelan/umum": "setelan_umum", "/api/setelan/papan": "setelan_papan",
                   "/api/setelan/ruang": "ruang_set", "/api/setelan/ruang-hapus": "ruang_hapus",
                   "/api/setelan/pulihkan": "setelan_pulihkan", "/api/setelan/kabar": "setelan_kabar", "/api/setelan/wizard": "setelan_wizard",
                   "/api/kabar/tes": "kabar_tes", "/api/kabar/baca": "kabar_baca",
                   "/api/anggaran/set": "ang_set", "/api/anggaran/decide": "ang_decide",
                   "/api/anggaran/release": "ang_release", "/api/anggaran/settings": "ang_settings",
                   "/api/aman/login-periksa": "lg_check", "/api/aman/backup": "bk_run",
                   "/api/aman/backup-uji": "bk_test", "/api/aman/backup-atur": "bk_set",
                   "/api/mcp/test": "mcp_test", "/api/mcp/toggle": "mcp_toggle", "/api/mcp/remove": "mcp_remove"}
            if path not in ops:
                return self.send_json(404, {"error": "tidak ditemukan"})
            req["op"] = ops[path]
            req["_post"], req["_ip"] = True, ip   # jejak audit di agentd
            return self.ctl_reply(req)

        if path == "/claude-term-login":
            s = self.session()
            if not s or not s[1]:
                return self.redirect("/login")
            if not self.same_origin():
                return self.send_body(400, b"Permintaan ditolak", "text/plain; charset=utf-8")
            key = "term:" + ip
            if not os.path.exists(TERM_USERS):
                return self.redirect("/claude-term-login?e=3")
            if not coba(key, now):
                print("login terminal ditolak (terkunci) dari", ip, flush=True)
                return self.redirect("/claude-term-login?e=2")
            form = urllib.parse.parse_qs(body)
            sd = sidik_term(form.get("name", [""])[0].strip())
            name = term_check(form.get("name", [""])[0].strip(), form.get("password", [""])[0],
                              form.get("code", [""])[0], now)
            if not name:
                time.sleep(0.7)
                print("login terminal gagal dari", ip, flush=True)
                note_login(ip, False, "?", "Terminal Claude")
                return self.redirect("/claude-term-login?e=1")
            tok = secrets.token_urlsafe(32)
            with lock:
                berhasil(key, now)
                for k in [k for k, v in term_sessions.items() if v[0] < now]:
                    del term_sessions[k]
                term_sessions[tok] = (now + TERM_TTL, name, self.token(), sd)
            note_login(ip, True, name, "Terminal Claude")
            print("login terminal berhasil:", name, "dari", ip, flush=True)
            cookie = "sd_term=%s; Path=/; Max-Age=%d; HttpOnly; Secure; SameSite=Strict" % (tok, TERM_TTL)
            return self.redirect("/claude-term/", [("Set-Cookie", cookie)])

        if path == "/claude-term-logout":
            with lock:
                term_sessions.pop(self.term_token() or "", None)
            return self.redirect("/", [("Set-Cookie", "sd_term=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict")])

        if path == "/logout":
            tok = self.token()
            with lock:
                sessions.pop(tok, None)
            return self.redirect("/login", [("Set-Cookie", "sd_session=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict")])

        if path == "/login":
            alat = alat_cek(self.cookie("sd_alat"), now)
            key = "alat:" + alat if alat else ip
            if not coba(key, now, semua=not alat):
                print("login ditolak (terkunci) dari", ip, flush=True)
                return self.redirect("/login?e=2")
            form = urllib.parse.parse_qs(body)
            sd = sidik()
            ok = check_password(form.get("password", [""])[0])
            if ok is None:
                with lock:
                    berhasil(key, now)
                return self.redirect("/login?e=3")
            secret = totp_secret()
            if secret:
                # Kode dicek hanya bila password benar, supaya kode tidak "terpakai" oleh tebakan.
                ok = ok and check_totp(secret, form.get("code", [""])[0], now)
            if not ok:
                time.sleep(0.7)
                print("login gagal dari", ip, flush=True)
                note_login(ip, False, "?")
                return self.redirect("/login?e=1")
            tok = secrets.token_urlsafe(32)
            with lock:
                berhasil(key, now)
                for k in [k for k, v in sessions.items() if v[0] < now]:
                    del sessions[k]
                sessions[tok] = (now + SESSION_TTL, bool(secret), sd)
            note_login(ip, True)
            print("login berhasil dari", ip, "(dengan kode HP)" if secret else "(tanpa kode HP, hanya tampilan)", flush=True)
            cookie = "sd_session=%s; Path=/; Max-Age=%d; HttpOnly; Secure; SameSite=Strict" % (tok, SESSION_TTL)
            ingat = "sd_alat=%s; Path=/login; Max-Age=%d; HttpOnly; Secure; SameSite=Strict" % (alat_baru(now), ALAT_TTL)
            return self.redirect("/", [("Set-Cookie", cookie), ("Set-Cookie", ingat)])

        self.send_body(404, b"Tidak ditemukan", "text/plain; charset=utf-8")


class Server(http.server.ThreadingHTTPServer):
    """Tiap sambungan memakai satu thread, dan unit ini dibatasi 128 thread (TasksMax). Supaya orang tanpa
    login tidak bisa menghabiskannya: sambungan tanpa login paling banyak TAMU_MAX (bila penuh, yang terlama
    dari alamat terbanyak diputus untuk memberi tempat) dan tiap permintaannya dibatasi TAMU_DETIK."""
    daemon_threads = True
    request_queue_size = 128
    TAMU_MAX = 40
    TOTAL_MAX = 110
    TAMU_DETIK = 45

    def __init__(self, addr, handler, ctx):
        self.ctx = ctx
        self.conns = {}  # alamat klien -> {"s": soket, "t": mulai permintaan, "auth": sudah login, "mati": diputus}
        self.conns_lock = threading.Lock()
        super().__init__(addr, handler)
        threading.Thread(target=self.sapu, daemon=True).start()

    def putus(self, c):
        c["mati"] = True
        try:  # lewat kelas dasar: aman untuk SSLSocket yang sedang dibaca thread lain
            socket.socket.shutdown(c["s"], socket.SHUT_RDWR)
        except OSError:
            pass

    def sapu(self):
        while True:
            time.sleep(2)
            with self.conns_lock:
                for c in self.conns.values():
                    if not c["auth"] and not c["mati"] and time.monotonic() - c["t"] > self.TAMU_DETIK:
                        self.putus(c)

    def process_request(self, request, client_address):
        with self.conns_lock:
            tamu = [(k, c) for k, c in self.conns.items() if not c["auth"] and not c["mati"]]
            if tamu and (len(tamu) >= self.TAMU_MAX or len(self.conns) >= self.TOTAL_MAX):
                n = {}
                for k, _ in tamu:
                    n[k[0]] = n.get(k[0], 0) + 1
                self.putus(max(tamu, key=lambda x: (n[x[0][0]], -x[1]["t"]))[1])
            penuh = len(self.conns) >= self.TOTAL_MAX + 8
            if not penuh:
                self.conns[client_address] = {"s": request, "t": time.monotonic(), "auth": False, "mati": False}
        if penuh:
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except Exception:
            self.lepas(client_address)
            raise

    def lepas(self, client_address):
        with self.conns_lock:
            self.conns.pop(client_address, None)

    # Jabat tangan TLS dilakukan di thread masing-masing sambungan, supaya satu
    # klien yang lambat tidak menahan klien lain.
    def process_request_thread(self, request, client_address):
        try:
            try:
                request.settimeout(10)
                # Jabat tangan setelah soket baru dicatat, supaya putus() mengenai soket yang benar.
                request = self.ctx.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
                with self.conns_lock:
                    c = self.conns[client_address]
                    c["s"] = request
                    if c["mati"]:
                        raise OSError("diputus")
                request.do_handshake()
            except Exception:
                try:
                    request.close()
                except Exception:
                    pass
                return
            super().process_request_thread(request, client_address)
        finally:
            self.lepas(client_address)

    def handle_error(self, request, client_address):
        pass


def main():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(os.path.join(CONF, "cert.pem"), os.path.join(CONF, "key.pem"))
    srv = Server((BIND, PORT), Handler, ctx)
    print("dashboard jalan di port", PORT, flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
