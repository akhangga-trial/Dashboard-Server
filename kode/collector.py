#!/usr/bin/env python3
# Dashboard Server · dibuat oleh Aboe-BZ32 (https://github.com/akhangga-trial/Dashboard-Server)
"""Pengumpul data dashboard server. Jalan sebagai root, hanya MEMBACA.

Menulis /run/server-dash/status.json tiap beberapa detik. Layanan web
(user srvdash, tanpa hak khusus) hanya membaca file itu.
Status layanan agent dibaca dari cgroup, tanpa menyentuh agent-nya.
"""
import collections
import json
import os
import pwd
import shlex
import shutil
import subprocess
import time

OUT = "/run/server-dash/status.json"
INTERVAL = 5
HIST = 120  # 120 x 5 detik = 10 menit

# (user, unit, nama tampil, keterangan)
USER_UNITS = [
    ("openclaw", "openclaw-gateway.service", "OpenClaw Gateway", "Agent Himura"),
    ("openclaw", "syncthing.service", "Syncthing", "Sinkron wiki ke PC"),
    ("hermes", "hermes-gateway.service", "Hermes Gateway", "Agent Flash"),
    ("hermes", "hermes-dashboard.service", "Hermes Dashboard", "Port 9119, hanya lokal"),
]
SYSTEM_UNITS = [
    ("ssh.service", "SSH", "Akses jarak jauh"),
    ("fail2ban.service", "fail2ban", "Pemblokir percobaan login"),
    ("ufw.service", "Firewall", "ufw"),
]


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def cpu_times():
    line = read("/proc/stat").splitlines()[0].split()[1:]
    v = [int(x) for x in line]
    idle = v[3] + (v[4] if len(v) > 4 else 0)
    return sum(v[:8]), idle


def meminfo():
    d = {}
    for line in read("/proc/meminfo").splitlines():
        k, _, rest = line.partition(":")
        d[k] = int(rest.split()[0]) * 1024
    total = d.get("MemTotal", 0)
    avail = d.get("MemAvailable", 0)
    return total, total - avail


def net_bytes():
    rx = tx = 0
    for line in read("/proc/net/dev").splitlines()[2:]:
        name, _, rest = line.partition(":")
        if name.strip() == "lo":
            continue
        f = rest.split()
        rx += int(f[0])
        tx += int(f[8])
    return rx, tx


def _num(path, div=1):
    v = read(path)
    try:
        return int(v.strip()) / div if v is not None else None
    except ValueError:
        return None


def gpu_amd():
    """Kartu AMD (driver amdgpu): angka dibaca dari sysfs, tanpa alat tambahan."""
    base = "/sys/class/drm"
    try:
        cards = sorted(c for c in os.listdir(base) if c.startswith("card") and "-" not in c)
    except OSError:
        return []
    out = []
    for c in cards:
        dev = os.path.join(base, c, "device")
        busy = _num(dev + "/gpu_busy_percent")
        if busy is None:
            continue
        g = {"name": "AMD", "busy": busy,
             "vram_used": _num(dev + "/mem_info_vram_used"),
             "vram_total": _num(dev + "/mem_info_vram_total")}
        ue = read(dev + "/uevent") or ""
        for line in ue.splitlines():
            if line.startswith("PCI_ID="):
                g["pci"] = line[7:]
        try:
            hw = [os.path.join(dev, "hwmon", x) for x in os.listdir(dev + "/hwmon")]
        except OSError:
            hw = []
        for h in hw:
            t = _num(h + "/temp1_input", 1000)
            if t is not None:
                g["temp"] = t
            pw = _num(h + "/power1_average", 1e6)
            if pw is None:
                pw = _num(h + "/power1_input", 1e6)
            if pw is not None:
                g["power"] = round(pw, 1)
            f = _num(h + "/freq1_input", 1e6)
            if f is not None:
                g["clock"] = int(f)
        out.append(g)
    return out


def gpu_nvidia():
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        txt = subprocess.run([exe, "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,clocks.gr",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    out = []
    for line in txt.splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) < 7:
            continue

        def n(x, k=1):
            try:
                return float(x) * k
            except ValueError:
                return None
        out.append({"name": f[0], "busy": n(f[1]), "vram_used": n(f[2], 1 << 20), "vram_total": n(f[3], 1 << 20),
                    "temp": n(f[4]), "power": n(f[5]), "clock": n(f[6])})
    return out


GPU_NAMES = {}


def gpu_name(pci):
    """Nama kartu dari lspci (sekali per kartu, disimpan)."""
    if pci in GPU_NAMES:
        return GPU_NAMES[pci]
    name = None
    try:
        txt = subprocess.run(["lspci", "-mm", "-d", pci], capture_output=True, text=True, timeout=10).stdout
        for line in txt.splitlines():
            f = shlex.split(line)
            if len(f) >= 4:
                dev = f[3]
                name = dev[dev.index("[") + 1:dev.rindex("]")] if "[" in dev and "]" in dev else dev
                if "AMD" in f[2] and not name.startswith("AMD"):
                    name = "AMD " + name
                break
    except Exception:
        pass
    GPU_NAMES[pci] = name
    return name


def gpus():
    res = gpu_amd() + gpu_nvidia()
    for g in res:
        pci = g.pop("pci", None)
        if pci:
            g["name"] = gpu_name(pci) or g["name"]
    return res


UNITS_FILE = os.environ.get("SD_UNITS", "/var/lib/server-dash/units.json")


def unit_units():
    """Gateway OpenClaw tiap unit lembaga yang didaftarkan skrip pemasangan unit."""
    try:
        st = os.lstat(UNITS_FILE)
        if st.st_uid != 0 or st.st_mode & 0o022:
            return []
        with open(UNITS_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return []
    out = []
    for u in raw if isinstance(raw, list) else []:
        if not isinstance(u, dict):
            continue
        user, unit = str(u.get("user") or ""), str(u.get("unit") or "openclaw-gateway.service")
        if user in ("", "root", "openclaw", "hermes", "claude") or "/" in user or "/" in unit:
            continue
        label = str(u.get("label") or u.get("key") or user)[:24]
        out.append((user, unit, "OpenClaw unit " + label, "Agent unit " + label))
    return out


def user_unit(user, unit):
    try:
        uid = pwd.getpwnam(user).pw_uid
    except KeyError:
        return {"running": False}
    base = "/sys/fs/cgroup/user.slice/user-%d.slice/user@%d.service/app.slice/%s" % (uid, uid, unit)
    # Hitung juga sub-cgroup (OpenClaw baru menaruh prosesnya di <layanan>/gateway).
    ev = read(base + "/cgroup.events") or ""
    if "populated 1" not in ev:
        return {"running": False}
    n = 0
    for d, _, fs in os.walk(base):
        if "cgroup.procs" in fs:
            n += len((read(os.path.join(d, "cgroup.procs")) or "").split())
    info = {"running": True, "procs": n}
    cur = read(base + "/memory.current")
    if cur:
        info["mem"] = int(cur)
    mx = read(base + "/memory.max")
    if mx and mx.strip() != "max":
        info["mem_max"] = int(mx)
    try:
        info["since"] = int(os.stat(base).st_ctime)
    except OSError:
        pass
    return info


def system_units():
    names = [u[0] for u in SYSTEM_UNITS]
    try:
        out = subprocess.run(["systemctl", "is-active"] + names, capture_output=True,
                             text=True, timeout=10).stdout.split()
    except Exception:
        out = []
    res = []
    for i, (unit, name, desc) in enumerate(SYSTEM_UNITS):
        state = out[i] if i < len(out) else "unknown"
        res.append({"name": name, "desc": desc, "owner": "sistem", "running": state == "active"})
    return res


def fail2ban():
    try:
        out = subprocess.run(["fail2ban-client", "status", "sshd"], capture_output=True,
                             text=True, timeout=10).stdout
    except Exception:
        return None
    d = {}
    for line in out.splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k = k.strip("|-` \t")
        v = v.strip()
        if k == "Currently banned":
            d["banned_now"] = int(v)
        elif k == "Total banned":
            d["banned_total"] = int(v)
        elif k == "Total failed":
            d["failed_total"] = int(v)
    return d or None


def main():
    hist = collections.deque(maxlen=HIST)
    prev_cpu = cpu_times()
    prev_net = net_bytes()
    prev_t = time.time()
    f2b = None
    f2b_t = 0
    sysu = []
    sysu_t = 0
    hostname = os.uname().nodename
    ncpu = os.cpu_count() or 1
    while True:
        time.sleep(INTERVAL)
        now = time.time()
        dt = max(now - prev_t, 0.001)

        total, idle = cpu_times()
        dtot = total - prev_cpu[0]
        cpu = 0.0 if dtot <= 0 else max(0.0, min(100.0, 100.0 * (1 - (idle - prev_cpu[1]) / dtot)))
        prev_cpu = (total, idle)

        rx, tx = net_bytes()
        rx_rate = max(0, (rx - prev_net[0]) / dt)
        tx_rate = max(0, (tx - prev_net[1]) / dt)
        prev_net = (rx, tx)
        prev_t = now

        mem_total, mem_used = meminfo()
        du = shutil.disk_usage("/")
        up = float(read("/proc/uptime").split()[0])

        if now - sysu_t > 30:
            sysu = system_units()
            sysu_t = now
        if now - f2b_t > 60:
            f2b = fail2ban()
            f2b_t = now

        services = []
        for user, unit, name, desc in USER_UNITS + unit_units():
            s = user_unit(user, unit)
            s.update({"name": name, "desc": desc, "owner": user})
            services.append(s)
        services.extend(sysu)

        mem_pct = 100.0 * mem_used / mem_total if mem_total else 0.0
        gl = gpus()
        gbusy = round(max(g["busy"] or 0 for g in gl), 1) if gl else None
        hist.append([int(now), round(cpu, 1), round(mem_pct, 1), gbusy])

        data = {
            "ts": int(now),
            "host": hostname,
            "ncpu": ncpu,
            "cpu": round(cpu, 1),
            "load": [round(x, 2) for x in os.getloadavg()],
            "mem": {"total": mem_total, "used": mem_used},
            "disk": {"total": du.total, "used": du.used},
            "uptime": int(up),
            "net": {"rx": int(rx_rate), "tx": int(tx_rate)},
            "gpu": gl,
            "services": services,
            "fail2ban": f2b,
            "reboot_required": os.path.exists("/var/run/reboot-required"),
            "interval": INTERVAL,
            "history": list(hist),
        }
        tmp = OUT + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(data, f, separators=(",", ":"))
            os.replace(tmp, OUT)
        except OSError as e:
            print("gagal menulis status:", e, flush=True)


if __name__ == "__main__":
    main()
