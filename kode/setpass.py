#!/usr/bin/env python3
# Dashboard Server · dibuat oleh Aboe-BZ32 (https://github.com/akhangga-trial/Dashboard-Server)
"""Membuat atau mengganti password login dashboard. Jalankan sebagai root."""
import getpass
import grp
import hashlib
import os
import secrets
import sys

PATH = "/etc/server-dash/passwd"
ITERS = 300000


def main():
    if os.geteuid() != 0:
        sys.exit("Jalankan sebagai root.")
    pw = getpass.getpass("Password baru dashboard (minimal 10 karakter): ")
    if len(pw) < 10:
        sys.exit("Terlalu pendek. Tidak ada yang diubah.")
    if pw != getpass.getpass("Ulangi password: "):
        sys.exit("Tidak sama. Tidak ada yang diubah.")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, ITERS)
    tmp = PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w") as f:
        f.write("pbkdf2_sha256$%d$%s$%s\n" % (ITERS, salt.hex(), digest.hex()))
    os.chown(tmp, 0, grp.getgrnam("srvdash").gr_gid)
    os.chmod(tmp, 0o640)
    os.replace(tmp, PATH)
    print("Password tersimpan. Langsung berlaku; semua sesi dashboard yang sedang masuk berakhir.")


if __name__ == "__main__":
    main()
