"""Running the server desktop's operations: who as, with what limits, and what is written down.

Who may ask is decided before this: exactly who may open a remote terminal here. Commands run as the account that
terminal logs in as (``accounts.terminal``), so the desktop can do what a shell there can and no more. What needs an
administrator goes through ``sudo``: without a password where the system allows that, else with the one the user types
(``code: "sudo"`` asks the page for it). It is handed to sudo on its stdin, never kept, logged or put in an argument.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import secrets
import shlex
import shutil
import signal
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..features import SYSTEM as FEATURE

log = logging.getLogger(__name__)
#: what one command may print before it is cut
OUT_MAX = 2 * 1024 * 1024
#: commands running for desktops at once, and jobs kept with their output
COMMANDS_AT_ONCE = 8
JOBS_KEPT = 30
JOB_OUTPUT = 512 * 1024
#: a sudo password that worked is not checked again for this long (only its salted digest is remembered)
SUDO_CHECKED_S = 900.0
HISTORY_MAX = 1024 * 1024
FOLDERS_WATCHED = 200
PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"


class OpError(Exception):
    """A refusal shown as it is; ``code`` tells the page what to offer (``sudo``: ask for the password)."""

    def __init__(self, message: str, code: str = "failed", **extra: Any):
        super().__init__(message)
        self.code, self.extra = code, extra

    def body(self) -> dict:
        return {"error": str(self), "code": self.code, **self.extra}


def available() -> bool:
    """Linux with systemd, the first systems supported (Ubuntu, Debian)."""
    return sys.platform.startswith("linux") and os.path.isdir("/run/systemd/system")


OPS: dict[str, tuple[Callable[["Call", dict], Awaitable[Any]], bool]] = {}


def op(name: str, *, changes: bool = False):
    """Register an operation. ``changes``: it alters the system, so it is written to the history."""
    def register(fn):
        OPS[name] = (fn, changes)
        return fn
    return register


@dataclass
class Result:
    code: int
    out: bytes
    err: bytes
    cut: bool = False

    @property
    def text(self) -> str:
        return self.out.decode("utf-8", "replace")

    @property
    def error(self) -> str:
        return (self.err or self.out).decode("utf-8", "replace").strip()


@dataclass
class Job:
    """A command that may take minutes: its output is read in pieces while it runs."""
    id: str
    title: str
    command: str
    started: float
    state: str = "running"
    code: int | None = None
    ended: float | None = None
    output: bytearray = field(default_factory=bytearray)
    dropped: int = 0
    process: Any = None
    task: Any = None

    def add(self, data: bytes) -> None:
        self.output += data
        extra = len(self.output) - JOB_OUTPUT
        if extra > 0:
            del self.output[:extra]
            self.dropped += extra

    def facts(self) -> dict:
        return {"id": self.id, "title": self.title, "command": self.command, "state": self.state, "code": self.code,
                "started": self.started, "ended": self.ended, "size": self.dropped + len(self.output)}


async def _read(stream, limit: int) -> tuple[bytes, bool]:
    parts, size = [], 0
    while data := await stream.read(65536):
        if size < limit:
            parts.append(data[:limit - size])
        size += len(data)
        if size > 8 * limit:
            break
    return b"".join(parts), size > limit


def _stop(process) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGTERM)


class ServerDesktop:
    def __init__(self, account: Callable[[], Any] | None = None, *, history: Path | None = None):
        self.account = account or (lambda: None)
        self.history = history
        self.jobs: dict[str, Job] = {}
        self.slots: asyncio.Semaphore | None = None
        self._salt = secrets.token_bytes(16)
        #: (uid, digest of the password) -> when it was last found right; (uid,) -> sudo needs no password
        self._sudo: dict[tuple, float] = {}
        #: folders the account has listed: only of these does ``sys.stats`` say when they last changed
        self._listed: dict[str, None] = {}

    def seen(self, path: str) -> None:
        self._listed.pop(path, None)
        self._listed[path] = None
        if len(self._listed) > FOLDERS_WATCHED:
            del self._listed[next(iter(self._listed))]

    def changed(self, paths: Any) -> dict[str, int]:
        """When each of the folders on the page last changed (microseconds; 0: it is not there)."""
        found = {}
        for path in paths[:40] if isinstance(paths, list) else ():
            if isinstance(path, str) and path in self._listed:
                try:
                    found[path] = os.stat(path).st_mtime_ns // 1000
                except OSError:
                    found[path] = 0
        return found

    async def call(self, params: Any, caller: str = "") -> dict:
        """One operation: ``{"op", "args", "sudo"}`` -> ``{"ok": …}`` or ``{"error", "code"}``."""
        from . import containers, files, network, services, software, system  # noqa: F401 -- they fill OPS
        params = params if isinstance(params, dict) else {}
        name, args = str(params.get("op") or ""), params.get("args")
        fn, changes = OPS.get(name, (None, False))
        if fn is None:
            return {"error": f"这台设备的版本不支持这个操作（{name[:40]}）", "code": "unknown_op"}
        if self.slots is None:
            self.slots = asyncio.Semaphore(COMMANDS_AT_ONCE)
        password = params.get("sudo")
        run = Call(self, password if isinstance(password, str) and password else None)
        started = time.time()
        error = ""
        try:
            return {"ok": await fn(run, args if isinstance(args, dict) else {})}
        except OpError as exc:
            error = str(exc)
            return exc.body()
        except (OSError, ValueError, TypeError, KeyError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            log.info("server desktop %s failed: %s", name, error)
            return {"error": error, "code": "failed"}
        finally:
            if changes:
                self.note({"at": round(started, 3), "by": caller, "op": name, "commands": run.commands[-6:],
                           "ms": round((time.time() - started) * 1000), **({"error": error[:300]} if error else {})})

    async def rpc(self, params: dict) -> dict:
        """The gateway's reverse RPC ``sys_call``; ``by`` is who asked it."""
        return await self.call(params, str(params.get("by") or "")[:80])

    def busy(self) -> bool:
        return any(job.state == "running" for job in self.jobs.values())

    # -- what was done here (操作记录)
    def note(self, entry: dict) -> None:
        if self.history is None:
            return
        with contextlib.suppress(OSError):
            self.history.parent.mkdir(parents=True, exist_ok=True)
            if self.history.exists() and self.history.stat().st_size > HISTORY_MAX:
                os.replace(self.history, self.history.with_suffix(".old"))
            fd = os.open(self.history, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def close(self) -> None:
        for job in self.jobs.values():
            if job.state == "running" and job.process is not None:
                _stop(job.process)


class Call:
    """One operation while it runs: the commands it starts, as whom, with which sudo password."""

    def __init__(self, desk: ServerDesktop, password: str | None):
        self.desk, self.password = desk, password
        self.commands: list[str] = []
        self.who = desk.account()

    @property
    def uid(self) -> int:
        return self.who.uid if self.who is not None else os.geteuid()

    @property
    def home(self) -> str:
        return self.who.home if self.who is not None else str(Path.home())

    @property
    def user(self) -> str:
        if self.who is not None:
            return self.who.name
        import pwd
        return pwd.getpwuid(os.geteuid()).pw_name

    @staticmethod
    def has(program: str) -> bool:
        return shutil.which(program, path=PATH) is not None

    def _env(self) -> dict:
        from .. import paths
        env = self.who.env() if self.who is not None else paths.clean_env()
        for key in ("LANGUAGE", "LS_COLORS", "DISPLAY", "WAYLAND_DISPLAY"):
            env.pop(key, None)
        env.update(PATH=PATH, LC_ALL="C.UTF-8", LANG="C.UTF-8", TERM="dumb", PAGER="cat", SYSTEMD_PAGER="",
                   SYSTEMD_COLORS="0", GIT_TERMINAL_PROMPT="0", DEBIAN_FRONTEND="noninteractive")
        return env

    async def _spawn(self, argv: list[str], *, stdin: bool, cwd: str | None = None, merge: bool = False):
        extra = self.who.popen_args() if self.who is not None and self.who.uid != os.geteuid() else {}
        try:
            return await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT if merge else asyncio.subprocess.PIPE,
                env=self._env(), cwd=cwd or "/", start_new_session=True, **extra)
        except FileNotFoundError:
            raise OpError(f"这台设备没有安装 {argv[0]}", "missing", program=argv[0]) from None

    async def _plain(self, argv: list[str], data: bytes | None, timeout: float, cwd: str | None, limit: int) -> Result:
        process = await self._spawn(argv, stdin=data is not None, cwd=cwd)

        async def feed():
            if data is None:
                return
            with contextlib.suppress(ConnectionError):
                process.stdin.write(data)
                await process.stdin.drain()
            process.stdin.close()
        try:
            (out, cut), (err, _), _ = await asyncio.wait_for(
                asyncio.gather(_read(process.stdout, limit), _read(process.stderr, 65536), feed()), timeout)
            if cut:
                _stop(process)
            code = await asyncio.wait_for(process.wait(), 10)
        except asyncio.TimeoutError:
            raise OpError(f"{os.path.basename(argv[0])} 超过 {timeout:.0f} 秒没有完成", "timeout") from None
        finally:
            if process.returncode is None:
                _stop(process)
        return Result(code, out, err, cut)

    async def _sudo_prefix(self) -> tuple[list[str], bytes]:
        """How sudo is asked here: (its argv, what goes to its stdin first)."""
        now, uid = time.monotonic(), self.uid
        remembered = self.desk._sudo
        if now - remembered.get((uid,), -1e9) < SUDO_CHECKED_S:
            return ["sudo", "-n", "--"], b""
        if not self.has("sudo"):
            raise OpError(f"需要管理员权限：这台设备的执行账户 {self.user} 不是 root，也没有安装 sudo", "denied")
        if (await self._plain(["sudo", "-k", "-n", "true"], None, 15, None, 4096)).code == 0:
            remembered[(uid,)] = now
            return ["sudo", "-n", "--"], b""
        if self.password is None:
            raise OpError(f"需要 {self.user} 的管理员密码", "sudo", user=self.user)
        # -k: read the password every time, so that it never becomes the command's own input
        line = self.password.encode() + b"\n"
        if b"\n" in line[:-1]:
            raise OpError("密码不正确", "sudo", user=self.user, wrong=True)
        key = (uid, hashlib.sha256(self.desk._salt + line).digest())
        if now - remembered.get(key, -1e9) >= SUDO_CHECKED_S:
            checked = await self._plain(["sudo", "-k", "-S", "-p", "", "true"], line, 20, None, 4096)
            if checked.code != 0:
                if "sudoers" in checked.error or "not allowed" in checked.error:
                    raise OpError(f"{self.user} 没有使用 sudo 的权限", "denied")
                raise OpError("密码不正确", "sudo", user=self.user, wrong=True)
            for old in [k for k, at in remembered.items() if now - at >= SUDO_CHECKED_S]:
                del remembered[old]
            remembered[key] = now
        return ["sudo", "-k", "-S", "-p", "", "--"], line

    async def _argv(self, argv: tuple, root: bool, stdin: bytes | None, user: str = "") -> tuple[list[str], bytes | None]:
        line = [str(part) for part in argv]
        self.commands.append(("sudo " if root and self.uid else "") + shlex.join(line)[:600])
        if user:  # another account of the system, e.g. postgres
            root, line = True, ["runuser", "-u", user, "--", *line]
        if not root or self.uid == 0:
            return line, stdin
        prefix, first = await self._sudo_prefix()
        # sudo clears the environment: what the parsers rely on is set again
        line = [*prefix, "env", "LC_ALL=C.UTF-8", "DEBIAN_FRONTEND=noninteractive", "SYSTEMD_PAGER=", f"PATH={PATH}", *line]
        return line, (first + (stdin or b"")) if first or stdin is not None else None

    async def run(self, *argv, root: bool = False, stdin: bytes | None = None, timeout: float = 25, check: bool = True,
                  cwd: str | None = None, limit: int = OUT_MAX, user: str = "") -> Result:
        async with self.desk.slots:
            line, data = await self._argv(argv, root, stdin, user)
            result = await self._plain(line, data, timeout, cwd, limit)
        if check and result.code != 0:
            raise failure(result, str(argv[0]))
        return result

    async def text(self, *argv, **options) -> str:
        return (await self.run(*argv, **options)).text

    async def sh(self, script: str, *args, **options) -> Result:
        """A fixed ``script``; what comes from the caller is only ever an argument (``"$1"``)."""
        return await self.run("sh", "-c", script, "sh", *args, **options)

    # -- jobs
    async def job(self, title: str, *argv, root: bool = False, wait: float = 1.2, cwd: str | None = None,
                  stdin: bytes | None = None, user: str = "") -> dict:
        """Start a long command; ``{"job": facts}``, already over when it was quick."""
        line, data = await self._argv(argv, root, stdin, user)
        process = await self._spawn(line, stdin=data is not None, cwd=cwd, merge=True)
        entry = Job(secrets.token_hex(6), title, self.commands[-1], time.time(), process=process)
        jobs = self.desk.jobs
        jobs[entry.id] = entry
        for old in [j.id for j in jobs.values() if j.state != "running"][:max(0, len(jobs) - JOBS_KEPT)]:
            del jobs[old]

        async def follow():
            if data is not None:
                with contextlib.suppress(ConnectionError):
                    process.stdin.write(data)
                    await process.stdin.drain()
                process.stdin.close()
            while part := await process.stdout.read(16384):
                entry.add(part)
            entry.code = await process.wait()
            entry.state = "stopped" if entry.state == "stopping" else "done" if entry.code == 0 else "failed"
            entry.ended = time.time()
        entry.task = asyncio.create_task(follow())
        await asyncio.wait({entry.task}, timeout=wait)
        return {"job": entry.facts()}


def failure(result: Result, program: str = "") -> OpError:
    """What went wrong in the system's own words, with a code for what the page can help with."""
    text = result.error
    lower = text.lower()
    if any(words in lower for words in ("permission denied", "access denied", "operation not permitted", "must be root",
                                        "authentication is required", "interactive authentication", "are you root")):
        return OpError(f"没有权限：{text[:400]}", "permission")
    if "no such file or directory" in lower:
        return OpError(f"不存在：{text[:400]}", "missing_path")
    return OpError(text[:800] or f"{program} 失败（退出码 {result.code}）", "failed", exit=result.code)


# -- operations about the desktop itself

@op("job.list")
async def _jobs(call: Call, args: dict) -> dict:
    return {"jobs": [job.facts() for job in sorted(call.desk.jobs.values(), key=lambda j: -j.started)]}


@op("job.read")
async def _job(call: Call, args: dict) -> dict:
    job = call.desk.jobs.get(str(args.get("id")))
    if job is None:
        raise OpError("这个任务已经不在了", "missing")
    if job.state == "running" and args.get("wait"):
        await asyncio.wait({job.task}, timeout=min(5.0, float(args["wait"])))
    offset = max(int(args.get("offset") or 0), job.dropped)
    data = bytes(job.output[offset - job.dropped:][:256 * 1024])
    return {**job.facts(), "offset": offset + len(data), "text": data.decode("utf-8", "replace")}


@op("job.stop", changes=True)
async def _job_stop(call: Call, args: dict) -> dict:
    job = call.desk.jobs.get(str(args.get("id")))
    if job is None or job.state != "running":
        return {}
    call.commands.append(f"stop: {job.command}")
    job.state = "stopping"
    try:
        os.killpg(job.process.pid, signal.SIGTERM)
    except PermissionError:  # started through sudo
        await call.run("kill", "-TERM", f"-{job.process.pid}", root=True)
    except ProcessLookupError:
        pass
    await asyncio.wait({job.task}, timeout=3)
    return job.facts()


@op("history")
async def _history(call: Call, args: dict) -> dict:
    def read() -> list[dict]:
        path, rows = call.desk.history, []
        if path is None:
            return rows
        for name in (path.with_suffix(".old"), path):
            with contextlib.suppress(OSError):
                rows += name.read_text(encoding="utf-8").splitlines()
        found = []
        for row in rows[-500:]:
            with contextlib.suppress(ValueError):
                found.append(json.loads(row))
        return found[::-1]
    return {"entries": await asyncio.to_thread(read)}
