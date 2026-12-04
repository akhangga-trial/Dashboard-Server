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
| `installer.py` | Daftar resep pemasangan alat dan pelaksananya (layanan `server-dash-install@`). |
| `index.html`, `login.html` | Antarmuka web. |
| `setpass.py`, `set2fa.py` | Perintah untuk memasang password dan kode autentikator dari terminal. |
| `install.sh` | Pemasang. Aman dijalankan ulang. |
