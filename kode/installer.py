#!/usr/bin/env python3
"""Pemasang alat dan skill untuk dashboard.

Dijalankan oleh layanan server-dash-install@<id>.service (root, tanpa kurungan
ProtectSystem, karena apt dan npm menulis ke /usr dan /etc). agentd hanya menulis
berkas permintaan <id>.json lalu menyalakan layanan itu; berkas ini memeriksa ulang
permintaannya dan hanya menjalankan resep dari daftar TOOLS di bawah atau perintah
pasang skill resmi OpenClaw/Hermes. Tidak ada perintah bebas dari browser.

agentd juga mengimpor berkas ini untuk membaca daftar TOOLS dan aturan nama skill.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time

DIR = "/var/lib/server-dash/install"
JOB_RE = re.compile(r"^\d{10,13}$")
AGENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
# Rujukan skill: OpenClaw "@pemilik/nama" atau "skills-sh:pemilik/repo/nama";
# Hermes "sumber/pemilik/.../nama". Tanpa spasi, tanda kutip, atau karakter shell.
OC_REF_RE = re.compile(r"^(@[A-Za-z0-9_.-]{1,60}/[A-Za-z0-9_.-]{1,80}|skills-sh:[A-Za-z0-9_.-]{1,60}(/[A-Za-z0-9_.-]{1,80}){1,4})$")
HM_REF_RE = re.compile(r"^[A-Za-z0-9_.-]{1,60}(/[A-Za-z0-9_.-]{1,80}){1,5}$")
TIMEOUT = 3600

APT = ("export DEBIAN_FRONTEND=noninteractive; "
       "apt-get -o DPkg::Lock::Timeout=300 update -q && "
       "apt-get -o DPkg::Lock::Timeout=300 install -y -q --no-install-recommends %s")


# agentd hanya bisa menulis ke /home/<user> yang sudah ada saat ia mulai, jadi dinyalakan ulang
# setelah user agent baru dibuat. --no-block supaya pekerjaan ini sempat mencatat hasilnya.
RESTART_AGENTD = "systemctl --no-block try-restart server-dash-agentd.service"


# npm 11 tidak menjalankan skrip pasang paket tanpa izin; OpenClaw butuh skrip pasangnya
# (plugin bawaan) dan beberapa dependensinya.
OC_NPM = ("npm install -g --allow-scripts=@google/genai,esbuild,protobufjs,openclaw "
          "openclaw@latest")
# systemctl --user dan perintah gateway OpenClaw butuh bus sesi user.
USER_BUS = "export XDG_RUNTIME_DIR=/run/user/$(id -u); "


def ensure_user(name):
    return ("id %s >/dev/null 2>&1 || useradd --create-home --shell /bin/bash %s; "
            "loginctl enable-linger %s" % (name, name, name))


# Tiap alat: cek terpasang (cmds = perintah di PATH root, atau path = berkas), needs = perintah
# yang harus sudah ada (dari "Alat dasar"), requires = alat lain yang harus terpasang,
# perintah versi, dan langkah pasang [(user atau None untuk root, skrip)].
TOOLS = [
    {"id": "dasar", "name": "Alat dasar",
     "desc": "git, curl, jq, ripgrep, unzip, dan build-essential. Dipakai hampir semua pemasang dan agent.",
     "cmds": ["git", "curl", "jq", "rg", "unzip", "make"], "ver": "git --version",
     "steps": [(None, APT % "git curl ca-certificates gnupg jq ripgrep unzip xz-utils build-essential")]},
    {"id": "python", "name": "Python 3",
     "desc": "Python 3 dengan pip dan venv. Dipakai dashboard ini, Hermes, dan banyak skill.",
     "cmds": ["python3", "pip3"], "ver": "python3 --version",
     "steps": [(None, APT % "python3 python3-pip python3-venv")]},
    {"id": "node", "name": "Node.js (LTS)",
     "desc": "Node.js versi LTS dari repositori NodeSource. Wajib untuk OpenClaw.",
     "cmds": ["node", "npm"], "ver": "node --version", "needs": ["curl"],
     "steps": [(None, "curl -fsSL https://deb.nodesource.com/setup_lts.x -o /tmp/nodesource_setup.sh && "
                      "bash /tmp/nodesource_setup.sh && rm -f /tmp/nodesource_setup.sh && " + APT % "nodejs")]},
    {"id": "ffmpeg", "name": "FFmpeg",
     "desc": "Olah audio dan video (memotong, mengubah format, render). Dipakai skill media.",
     "cmds": ["ffmpeg"], "ver": "ffmpeg -version | head -1",
     "steps": [(None, APT % "ffmpeg")]},
    {"id": "chrome", "name": "Google Chrome",
     "desc": "Browser untuk alat browser agent (membuka situs, mengisi formulir, tangkapan layar). Hanya untuk server amd64.",
     "cmds": ["google-chrome"], "ver": "google-chrome --version", "arch": "amd64", "needs": ["curl"],
     "steps": [(None, "curl -fsSL -o /tmp/chrome.deb https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb && "
                      + APT % "/tmp/chrome.deb" + " && rm -f /tmp/chrome.deb")]},
    {"id": "firefox", "name": "Firefox",
     "desc": "Browser Firefox dari repositori resmi Mozilla (bukan snap). Alternatif bila server bukan amd64.",
     "cmds": ["firefox"], "ver": "firefox --version", "needs": ["curl"],
     "steps": [(None, "install -d -m 0755 /etc/apt/keyrings && "
                      "curl -fsSL https://packages.mozilla.org/apt/repo-signing-key.gpg -o /etc/apt/keyrings/packages.mozilla.org.asc && "
                      "echo 'deb [signed-by=/etc/apt/keyrings/packages.mozilla.org.asc] https://packages.mozilla.org/apt mozilla main' "
                      "> /etc/apt/sources.list.d/mozilla.list && "
                      "printf 'Package: *\\nPin: origin packages.mozilla.org\\nPin-Priority: 1000\\n' > /etc/apt/preferences.d/mozilla && "
                      + APT % "firefox")]},
    {"id": "openclaw", "name": "OpenClaw",
     "desc": "Gateway agent OpenClaw, dipasang lewat npm untuk user openclaw. Setelah terpasang, jalankan penyiapan awal di terminal.",
     "cmds": ["openclaw"], "ver": "openclaw --version", "requires": ["node"],
     "steps": [(None, ensure_user("openclaw")), (None, OC_NPM), (None, RESTART_AGENTD)],
     "latest": "npm view openclaw version",
     # Tombol Perbarui di OpenClaw Control gagal karena berjalan sebagai user openclaw,
     # padahal paketnya milik root. Di sini paket diperbarui sebagai root, lalu langkah
     # lanjutan resmi (sinkron plugin, migrasi config, restart gateway) dijalankan
     # sebagai user openclaw.
     "update": [(None, OC_NPM),
                ("openclaw", USER_BUS + "openclaw update repair --yes"),
                ("openclaw", USER_BUS + "openclaw doctor --fix --non-interactive"),
                ("openclaw", USER_BUS + "systemctl --user start openclaw-gateway.service && "
                             "systemctl --user is-active openclaw-gateway.service"),
                (None, RESTART_AGENTD)],
     "next": ["sudo -iu openclaw openclaw onboard --install-daemon"]},
    {"id": "hermes", "name": "Hermes Agent",
     "desc": "Agent Hermes dari Nous Research, dipasang dengan pemasang resminya untuk user hermes. Setelah terpasang, jalankan penyiapan awal di terminal.",
     "path": "/home/hermes/.local/bin/hermes", "ver_file": "/home/hermes/.hermes/hermes-agent/install-stamp.json",
     "needs": [],
     "steps": [(None, APT % "git curl ca-certificates libatomic1 ripgrep ffmpeg xz-utils"),
               (None, ensure_user("hermes")),
               ("hermes", "curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash -s -- --non-interactive"),
               (None, RESTART_AGENTD)],
     "next": ["sudo -iu hermes hermes setup", "sudo -iu hermes hermes gateway install"]},
]
TOOL = {t["id"]: t for t in TOOLS}


def skill_cmd(req):
    """Perintah pasang skill resmi; None bila permintaan tidak sah."""
    system, ref, target = req.get("system"), req.get("ref"), req.get("target")
    if not isinstance(ref, str):
        return None
    if system == "openclaw" and OC_REF_RE.match(ref):
        if target == "global":
            where = "--global"
        elif isinstance(target, str) and AGENT_RE.match(target):
            where = "--agent " + shlex.quote(target)
        else:
            return None
        return ("openclaw", "openclaw skills install %s %s" % (shlex.quote(ref), where))
    if system == "hermes" and HM_REF_RE.match(ref):
        return ("hermes", "hermes skills install %s --yes" % shlex.quote(ref))
    return None


def plan(req):
    """Langkah untuk satu permintaan, atau None bila tidak sah. Dipakai juga oleh agentd."""
    if req.get("kind") == "tool" and req.get("tool") in TOOL:
        return TOOL[req["tool"]]["steps"]
    if req.get("kind") == "update" and req.get("tool") in TOOL:
        return TOOL[req["tool"]].get("update")
    if req.get("kind") == "skill":
        c = skill_cmd(req)
        return [c] if c else None
    return None


def run(job):
    if not JOB_RE.match(job):
        sys.exit("id pekerjaan tidak sah")
    with open(os.path.join(DIR, job + ".json")) as f:
        req = json.load(f)
    steps = plan(req)
    log = open(os.path.join(DIR, job + ".log"), "a", buffering=1, encoding="utf-8")

    def say(t):
        log.write(t + "\n")
        print(t, flush=True)
    if not steps:
        say("Permintaan tidak sah, tidak ada yang dijalankan.")
        rc = 2
    else:
        rc = 0
        end = time.time() + TIMEOUT
        env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
               "HOME": "/root", "LANG": "C.UTF-8"}
        for user, script in steps:
            say("$ " + ("(sebagai %s) " % user if user else "") + script)
            argv = ["runuser", "-l", user, "-c", script] if user else ["bash", "-c", script]
            p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=env, cwd="/")
            for line in p.stdout:
                say(line.decode("utf-8", "replace").rstrip()[:2000])
                if time.time() > end:
                    p.kill()
            rc = p.wait()
            if rc != 0:
                say("Langkah gagal (kode %d). Langkah berikutnya tidak dijalankan." % rc)
                break
    with open(os.path.join(DIR, job + ".result"), "w") as f:
        json.dump({"rc": rc, "ended": time.time()}, f)
    say("Selesai." if rc == 0 else "Gagal.")
    sys.exit(0 if rc == 0 else 1)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "run":
        run(sys.argv[2])
    else:
        sys.exit("pakai: installer.py run <id>")
