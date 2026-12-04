# Panduan pemasangan

Panduan ini memasang dashboard ke server Linux Anda sendiri. Hasilnya: halaman web HTTPS
dengan login password dan kode dari aplikasi autentikator di HP, berisi status server, panel
kendali agent [OpenClaw](https://openclaw.ai) dan [Hermes Agent](https://github.com/NousResearch/hermes-agent),
dan halaman **Pemasangan** untuk memasang alat server dan skill agent dengan satu tombol.

Waktu yang dibutuhkan: sekitar 15 menit untuk dashboard, ditambah waktu penyiapan OpenClaw dan Hermes.

---

## 1. Yang dibutuhkan

| Kebutuhan | Keterangan |
| --- | --- |
| Server | Ubuntu 24.04 (yang sudah diuji), arsitektur amd64. Debian dan Ubuntu lain kemungkinan jalan, belum diuji. |
| Akses | Login `root` atau `sudo` lewat SSH. |
| Bawaan sistem | `python3`, `openssl`, `systemd`, `git`. Sudah ada di Ubuntu standar; `git` bisa dipasang dengan `apt install git`. |
| HP | Aplikasi autentikator (Google Authenticator, Aegis, 2FAS, dan sejenisnya). |
| Agent (opsional) | OpenClaw dan/atau Hermes. Belum punya? Pasang nanti dari halaman **Pemasangan** (langkah 6). |

Dashboard tetap berguna tanpa agent: halaman **Server** dan **Pemasangan** jalan sendiri. Halaman
lain menampilkan pesan bahwa agent belum terpasang.

### Susunan yang diharapkan dashboard

Dashboard mengandalkan susunan berikut. Halaman **Pemasangan** menyiapkannya untuk Anda; kalau
memasang sendiri, ikuti susunan yang sama.

| Bagian | Susunan |
| --- | --- |
| OpenClaw | User Linux `openclaw`, perintah `openclaw` dari `npm install -g openclaw@latest`, gateway berjalan sebagai layanan user `openclaw-gateway.service` di port 18789. |
| Hermes | User Linux `hermes`, perintah di `/home/hermes/.local/bin/hermes` (pemasang resmi), gateway sebagai layanan user `hermes-gateway.service`, dan Dashboard Hermes `hermes-dashboard.service` di `127.0.0.1:9119` (langkah 7). |
| Linger | `loginctl enable-linger openclaw` dan `loginctl enable-linger hermes`, supaya layanan user tetap hidup tanpa ada yang login. |

---

## 2. Ambil kode

Jalankan di server sebagai root:

```bash
cd /root
git clone https://github.com/akhangga-trial/Dashboard-Server.git
cd Dashboard-Server/kode
```

## 3. Isi `server.conf`

```bash
cp server.conf.example server.conf
nano server.conf
```

| Isian | Arti | Contoh |
| --- | --- | --- |
| `CERT_SAN` | Alamat server yang dimuat sertifikat HTTPS. Isi IP publik dan/atau IP LAN server. Untuk nama domain pakai `DNS:`. | `IP:203.0.113.10,IP:192.168.1.10` atau `DNS:dash.contoh.id` |
| `SSH_2FA` | Perintah yang ditampilkan di halaman Agent untuk memasang kode HP. Sesuaikan dengan cara Anda masuk SSH. | `ssh -t root@203.0.113.10 server-dash-2fa` |

`server.conf` tidak masuk git, jadi alamat server Anda tidak ikut terunggah kalau Anda menyimpan
salinan repo sendiri.

## 4. Pasang

```bash
bash install.sh
```

Pemasang membuat user sistem `srvdash`, menyalin kode ke `/opt/server-dash`, membuat sertifikat HTTPS
buatan sendiri di `/etc/server-dash`, dan menyalakan tiga layanan:

| Layanan | Peran | Hak |
| --- | --- | --- |
| `server-dash-web` | Halaman web HTTPS di port 8443, login. | User `srvdash`, dikurung (`ProtectSystem=strict`, `ProtectHome`). |
| `server-dash-agentd` | Kendali agent: baca/tulis berkas aturan, chat, model, sesi, tugas terjadwal. Hanya menerima perintah dari layanan web lewat soket lokal. | Root, dikurung (`ProtectSystem=strict`); berkas agent ditulis sebagai user pemilik agent. |
| `server-dash-collector` | Mengumpulkan angka CPU, memori, disk, layanan. | Hanya membaca. |
| `server-dash-install@` | Dinyalakan per pemasangan dari halaman Pemasangan. Hanya menjalankan resep tetap di `installer.py`. | Root, tanpa kurungan (apt dan npm menulis ke `/usr` dan `/etc`). |

Di akhir harus tampil `active` tiga kali. Pemasang aman dijalankan ulang: password, kode HP, dan
sertifikat yang sudah ada tidak diubah.

## 5. Password, kode HP, dan firewall

```bash
server-dash-passwd     # buat password login
server-dash-2fa        # tampilkan kode QR, pindai dengan aplikasi autentikator
ufw allow 8443/tcp     # bila memakai ufw
```

Buka `https://<alamat-server>:8443`. Browser memperingatkan sertifikat buatan sendiri; itu wajar.
Periksa alamatnya, lalu lanjutkan. Masuk dengan password dan kode 6 angka dari HP.

Halaman **Agent**, **Pemasangan**, dan halaman kendali lain hanya terbuka bila login memakai kode HP.
Login password saja hanya melihat halaman Server.

Akses dari luar jaringan tanpa membuka port: pakai terowongan SSH.

```bash
ssh -N -L 8443:127.0.0.1:8443 root@<alamat-server>
# lalu buka https://localhost:8443 di PC Anda
```

## 6. Pasang alat dan agent dari halaman Pemasangan

Menu **Pemasangan** memeriksa apa yang sudah ada di server dan memberi tombol **Pasang** untuk yang
belum. Urutan yang disarankan:

1. **Alat dasar** (git, curl, jq, ripgrep, unzip, build-essential)
2. **Python 3** (pip dan venv)
3. **Node.js (LTS)**, wajib untuk OpenClaw
4. **FFmpeg** dan browser (**Google Chrome** untuk amd64, atau **Firefox**), bila agent perlu mengolah media atau membuka situs
5. **OpenClaw** dan/atau **Hermes Agent**

Tiap tombol meminta konfirmasi (tekan dua kali). Keluaran pemasangan tampil langsung di bagian
**Pemasangan terakhir**. Hanya satu pemasangan berjalan dalam satu waktu, dengan batas 1 jam.

OpenClaw yang sudah terpasang punya tombol **Perbarui**. Tombol Perbarui di OpenClaw Control
sendiri gagal (`EACCES`), karena berjalan sebagai user `openclaw`, sedangkan paket npm global
milik root. Tombol di dashboard memperbarui paketnya sebagai root, lalu menjalankan
`openclaw update repair`, `openclaw doctor --fix --non-interactive`, dan menyalakan gateway lagi
sebagai user `openclaw`. Agent berhenti menjawab beberapa menit selama pembaruan.

Alat lain diperbarui di terminal: `sudo apt upgrade`, `sudo -iu hermes hermes update`.

### Penyiapan awal agent (sekali, di terminal)

Pemasang tidak meminta kunci API atau login akun; itu dimasukkan sendiri di terminal server, tidak
lewat browser.

**OpenClaw:**

```bash
sudo -iu openclaw openclaw onboard --install-daemon
```

**Hermes:**

```bash
sudo -iu hermes hermes setup
sudo -iu hermes hermes gateway install
```

Setelah itu, muat ulang halaman Agent di dashboard.

### Skill agent

Bagian **Skill agent** di halaman Pemasangan mencari skill di registry resmi:

- OpenClaw: [ClawHub](https://clawhub.ai), dipasang untuk semua agent OpenClaw atau satu agent saja.
- Hermes: skills.sh, GitHub, ClawHub, dan registry lain yang dikenal Hermes.

Skill buatan pihak lain bisa berisi instruksi dan skrip yang ikut dijalankan agent. Pasang hanya dari
pembuat yang Anda percayai, dan buka tautan **Lihat** untuk membaca isinya dulu. Pemindai keamanan
bawaan OpenClaw dan Hermes tetap berlaku; skill yang mereka blokir tidak dipaksa masuk. Nyala/mati
skill yang sudah terpasang diatur di halaman **Skills & kanal**.

## 7. Tombol Dashboard Hermes dan OpenClaw Control (opsional)

Dashboard ini bisa membuka dashboard bawaan kedua agent di alamat yang sama (`/hermes/` dan
`/openclaw/`), tetap di balik login kode HP. Halaman Sesi, Tugas terjadwal, dan Log untuk Hermes juga
memakai Dashboard Hermes.

**Dashboard Hermes** di `127.0.0.1:9119` sebagai layanan user `hermes`:

```bash
install -d -o hermes -g hermes /home/hermes/.config/systemd/user
cat > /home/hermes/.config/systemd/user/hermes-dashboard.service <<'EOF'
[Unit]
Description=Hermes Agent Dashboard (hanya 127.0.0.1:9119)
After=network-online.target

[Service]
ExecStart=/home/hermes/.local/bin/hermes dashboard --host 127.0.0.1 --port 9119 --no-open
WorkingDirectory=/home/hermes/.hermes
Environment=HERMES_HOME=/home/hermes/.hermes
Restart=on-failure
RestartSec=10
MemoryMax=1G

[Install]
WantedBy=default.target
EOF
chown hermes:hermes /home/hermes/.config/systemd/user/hermes-dashboard.service
sudo -iu hermes env XDG_RUNTIME_DIR=/run/user/$(id -u hermes) systemctl --user daemon-reload
sudo -iu hermes env XDG_RUNTIME_DIR=/run/user/$(id -u hermes) systemctl --user enable --now hermes-dashboard
```

Dashboard Hermes tidak punya login untuk alamat `127.0.0.1`. Supaya program lain di server (termasuk
agent OpenClaw) tidak bisa membukanya, batasi port 9119 untuk root, `hermes`, dan `srvdash`. Dengan ufw,
tambahkan baris ini di `/etc/ufw/before.rules` sebelum baris `COMMIT` terakhir, lalu `ufw reload`:

```
-A ufw-before-output -o lo -p tcp --dport 9119 -m owner --uid-owner 0 -j ACCEPT
-A ufw-before-output -o lo -p tcp --dport 9119 -m owner --uid-owner hermes -j ACCEPT
-A ufw-before-output -o lo -p tcp --dport 9119 -m owner --uid-owner srvdash -j ACCEPT
-A ufw-before-output -o lo -p tcp --dport 9119 -j REJECT --reject-with tcp-reset
```

**OpenClaw Control** di `/openclaw/`:

```bash
echo '{"gateway":{"controlUi":{"basePath":"/openclaw"}}}' | sudo -iu openclaw openclaw config patch --stdin
sudo -iu openclaw env XDG_RUNTIME_DIR=/run/user/$(id -u openclaw) systemctl --user restart openclaw-gateway
```

Lalu tekan **Sambungkan browser** di menu samping sekali per browser. Dashboard membuat tautan login
sekali pakai; token gateway tidak pernah dikirim ke browser.

## 8. Memperbarui dashboard

```bash
cd /root/Dashboard-Server
git pull
bash kode/install.sh
```

Pasang selalu lewat `install.sh`. Jangan menyalin `index.html` langsung ke `/opt/server-dash`: berkas
itu berisi tanda `__SSH_2FA__` yang diisi pemasang dari `server.conf`. Layanan web dinyalakan ulang,
jadi Anda perlu login lagi.

## 9. Menyesuaikan nama

Kode ini berasal dari satu server tertentu, jadi beberapa nama masih tertulis langsung:

| Di mana | Yang diubah |
| --- | --- |
| `kode/agentd.py`, `HERMES_DEFAULT_NAME` | Nama tampilan agent Hermes utama (bawaan `Flash`). |
| `kode/index.html`, `<title>` dan `class="brand"` | Judul "Dashboard Server" di tab browser dan menu samping (juga di `kode/login.html`). |
| `kode/index.html`, teks keterangan halaman Sesi, Tugas terjadwal, Skills, dan Pekerjaan & rem | Nama agent contoh (Himura, Riset, Ali, Flash). |

Setelah mengubah, jalankan ulang `bash kode/install.sh`.

## 10. Keamanan, ringkas

- Login: password (disimpan sebagai hash PBKDF2-SHA256) dan kode autentikator. Percobaan login gagal berulang dikunci sementara.
- Semua tindakan yang mengubah sesuatu hanya terbuka untuk login dengan kode HP, dan permintaan dari situs lain ditolak.
- `agentd` berjalan sebagai root tetapi dikurung `ProtectSystem=strict` dan hanya menjalankan daftar perintah tetap. Berkas agent ditulis sebagai user pemilik agent, dan versi lamanya disimpan.
- Halaman Pemasangan tidak menerima perintah bebas dari browser. Ia hanya menjalankan resep di `installer.py` atau perintah pasang skill resmi, dengan nama skill yang diperiksa ketat.
- Sertifikat HTTPS buatan sendiri. Kalau dashboard dibuka ke internet, pertimbangkan membatasi port 8443 untuk IP tertentu atau memakai terowongan SSH saja.
- Jangan menaruh password, token, atau kunci API di `server.conf` atau di repo.

## 11. Masalah yang sering muncul

| Gejala | Penyebab dan jalan keluar |
| --- | --- |
| Halaman tidak terbuka | Cek `systemctl status server-dash-web` dan firewall (`ufw status`). |
| Halaman Agent meminta kode HP | Jalankan `server-dash-2fa`, lalu keluar dan masuk lagi. |
| Daftar agent kosong | OpenClaw/Hermes belum terpasang atau belum disiapkan (langkah 6). Kunjungan pertama setelah layanan dinyalakan bisa butuh sekitar 15 detik. |
| Pemasangan "Terhenti" | Lihat log di halaman Pemasangan, atau `journalctl -u 'server-dash-install@*' -n 100`. |
| "Dashboard Hermes tidak menjawab" | Layanan `hermes-dashboard` milik user `hermes` mati (langkah 7). |
| Log dashboard | `journalctl -u server-dash-web -u server-dash-agentd -n 100` |

## 12. Mencopot

Tidak menyentuh agent maupun alat yang sudah dipasang.

```bash
systemctl disable --now server-dash-web server-dash-agentd server-dash-collector
rm /etc/systemd/system/server-dash-*.service
systemctl daemon-reload
rm -rf /opt/server-dash /etc/server-dash /var/lib/server-dash
rm /usr/local/sbin/server-dash-passwd /usr/local/sbin/server-dash-2fa
ufw delete allow 8443/tcp
userdel srvdash
```

Bagian kartu peran yang sudah tertulis di berkas aturan agent tetap ada. Untuk menghapusnya, kosongkan
kartu dari dashboard sebelum mencopot, atau hapus teks di antara dua penanda `KARTU-PERAN`.
