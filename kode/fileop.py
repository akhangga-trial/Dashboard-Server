#!/usr/bin/env python3
# Dashboard Server · dibuat oleh Aboe-BZ32 (https://github.com/akhangga-trial/Dashboard-Server)
"""Operasi berkas untuk dashboard. Dijalankan agentd SEBAGAI user pemilik agent
(openclaw atau hermes), bukan root, sehingga tidak bisa keluar dari home user itu.

Pemakaian: fileop.py read|write|lsmd|lsdir <path absolut>
"""
import json
import os
import pwd
import stat
import sys

MAX = 256 * 1024


def fail(code, msg):
    sys.stderr.write(msg + "\n")
    sys.exit(code)


def check(path):
    home = os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
    if not os.path.isabs(path):
        fail(2, "path harus absolut")
    parent = os.path.realpath(os.path.dirname(path))
    if not (parent + "/").startswith(home + "/"):
        fail(2, "di luar home")
    return os.path.join(parent, os.path.basename(path))


def main():
    if os.getuid() == 0:
        fail(2, "tidak boleh sebagai root")
    op, path = sys.argv[1], sys.argv[2]
    if op in ("lsmd", "lsdir"):
        real = os.path.realpath(path)
        home = os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
        if not (real + "/").startswith(home + "/"):
            fail(2, "di luar home")
        out = []
        try:
            names = sorted(os.listdir(real))
        except OSError:
            names = []
        for n in names:
            try:
                st = os.lstat(os.path.join(real, n))
            except OSError:
                continue
            if op == "lsmd" and stat.S_ISREG(st.st_mode) and n.endswith(".md"):
                out.append({"name": n, "size": st.st_size, "mtime": int(st.st_mtime)})
            elif op == "lsdir" and stat.S_ISDIR(st.st_mode):
                out.append(n)
        sys.stdout.write(json.dumps(out))
        return
    path = check(path)
    if op == "read":
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)  # FIFO: jangan menunggu
        except FileNotFoundError:
            sys.exit(3)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                fail(2, "bukan berkas biasa")
            data = f.read(MAX + 1)
        if len(data) > MAX:
            fail(4, "terlalu besar")
        sys.stdout.buffer.write(data)
    elif op == "write":
        data = sys.stdin.buffer.read(MAX + 1)
        if len(data) > MAX:
            fail(4, "terlalu besar")
        mode = 0o644
        try:
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                fail(2, "bukan berkas biasa")
            mode = stat.S_IMODE(st.st_mode)
        except FileNotFoundError:
            pass
        tmp = path + ".dash-tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    else:
        fail(2, "operasi tidak dikenal")


if __name__ == "__main__":
    main()
