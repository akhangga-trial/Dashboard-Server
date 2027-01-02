#!/usr/bin/env python3
# Dashboard Server · dibuat oleh Aboe-BZ32 (https://github.com/akhangga-trial/Dashboard-Server)
"""Akun Terminal Claude: login kedua di dashboard untuk membuka terminal sesi Claude Code.
Jalankan sebagai root di terminal Anda sendiri (password dan kode tidak pernah lewat chat).

  claude-term-user add NAMA     tambah akun, atau ganti password + kode akun itu
  claude-term-user del NAMA     hapus akun
  claude-term-user list         daftar akun
"""
import base64
import getpass
import grp
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.parse

sys.path.insert(0, "/opt/server-dash")
PATH = "/etc/server-dash/claude-term.json"
ITERS = 300000


def code(secret, step):
    import hmac
    import struct
    key = base64.b32decode(secret, casefold=True)
    h = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = h[-1] & 15
    return "%06d" % ((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 1000000)


def load():
    try:
        with open(PATH) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"users": {}}


def save(d):
    tmp = PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f, indent=1)
    os.chown(tmp, 0, grp.getgrnam("srvdash").gr_gid)
    os.chmod(tmp, 0o640)
    os.replace(tmp, PATH)


def add(name):
    d = load()
    pw = getpass.getpass("Password Terminal Claude untuk %s (minimal 12 karakter, beda dari password dashboard): " % name)
    if len(pw) < 12:
        sys.exit("Terlalu pendek. Tidak ada yang diubah.")
    if pw != getpass.getpass("Ulangi password: "):
        sys.exit("Tidak sama. Tidak ada yang diubah.")
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    label = urllib.parse.quote("Terminal Claude:%s" % name)
    uri = "otpauth://totp/%s?secret=%s&issuer=%s" % (label, secret, urllib.parse.quote("Terminal Claude"))
    print("\nTambahkan akun BARU di aplikasi autentikator (terpisah dari kode Dashboard Server):\n")
    if shutil.which("qrencode"):
        subprocess.run(["qrencode", "-t", "ANSIUTF8", "-m", "2", uri])
    else:
        print("(qrencode tidak terpasang, pakai kunci di bawah)")
    print("\nAtau masukkan kunci penyiapan:")
    print("  Nama akun : Terminal Claude (%s)" % name)
    print("  Kunci     : " + " ".join(secret[i:i + 4] for i in range(0, len(secret), 4)))
    print("  Jenis     : berbasis waktu\n")
    for _ in range(3):
        got = "".join(c for c in input("Ketik 6 angka yang sekarang tampil untuk Terminal Claude: ") if c.isdigit())
        step = int(time.time()) // 30
        if got in (code(secret, step - 1), code(secret, step), code(secret, step + 1)):
            salt = secrets.token_bytes(16)
            digest = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, ITERS)
            d["users"][name] = {"pw": "pbkdf2_sha256$%d$%s$%s" % (ITERS, salt.hex(), digest.hex()),
                                "totp": secret, "created": int(time.time())}
            save(d)
            print("\nCocok. Akun %s tersimpan, langsung berlaku." % name)
            return
        print("Tidak cocok, coba lagi dengan angka yang baru.")
    sys.exit("Gagal tiga kali. Tidak ada yang diubah.")


def main():
    if os.geteuid() != 0:
        sys.exit("Jalankan sebagai root.")
    a = sys.argv[1:]
    if len(a) == 1 and a[0] == "list":
        users = load()["users"]
        print("\n".join("%s  (dibuat %s)" % (n, time.strftime("%Y-%m-%d", time.localtime(u.get("created", 0))))
                        for n, u in sorted(users.items())) or "(belum ada akun)")
        return
    if len(a) != 2 or a[0] not in ("add", "del"):
        sys.exit(__doc__.strip())
    name = a[1]
    if not re.match(r"^[A-Za-z0-9._-]{2,32}$", name):
        sys.exit("Nama hanya huruf, angka, titik, garis bawah, atau tanda hubung (2-32 karakter).")
    if a[0] == "add":
        add(name)
    else:
        d = load()
        if d["users"].pop(name, None) is None:
            sys.exit("Akun %s tidak ada." % name)
        save(d)
        print("Akun %s dihapus. Sesi terminalnya ikut berakhir, terminal yang sedang terbuka "
              "putus dalam beberapa detik." % name)


if __name__ == "__main__":
    main()
