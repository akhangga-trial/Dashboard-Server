#!/usr/bin/env python3
# Dashboard Server · dibuat oleh Aboe-BZ32 (https://github.com/akhangga-trial/Dashboard-Server)
"""Memasang atau mengganti kode sekali pakai (aplikasi autentikator) untuk login
dashboard. Jalankan sebagai root di terminal Anda sendiri.

  server-dash-2fa          pasang atau ganti
  server-dash-2fa --off    matikan (dashboard kembali hanya tampilan)
"""
import base64
import grp
import hashlib
import hmac
import os
import secrets
import shutil
import struct
import subprocess
import sys
import time
import urllib.parse

PATH = "/etc/server-dash/totp"


def code(secret, step):
    key = base64.b32decode(secret, casefold=True)
    h = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = h[-1] & 15
    return "%06d" % ((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 1000000)


def main():
    if os.geteuid() != 0:
        sys.exit("Jalankan sebagai root.")
    if "--off" in sys.argv:
        if os.path.exists(PATH):
            os.unlink(PATH)
        print("Kode HP dimatikan. Semua sesi berakhir; login berikutnya hanya bisa melihat, tidak bisa mengendalikan agent.")
        return
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    label = urllib.parse.quote("Dashboard Server:admin")
    uri = "otpauth://totp/%s?secret=%s&issuer=%s" % (label, secret, urllib.parse.quote("Dashboard Server"))
    print("\nBuka aplikasi autentikator di HP (Google Authenticator, Microsoft Authenticator,")
    print("Aegis, atau sejenisnya), lalu tambahkan akun dengan memindai kode ini:\n")
    if shutil.which("qrencode"):
        subprocess.run(["qrencode", "-t", "ANSIUTF8", "-m", "2", uri])
    else:
        print("(qrencode tidak terpasang, pakai kunci di bawah)")
    print("\nKalau tidak bisa memindai, pilih 'masukkan kunci penyiapan' dan ketik:")
    print("  Nama akun : Dashboard Server")
    print("  Kunci     : " + " ".join(secret[i:i + 4] for i in range(0, len(secret), 4)))
    print("  Jenis     : berbasis waktu\n")
    for _ in range(3):
        got = "".join(c for c in input("Ketik 6 angka yang sekarang tampil di aplikasi: ") if c.isdigit())
        step = int(time.time()) // 30
        if got in (code(secret, step - 1), code(secret, step), code(secret, step + 1)):
            tmp = PATH + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
            with os.fdopen(fd, "w") as f:
                f.write(secret + "\n")
            os.chown(tmp, 0, grp.getgrnam("srvdash").gr_gid)
            os.chmod(tmp, 0o640)
            os.replace(tmp, PATH)
            print("\nCocok. Kode HP aktif. Semua sesi lama berakhir; masuk lagi dengan password + kode.")
            return
        print("Tidak cocok, coba lagi dengan angka yang baru.")
    sys.exit("Gagal tiga kali. Tidak ada yang diubah.")


if __name__ == "__main__":
    main()
