"""systemd services and timers, the journal, and cron."""
from __future__ import annotations

import json
import re

from .core import Call, OpError, op

UNIT = re.compile(r"[A-Za-z0-9:_.\\@-]{1,240}\.(service|timer|socket|target|mount|path|slice)")
SHOWN = ("Id", "Description", "LoadState", "ActiveState", "SubState", "UnitFileState", "FragmentPath", "MainPID", "ExecStart", "MemoryCurrent",
         "CPUUsageNSec", "TasksCurrent", "ActiveEnterTimestamp", "NRestarts", "User", "WorkingDirectory", "TriggeredBy", "DropInPaths",
         "Result", "Restart")


def unit(name) -> str:
    value = str(name or "")
    if not UNIT.fullmatch(value) or value.startswith("-"):
        raise OpError("服务名无效")
    return value


def properties(text: str) -> list[dict]:
    """``systemctl show``: one dict per unit, units separated by an empty line."""
    found, now = [], {}
    for line in [*text.splitlines(), ""]:
        if not line:
            if now:
                found.append(now)
            now = {}
            continue
        key, _, value = line.partition("=")
        now[key] = value
    return found


def unit_rows(units: str, files: str) -> list[dict]:
    """``list-units`` and ``list-unit-files`` as one list: a unit that is off is only in the second."""
    rows = {}
    for line in units.splitlines():
        part = line.replace("●", " ").split(None, 4)
        if len(part) >= 4:
            rows[part[0]] = {"name": part[0], "load": part[1], "active": part[2], "sub": part[3], "description": part[4] if len(part) > 4 else "",
                             "enabled": ""}
    for line in files.splitlines():
        part = line.split()
        if len(part) >= 2:
            row = rows.setdefault(part[0], {"name": part[0], "load": "", "active": "inactive", "sub": "dead", "description": ""})
            row["enabled"] = part[1]
    return sorted(rows.values(), key=lambda row: row["name"].lower())


@op("svc.list")
async def _list(call: Call, args: dict) -> dict:
    import asyncio
    kind = "timer" if args.get("kind") == "timer" else "service"
    flags = ("--plain", "--no-legend", "--no-pager", "--full")
    units, files = await asyncio.gather(call.text("systemctl", "list-units", f"--type={kind}", "--all", *flags),
                                        call.text("systemctl", "list-unit-files", f"--type={kind}", *flags))
    return {"units": unit_rows(units, files)}


@op("svc.show")
async def _show(call: Call, args: dict) -> dict:
    name = unit(args.get("name"))
    found = properties(await call.text("systemctl", "show", name, "--no-pager", "--property=" + ",".join(SHOWN)))
    text = await call.text("systemctl", "cat", name, "--no-pager", check=False)
    return {"facts": found[0] if found else {}, "text": text}


ACTIONS = ("start", "stop", "restart", "reload", "enable", "disable", "mask", "unmask", "reset-failed")


@op("svc.act", changes=True)
async def _act(call: Call, args: dict) -> dict:
    name, action = unit(args.get("name")), str(args.get("action"))
    if action not in ACTIONS:
        raise OpError("不认识的操作")
    if name.startswith("agent-nexus") and action in ("stop", "disable", "mask"):
        raise OpError("这是桌面自己所在的服务，停掉后就连不上这台设备了")
    result = await call.run("systemctl", action, name, root=True, timeout=95, check=False)
    if result.code != 0:
        why = await call.text("journalctl", "-u", name, "-n", "12", "--no-pager", "-o", "cat", root=True, check=False)
        raise OpError((result.error + ("\n\n" + why if why.strip() else ""))[:2000], "failed")
    return {}


def service_text(spec: dict) -> str:
    """A unit file for a program that should keep running (进程守护)."""
    def line(key: str, limit: int = 1000) -> str:
        value = str(spec.get(key) or "").strip()
        if "\n" in value or "\r" in value or len(value) > limit:
            raise OpError("每一项只能写一行")
        return value
    command = line("exec", 4000)
    if not command.startswith("/"):
        raise OpError("启动命令要从程序的完整路径写起，例如 /usr/bin/node /srv/app/index.js")
    rows = ["[Unit]", f"Description={line('description') or line('name')}", "After=network-online.target", "Wants=network-online.target", "",
            "[Service]", f"ExecStart={command}"]
    if line("cwd"):
        rows.append(f"WorkingDirectory={line('cwd')}")
    if line("user"):
        rows.append(f"User={line('user')}")
    for item in str(spec.get("env") or "").splitlines():
        if item.strip():
            if not re.match(r"[A-Za-z_][A-Za-z0-9_]*=", item.strip()):
                raise OpError("环境变量每行写一个 名称=值")
            quoted = item.strip().replace("\\", "\\\\").replace('"', '\\"')
            rows.append(f'Environment="{quoted}"')
    restart = line("restart") or "always"
    if restart not in ("always", "on-failure", "no"):
        raise OpError("重启方式不对")
    rows += [f"Restart={restart}", "RestartSec=3", "", "[Install]", "WantedBy=multi-user.target", ""]
    return "\n".join(rows)


@op("svc.create", changes=True)
async def _create(call: Call, args: dict) -> dict:
    name = unit(str(args.get("name") or "").removesuffix(".service") + ".service")
    text = service_text({**args, "name": name})
    path = f"/etc/systemd/system/{name}"
    await call.sh('[ ! -e "$1" ] || { echo "已经有这个服务" >&2; exit 1; }; cat > "$1" && systemctl daemon-reload', path, root=True,
                  stdin=text.encode())
    if args.get("start", True):
        await call.run("systemctl", "enable", "--now", name, root=True, timeout=60)
    return {"name": name, "path": path}


@op("svc.remove", changes=True)
async def _remove(call: Call, args: dict) -> dict:
    """Only what was made by hand (in /etc/systemd/system), never a package's unit."""
    name = unit(args.get("name"))
    await call.sh('f="/etc/systemd/system/$1"; [ -f "$f" ] && [ ! -L "$f" ] || { echo "这个服务由软件包提供，请卸载软件包" >&2; exit 1; }; '
                  'systemctl disable --now "$1"; rm -f -- "$f"; systemctl daemon-reload; systemctl reset-failed "$1" 2>/dev/null; :', name,
                  root=True, timeout=95)
    return {}


# -- the journal

PRIORITIES = {"error": "3", "warning": "4", "info": "6", "all": "7"}
SINCE = {"hour": "-1h", "day": "-1d", "week": "-7d", "month": "-30d"}


def journal_rows(text: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        message = entry.get("MESSAGE")
        if isinstance(message, list):  # bytes that are not text
            message = bytes(n for n in message if isinstance(n, int) and 0 <= n < 256).decode("utf-8", "replace")
        rows.append({"cursor": entry.get("__CURSOR"), "at": int(entry.get("__REALTIME_TIMESTAMP") or 0) / 1e6,
                     "level": int(entry.get("PRIORITY") or 6), "unit": entry.get("_SYSTEMD_UNIT") or entry.get("UNIT") or "",
                     "from": entry.get("SYSLOG_IDENTIFIER") or entry.get("_COMM") or "", "pid": entry.get("_PID") or "",
                     "message": str(message or "")[:8000]})
    return rows


@op("log.read")
async def _log(call: Call, args: dict) -> dict:
    command = ["journalctl", "-o", "json", "--no-pager", "-q",
               "--output-fields=MESSAGE,PRIORITY,_SYSTEMD_UNIT,UNIT,SYSLOG_IDENTIFIER,_COMM,_PID"]
    if args.get("cursor"):
        command += ["--after-cursor", str(args["cursor"])[:400], "-n", "500"]
    else:
        command += ["-n", str(max(1, min(2000, int(args.get("lines") or 300))))]
        if args.get("since") in SINCE:
            command += ["--since", SINCE[args["since"]]]
    if args.get("unit"):
        command += ["-u", unit(args["unit"])]
    if args.get("level") in PRIORITIES:
        command += ["-p", PRIORITIES[args["level"]]]
    if args.get("kernel"):
        command.append("-k")
    if args.get("boot"):
        command.append("-b")
    if args.get("find"):
        command += ["-g", re.escape(str(args["find"])[:200]), "--case-sensitive=no"]
    root = bool(args.get("root"))
    result = await call.run(*command, root=root, check=False, timeout=40)
    if result.code != 0 and not result.out and result.err and b"No entries" not in result.err:
        from .core import failure
        raise failure(result)
    limited = False
    if not root and call.uid:
        groups = (await call.text("id", "-Gn", check=False)).split()
        limited = not {"adm", "systemd-journal"} & set(groups)
    return {"entries": journal_rows(result.text), "limited": limited}


@op("log.size")
async def _journal_size(call: Call, args: dict) -> dict:
    return {"text": (await call.text("journalctl", "--disk-usage", check=False)).strip()}


@op("log.trim", changes=True)
async def _trim(call: Call, args: dict) -> dict:
    size = max(50, min(20000, int(args.get("mb") or 500)))
    return {"text": (await call.run("journalctl", f"--vacuum-size={size}M", root=True, timeout=60)).error}


# -- cron

def cron_rows(text: str, *, with_user: bool = False) -> list[dict]:
    """The jobs of a crontab, with the line each stands on; a job commented out as ``#~ `` is one switched off here."""
    rows = []
    for number, raw in enumerate(text.splitlines()):
        off = raw.startswith("#~ ")
        line = raw[3:].strip() if off else raw.strip()
        if not line or line.startswith("#") or re.match(r"[A-Za-z_][A-Za-z0-9_]*\s*=", line):
            continue
        part = line.split(None, 1 if line.startswith("@") else 5)
        when = part[0] if line.startswith("@") else " ".join(part[:5])
        rest = part[1] if line.startswith("@") and len(part) > 1 else part[5] if len(part) > 5 else ""
        if not rest:
            continue
        user = ""
        if with_user:
            user, _, rest = rest.partition(" ")
        rows.append({"line": number, "when": when, "command": rest.strip(), "user": user, "on": not off})
    return rows


@op("cron.list")
async def _cron(call: Call, args: dict) -> dict:
    root = bool(args.get("root"))
    mine = await call.run("crontab", "-l", root=root, check=False) if call.has("crontab") else None
    text = mine.text if mine is not None and mine.code == 0 else ""
    system = await call.sh('for f in /etc/crontab /etc/cron.d/*; do [ -f "$f" ] && printf "\\001%s\\n" "$f" && cat -- "$f"; done; :', check=False)
    rows = []
    for block in system.text.split("\x01")[1:]:
        path, _, body = block.partition("\n")
        rows += [{**row, "file": path} for row in cron_rows(body, with_user=True)]
    timers = properties(await call.text("systemctl", "show", "*.timer", "--no-pager", check=False,
                                        *("--property=" + "Id,Description,ActiveState,NextElapseUSecRealtime,LastTriggerUSec,Unit",)))
    return {"available": call.has("crontab"), "text": text, "jobs": cron_rows(text), "system": rows, "timers": timers}


@op("cron.save", changes=True)
async def _cron_save(call: Call, args: dict) -> dict:
    text, seen, root = str(args.get("text") or ""), args.get("seen"), bool(args.get("root"))
    if seen is not None:
        now = await call.run("crontab", "-l", root=root, check=False)
        if (now.text if now.code == 0 else "") != seen:
            raise OpError("计划任务在打开之后被别的程序改过，请刷新后再改", "changed")
    await call.run("crontab", "-", root=root, stdin=(text.rstrip("\n") + "\n").encode() if text.strip() else b"")
    return {}
