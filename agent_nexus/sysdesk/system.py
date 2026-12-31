"""The machine itself: what it is, what it is doing, its processes, time, names, memory and power."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import posixpath
import re
import signal
import time
from pathlib import Path

from .core import Call, OpError, op

PROC = Path("/proc")
#: file systems on a local disk; asking a dead network share for its size would never return
LOCAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "vfat", "exfat", "ntfs", "ntfs3", "fuseblk", "jfs", "reiserfs"}
SECTOR = 512
TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
PROGRAMS = ("docker", "podman", "nginx", "ufw", "crontab", "apt-get", "mysql", "mariadb", "psql", "redis-cli", "git", "zip",
            "unzip", "7z", "certbot", "nvidia-smi", "journalctl", "fail2ban-client", "curl", "wget", "resolvectl")


def _read(path: Path | str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def meminfo(text: str) -> dict[str, int]:
    """``/proc/meminfo`` in bytes."""
    found = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        number = rest.split()
        if number and number[0].isdigit():
            found[key] = int(number[0]) * (1024 if len(number) > 1 else 1)
    return found


def cpu_times(text: str) -> list[list[int]]:
    """``/proc/stat``: [busy, total] ticks, all cores together first, then each."""
    rows = []
    for line in text.splitlines():
        if not line.startswith("cpu"):
            break
        numbers = [int(n) for n in line.split()[1:9]]
        total = sum(numbers)
        rows.append([total - numbers[3] - (numbers[4] if len(numbers) > 4 else 0), total])
    return rows


def disk_io(text: str) -> dict[str, list[int]]:
    """``/proc/diskstats``: whole disks only, bytes [read, written]."""
    found = {}
    for line in text.splitlines():
        part = line.split()
        if len(part) >= 10 and re.fullmatch(r"(sd[a-z]+|vd[a-z]+|xvd[a-z]+|hd[a-z]+|nvme\d+n\d+|mmcblk\d+)", part[2]):
            found[part[2]] = [int(part[5]) * SECTOR, int(part[9]) * SECTOR]
    return found


def net_io(text: str) -> dict[str, list[int]]:
    """``/proc/net/dev``: bytes [received, sent] of the interfaces that lead somewhere."""
    found = {}
    for line in text.splitlines()[2:]:
        name, _, rest = line.partition(":")
        name, numbers = name.strip(), rest.split()
        if len(numbers) >= 9 and not re.match(r"(lo|veth|br-|docker|virbr|cni|flannel|cali|tun|tap|dummy|sit|ip6)", name):
            found[name] = [int(numbers[0]), int(numbers[8])]
    return found


def mounts(text: str) -> list[dict]:
    rows, seen = [], set()
    for line in text.splitlines():
        part = line.split()
        if len(part) < 3 or part[2] not in LOCAL_FS or part[0] in seen or part[0].startswith("/dev/loop"):
            continue
        seen.add(part[0])
        rows.append({"device": part[0], "path": part[1].replace("\\040", " "), "fs": part[2]})
    return rows


def _space(row: dict) -> dict | None:
    try:
        info = os.statvfs(row["path"])
    except OSError:
        return None
    total, free = info.f_blocks * info.f_frsize, info.f_bavail * info.f_frsize
    used = (info.f_blocks - info.f_bfree) * info.f_frsize
    return {**row, "total": total, "used": used, "free": free, "inodes": info.f_files, "inodes_free": info.f_favail} if total else None


def temperature() -> float | None:
    hottest = None
    for zone in Path("/sys/class/hwmon").glob("hwmon*"):
        if _read(zone / "name").strip() in ("coretemp", "k10temp", "zenpower", "cpu_thermal"):
            for sensor in zone.glob("temp*_input"):
                with contextlib.suppress(ValueError):
                    hottest = max(hottest or 0.0, int(_read(sensor)) / 1000)
    return hottest


def stats() -> dict:
    """Counters as they stand; the page takes the difference of two of these, so nothing is remembered here."""
    memory = meminfo(_read(PROC / "meminfo"))
    load = _read(PROC / "loadavg").split()
    return {
        "at": time.monotonic(), "time": time.time(), "cpu": cpu_times(_read(PROC / "stat")), "load": [float(n) for n in load[:3]],
        "tasks": load[3] if len(load) > 3 else "",
        "memory": {"total": memory.get("MemTotal", 0), "available": memory.get("MemAvailable", 0),
                   "cached": memory.get("Cached", 0) + memory.get("Buffers", 0),
                   "swap_total": memory.get("SwapTotal", 0), "swap_free": memory.get("SwapFree", 0)},
        "disk": disk_io(_read(PROC / "diskstats")), "net": net_io(_read(PROC / "net/dev")),
        "space": [row for row in map(_space, mounts(_read(PROC / "mounts"))) if row],
        "uptime": float((_read(PROC / "uptime").split() or ["0"])[0]), "temperature": temperature()}


@op("sys.stats")
async def _stats(call: Call, args: dict) -> dict:
    """The counters, and when the folders in ``watch`` last changed (a file window that shows one looks again)."""
    found = await asyncio.to_thread(stats)
    if args.get("watch"):
        found["folders"] = await asyncio.to_thread(call.desk.changed, args["watch"])
    return found


async def _desktop(call: Call) -> str:
    """The account's own desktop folder: where a desktop environment here would look (xdg-user-dirs), else ``~/Desktop``."""
    named = ""
    with contextlib.suppress(OpError):
        named = await call.text("sed", "-n", 's/^XDG_DESKTOP_DIR="\\(.*\\)"$/\\1/p', posixpath.join(call.home, ".config/user-dirs.dirs"), check=False)
    path = posixpath.normpath(named.strip().split("\n")[-1].replace("$HOME", call.home, 1) or "/")
    return path if path.startswith("/") and path not in ("/", posixpath.normpath(call.home)) else posixpath.join(call.home, "Desktop")


def os_release(text: str) -> dict[str, str]:
    return {key: value.strip().strip('"') for key, _, value in (line.partition("=") for line in text.splitlines()) if value}


def timezone() -> str:
    """The zone's name, for the clock on the page: where /etc/localtime leads."""
    with contextlib.suppress(OSError):
        return os.readlink("/etc/localtime").rpartition("zoneinfo/")[2]
    return _read("/etc/timezone").strip()


def _identity() -> dict:
    release = os_release(_read("/etc/os-release"))
    info = _read(PROC / "cpuinfo")
    model = re.search(r"^(?:model name|Hardware|Model)\s*:\s*(.+)$", info, re.M)
    host = os.uname()
    return {"hostname": host.nodename, "os": release.get("PRETTY_NAME", "Linux"), "distro": release.get("ID", ""),
            "like": release.get("ID_LIKE", ""), "kernel": host.release, "arch": host.machine,
            "cpu": model.group(1).strip() if model else host.machine, "cores": os.cpu_count() or 1,
            "memory": meminfo(_read(PROC / "meminfo")).get("MemTotal", 0),
            "product": _read("/sys/class/dmi/id/product_name").strip(), "timezone": timezone(),
            "reboot_needed": os.path.exists("/run/reboot-required")}


@op("sys.hello")
async def _hello(call: Call, args: dict) -> dict:
    facts = await asyncio.to_thread(_identity)
    groups = set()
    if call.uid:
        with contextlib.suppress(OpError):
            groups = set((await call.text("id", "-Gn", check=False)).split())
    addresses = []
    with contextlib.suppress(OpError, ValueError):
        for link in json.loads(await call.text("ip", "-j", "addr") or "[]"):
            if re.match(r"(lo|veth|br-|docker|virbr)", link.get("ifname", "")):
                continue
            addresses += [{"name": link["ifname"], "address": a["local"], "family": a["family"]}
                          for a in link.get("addr_info", []) if a.get("scope") == "global"]
    virtual = (await call.run("systemd-detect-virt", check=False)).text.strip()
    desktop = await _desktop(call)
    call.desk.seen(desktop)
    return {**facts, "addresses": addresses, "virtual": "" if virtual == "none" else virtual, "user": call.user,
            "home": call.home, "desktop": desktop, "admin": "root" if call.uid == 0 else "sudo" if groups & {"sudo", "wheel", "admin"} else "none",
            "programs": [name for name in PROGRAMS if call.has(name)]}


@op("sys.gpu")
async def _gpu(call: Call, args: dict) -> dict:
    fields = "index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw"
    rows = await call.text("nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits", timeout=10)

    def number(text: str) -> float | None:
        try:
            return float(text)
        except ValueError:
            return None
    found = []
    for line in rows.splitlines():
        part = [p.strip() for p in line.split(",")]
        if len(part) == 7:
            found.append({"index": part[0], "name": part[1], "use": number(part[2]), "memory": (number(part[3]) or 0) * 2**20,
                          "memory_total": (number(part[4]) or 0) * 2**20, "temperature": number(part[5]), "power": number(part[6])})
    return {"gpus": found}


# -- processes

_COMMANDS: dict[tuple[int, int], tuple[str, str]] = {}


def processes() -> list[list]:
    """[pid, parent, uid, state, name, command, cpu ticks, resident bytes, threads, start tick] of every process."""
    rows, alive = [], set()
    for entry in os.listdir(PROC):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as handle:
                raw = handle.read().decode("utf-8", "replace")
            end = raw.rindex(")")
            part = raw[end + 2:].split()
            pid, start = int(entry), int(part[19])
            key = (pid, start)
            alive.add(key)
            if key not in _COMMANDS:
                with open(f"/proc/{entry}/cmdline", "rb") as handle:
                    line = handle.read(400).replace(b"\0", b" ").decode("utf-8", "replace").strip()
                _COMMANDS[key] = (raw[raw.index("(") + 1:end], line)
            name, line = _COMMANDS[key]
            rows.append([pid, int(part[1]), os.stat(f"/proc/{entry}").st_uid, part[0], name, line,
                         int(part[11]) + int(part[12]), int(part[21]) * PAGE, int(part[17]), start])
        except (OSError, ValueError, IndexError):
            continue
    for key in [key for key in _COMMANDS if key not in alive]:
        del _COMMANDS[key]
    return rows


def user_names() -> dict[int, str]:
    import pwd
    return {entry.pw_uid: entry.pw_name for entry in pwd.getpwall()}


@op("sys.processes")
async def _processes(call: Call, args: dict) -> dict:
    rows, names = await asyncio.gather(asyncio.to_thread(processes), asyncio.to_thread(user_names))
    used = {row[2] for row in rows}
    return {"at": time.monotonic(), "ticks": TICKS, "cores": os.cpu_count() or 1, "rows": rows,
            "users": {uid: name for uid, name in names.items() if uid in used},
            "memory": meminfo(_read(PROC / "meminfo")).get("MemTotal", 0), "uptime": float((_read(PROC / "uptime").split() or ["0"])[0])}


SIGNALS = {"TERM": signal.SIGTERM, "KILL": getattr(signal, "SIGKILL", 9), "HUP": getattr(signal, "SIGHUP", 1),
           "STOP": getattr(signal, "SIGSTOP", 19), "CONT": getattr(signal, "SIGCONT", 18)}


@op("sys.signal", changes=True)
async def _signal(call: Call, args: dict) -> dict:
    pid, name = int(args["pid"]), str(args.get("signal") or "TERM")
    if pid <= 1 or name not in SIGNALS:
        raise OpError("不能对这个进程这样做")
    raw = _read(PROC / str(pid) / "stat")
    if not raw:
        raise OpError("这个进程已经结束", "missing")
    if args.get("start") is not None and int(raw[raw.rindex(")") + 2:].split()[19]) != int(args["start"]):
        raise OpError("这个进程号已经是另一个程序", "missing")
    await call.run("kill", f"-{name}", str(pid), root=os.stat(PROC / str(pid)).st_uid != call.uid)
    return {}


@op("sys.renice", changes=True)
async def _renice(call: Call, args: dict) -> dict:
    level = max(-20, min(19, int(args["nice"])))
    await call.run("renice", "-n", str(level), "-p", str(int(args["pid"])), root=True)
    return {}


# -- settings of the machine

def resolvers(text: str) -> list[str]:
    """``resolvectl dns``: "Global: …" and "Link 2 (eth0): …", long lists on lines of their own."""
    rows = [re.sub(r"^(Global|Link \d+ \([^)]*\)):", "", line) for line in text.splitlines()]
    return list(dict.fromkeys(address for row in rows for address in row.split()))


@op("sys.settings")
async def _settings(call: Call, args: dict) -> dict:
    clock = dict(line.partition("=")[::2] for line in (await call.text("timedatectl", "show", check=False)).splitlines())
    resolv = [line.split()[1] for line in _read("/etc/resolv.conf").splitlines() if line.startswith("nameserver") and len(line.split()) > 1]
    if call.has("resolvectl"):
        resolv = resolvers(await call.text("resolvectl", "dns", check=False)) or resolv
    swaps = [{"path": part[0], "type": part[1], "size": int(part[2]) * 1024, "used": int(part[3]) * 1024}
             for part in (line.split() for line in _read(PROC / "swaps").splitlines()[1:]) if len(part) >= 4]
    return {"hostname": os.uname().nodename, "timezone": clock.get("Timezone", ""), "ntp": clock.get("NTP") == "yes",
            "synced": clock.get("NTPSynchronized") == "yes", "time": time.time(), "dns": resolv, "swaps": swaps,
            "swappiness": _read(PROC / "sys/vm/swappiness").strip()}


@op("sys.timezones")
async def _timezones(call: Call, args: dict) -> dict:
    return {"zones": (await call.text("timedatectl", "list-timezones")).split()}


HOSTNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9-]{1,63})*")
_DNS_SCRIPT = """mkdir -p /etc/systemd/resolved.conf.d && printf '[Resolve]\\nDNS=%s\\nDomains=~.\\n' "$1" \
> /etc/systemd/resolved.conf.d/agent-nexus.conf && systemctl restart systemd-resolved"""
_DNS_CLEAR = "rm -f /etc/systemd/resolved.conf.d/agent-nexus.conf && systemctl restart systemd-resolved"
_SWAP_SCRIPT = """set -e
f=/swapfile
[ "$1" -eq 0 ] || [ "$(df --output=avail -B1M / | tail -1)" -gt "$(($1 + 512))" ] || { echo 磁盘空间不够 >&2; exit 1; }
if grep -q "^$f " /proc/swaps; then swapoff "$f"; fi
rm -f "$f"
sed -i "\\|^$f |d" /etc/fstab
[ "$1" -gt 0 ] || exit 0
dd if=/dev/zero of="$f" bs=1M count="$1" status=none
chmod 600 "$f"; mkswap "$f" >/dev/null; swapon "$f"
printf '%s none swap sw 0 0\\n' "$f" >> /etc/fstab"""


@op("sys.set", changes=True)
async def _set(call: Call, args: dict) -> dict:
    import ipaddress
    what, value = str(args.get("what")), args.get("value")
    if what == "hostname":
        if not HOSTNAME.fullmatch(str(value)):
            raise OpError("主机名只能用字母、数字、连字符和点")
        await call.run("hostnamectl", "set-hostname", str(value), root=True)
    elif what == "timezone":
        await call.run("timedatectl", "set-timezone", str(value), root=True)
    elif what == "ntp":
        await call.run("timedatectl", "set-ntp", "true" if value else "false", root=True)
    elif what == "dns":
        servers = [str(ipaddress.ip_address(str(item).strip())) for item in (value or [])][:4]
        if not os.path.isdir("/run/systemd/resolve"):
            raise OpError("这台设备没有使用 systemd-resolved，请直接编辑 /etc/resolv.conf")
        await (call.sh(_DNS_SCRIPT, " ".join(servers), root=True) if servers else call.sh(_DNS_CLEAR, root=True))
    elif what == "swap":
        size = int(value)
        if not 0 <= size <= 262144:
            raise OpError("交换空间的大小不对")
        return await call.job(f"设置交换空间 {size} MB" if size else "关闭交换空间", "sh", "-c", _SWAP_SCRIPT, "sh", str(size), root=True)
    elif what == "swappiness":
        level = max(0, min(100, int(value)))
        await call.sh('printf "vm.swappiness=%s\\n" "$1" > /etc/sysctl.d/99-agent-nexus-swappiness.conf && sysctl -q -w "vm.swappiness=$1"',
                      str(level), root=True)
    else:
        raise OpError("不认识的设置")
    return {}


@op("sys.power", changes=True)
async def _power(call: Call, args: dict) -> dict:
    action = {"reboot": "reboot", "off": "poweroff"}.get(str(args.get("action")))
    if action is None:
        raise OpError("不认识的操作")
    # answered before the machine goes away
    await call.run("systemd-run", "--on-active=2", "--timer-property=AccuracySec=200ms", "systemctl", action, root=True)
    return {}


# -- disks

@op("disk.list")
async def _disks(call: Call, args: dict) -> dict:
    tree = json.loads(await call.text("lsblk", "-J", "-b", "-o", "NAME,PATH,TYPE,SIZE,FSTYPE,MOUNTPOINT,MODEL,ROTA,LABEL,UUID"))
    space = await asyncio.to_thread(lambda: [row for row in map(_space, mounts(_read(PROC / "mounts"))) if row])
    return {"disks": [d for d in tree.get("blockdevices", []) if d.get("type") not in ("loop", "rom")], "space": space}


@op("disk.usage")
async def _usage(call: Call, args: dict) -> dict:
    """What the folders directly in ``path`` take, on its own file system."""
    path = str(args.get("path") or "/")
    result = await call.run("du", "-x", "-B1", "--max-depth=1", "--", path, root=bool(args.get("root")), check=False, timeout=90)
    rows = [line.split("\t", 1) for line in result.text.splitlines() if "\t" in line]
    found = [{"path": name, "size": int(size)} for size, name in rows if size.isdigit()]
    total = found.pop()["size"] if found else 0
    files = await call.text("find", path, "-mindepth", "1", "-maxdepth", "1", "-type", "f", "-size", "+1M", "-printf", "%s\\t%p\\n",
                            root=bool(args.get("root")), check=False)
    found += [{"path": name, "size": int(size), "file": True} for size, name in
              (line.split("\t", 1) for line in files.splitlines() if "\t" in line)]
    return {"path": path, "total": total, "entries": sorted(found, key=lambda e: -e["size"])[:200],
            "partial": b"cannot" in result.err}


@op("disk.mount", changes=True)
async def _mount(call: Call, args: dict) -> dict:
    device, path = str(args.get("device") or ""), str(args.get("path") or "")
    if not re.fullmatch(r"/dev/[A-Za-z0-9/_-]+", device):
        raise OpError("不认识的磁盘")
    if args.get("off"):
        await call.run("umount", "--", device, root=True)
        return {}
    if not path.startswith("/") or path == "/":
        raise OpError("挂载位置必须是一个文件夹的完整路径")
    await call.sh('mkdir -p -- "$2" && mount -- "$1" "$2"', device, path, root=True)
    if args.get("keep"):
        await call.sh('u=$(blkid -s UUID -o value -- "$1"); t=$(blkid -s TYPE -o value -- "$1"); [ -n "$u" ] && '
                      'grep -q "UUID=$u " /etc/fstab || printf "UUID=%s %s %s defaults,nofail 0 2\\n" "$u" "$2" "$t" >> /etc/fstab',
                      device, path, root=True)
    return {}
