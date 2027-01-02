#!/bin/bash
# Dashboard Server · dibuat oleh Aboe-BZ32 (https://github.com/akhangga-trial/Dashboard-Server)
# Pemasang dashboard server. Jalankan sebagai root dari folder berisi berkasnya.
# Aman dijalankan ulang: password, kode HP, dan sertifikat yang sudah ada tidak diubah.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
# Nilai khusus server ada di server.conf (tidak masuk git). Contoh: server.conf.example.
[ -f "$SRC/server.conf" ] || { echo "server.conf belum ada; salin dari server.conf.example" >&2; exit 1; }
. "$SRC/server.conf"
: "${CERT_SAN:?isi CERT_SAN di server.conf}" "${SSH_2FA:?isi SSH_2FA di server.conf}"

id srvdash >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin srvdash
command -v qrencode >/dev/null 2>&1 || { apt-get update -q >/dev/null; DEBIAN_FRONTEND=noninteractive apt-get install -y -q qrencode >/dev/null; }

install -d -o root -g root -m 755 /opt/server-dash
install -d -o root -g srvdash -m 750 /etc/server-dash
install -d -o root -g root -m 700 /var/lib/server-dash
install -d -o root -g root -m 700 /var/lib/server-dash/install
# Papan Tugas: lampiran (dibaca layanan web) dan tempat unggahan sementara (ditulis layanan web).
install -d -o root -g srvdash -m 750 /var/lib/server-dash-papan /var/lib/server-dash-papan/files
install -d -o srvdash -g srvdash -m 700 /var/lib/server-dash-papan/upload
install -o root -g root -m 644 "$SRC/collector.py" "$SRC/web.py" "$SRC/agentd.py" "$SRC/fileop.py" "$SRC/installer.py" \
  "$SRC/papan.py" "$SRC/sambung.py" "$SRC/login.html" /opt/server-dash/
# Perintah `papan` untuk agent (lihat papan-cli.py).
install -o root -g root -m 755 "$SRC/papan-cli.py" /usr/local/bin/papan
# Pemberitahuan Papan Tugas: chat Telegram pemilik (untuk bot OpenClaw) dan alamat dashboard.
umask 077
{ echo "SD_TG_CHAT=${TG_CHAT:-}"; echo "SD_URL=${DASH_URL:-}"; echo "SD_OWNER_NAME=${OWNER_NAME:-Pemilik}"; } > /etc/server-dash/agentd.env
umask 022
# Perintah pemasangan kode HP yang ditampilkan di tab Agent.
python3 - "$SRC/index.html" /opt/server-dash/index.html "$SSH_2FA" <<'PY'
import sys
s = open(sys.argv[1], encoding="utf-8").read().replace("__SSH_2FA__", sys.argv[3])
open(sys.argv[2], "w", encoding="utf-8").write(s)
PY
chmod 644 /opt/server-dash/index.html
install -o root -g root -m 755 "$SRC/setpass.py" /usr/local/sbin/server-dash-passwd
install -o root -g root -m 755 "$SRC/set2fa.py" /usr/local/sbin/server-dash-2fa

if [ ! -f /etc/server-dash/key.pem ]; then
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 \
    -subj "/CN=hermes-dashboard" \
    -addext "subjectAltName=$CERT_SAN" \
    -keyout /etc/server-dash/key.pem -out /etc/server-dash/cert.pem 2>/dev/null
  chown root:srvdash /etc/server-dash/key.pem /etc/server-dash/cert.pem
  chmod 640 /etc/server-dash/key.pem
  chmod 644 /etc/server-dash/cert.pem
fi

cat > /etc/systemd/system/server-dash-collector.service <<'EOF'
[Unit]
Description=Server dashboard - pengumpul data (hanya membaca)
After=network.target

[Service]
User=root
Group=srvdash
UMask=0027
RuntimeDirectory=server-dash
RuntimeDirectoryMode=0750
ExecStart=/usr/bin/python3 /opt/server-dash/collector.py
Restart=always
RestartSec=5
Nice=10
MemoryMax=64M
NoNewPrivileges=yes
ProtectHome=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/server-dash-agentd.service <<'EOF'
[Unit]
Description=Server dashboard - kendali agent (baca/tulis berkas aturan agent)
After=network.target

[Service]
User=root
Group=srvdash
RuntimeDirectory=server-dash-ctl
# 0751: agent boleh mencapai papan.sock (soket kendali ctl.sock tetap hanya root:srvdash).
RuntimeDirectoryMode=0751
EnvironmentFile=-/etc/server-dash/agentd.env
ExecStart=/usr/bin/python3 /opt/server-dash/agentd.py
Restart=always
RestartSec=5
MemoryMax=512M
# Proses agent yang menghabiskan memori dihentikan sendiri, layanan ini tetap jalan.
OOMPolicy=continue
PrivateTmp=yes
ProtectSystem=strict
ReadWritePaths=-/home/openclaw -/home/hermes /var/lib/server-dash /var/lib/server-dash-papan

[Install]
WantedBy=multi-user.target
EOF

# Pemasang alat dan skill. Dinyalakan agentd per pekerjaan; tidak dikurung ProtectSystem
# karena apt dan npm menulis ke /usr dan /etc. Hanya menjalankan resep di installer.py.
cat > /etc/systemd/system/server-dash-install@.service <<'EOF'
[Unit]
Description=Server dashboard - pemasang alat dan skill (%i)

[Service]
Type=exec
ExecStart=/usr/bin/python3 /opt/server-dash/installer.py run %i
RuntimeMaxSec=3600
Nice=5
EOF

cat > /etc/systemd/system/server-dash-web.service <<'EOF'
[Unit]
Description=Server dashboard - halaman web HTTPS port 8443
After=network.target server-dash-collector.service server-dash-agentd.service

[Service]
User=srvdash
Group=srvdash
ExecStart=/usr/bin/python3 /opt/server-dash/web.py
Restart=always
RestartSec=3
MemoryMax=128M
TasksMax=128
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ReadWritePaths=/var/lib/server-dash-papan/upload

[Install]
WantedBy=multi-user.target
EOF

# Catat folder repo supaya dashboard bisa memperbarui dirinya (Pemasangan > Dashboard). Hanya repo git
# milik root yang dicatat; dashboard yang dipasang dari salinan biasa diperbarui manual.
REPO="$(cd "$SRC/.." && pwd)"
if [ -d "$REPO/.git" ] && [ "$(stat -c %u "$REPO/.git")" = 0 ]; then
  printf '%s\n' "$REPO" > /etc/server-dash/repo.tmp && chmod 644 /etc/server-dash/repo.tmp && mv /etc/server-dash/repo.tmp /etc/server-dash/repo
else
  rm -f /etc/server-dash/repo
fi

systemctl daemon-reload
systemctl enable server-dash-collector.service server-dash-agentd.service server-dash-web.service >/dev/null 2>&1
systemctl restart server-dash-agentd.service server-dash-web.service
systemctl is-active server-dash-collector.service >/dev/null || systemctl restart server-dash-collector.service
sleep 3
systemctl is-active server-dash-collector.service server-dash-agentd.service server-dash-web.service
