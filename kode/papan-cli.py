#!/usr/bin/env python3
# Dashboard Server · dibuat oleh Aboe-BZ32 (https://github.com/akhangga-trial/Dashboard-Server)
"""papan: perintah Papan Tugas untuk agent di server (dipasang sebagai /usr/local/bin/papan).

  papan daftar [--semua]                      tiket ruang kerja ini yang masih berjalan
  papan lihat NOMOR                            isi, lampiran (path), dan riwayat tiket
  papan buat "JUDUL" [--lembaga X] [--langkah N] [--untuk NAMA] [--isi BERKAS|-] [--antre]
              [--induk NOMOR] [--setelah NOMOR,NOMOR] [--tujuan T1]
                                               tiket baru; --langkah N = tiket alur mulai di langkah N
                                               --induk = jadi sub-tiket; induknya baru bisa ditutup setelah
                                               semua sub-tiket ditutup
                                               --setelah = tunggu tiket itu selesai, lalu dimulai sendiri
  papan ubah NOMOR [--judul ..] [--isi BERKAS|-] [--untuk NAMA] [--status antre|kerja|batal]
                                               (batal hanya untuk pengelola dari ruang kerja lain)
  papan tujuan                                 tujuan ruang kerja ini (dibuat pemilik) dan kemajuannya
  papan catat NOMOR "TEKS" [--oleh NAMA]       tambah catatan ke riwayat
  papan lampir NOMOR /path/berkas [...]        lampirkan hasil kerja (maks 500 MB per berkas)
  papan lanjut NOMOR ["RINGKASAN"]             langkahmu selesai, pindah ke langkah berikutnya
  papan minta NOMOR "PERTANYAAN"               minta persetujuan pemilik (dikirim ke Telegram)
  papan putus NOMOR setuju|revisi|batal ["ALASAN"]
                                               catat keputusan pemilik yang ia kirim lewat Telegram;
                                               untuk sebagian agent, setuju hanya bisa dari dashboard
  papan selesai NOMOR ["RINGKASAN"]            tutup tiket; bila pemeriksaan hasil dinyalakan
                                               pemilik, hasil diperiksa agent lain dulu

Struktur organisasi (diatur pemilik di dashboard, menu Organisasi):
  papan struktur                               posisimu: atasan, bawahan, dan siapa yang boleh kamu perintah
  papan ruang                                  daftar ruang kerja, atasannya, dan hakmu di sana
  papan --ruang NAMA PERINTAH                  bertindak di ruang kerja agent lain, sesuai hakmu:
                                               memerintah = buat; mengelola = ubah, catat, lampir, putus,
                                               batalkan (ubah --status batal); memantau = daftar, lihat.
                                               Nomor tiket (L-3, C-5, ...) otomatis memilih ruang kerjanya.
  papan kotak [--intip]                        kabar baru untukmu (diambil lalu dikosongkan)
"""
import json
import socket
import sys
import time

SOCK = "/run/server-dash-ctl/papan.sock"
STATUS = {"antre": "Antre", "kerja": "Dikerjakan", "tunggu": "Menunggu pemilik", "selesai": "Selesai",
          "batal": "Dibatalkan"}


def die(msg, code=1):
    sys.stderr.write("papan: %s\n" % msg)
    sys.exit(code)


def call(req):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(600)
    try:
        s.connect(SOCK)
    except OSError:
        die("layanan papan tidak menjawab (dashboard mati?)")
    s.sendall(json.dumps(req).encode("utf-8"))
    s.shutdown(socket.SHUT_WR)
    buf = b""
    while True:
        b = s.recv(65536)
        if not b:
            break
        buf += b
    res = json.loads(buf.decode("utf-8"))
    if "error" in res:
        die(res["error"])
    return res


def opts(args, flags, bools=()):
    pos, kw, i = [], {}, 0
    while i < len(args):
        a = args[i]
        if a in bools:
            kw[a] = True
        elif a in flags:
            if i + 1 >= len(args):
                die("%s butuh nilai" % a)
            kw[a] = args[i + 1]
            i += 1
        elif a.startswith("--"):
            die("pilihan tidak dikenal: %s" % a)
        else:
            pos.append(a)
        i += 1
    return pos, kw


def body_of(v):
    if v is None:
        return None
    if v == "-":
        return sys.stdin.read()
    try:
        with open(v, encoding="utf-8") as f:
            return f.read()
    except OSError as e:
        die("berkas isi tidak bisa dibaca: %s" % e)


def step_txt(t, flow):
    if t["kind"] != "alur":
        return "tugas"
    if t["step"] >= len(flow):
        return "langkah %d" % (t["step"] + 1)
    s = flow[t["step"]]
    return "langkah %d/%d %s" % (t["step"] + 1, len(flow), s[0])


def line(t, flow):
    out = "%-7s %-17s %-8s %s · %s · %s" % (t["id"], STATUS.get(t["status"], t["status"]), t["org"],
                                           t["title"], step_txt(t, flow), t["who"])
    if t.get("tahan"):
        out += " · menunggu " + ", ".join(b["id"] for b in t["blok"] if b["status"] != "selesai")
    if t.get("anak"):
        out += " · sub-tiket %d/%d" % (sum(x["status"] in ("selesai", "batal") for x in t["anak"]), len(t["anak"]))
    if (t.get("cek") or {}).get("status") in ("antre", "jalan"):
        out += " · sedang diperiksa " + t["cek"]["nama"]
    return out


def ref_txt(x):
    return "%s (%s)%s" % (x["id"], STATUS.get(x["status"], x["status"]), " " + x["title"] if x["title"] else "")


def main():
    a = sys.argv[1:]
    if not a or a[0] in ("-h", "--help", "bantuan"):
        print(__doc__.strip())
        return
    ws = None
    if "--ruang" in a:
        i = a.index("--ruang")
        if i + 1 >= len(a):
            die("--ruang butuh nama ruang kerja")
        ws = a[i + 1]
        del a[i:i + 2]
        if not a:
            die("perintah apa? (lihat `papan bantuan`)")
    global call
    if ws:
        base = call
        call = lambda req: base(dict(req, ws=ws))
    cmd, rest = a[0], a[1:]
    if cmd == "struktur":
        print(call({"op": "struct"})["text"])
        return
    if cmd == "ruang":
        hak = {"cmd": "perintah", "mng": "kelola", "watch": "pantau", "sendiri": "milikmu"}
        for w in call({"op": "spaces"})["workspaces"]:
            print("%-10s %-22s %s + %s · %s · atasan: %s · hakmu: %s · lembaga: %s" % (
                w["id"], w["label"], w["main"], w["team"] or "-", w["runtime"], w.get("atasan", "-"),
                ", ".join(hak.get(x, x) for x in w.get("hak", [])) or "tidak ada", ", ".join(w["orgs"])))
        return
    if cmd == "kotak":
        _, kw = opts(rest, (), ("--intip",))
        items = call({"op": "inbox", "peek": "--intip" in kw})["items"]
        if not items:
            print("(kotak masuk kosong)")
        for e in items:
            print("%s  %s" % (time.strftime("%d-%m %H:%M", time.localtime(e["t"])), e["text"]))
        return
    if cmd == "tujuan":
        gs = call({"op": "goals"})["goals"]
        if not gs:
            print("(belum ada tujuan)")
        for g in gs:
            print("%-4s %-8s %s · %d dari %d tiket selesai%s" % (g["id"], g["org"], g["title"], g["selesai"], g["total"],
                                                                " · tenggat " + g["due"] if g["due"] else ""))
            if g["ket"]:
                print("     " + g["ket"].replace("\n", "\n     "))
        return
    if cmd == "daftar":
        _, kw = opts(rest, (), ("--semua",))
        r = call({"op": "list", "all": "--semua" in kw})
        if not r["tickets"]:
            print("(tidak ada tiket)")
        for t in r["tickets"]:
            print(line(t, r["flow"]))
        return
    if cmd == "lihat":
        pos, _ = opts(rest, ())
        if len(pos) != 1:
            die("pemakaian: papan lihat NOMOR")
        r = call({"op": "show", "id": pos[0]})
        t, flow = r["ticket"], r["flow"]
        print(line(t, flow))
        if t["kind"] == "alur":
            print("Alur: " + " → ".join(("[%s]" if i == t["step"] else "%s") % s[0] for i, s in enumerate(flow)))
        if t.get("wait_until"):
            print("Langkah tunggu: lanjut sendiri %s" % time.strftime("%d-%m %H:%M", time.localtime(t["wait_until"])))
        fx = []
        if t.get("prio"):
            fx.append("prioritas " + t["prio"])
        if t.get("due"):
            fx.append("tenggat " + t["due"])
        fx += ["%s: %s" % kv for kv in sorted((t.get("extra") or {}).items())]
        if fx:
            print("Isian: " + " · ".join(fx))
        if t.get("tujuan"):
            print("Tujuan: %s %s%s" % (t["tujuan"], t["tujuan_nama"], " · " + t["ket_tujuan"] if t.get("ket_tujuan") else ""))
        if t.get("induk"):
            print("Bagian dari: " + ref_txt(t["induk"]))
        for judul, k in (("Menunggu", "blok"), ("Sub-tiket", "anak"), ("Ditunggu oleh", "ditunggu")):
            if t.get(k):
                print("%s: %s" % (judul, "; ".join(ref_txt(x) for x in t[k])))
        c = t.get("cek")
        if c and c["status"] != "lewati":
            print("Pemeriksa: %s, putaran selesai %d dari %d%s" % (c["nama"], c["putaran"], c["maks"],
                                                                 " · sedang diperiksa" if c["status"] in ("antre", "jalan") else ""))
            for i, x in enumerate(c["syarat"]):
                h = c["hasil"][i] if i < len(c["hasil"]) else None
                print("  [%s] %s%s" % (" " if not h else "lolos" if h["ok"] else "belum", x,
                                       " · " + h["alasan"] if h and h["alasan"] else ""))
        if t["question"]:
            print("Menunggu pemilik: " + t["question"])
        print("\n" + (t["body"] or "(isi kosong)"))
        if t["files"]:
            print("\nLampiran:")
            for f in t["files"]:
                print("  %s  (%d KB, dari %s)" % (f["path"], f["size"] // 1024, f["by"]))
        print("\nRiwayat:")
        for e in t["log"][-15:]:
            print("  %s  %s: %s" % (time.strftime("%d-%m %H:%M", time.localtime(e["t"])), e["by"], e["text"]))
        return
    if cmd == "buat":
        pos, kw = opts(rest, ("--lembaga", "--langkah", "--untuk", "--isi", "--induk", "--setelah", "--tujuan"),
                       ("--antre",))
        if len(pos) != 1:
            die('pemakaian: papan buat "JUDUL" [--lembaga X] [--langkah N] [--untuk NAMA] [--isi BERKAS|-]')
        req = {"op": "create", "title": pos[0], "org": kw.get("--lembaga"), "who": kw.get("--untuk"),
               "body": body_of(kw.get("--isi")), "start": "--antre" not in kw, "induk": kw.get("--induk"), "tujuan": kw.get("--tujuan"),
               "blok": [x.strip() for x in kw.get("--setelah", "").split(",") if x.strip()]}
        if "--langkah" in kw:
            req["step"] = kw["--langkah"]
        t = call(req)["ticket"]
        print("dibuat: %s (%s%s)" % (t["id"], STATUS[t["status"]], ", menunggu " + ", ".join(
            b["id"] for b in t["blok"] if b["status"] != "selesai") if t.get("tahan") else ""))
        return
    if cmd == "ubah":
        pos, kw = opts(rest, ("--judul", "--isi", "--untuk", "--status"))
        if len(pos) != 1:
            die("pemakaian: papan ubah NOMOR [--judul ..] [--isi BERKAS|-] [--untuk NAMA] [--status antre|kerja|batal]")
        call({"op": "update", "id": pos[0], "title": kw.get("--judul"), "body": body_of(kw.get("--isi")),
              "who": kw.get("--untuk"), "status": kw.get("--status")})
        print("tersimpan")
        return
    if cmd == "catat":
        pos, kw = opts(rest, ("--oleh",))
        if len(pos) != 2:
            die('pemakaian: papan catat NOMOR "TEKS"')
        call({"op": "note", "id": pos[0], "text": pos[1], "by": kw.get("--oleh")})
        print("tercatat")
        return
    if cmd == "lampir":
        pos, _ = opts(rest, ())
        if len(pos) < 2:
            die("pemakaian: papan lampir NOMOR /path/berkas [...]")
        import os
        r = call({"op": "attach", "id": pos[0], "paths": [os.path.abspath(p) for p in pos[1:]]})
        for f in r["files"]:
            print("terlampir: %s (%d KB)" % (f["name"], f["size"] // 1024))
        return
    if cmd in ("lanjut", "selesai", "minta"):
        pos, _ = opts(rest, ())
        if not 1 <= len(pos) <= 2 or (cmd == "minta" and len(pos) != 2):
            die('pemakaian: papan %s NOMOR "TEKS"' % cmd)
        t = call({"op": {"lanjut": "next", "selesai": "done", "minta": "ask"}[cmd], "id": pos[0],
                  "text": pos[1] if len(pos) > 1 else ""})["ticket"]
        print("%s: %s · pelaksana %s" % (t["id"], STATUS[t["status"]], t["who"]))
        if (t.get("cek") or {}).get("status") in ("antre", "jalan"):
            print("hasil sedang diperiksa %s; kamu dikabari kalau ada yang perlu diperbaiki" % t["cek"]["nama"])
        if t["status"] == "tunggu":
            print("pemilik sudah diberi tahu lewat Telegram; tunggu keputusannya")
        return
    if cmd == "putus":
        pos, _ = opts(rest, ())
        if len(pos) not in (2, 3):
            die('pemakaian: papan putus NOMOR setuju|revisi|batal ["ALASAN"]')
        r = call({"op": "decide", "id": pos[0], "decision": pos[1], "reason": pos[2] if len(pos) > 2 else ""})
        print("%s: %s" % (pos[0], r["result"]))
        return
    die("perintah tidak dikenal: %s (lihat `papan bantuan`)" % cmd)


if __name__ == "__main__":
    main()
