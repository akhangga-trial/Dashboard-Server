#!/usr/bin/env python3
# Dashboard Server · dibuat oleh Aboe-BZ32 (https://github.com/akhangga-trial/Dashboard-Server)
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

# Folder unduhan baru milik root untuk tiap langkah: nama tetap di /tmp bisa disiapkan lebih dulu oleh user lain.
TMPD = "T=$(mktemp -d) && trap 'rm -rf \"$T\"' EXIT && chmod 755 \"$T\" && "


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
     "steps": [(None, TMPD + "curl -fsSL https://deb.nodesource.com/setup_lts.x -o \"$T/setup.sh\" && "
                      "bash \"$T/setup.sh\" && " + APT % "nodejs")]},
    {"id": "ffmpeg", "name": "FFmpeg",
     "desc": "Olah audio dan video (memotong, mengubah format, render). Dipakai skill media.",
     "cmds": ["ffmpeg"], "ver": "ffmpeg -version | head -1",
     "steps": [(None, APT % "ffmpeg")]},
    {"id": "chrome", "name": "Google Chrome",
     "desc": "Browser untuk alat browser agent (membuka situs, mengisi formulir, tangkapan layar). Hanya untuk server amd64.",
     "cmds": ["google-chrome"], "ver": "google-chrome --version", "arch": "amd64", "needs": ["curl"],
     "steps": [(None, TMPD + "curl -fsSL -o \"$T/chrome.deb\" https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb && "
                      + APT % "\"$T/chrome.deb\"")]},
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
     "path": "/home/hermes/.local/bin/hermes", "ver_user": "hermes", "ver_file": "/home/hermes/.hermes/hermes-agent/install-stamp.json",
     "needs": [],
     "steps": [(None, APT % "git curl ca-certificates libatomic1 ripgrep ffmpeg xz-utils"),
               (None, ensure_user("hermes")),
               ("hermes", "curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash -s -- --non-interactive"),
               (None, RESTART_AGENTD)],
     "next": ["sudo -iu hermes hermes setup", "sudo -iu hermes hermes gateway install"]},

    # ---- Produksi konten ----
    {"id": "ytdlp", "name": "yt-dlp", "group": "konten",
     "desc": "Unduh video atau audio referensi beserta subtitle dari YouTube dan situs lain. Versi resmi terbaru (bukan paket Ubuntu yang cepat usang).",
     "cmds": ["yt-dlp"], "ver": "yt-dlp --version", "requires": ["python"], "needs": ["curl"],
     "steps": [(None, "curl -fsSL -o /usr/local/bin/yt-dlp.new https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp && "
                      "chmod 755 /usr/local/bin/yt-dlp.new && mv /usr/local/bin/yt-dlp.new /usr/local/bin/yt-dlp && yt-dlp --version")],
     "latest": "curl -fsSL https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest | jq -r .tag_name"},
    {"id": "whisper", "name": "whisper.cpp", "group": "konten",
     "desc": "Transkrip VO atau video menjadi teks dan subtitle (bahasa Indonesia juga), jalan di CPU. Dibangun dari sumber (5-15 menit) dengan model small (±470 MB). Perintah: whisper-cli -m /opt/whisper.cpp/models/ggml-small.bin -l id -f audio.wav",
     "cmds": ["whisper-cli"], "ver": "git -c safe.directory=/opt/whisper.cpp -C /opt/whisper.cpp describe --tags --always", "requires": ["dasar"],
     "steps": [(None, APT % "cmake"),
               (None, "rm -rf /opt/whisper.cpp && git clone --depth 1 https://github.com/ggml-org/whisper.cpp /opt/whisper.cpp && "
                      "cd /opt/whisper.cpp && cmake -B build -DCMAKE_BUILD_TYPE=Release -DWHISPER_BUILD_TESTS=OFF && "
                      "cmake --build build -j$(nproc) --config Release && "
                      "ln -sf /opt/whisper.cpp/build/bin/whisper-cli /usr/local/bin/whisper-cli"),
               (None, "cd /opt/whisper.cpp && sh ./models/download-ggml-model.sh small && chmod -R a+rX /opt/whisper.cpp")]},
    {"id": "magick", "name": "ImageMagick", "group": "konten",
     "desc": "Olah gambar massal: ubah ukuran, potong, beri teks, gabung untuk thumbnail.",
     "cmds": ["convert", "identify"], "ver": "convert -version | head -1",
     "steps": [(None, APT % "imagemagick")]},
    {"id": "fonts", "name": "Paket font", "group": "konten",
     "desc": "Noto (termasuk emoji), Inter, Montserrat, Roboto, Open Sans. Supaya teks di render Remotion, Chrome, dan thumbnail tidak berantakan.",
     "pkgs": ["fonts-noto-core", "fonts-noto-color-emoji", "fonts-inter", "fonts-montserrat", "fonts-roboto", "fonts-open-sans"],
     "ver": "echo $(fc-list : family | sort -u | wc -l) keluarga font",
     "steps": [(None, APT % "fontconfig fonts-noto-core fonts-noto-color-emoji fonts-inter fonts-montserrat fonts-roboto fonts-open-sans"
                + " && fc-cache -f")]},
    {"id": "mediainfo", "name": "MediaInfo", "group": "konten",
     "desc": "Cek isi berkas video dan audio: resolusi, fps, codec, durasi. Dipakai untuk QA sebelum tayang.",
     "cmds": ["mediainfo"], "ver": "mediainfo --version | tail -1",
     "steps": [(None, APT % "mediainfo")]},
    {"id": "sox", "name": "SoX", "group": "konten",
     "desc": "Olah audio: potong, normalisasi, hapus hening pada VO. Termasuk dukungan MP3.",
     "cmds": ["sox"], "ver": "sox --version",
     "steps": [(None, APT % "sox libsox-fmt-mp3")]},

    # ---- Data analis ----
    {"id": "duckdb", "name": "DuckDB", "group": "data",
     "desc": "Query SQL langsung ke CSV, Excel, JSON, dan Parquet besar tanpa server database. Cepat dan hemat RAM.",
     "cmds": ["duckdb"], "ver": "duckdb --version", "needs": ["curl", "unzip"],
     "steps": [(None, TMPD + "curl -fsSL -o \"$T/duckdb.zip\" https://github.com/duckdb/duckdb/releases/latest/download/duckdb_cli-linux-$(dpkg --print-architecture).zip && "
                      "unzip -o \"$T/duckdb.zip\" -d /usr/local/bin && chmod 755 /usr/local/bin/duckdb && duckdb --version")],
     "latest": "curl -fsSL https://api.github.com/repos/duckdb/duckdb/releases/latest | jq -r .tag_name | sed s/^v//"},
    {"id": "uv", "name": "uv", "group": "data",
     "desc": "Pengelola Python yang cepat: agent bisa membuat lingkungan terpisah per proyek tanpa mengotori Python sistem.",
     "cmds": ["uv"], "ver": "uv --version", "needs": ["curl"],
     "steps": [(None, "curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh && uv --version")],
     "latest": "curl -fsSL https://api.github.com/repos/astral-sh/uv/releases/latest | jq -r .tag_name"},
    {"id": "pydata", "name": "Paket data Python", "group": "data",
     "desc": "pandas, polars, matplotlib, seaborn, openpyxl, xlsxwriter, pyarrow, duckdb dalam satu lingkungan bersama di /opt/agent-data. Jalankan dengan perintah data-python.",
     "path": "/usr/local/bin/data-python", "requires": ["uv", "python"],
     "ver": "data-python -c \"import pandas,polars;print('pandas',pandas.__version__,'· polars',polars.__version__)\"",
     "steps": [(None, "uv venv --python /usr/bin/python3 /opt/agent-data && "
                      "VIRTUAL_ENV=/opt/agent-data uv pip install pandas polars matplotlib seaborn openpyxl xlsxwriter pyarrow duckdb && "
                      "ln -sf /opt/agent-data/bin/python /usr/local/bin/data-python && chmod -R a+rX /opt/agent-data")],
     "update": [(None, "VIRTUAL_ENV=/opt/agent-data uv pip install -U pandas polars matplotlib seaborn openpyxl xlsxwriter pyarrow duckdb && "
                       "chmod -R a+rX /opt/agent-data")]},
    {"id": "miller", "name": "Miller", "group": "data",
     "desc": "Bersihkan, saring, urutkan, dan ubah CSV/TSV/JSON dari terminal (perintah mlr).",
     "cmds": ["mlr"], "ver": "mlr --version",
     "steps": [(None, APT % "miller")]},
    {"id": "csvkit", "name": "csvkit", "group": "data",
     "desc": "Kumpulan alat CSV: ringkasan kolom (csvstat), tampilan tabel (csvlook), gabung, ubah ke JSON atau SQL.",
     "cmds": ["csvlook", "csvstat"], "ver": "csvlook --version",
     "steps": [(None, APT % "csvkit")]},

    # ---- Dokumen ----
    {"id": "libreoffice", "name": "LibreOffice", "group": "dokumen",
     "desc": "Tanpa tampilan (headless): ubah docx, xlsx, pptx ke PDF dan sebaliknya (soffice --headless --convert-to pdf). Sekitar 400 MB.",
     "cmds": ["soffice"], "ver": "soffice --version",
     "steps": [(None, APT % "libreoffice-writer-nogui libreoffice-calc-nogui libreoffice-impress-nogui")]},
    {"id": "pandoc", "name": "Pandoc", "group": "dokumen",
     "desc": "Ubah Markdown ke Word, HTML, EPUB, atau sebaliknya. Cocok untuk naskah, laporan, dan copy.",
     "cmds": ["pandoc"], "ver": "pandoc --version | head -1",
     "steps": [(None, APT % "pandoc")]},
    {"id": "poppler", "name": "Poppler", "group": "dokumen",
     "desc": "pdftotext, pdftoppm, pdfinfo, pdfunite: ambil teks dan gambar dari PDF, gabung PDF.",
     "cmds": ["pdftotext", "pdftoppm"], "ver": "pdftotext -v 2>&1 | head -1",
     "steps": [(None, APT % "poppler-utils")]},
    {"id": "tesseract", "name": "Tesseract OCR", "group": "dokumen",
     "desc": "Baca teks dari gambar dan hasil scan, dengan bahasa Indonesia dan Inggris.",
     "cmds": ["tesseract"], "ver": "tesseract --version 2>&1 | head -1",
     "steps": [(None, APT % "tesseract-ocr tesseract-ocr-ind tesseract-ocr-eng")]},

    # ---- Penghubung ----
    {"id": "rclone", "name": "rclone", "group": "penghubung",
     "desc": "Sinkron folder server dengan Google Drive dan penyimpanan lain. Pemasang resmi rclone. Login dilakukan di terminal.",
     "cmds": ["rclone"], "ver": "rclone version | head -1", "needs": ["curl", "unzip"],
     "steps": [(None, TMPD + "curl -fsSL https://rclone.org/install.sh -o \"$T/install.sh\" && "
                      "{ bash \"$T/install.sh\"; rc=$?; [ $rc -eq 0 ] || [ $rc -eq 3 ]; }")],
     "latest": "curl -fsSL https://downloads.rclone.org/version.txt | sed 's/.*v//'",
     "next": ["sudo -iu hermes rclone config"]},
    {"id": "gh", "name": "GitHub CLI", "group": "penghubung",
     "desc": "Agent bisa membaca dan mengelola repo, issue, dan PR GitHub. Dari repositori resmi GitHub. Login dilakukan di terminal.",
     "cmds": ["gh"], "ver": "gh --version | head -1", "needs": ["curl"],
     "steps": [(None, "install -d -m 0755 /etc/apt/keyrings && "
                      "curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /etc/apt/keyrings/githubcli-archive-keyring.gpg && "
                      "chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg && "
                      "echo \"deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] "
                      "https://cli.github.com/packages stable main\" > /etc/apt/sources.list.d/github-cli.list && " + APT % "gh")],
     "next": ["sudo -iu hermes gh auth login"]},
]
# Agent CLI tambahan (Pemasangan → Agent). Tiap agent punya user Linux sendiri, CLI-nya dipasang
# lewat npm di ~/.local user itu (bukan global milik root), dan bekerja di ~/kerja.
# agentd hanya boleh menulis ke home yang tercantum di ReadWritePaths unitnya, jadi pemasangan
# menambah drop-in untuk home user baru lalu menyalakan ulang agentd.
AGENT_CLI = {
    "codex": {"name": "Codex CLI", "main": "Codex", "user": "codex", "pkg": "@openai/codex", "bin": "codex",
              "prefix": "X", "icon": "🟢", "logins": ["oauth", "api"], "net": True,
              "desc": "Agent coding dari OpenAI. Login langganan ChatGPT (kode perangkat) atau API key OpenAI."},
    "gemini": {"name": "Gemini CLI", "main": "Gemini", "user": "gemini", "pkg": "@google/gemini-cli", "bin": "gemini",
               "prefix": "G", "icon": "✨", "logins": ["api"], "net": False,
               "desc": "Agent dari Google. Lewat dashboard hanya dengan API key Gemini (Google AI Studio)."},
    "opencode": {"name": "OpenCode", "main": "OpenCode", "user": "opencode", "pkg": "opencode-ai", "bin": "opencode",
                 "prefix": "O", "icon": "⌨️", "logins": ["free"], "net": False,
                 "desc": "Agent sumber terbuka. Bisa langsung dipakai dengan model gratis OpenCode Zen tanpa login."},
    # CLI resmi Google, dipasang dengan skrip resminya (memeriksa SHA-512) ke ~/.local/bin user itu.
    "antigravity": {"name": "Antigravity", "main": "Antigravity", "user": "antigravity", "bin": "agy",
                    "script": "https://antigravity.google/cli/install.sh", "prefix": "A", "icon": "🪐",
                    "logins": ["google"], "net": False,
                    "desc": "CLI resmi Google Antigravity (agy). Login akun Google lewat tautan, lalu tempel kodenya."},
}
AGENT_DROPIN = "/etc/systemd/system/server-dash-agentd.service.d"


def agent_bin(a):
    return "/home/%s/.local/bin/%s" % (a["user"], a["bin"])


for _id, _a in AGENT_CLI.items():
    if _a.get("pkg"):
        _npm = (_a["user"], "mkdir -p ~/kerja ~/.config && npm install -g --prefix ~/.local --no-fund --no-audit "
                "--loglevel=error %s" % _a["pkg"])
    else:
        _npm = (_a["user"], "mkdir -p ~/kerja ~/.config && curl -fsSL %s -o ~/.agent-install.sh && "
                "bash ~/.agent-install.sh; rc=$?; rm -f ~/.agent-install.sh; exit $rc" % _a["script"])
    TOOLS.append({
        "id": "agent-" + _id, "name": _a["name"], "group": "agent", "desc": _a["desc"],
        "path": agent_bin(_a), "requires": ["node"] if _a.get("pkg") else [], "needs": [] if _a.get("pkg") else ["curl"],
        # versi dibaca SEBAGAI user agent: biner di home agent tidak pernah dijalankan sebagai root
        "ver": "%s --version 2>/dev/null | grep -Eo '[0-9]+\\.[0-9]+\\.[0-9]+' | head -1" % agent_bin(_a), "ver_user": _a["user"],
        "latest": "npm view %s version" % _a["pkg"] if _a.get("pkg") else "",
        "steps": [(None, ensure_user(_a["user"])), _npm,
                  (None, "install -d -m 0755 %s && printf '[Service]\\nReadWritePaths=-/home/%s\\n' > %s/agent-%s.conf && "
                         "systemctl daemon-reload" % (AGENT_DROPIN, _a["user"], AGENT_DROPIN, _a["user"])),
                  (None, RESTART_AGENTD)],
        "update": [_npm] if _a.get("pkg") else []})  # agy memperbarui dirinya sendiri

# Alat lama tanpa kelompok masuk "Dasar dan agent", kecuali FFmpeg (produksi konten).
GROUPS = [("dasar", "Dasar dan agent"), ("konten", "Produksi konten"), ("data", "Data analis"),
          ("dokumen", "Dokumen"), ("penghubung", "Penghubung")]
for _t in TOOLS:
    _t.setdefault("group", "konten" if _t["id"] == "ffmpeg" else "dasar")
# Pembaruan alat yang dipasang dari rilis terbaru = menjalankan langkah pasangnya lagi.
for _t in TOOLS:
    if _t.get("latest") and "update" not in _t:
        _t["update"] = _t["steps"]
TOOL = {t["id"]: t for t in TOOLS}


# Plugin Hermes yang dipasang dari menu Koneksi. Nama katalog Hermes = versi tersemat
# (commit di plugin-catalog/<nama>.yaml), jadi tidak mengambil kode terbaru begitu saja.
# antigravity-oauth TIDAK RESMI: login akun Google lewat CLI Antigravity (agy) untuk
# model Gemini. Pemakaian seperti ini melanggar ketentuan Google; dashboard meminta
# pemilik menyetujui peringatannya sebelum memasang.
HM_PLUGINS = {
    "antigravity-oauth": {
        "name": "plugin OAuth Gemini (antigravity-oauth, tidak resmi)",
        "install": [("hermes", "hermes plugins install antigravity-oauth --enable --yes-deps")],
        "remove": [("hermes", "hermes plugins remove antigravity-oauth")],
    },
}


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


# Perbarui dashboard dari repo git yang dicatat install.sh (/etc/server-dash/repo): ambil commit terbaru
# cabang yang sama (hanya maju lurus, tanpa menimpa perubahan lokal), pasang dengan install.sh, lalu
# periksa layanannya. Bila gagal, kembali ke commit lama dan pasang ulang versi lama.
DASH_UPDATE = r"""set -uo pipefail
R=$(head -n1 /etc/server-dash/repo 2>/dev/null) || { echo "Lokasi repo dashboard tidak tercatat."; exit 1; }
cd "$R" || exit 1
[ -d .git ] || { echo "Folder $R bukan repo git."; exit 1; }
P=$(pwd -P)/.git
while :; do
  [ "$(stat -c %u "$P")" = 0 ] && [ $(( 0$(stat -c %a "$P") & 022 )) = 0 ] || { echo "$P bukan milik root atau bisa ditulis user lain; perbarui manual."; exit 1; }
  [ "$P" = / ] && break; P=$(dirname "$P")
done
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "Ada perubahan lokal di $R. Simpan atau buang dulu (git status), lalu ulangi."; exit 1
fi
OLD=$(git rev-parse HEAD); BR=$(git rev-parse --abbrev-ref HEAD)
echo "Versi terpasang: $(git log -1 --format='%h %s' HEAD)"
git fetch -q origin "$BR" || { echo "Gagal mengambil pembaruan dari $(git remote get-url origin)."; exit 1; }
NEW=$(git rev-parse FETCH_HEAD)
if [ "$OLD" = "$NEW" ]; then echo "Sudah versi terbaru."; exit 0; fi
echo "Perubahan:"; git log --format='  %h %s' "$OLD..$NEW" | head -60
git merge -q --ff-only "$NEW" || { echo "Riwayat repo bercabang dari GitHub; perbarui manual."; exit 1; }
echo "Memasang $(git rev-parse --short HEAD). Layanan web dimulai ulang, login lagi setelah selesai."
if bash kode/install.sh; then
  sleep 5
  if systemctl is-active -q server-dash-agentd server-dash-web; then echo "Diperbarui ke $(git log -1 --format='%h %s')."; exit 0; fi
fi
echo "Pembaruan gagal; memulihkan versi sebelumnya ($(git rev-parse --short "$OLD"))."
git reset -q --hard "$OLD" && bash kode/install.sh
exit 1
"""


def plan(req):
    """Langkah untuk satu permintaan, atau None bila tidak sah. Dipakai juga oleh agentd."""
    if req.get("kind") == "tool" and req.get("tool") in TOOL:
        return TOOL[req["tool"]]["steps"]
    if req.get("kind") == "update" and req.get("tool") in TOOL:
        return TOOL[req["tool"]].get("update")
    if req.get("kind") == "dashboard":
        return [(None, DASH_UPDATE)]
    if req.get("kind") == "skill":
        c = skill_cmd(req)
        return [c] if c else None
    if req.get("kind") == "plugin" and req.get("plugin") in HM_PLUGINS and req.get("action") in ("install", "remove"):
        return HM_PLUGINS[req["plugin"]][req["action"]]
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
