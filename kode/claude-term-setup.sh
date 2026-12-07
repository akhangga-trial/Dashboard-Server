#!/bin/bash
# Dashboard Server · dibuat oleh Aboe-BZ32 (https://github.com/akhangga-trial/Dashboard-Server)
# Pasang Terminal Claude: ttyd yang tersambung ke sesi tmux "telegram" milik user claude,
# hanya bisa dicapai lewat dashboard (soket Unix di /run/claude-term, folder root grup srvdash).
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

cat > /etc/systemd/system/claude-term.service <<EOF
[Unit]
Description=Terminal Claude: ttyd ke sesi tmux "telegram" (user $CU), hanya lewat dashboard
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
ExecStartPost=+/bin/sh -c 'for i in 1 2 3 4 5 6 7 8 9 10; do [ -S /run/claude-term/ttyd.sock ] && break; sleep 0.5; done; chgrp srvdash /run/claude-term /run/claude-term/ttyd.sock'
UMask=0000
ExecStart=/usr/bin/ttyd -i /run/claude-term/ttyd.sock -b /claude-term -W -m 2 -P 20 \\
  -t "titleFixed=Terminal Claude" -t fontSize=14 -t disableLeaveAlert=true \\
  tmux attach -t telegram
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
