# Panduan pemasangan

Panduan ini memasang dashboard ke server Linux Anda sendiri. Hasilnya: halaman web HTTPS
dengan login password dan kode dari aplikasi autentikator di HP, berisi status server, panel
kendali agent [OpenClaw](https://openclaw.ai) dan [Hermes Agent](https://github.com/NousResearch/hermes-agent),
halaman **Pemasangan** untuk memasang alat server, agent, dan skill agent dengan satu tombol, serta
**Papan Tugas** bersama untuk pemilik dan agent.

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

### Agent CLI (Codex, Gemini CLI, OpenCode, Antigravity)

Bagian **Agent** di halaman Pemasangan juga memasang agent baris perintah. Tiap agent mendapat user Linux
sendiri (misalnya `codex`), folder kerja `~/kerja`, dan izin baca-tulis terbatas di folder rumahnya.

Penyiapannya memakai wizard enam langkah:

1. **Pasang.** Codex, Gemini CLI, dan OpenCode lewat npm sebagai user agent; Antigravity lewat skrip resmi.
2. **Login.**
   - Codex: login akun lewat kode perangkat, atau API key.
   - Gemini CLI: API key, disimpan di `~/.config/papan-agent.env` dengan izin 600.
   - Antigravity: login Google. Buka tautan yang tampil, lalu tempel kodenya dalam 60 detik.
   - OpenCode: tidak perlu login, karena ada model gratis.
3. **Peran.** Ditulis ke `PERAN.md`, `AGENTS.md`, dan `GEMINI.md` di folder kerja.
4. **Ruang kerja.** Ruang sendiri di Papan Tugas, dengan awalan X, G, O, atau A.
5. **Izin.** Hanya mengubah berkas di folder kerja, atau bebas penuh; lalu akses internet nyala atau mati; lalu model.
6. **Uji.** Satu perintah percobaan.

Agent yang terpasang muncul di tab **Agent**, bagian "Agent lain". Tiket baru di ruang kerjanya
dijalankan sebagai satu perintah sekali jalan, dan jawabannya ditulis sebagai catatan di tiket.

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

## 8. Papan Tugas

Papan Tugas berjalan di dalam `agentd`. Ia ikut terpasang dengan `install.sh`, bersama perintah `papan` untuk agent.
Pemberitahuan ke pemilik dikirim lewat Telegram. Isi `TG_CHAT` di `server.conf`, juga `DASH_URL` dan
`OWNER_NAME` kalau perlu, lalu jalankan ulang `install.sh`.

Agent memakai perintah `papan` dari terminalnya:

```bash
papan daftar               # tiket di ruang kerja agent ini
papan lihat L-12           # isi tiket
papan catat L-12 "teks"    # tambah catatan
papan bantuan              # semua perintah
```

Identitas agent diambil dari user Linux pemanggil, bukan dari isi perintah.

Untuk agent utama OpenClaw dan Hermes, persetujuan hanya bisa diberikan pemilik dari dashboard. Balasan "setuju" di
Telegram tidak cukup, karena pesan itu lewat agent; mereka hanya bisa mencatat revisi atau pembatalan (`papan putus`).
Agent unit (user Linux sendiri) dan koordinator masih boleh mencatat persetujuan. Daftarnya: `SETUJU_DASHBOARD` di `papan.py`.

Ruang koordinator (di server asal: Claude Code sebagai user `claude`) boleh:
- melihat semua ruang kerja dengan `papan ruang`;
- membuat atau mengubah tiket di ruang lain dengan `papan --ruang NAMA-RUANG ...`;
- membaca kabar tiket buatannya dengan `papan kotak`.

Ruang koordinator ditulis langsung di `kode/papan.py` (`WS["claude"]`). Sesuaikan atau hapus entri itu kalau server
Anda tidak memakai Claude Code.

## 9. Terminal Claude (opsional)

Menu samping punya tautan **Terminal Claude**. Tautan ini membuka terminal biasa milik user `claude` di browser (sesi tmux `term`, dipakai bersama oleh semua tab). Di terminal itu:

- `claude` memulai sesi Claude Code baru, terpisah dari sesi Telegram. Plugin Telegram dimatikan untuk sesi ini, karena bot Telegram hanya boleh punya satu penerima dan sesi baru dengan plugin itu akan mengambil alih bot.
- `telegram` berpindah ke sesi tmux `telegram` yang melayani Telegram. Untuk kembali, tekan Ctrl-b lalu s dan pilih `term`.
Halamannya punya login kedua: akun, password, dan kode autentikator sendiri. Hanya akun yang didaftarkan
root yang bisa masuk.

Pasang sekali sebagai root:

```bash
sudo bash kode/claude-term-setup.sh      # ttyd + layanan claude-term
sudo claude-term-user add NAMA           # password (minimal 12 karakter) + kode autentikator baru
```

ttyd hanya mendengar di soket Unix `/run/claude-term/ttyd.sock`. Soket itu hanya bisa dicapai user
`claude` dan layanan web dashboard, tidak terbuka ke jaringan.

Untuk akun lain:
- `claude-term-user list` melihat daftar akun;
- `claude-term-user del NAMA` menghapus akun dan memutus sesinya, termasuk terminal yang sedang terbuka (paling lama beberapa detik).

Kalau user atau nama sesi tmux Anda berbeda, jalankan dengan `CLAUDE_USER=...` dan ubah `tmux attach -t telegram` di
skrip.

## 9b. Terminal SSH (opsional)

Menu samping juga punya tautan **Terminal SSH**. Tautan ini membuka `login as:` di browser, lalu
SSH ke server ini sendiri (127.0.0.1). Anda masuk sebagai user mana pun yang boleh SSH, dengan
password user itu, persis seperti dari PuTTY. Tiap tab punya sambungan sendiri; sesi putus bila tab
ditutup (jalankan `tmux` di dalamnya bila perlu).

```bash
sudo bash kode/ssh-term-setup.sh
```

ttyd berjalan sebagai user sementara tanpa hak apa pun dan hanya mendengar di soket Unix
`/run/ssh-term/ttyd.sock`, yang hanya bisa dicapai layanan web dashboard. Tautan ini juga butuh
login dashboard dengan kode HP. Bila SSH masih mengizinkan login root dengan password, matikan
(`PermitRootLogin prohibit-password`) dan masuk sebagai user biasa lalu `sudo`.

## 9c. Unit OpenClaw dan modul (opsional)

**Unit** adalah OpenClaw tambahan yang berjalan di user Linux sendiri, terpisah dari OpenClaw utama
(user `openclaw`). Gunanya untuk memisahkan data, misalnya satu unit per lembaga. Skrip pemasangan
unit (bukan bagian repo ini) menyiapkan user dan OpenClaw-nya, lalu mendaftarkannya di
`/var/lib/server-dash/units.json`:

```json
[{"key": "yhc", "label": "YHC", "user": "yhc", "unit": "openclaw-gateway.service"}]
```

- Berkas ini harus milik root dan tidak bisa ditulis user lain; selain itu diabaikan.
- `key`: huruf kecil dan angka, paling panjang 16. `unit`: layanan systemd user milik user unit.
- Layanan agentd perlu izin tulis ke home user unit. Tambahkan drop-in
  `/etc/systemd/system/server-dash-agentd.service.d/unit-<key>.conf` berisi
  `[Service]` dan `ReadWritePaths=-/home/<user>`, lalu `systemctl daemon-reload` dan restart agentd.

Di dashboard, agent unit ber-id `<key>~<id>`, misalnya `yhc~lead`. Menu Sesi dan Log punya pilihan per
unit. Hasil tugas terjadwal agent unit tidak dikirim ke Telegram pemilik; agent unit melapor lewat
kanalnya sendiri. Tombol "Hentikan semua" ikut menghentikan unit.

**Modul** menambah tampilan dan operasi tanpa mengubah kode dashboard. Satu folder per modul di
`/opt/server-dash/modul/<nama>/`, semua milik root dan tidak bisa ditulis user lain:

- `modul.json`: `{"nama": "...", "keterangan": "..."}` (wajib).
- `modul.js`: disisipkan di akhir halaman. Daftarkan kait dengan `SD.on(nama, fungsi)`:
  `lampiran` (tiket, berkas, url) dan `tiket` (tiket, ruang kerja) di Papan Tugas, `org` di Organisasi.
  Fungsi mengembalikan elemen untuk ditempel. Panggil operasi modul dengan `SD.modul(modul, op, body)`.
- `modul.py` (opsional, berjalan sebagai root di agentd): `OPS = {"op": fungsi(req)}`, `init(sd)`, `tick()` tiap menit.

Modul dimuat saat agentd dan layanan web mulai: restart keduanya setelah memasang atau mengubah modul.

## 9d. Gateway tersambung: Hermes atau OpenClaw yang sudah ada (opsional)

Punya Hermes atau OpenClaw yang sudah terpasang di user lain (misalnya user utama Anda) atau di server
lain? Tidak perlu dipindah. Sambungkan lewat **Pemasangan › Gateway tersambung**: pilih jenis, isi nama,
kode singkat, alamat, dan token. Dashboard menguji sambungannya sebelum menyimpan.

**Hermes Gateway.** Nyalakan API server di gateway Hermes itu dengan menambahkan kunci ke `~/.hermes/.env`
milik pemilik Hermes, lalu mulai ulang gateway-nya:

```bash
echo "API_SERVER_KEY=$(openssl rand -hex 32)" >> ~/.hermes/.env
systemctl --user restart hermes-gateway   # sesuaikan bila gateway Hermes dijalankan dengan cara lain
grep API_SERVER_KEY ~/.hermes/.env   # kunci ini yang diisi di dashboard
```

Alamatnya `http://127.0.0.1:8642` bila Hermes ada di server yang sama. Untuk Hermes di server lain, API
server hanya mendengar 127.0.0.1 kecuali diatur `API_SERVER_HOST`; lebih aman sambungkan lewat
terowongan SSH, Tailscale, atau reverse proxy HTTPS daripada membukanya ke internet.

**OpenClaw Gateway.** Alamatnya alamat WebSocket gateway (`ws://127.0.0.1:18789` di server yang sama,
`wss://...` lewat jaringan) dan tokennya `gateway.auth.token`:

```bash
openclaw config get gateway.auth.token     # dijalankan sebagai pemilik OpenClaw itu
```

Server dashboard memanggil gateway OpenClaw lewat perintah resmi `openclaw gateway call`, jadi paket
`openclaw` harus terpasang di server dashboard (cukup paketnya, tidak perlu gatewaynya).

Yang bisa dari dashboard:

| | Hermes tersambung | OpenClaw tersambung |
|---|---|---|
| Tampil di menu Agent, status tersambung | ya | ya, semua agent di gateway itu |
| Chat | ya (sesi "Server Dashboard") | ya |
| Kartu peran dan berkas aturan | tidak (API Hermes tidak menyediakannya) | ya (AGENTS.md, SOUL.md, ...) |
| Model, MCP, skill, sub-agent, log, pemakaian token | tidak | tidak |
| Papan Tugas, Sesi, Tugas terjadwal, Anggaran | belum | belum |

Token disimpan di `/var/lib/server-dash/gateways.json` (milik root, mode 600) dan tidak pernah dikirim ke
browser. Token/API key gateway memberi kendali penuh atas agent di sana, jadi perlakukan seperti password.
Menghapus gateway dari dashboard tidak mengubah gateway-nya.

## 10. Memperbarui dashboard

Paling mudah: **Pemasangan › Dashboard › Perbarui sekarang**. Dashboard menampilkan versi terpasang, versi
terbaru di GitHub, dan daftar perubahannya. Tombol itu mengambil commit terbaru cabang yang sama dari repo
tempat Anda memasang (hanya maju lurus; ditolak bila ada perubahan lokal), menjalankan `install.sh`, lalu
memeriksa layanannya. Bila gagal, versi sebelumnya dipasang lagi. Tombol ini hanya ada bila dashboard
dipasang dari folder hasil `git clone` milik root (dicatat `install.sh` di `/etc/server-dash/repo`).
Pembaruan menjalankan kode dari repo itu sebagai root, jadi pastikan akun GitHub pemilik repo aman (2FA).

Cara manual:

```bash
cd /root/Dashboard-Server
git pull
bash kode/install.sh
```

Pasang selalu lewat `install.sh`. Jangan menyalin `index.html` langsung ke `/opt/server-dash`: berkas
itu berisi tanda `__SSH_2FA__` yang diisi pemasang dari `server.conf`. Layanan web dinyalakan ulang,
jadi Anda perlu login lagi.

## 11. Menyesuaikan nama

Kode ini berasal dari satu server tertentu, jadi beberapa nama masih tertulis langsung:

| Di mana | Yang diubah |
| --- | --- |
| `kode/agentd.py`, `HERMES_DEFAULT_NAME` | Nama tampilan agent Hermes utama (bawaan `Flash`). |
| `kode/index.html`, `<title>` dan `class="brand"` | Judul "Dashboard Server" di tab browser dan menu samping (juga di `kode/login.html`). |
| `kode/index.html`, teks keterangan halaman Sesi, Tugas terjadwal, Skills, dan Pekerjaan & rem | Nama agent contoh (Himura, Riset, Ali, Flash). |

Setelah mengubah, jalankan ulang `bash kode/install.sh`.

## 12. Keamanan, ringkas

- Login: password (disimpan sebagai hash PBKDF2-SHA256) dan kode autentikator. Percobaan login gagal berulang dikunci sementara, per alamat dan secara keseluruhan; perangkat yang pernah berhasil login punya hitungan sendiri, jadi orang lain di alamat yang sama tidak bisa mengunci Anda. Lewat terowongan SSH semua user lokal server memakai alamat yang sama, jadi login pertama sekali dari perangkat Anda sebelum mengandalkannya.
- Semua tindakan yang mengubah sesuatu hanya terbuka untuk login dengan kode HP, dan permintaan dari situs lain ditolak.
- `agentd` berjalan sebagai root tetapi dikurung `ProtectSystem=strict` dan hanya menjalankan daftar perintah tetap. Berkas agent ditulis sebagai user pemilik agent, dan versi lamanya disimpan.
- Halaman Pemasangan tidak menerima perintah bebas dari browser. Ia hanya menjalankan resep di `installer.py` atau perintah pasang skill resmi, dengan nama skill yang diperiksa ketat.
- Sertifikat HTTPS buatan sendiri. Kalau dashboard dibuka ke internet, pertimbangkan membatasi port 8443 untuk IP tertentu atau memakai terowongan SSH saja.
- Agent di Papan Tugas dikenali dari user Linux pemanggil (SO_PEERCRED), dan langkah persetujuan hanya bisa diambil pemilik.
- Terminal Claude memberi akses penuh ke sesi Claude Code, jadi ia dikunci login kedua dengan akun dan kode autentikator sendiri, dan hanya lewat soket Unix.
- Jangan menaruh password, token, atau kunci API di `server.conf` atau di repo.

## 13. Masalah yang sering muncul

| Gejala | Penyebab dan jalan keluar |
| --- | --- |
| Halaman tidak terbuka | Cek `systemctl status server-dash-web` dan firewall (`ufw status`). |
| Halaman Agent meminta kode HP | Jalankan `server-dash-2fa`, lalu keluar dan masuk lagi. |
| Daftar agent kosong | OpenClaw/Hermes belum terpasang atau belum disiapkan (langkah 6). Kunjungan pertama setelah layanan dinyalakan bisa butuh sekitar 15 detik. |
| Pemasangan "Terhenti" | Lihat log di halaman Pemasangan, atau `journalctl -u 'server-dash-install@*' -n 100`. |
| "Dashboard Hermes tidak menjawab" | Layanan `hermes-dashboard` milik user `hermes` mati (langkah 7). |
| "Terminal Claude tidak menjawab" | Cek `systemctl status claude-term`; folder dan soket di `/run/claude-term` harus bergrup `srvdash`. |
| Agent CLI tidak menjawab tiket | Pastikan sudah login (langkah 2 wizard), lalu lihat `journalctl -u server-dash-agentd -n 100`. |
| Log dashboard | `journalctl -u server-dash-web -u server-dash-agentd -n 100` |

## 14. Mencopot

Tidak menyentuh agent maupun alat yang sudah dipasang.

```bash
systemctl disable --now server-dash-web server-dash-agentd server-dash-collector
rm /etc/systemd/system/server-dash-*.service
systemctl daemon-reload
rm -rf /opt/server-dash /etc/server-dash /var/lib/server-dash /var/lib/server-dash-papan /usr/local/bin/papan
rm /usr/local/sbin/server-dash-passwd /usr/local/sbin/server-dash-2fa
ufw delete allow 8443/tcp
# bila Terminal Claude dipasang:
systemctl disable --now claude-term; rm -r /etc/systemd/system/claude-term.service /usr/local/sbin/claude-term-user /usr/local/lib/claude-term
# bila Terminal SSH dipasang:
systemctl disable --now ssh-term; rm -r /etc/systemd/system/ssh-term.service /usr/local/lib/ssh-term
userdel srvdash
```

Bagian kartu peran yang sudah tertulis di berkas aturan agent tetap ada. Untuk menghapusnya, kosongkan
kartu dari dashboard sebelum mencopot, atau hapus teks di antara dua penanda `KARTU-PERAN`.
