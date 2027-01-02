# Dashboard Server

Dibuat oleh **Aboe-BZ32**.

Dashboard web kecil untuk satu server Linux: status server, plus panel kendali agent
[OpenClaw](https://openclaw.ai) dan Hermes (daftar agent, kartu peran, berkas aturan dengan
riwayat versi, chat, pemakaian token, pilihan model, sub-agent, tugas terjadwal, sesi, log, skills).

Halaman **Pemasangan** memasang alat yang dibutuhkan server dan agent dengan satu tombol
(alat dasar, Python, Node.js, FFmpeg, Google Chrome atau Firefox, OpenClaw, Hermes Agent), serta
mencari dan memasang skill agent dari registry resmi OpenClaw dan Hermes.

Halaman **Koneksi** menyambungkan penyedia model AI (login resmi atau API key), koneksi model
custom (endpoint kompatibel OpenAI atau Anthropic, untuk Hermes dan OpenClaw), dan server MCP,
lengkap dengan tabel "Koneksi saya" untuk tes, ubah, nyala/mati, dan hapus.

**Papan Tugas** adalah papan tiket bersama untuk pemilik dan agent:
- Tiap tim punya ruang kerja sendiri dengan nomor tiket berawalan huruf (misalnya `L-12`).
- Tiket bergerak lewat alur langkah yang bisa diberi persetujuan pemilik, dan bisa memuat lampiran.
- Tiket bisa menunggu tiket lain dan dimulai sendiri begitu yang ditunggu selesai, serta dipecah menjadi sub-tiket.
- Pemeriksaan hasil (pilihan per tiket): agent OpenClaw lain di gateway yang sama menilai hasil terhadap syarat selesai sebelum tiket ditutup, paling banyak dua putaran, lalu diserahkan ke pemilik.
- Tujuan: tiket dikelompokkan ke tujuan buatan pemilik, lengkap dengan kemajuannya.
- Agent memakai perintah `papan` di terminalnya. Identitasnya dikenali dari user Linux, jadi agent tidak bisa mengaku sebagai agent lain.
- Kabar tiket dikirim ke pemilik lewat Telegram.

Satu ruang kerja bisa dijadikan **koordinator**. Di server asal ini koordinatornya Claude Code, yang
berjalan sebagai user `claude`. Koordinator boleh:
- membuat tiket di ruang agent lain;
- mengikuti tiket buatannya, karena setiap perubahan pada tiket itu masuk ke kotak masuknya (`papan kotak`).

**Agent CLI** dipasang dari bagian Agent di halaman Pemasangan. Pilihannya: Codex, Gemini CLI,
OpenCode, dan Antigravity. Tiap agent:
- berjalan sebagai user Linux sendiri;
- disiapkan lewat wizard: pasang, login, peran, ruang kerja di Papan Tugas, izin, lalu uji;
- muncul di tab Agent bagian "Agent lain";
- menerima tiket dari Papan Tugas dan menuliskan jawabannya sebagai catatan di tiket itu.

**Pengaturan** menyesuaikan dashboard dengan cara kerja pemiliknya, tanpa mengubah kode:
- Alur kerja: ruang kerja (nama, ikon, awalan tiket, agent, label) dan langkah alurnya. Jenis langkah: dikerjakan agent, persetujuan pemilik, unggah berkas, atau tunggu sekian jam. Ada templat, serta ekspor/impor alur sebagai JSON untuk dibagikan.
- Papan & tiket: nama, warna, dan tampil/sembunyi kolom; isian tiket (prioritas, tenggat, isian tambahan); pengingat dan arsip otomatis.
- Kabar: tabel kejadian (persetujuan, kuota, model cadangan, tiket selesai, kabar koordinator, disk/RAM, ringkasan harian) per saluran (Telegram, lonceng dashboard, email lewat SMTP), jam tenang, penggabungan, dan tombol uji. Password SMTP disimpan terpisah di `/var/lib/server-dash/smtp-pass` (0600).
- Pemasangan pertama: wizard yang muncul sekali saat `pengaturan.json` baru dibuat (bahasa, nama, agent yang terdeteksi dengan alur awalnya, kabar Telegram). Bisa dijalankan lagi dari tab ini.
- Bahasa: Indonesia atau English. English menerjemahkan tampilan dashboard; teks dari agent, tiket, log, kabar Telegram, dan pesan galat server tetap seperti aslinya.
- Umum & menu: nama dashboard, nama pemilik, zona waktu, warna, halaman pembuka, urutan dan tampil/sembunyi menu; unduh dan pulihkan cadangan pengaturan.

Semua disimpan di `/var/lib/server-dash/pengaturan.json`. Kode hanya berisi contoh netral; pemasangan baru dimulai dengan ruang kerja contoh untuk OpenClaw, Hermes, dan Claude.

**Terminal Claude** (opsional) membuka terminal server di browser, di balik login kedua. Perintah `claude` di sana memulai sesi Claude Code baru, terpisah dari sesi Telegram. **Terminal SSH** (opsional) membuka login SSH ke server ini di browser, jadi Anda bisa masuk sebagai user mana pun dengan password user itu.
Login kedua ini memakai akun, password, dan kode autentikator yang terpisah dari login dashboard.

**Unit OpenClaw** (opsional): OpenClaw tambahan di user Linux sendiri, misalnya satu unit per lembaga.
Agent unit tampil di Agent, Sesi, Tugas terjadwal, Log, Anggaran, dan Organisasi dengan label unitnya, dan bisa
dipakai sebagai ruang kerja Papan Tugas. MCP bisa dipasang per agent dari menu Koneksi. Skill dan membuat atau
mengarsipkan agent unit diatur oleh skrip unit, tidak dari dashboard. **Modul** (opsional): tambahan tampilan dan operasi dari repo lain, dipasang
pemilik sebagai root. Lihat INSTALL.md bagian 9c.

**Gateway tersambung** (opsional): Hermes atau OpenClaw yang sudah terpasang di user lain atau di server lain
disambungkan cukup dengan alamat dan token, tanpa dipindah. Agent-nya tampil di menu Agent dengan chat, dan untuk
OpenClaw juga kartu peran serta berkas aturannya. Lihat INSTALL.md bagian 9d.

Hanya memakai pustaka standar Python 3. Tidak ada dependensi pihak ketiga.

## Memasang

Panduan lengkap langkah demi langkah: **[INSTALL.md](INSTALL.md)**. Ringkasnya:

```bash
cp kode/server.conf.example kode/server.conf   # isi alamat server Anda
sudo bash kode/install.sh
sudo server-dash-passwd
sudo server-dash-2fa
```

`server.conf` tidak masuk git. `install.sh` mengisi `__SSH_2FA__` di `index.html` dari berkas
itu, jadi pasang `index.html` lewat `install.sh`, bukan dengan menyalinnya langsung.

## Isi `kode/`

| Berkas | Peran |
| --- | --- |
| `web.py` | Layanan HTTPS (login password + kode autentikator), melayani halaman dan API. |
| `agentd.py` | Layanan root yang hanya menerima perintah dari `web.py` lewat soket lokal; semua baca/tulis berkas agent dijalankan sebagai user pemilik agent lewat `fileop.py`. |
| `collector.py` | Pengumpul data status server (hanya membaca). |
| `fileop.py` | Pembantu baca/tulis berkas yang dijalankan dengan hak user agent. |
| `installer.py` | Daftar resep pemasangan alat dan agent CLI, beserta pelaksananya (layanan `server-dash-install@`). |
| `papan.py` | Papan Tugas: tiket, alur, kotak masuk koordinator, pemberitahuan. Dijalankan di dalam `agentd`. |
| `papan-cli.py` | Perintah `papan` untuk agent, lewat soket `/run/server-dash-ctl/papan.sock`. |
| `claude-term-setup.sh` | Pemasang Terminal Claude: ttyd di soket Unix yang membuka terminal user claude (tmux `term`). |
| `claude-term-user.py` | Perintah `claude-term-user` untuk menambah, menghapus, dan melihat akun Terminal Claude. |
| `ssh-term-setup.sh` | Pemasang Terminal SSH: ttyd di soket Unix yang membuka `login as:` lalu SSH ke server ini sendiri. |
| `index.html`, `login.html` | Antarmuka web. |
| `setpass.py`, `set2fa.py` | Perintah untuk memasang password dan kode autentikator dari terminal. |
| `install.sh` | Pemasang. Aman dijalankan ulang. |
