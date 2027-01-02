#!/bin/bash
# Dashboard Server · dibuat oleh Aboe-BZ32 (https://github.com/akhangga-trial/Dashboard-Server)
# Pasang Terminal Claude: ttyd yang membuka terminal biasa (bash dalam sesi tmux "term") milik user
# claude, hanya bisa dicapai lewat dashboard (soket Unix di /run/claude-term, folder root grup srvdash).
# Di terminal itu, "claude" memulai sesi Claude Code baru tanpa plugin Telegram (supaya tidak merebut
# bot dari sesi Telegram), dan "telegram" berpindah ke sesi tmux "telegram" yang sedang berjalan.
# Jalankan sekali sebagai root:  sudo bash claude-term-setup.sh
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Jalankan sebagai root." >&2; exit 1; }
SRC=$(cd "$(dirname "$0")" && pwd)
CU=${CLAUDE_USER:-claude}
id "$CU" >/dev/null
getent group srvdash >/dev/null

command -v ttyd >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y ttyd
command -v qrencode >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y qrencode

install -m 755 -o root -g root "$SRC/claude-term-user.py" /usr/local/sbin/claude-term-user

mkdir -p /usr/local/lib/claude-term
cat > /usr/local/lib/claude-term/shell <<'SHELL_END'
#!/bin/bash
# Dijalankan ttyd untuk tiap tab browser: semua tab berbagi satu sesi tmux "term".
export PATH="$HOME/.local/bin:$HOME/.bun/bin:$PATH"
cd "$HOME"
umask 022   # unit-nya memakai umask 0000 untuk soket ttyd; berkas di terminal tidak boleh ikut terbuka
exec tmux new-session -A -s term "bash --rcfile /usr/local/lib/claude-term/bashrc -i"
SHELL_END
cat > /usr/local/lib/claude-term/bashrc <<'RC_END'
[ -f ~/.bashrc ] && . ~/.bashrc
# Plugin Telegram hanya boleh hidup di sesi Telegram: bot Telegram hanya boleh punya satu penerima,
# dan sesi baru dengan plugin itu akan mengambil alih bot dari sesi Telegram.
claude() { command claude --settings '{"enabledPlugins":{"telegram@claude-plugins-official":false}}' "$@"; }
telegram() {
  if tmux has-session -t telegram 2>/dev/null; then tmux switch-client -t telegram
  else echo "Sesi tmux telegram tidak berjalan."; fi
}
printf '\nTerminal %s. Ketik:\n  claude     mulai sesi Claude Code baru (terpisah dari sesi Telegram)\n  telegram   lihat sesi Claude yang melayani Telegram (kembali: Ctrl-b lalu s, pilih term)\n\n' "$(hostname)"
RC_END
chmod 755 /usr/local/lib/claude-term/shell
chmod 644 /usr/local/lib/claude-term/bashrc

cat > /etc/systemd/system/claude-term.service <<EOF
[Unit]
Description=Terminal Claude: ttyd ke terminal user $CU (tmux "term"), hanya lewat dashboard
After=claude-telegram.service

[Service]
User=$CU
Group=$CU
# Folder soket milik $CU, grup srvdash, 0750: hanya $CU dan layanan web dashboard yang bisa
# mencapai soketnya. User agent lain (openclaw, hermes) tidak bisa.
RuntimeDirectory=claude-term
RuntimeDirectoryMode=0750
# ttyd membuat soketnya sendiri (claude:claude 0660); setelah ada, root memberi grup srvdash
# pada folder dan soket supaya layanan web dashboard bisa tersambung.
ExecStartPost=+/bin/sh -c 'for i in 1 2 3 4 5 6 7 8 9 10; do [ -S /run/claude-term/ttyd.sock ] && break; sleep 0.5; done; [ -S /run/claude-term/ttyd.sock ] && [ ! -L /run/claude-term/ttyd.sock ] || exit 1; chgrp -h srvdash /run/claude-term /run/claude-term/ttyd.sock'
UMask=0000
ExecStart=/usr/bin/ttyd -i /run/claude-term/ttyd.sock -b /claude-term -W -m 2 -P 20 \\
  -t "titleFixed=Terminal Claude" -t fontSize=14 -t disableLeaveAlert=true \\
  /usr/local/lib/claude-term/shell
Restart=always
RestartSec=5
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable claude-term
systemctl restart claude-term
sleep 2
systemctl is-active claude-term
ls -la /run/claude-term
echo
echo "Selesai. Sekarang daftarkan akun Anda:  claude-term-user add NAMA"
