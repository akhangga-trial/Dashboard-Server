#!/bin/bash
# Dashboard Server · dibuat oleh Aboe-BZ32 (https://github.com/akhangga-trial/Dashboard-Server)
# Pasang Terminal SSH: ttyd yang membuka "login as:" lalu ssh ke server ini sendiri (127.0.0.1),
# jadi Anda masuk sebagai user mana pun yang boleh SSH, dengan password user itu.
# Hanya bisa dicapai lewat dashboard (soket Unix di /run/ssh-term, folder bergrup srvdash).
# ttyd berjalan sebagai user sementara (DynamicUser) tanpa hak apa pun; haknya datang dari login SSH.
# Jalankan sekali sebagai root:  sudo bash ssh-term-setup.sh
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Jalankan sebagai root." >&2; exit 1; }
getent group srvdash >/dev/null

command -v ttyd >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y ttyd
command -v ssh >/dev/null || DEBIAN_FRONTEND=noninteractive apt-get install -y openssh-client
systemctl is-active --quiet ssh || systemctl is-active --quiet sshd || {
  echo "Layanan SSH server tidak berjalan. Pasang dulu: apt-get install openssh-server" >&2; exit 1; }

mkdir -p /usr/local/lib/ssh-term
# Kunci host server ini sendiri, supaya ssh tidak perlu bertanya "yes/no" dan tidak menulis ke HOME.
: > /usr/local/lib/ssh-term/known_hosts
for f in /etc/ssh/ssh_host_*_key.pub; do
  [ -f "$f" ] && echo "127.0.0.1 $(cut -d' ' -f1,2 "$f")" >> /usr/local/lib/ssh-term/known_hosts
done
[ -s /usr/local/lib/ssh-term/known_hosts ] || { echo "Kunci host SSH tidak ditemukan di /etc/ssh." >&2; exit 1; }
chmod 644 /usr/local/lib/ssh-term/known_hosts

cat > /usr/local/lib/ssh-term/login <<'LOGIN_END'
#!/bin/bash
# Dijalankan ttyd untuk tiap tab browser: tiap tab punya sambungan SSH sendiri.
echo "Terminal SSH ke $(hostname)"
for i in 1 2 3; do
  read -r -p "login as: " u || exit 0
  if [[ $u =~ ^[a-z_][a-z0-9_-]{0,31}$ ]]; then
    exec ssh -F /dev/null -o UserKnownHostsFile=/usr/local/lib/ssh-term/known_hosts \
      -o StrictHostKeyChecking=yes -o PubkeyAuthentication=no -o LogLevel=ERROR \
      -o ServerAliveInterval=30 -l "$u" 127.0.0.1
  fi
  echo "Nama user tidak sah."
done
LOGIN_END
chmod 755 /usr/local/lib/ssh-term/login

cat > /etc/systemd/system/ssh-term.service <<'EOF'
[Unit]
Description=Terminal SSH: ttyd ke login SSH server ini, hanya lewat dashboard
After=network.target ssh.service

[Service]
DynamicUser=yes
# Folder soket bergrup srvdash, 0750: hanya layanan web dashboard yang bisa mencapai soketnya.
RuntimeDirectory=ssh-term
RuntimeDirectoryMode=0750
ExecStartPost=+/bin/sh -c 'for i in 1 2 3 4 5 6 7 8 9 10; do [ -S /run/ssh-term/ttyd.sock ] && break; sleep 0.5; done; [ -S /run/ssh-term/ttyd.sock ] && [ ! -L /run/ssh-term/ttyd.sock ] || exit 1; chgrp -h srvdash /run/ssh-term /run/ssh-term/ttyd.sock'
UMask=0000
ExecStart=/usr/bin/ttyd -i /run/ssh-term/ttyd.sock -b /ssh-term -W -m 4 -P 20 \
  -t "titleFixed=Terminal SSH" -t fontSize=14 -t disableLeaveAlert=true \
  /usr/local/lib/ssh-term/login
Restart=always
RestartSec=5
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable ssh-term
systemctl restart ssh-term
sleep 2
systemctl is-active ssh-term
ls -la /run/ssh-term
echo
if sshd -T 2>/dev/null | grep -qi '^permitrootlogin yes'; then
  echo "Catatan: SSH masih mengizinkan login root dengan password. Lebih aman dimatikan:"
  echo "  echo 'PermitRootLogin prohibit-password' > /etc/ssh/sshd_config.d/10-no-root-pass.conf && systemctl reload ssh"
  echo "  (pastikan dulu Anda punya user biasa dengan sudo)"
fi
echo "Selesai. Buka menu Terminal SSH di dashboard."
