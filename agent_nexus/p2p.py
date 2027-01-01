"""The P2P tunnels (muxi-p2p, ``p2p/1``): one ``muxi-p2p-agent connect-daemon`` per device.

That one process (:class:`Daemon`) does both halves:

* serving (:class:`AgentSidecar`): it registers with the gateway's signaling (``<gateway>/p2p``)
  under the device's id and answers hole punching, carrying the streams it accepts to this
  device's :class:`~agent_nexus.remote_hub.RemoteHub`;
* connecting (:class:`Connector`): for a terminal or desktop on another device, direct routes
  first (IPv6, LAN, a router mapping), then UDP + QUIC and TCP hole punching. Each target gets a
  loopback port; each connection to it is one stream to that device. A tunnel is kept while in
  use (and a while after).

The binary comes from ``ANX_MUXI_P2P``, ``<root>/tools/``, or PATH. Without it everything
still works through the gateway relay, only slower.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Callable

from . import paths

log = logging.getLogger(__name__)
FEATURE = "p2p/1"
EXE = "muxi-p2p-agent.exe" if sys.platform == "win32" else "muxi-p2p-agent"
CONNECT_TIMEOUT_S = 25.0
#: a tunnel that is only a TCP hole: UDP is tried again after this long, then at doubling pauses
UDP_RETRY_S = 20.0
UDP_RETRY_MAX_S = 300.0
START_TIMEOUT_S = 30.0  # a busy computer right after boot, an antivirus reading the program first
IDLE_S = 1800.0
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


ANDROID_LIBS_ENV = "ANX_ANDROID_NATIVE_LIBS"   # the APK's nativeLibraryDir, set by the Android app
ANDROID_EXE = "libmuxip2p.so"                  # Android only runs lib*.so files extracted there
# .NET's OpenSSL shim on bionic dlopens these exact names (not .so.3; without them it gets the
# system's BoringSSL and aborts on a missing symbol). The app ships OpenSSL for Python under its
# own names, so they are linked in a writable folder put first on LD_LIBRARY_PATH.
ANDROID_SSL_LINKS = {
    "libssl.so": "libssl_python.so", "libcrypto.so": "libcrypto_python.so",
    "libssl.so.3": "libssl_python.so", "libcrypto.so.3": "libcrypto_python.so",
}


def binary(root: Path | None = None) -> str | None:
    explicit = os.environ.get("ANX_MUXI_P2P")
    if explicit and Path(explicit).is_file():
        return explicit
    native = os.environ.get(ANDROID_LIBS_ENV)
    if native:
        exe = Path(native) / ANDROID_EXE
        return str(exe) if exe.is_file() else None
    # the root's tools, the runtime's (beside its .venv; frozen: beside core), the checkout's
    extra = [paths.program_dir() / "tools"] if paths.is_frozen() else []
    for base in ([Path(root) / "tools"] if root else []) + [Path(sys.prefix).parent / "tools", *extra,
                                                             Path(__file__).resolve().parents[1] / "tools"]:
        if (base / EXE).is_file():
            return str(base / EXE)
    return shutil.which(EXE)


def _free_port(preferred: int) -> int:
    """``preferred`` when nothing listens there (a stable port helps router mappings), else any."""
    import socket
    for port in (preferred, 0):
        family = socket.AF_INET6 if socket.has_ipv6 else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("::" if family == socket.AF_INET6 else "0.0.0.0", port))
            except OSError:
                continue
            return probe.getsockname()[1]
    return preferred


def android_ssl_links(native: str, env: dict) -> str | None:
    """A writable folder holding :data:`ANDROID_SSL_LINKS` into ``native``; None if none could be made.

    Links are rewritten when they point elsewhere: an app update moves nativeLibraryDir.
    """
    import tempfile
    candidates = [env.get("ANX_ANDROID_LINK_DIR"), env.get("TMPDIR"), env.get("HOME"), tempfile.gettempdir()]
    for parent in filter(None, candidates):
        folder = Path(parent) / "anx-p2p-libs"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for name, target in ANDROID_SSL_LINKS.items():
                link, source = folder / name, str(Path(native) / target)
                if link.is_symlink() and os.readlink(link) == source:
                    continue
                if link.is_symlink() or link.exists():
                    link.unlink()
                link.symlink_to(source)
            return str(folder)
        except OSError as error:
            log.debug("p2p: cannot link OpenSSL in %s: %s", folder, error)
    log.warning("p2p: no writable folder for the OpenSSL links; QUIC will fall back to TCP")
    return None


def child_env(exe: str, base: dict | None = None, *, platform: str | None = None) -> dict:
    """The environment for a muxi-p2p-agent process.

    On macOS the QUIC stack needs libmsquic and OpenSSL, shipped next to the binary. msquic is
    found there, but .NET's OpenSSL shim (statically linked into the single-file agent) looks for
    ``libssl.3.dylib`` by name, and macOS does not search the executable's folder for that: the
    client side aborted in InitializeOpenSSLShim right after a successful punch (seen on an
    arm64 Mac). With the folder on DYLD_LIBRARY_PATH the same build completes the QUIC handshake.

    On Android (``ANX_ANDROID_NATIVE_LIBS``) libmsquic.so and the app's OpenSSL sit in the APK's
    nativeLibraryDir; the OpenSSL links (:func:`android_ssl_links`) and that folder go first on
    LD_LIBRARY_PATH. Checked on a headset with ``libmuxip2p.so selftest``.
    """
    env = paths.clean_env(base)
    native = env.get(ANDROID_LIBS_ENV)
    if native:
        folders = [folder for folder in (android_ssl_links(native, env), native) if folder]
        current = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = ":".join(folders + ([current] if current else []))
        return env
    if (platform or sys.platform) == "darwin":
        from pathlib import PurePosixPath  # macOS paths (also when tested elsewhere); binary() gives it absolute
        folder = str(PurePosixPath(exe).parent)
        current = env.get("DYLD_LIBRARY_PATH", "")
        if folder not in current.split(":"):
            env["DYLD_LIBRARY_PATH"] = f"{folder}:{current}" if current else folder
    return env


#: what the tunnel agent logs after probing its NAT (PunchService.Publish, NatProfile.Describe)
NAT_LOG_PREFIX = "本机 NAT 类型："
NAT_LOG_TAIL = 256 * 1024


def nat_label(log_file: Path | None) -> str | None:
    """This device's NAT type as the tunnel agent last logged it (``NAT3 端口限制锥形``), or None."""
    if log_file is None:
        return None
    try:
        with open(log_file, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - NAT_LOG_TAIL))
            text = handle.read().decode("utf-8", "replace")
    except OSError:
        return None
    at = text.rfind(NAT_LOG_PREFIX)
    if at < 0:
        return None
    label = text[at + len(NAT_LOG_PREFIX):].split("\n", 1)[0].strip()
    return label[:80] or None


class Daemon:
    """The device's one ``muxi-p2p-agent connect-daemon`` process, started when first needed.

    JSON lines both ways: commands on its stdin (``open``, ``close``, ``serve``, ``unserve``), events
    on its stdout, given to every function in ``on_event``. ``on_exit`` runs when it has ended; the
    next :meth:`ensure` starts another one.
    """

    def __init__(self, exe: str, log_dir: Path | None = None, agent_log: Path | None = None, prepare=None):
        self.exe = exe
        #: called (in a thread) before each start: Windows' firewall rule for the program
        self.prepare = prepare
        #: ``connect-daemon.log`` (punch diagnostics) and its stderr go here
        self.log_dir = log_dir
        #: the serving half's own log: both halves of a punch are needed to debug it
        self.agent_log = agent_log
        self.process: asyncio.subprocess.Process | None = None
        self.on_event: list = []
        self.on_exit: list = []
        self._lock: asyncio.Lock | None = None
        self._reader: asyncio.Task | None = None

    async def ensure(self) -> asyncio.subprocess.Process:
        """The running process; RuntimeError when it does not start."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self.process is not None and self.process.returncode is None:
                return self.process
            if self._reader is not None:  # the last one's on_exit comes before anything of the next one
                await asyncio.wait({self._reader}, timeout=5)
            if self.prepare is not None:
                try:
                    await asyncio.to_thread(self.prepare)
                except Exception:
                    log.exception("p2p: preparing the start")
            env = {**child_env(self.exe), "MUXI_TCP_PUNCH": "1"}
            if self.agent_log is not None:
                env["MUXI_AGENT_LOG"] = str(self.agent_log)
            # a native abort (e.g. a crypto library that does not load) writes to stderr and nowhere else
            stderr = subprocess.DEVNULL
            if self.log_dir is not None:
                env["MUXI_LOG_FILE"] = str(self.log_dir / "connect-daemon.log")
                with contextlib.suppress(OSError):
                    self.log_dir.mkdir(parents=True, exist_ok=True)
                    stderr = open(self._stderr_log(), "wb")
            try:
                process = await asyncio.create_subprocess_exec(
                    self.exe, "connect-daemon", env=env,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=stderr,
                    creationflags=NO_WINDOW)
            except OSError as exc:
                raise RuntimeError(f"直连组件启动失败：{exc}") from exc
            finally:
                if stderr is not subprocess.DEVNULL:
                    stderr.close()  # the child has its own copy
            assert process.stdout is not None
            try:
                raw = await asyncio.wait_for(process.stdout.readline(), START_TIMEOUT_S)
                ready = json.loads(raw).get("event") == "daemon-ready"
            except (asyncio.TimeoutError, ValueError, AttributeError):
                ready = False
            except BaseException:
                self._end(process)
                raise
            if not ready:
                self._end(process)
                raise RuntimeError("直连组件没有启动（muxi-p2p-agent 没有回应）")
            self.process = process
            self._reader = asyncio.ensure_future(self._read(process))
            log.info("p2p connect-daemon started (pid %s)", process.pid)
            return process

    def _stderr_log(self) -> Path:
        assert self.log_dir is not None
        return self.log_dir / "connect-daemon.stderr.log"

    def _last_words(self) -> str:
        """The end of what it wrote to stderr (the next one starts that file over)."""
        if self.log_dir is None:
            return ""
        with contextlib.suppress(OSError):
            return self._stderr_log().read_bytes()[-2000:].decode("utf-8", "replace").strip()
        return ""

    async def _read(self, process: asyncio.subprocess.Process) -> None:
        assert process.stdout is not None
        with contextlib.suppress(OSError):
            while True:
                try:
                    raw = await process.stdout.readline()
                except ValueError:  # a line over the stream's limit
                    continue
                if not raw:
                    break
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                for handler in self.on_event:
                    try:
                        handler(event)
                    except Exception:
                        log.exception("p2p: event %s", event.get("event") if isinstance(event, dict) else event)
        if self.process is process:  # not close(): it ended on its own
            self.process = None
            log.warning("p2p connect-daemon exited (%s) %s", await process.wait(), self._last_words())
        for handler in self.on_exit:
            handler()

    def send(self, command: dict) -> bool:
        process = self.process
        if process is None or process.returncode is not None or process.stdin is None:
            return False
        try:
            process.stdin.write((json.dumps(command, separators=(",", ":")) + "\n").encode("utf-8"))
        except (OSError, RuntimeError):
            return False
        return True

    @staticmethod
    def _end(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        with contextlib.suppress(Exception):
            if process.stdin is not None:
                process.stdin.close()  # it also exits when its stdin closes
        with contextlib.suppress(ProcessLookupError):
            process.terminate()

    def close(self) -> None:
        process, self.process = self.process, None
        if process is not None:
            self._end(process)


class AgentSidecar:
    """The serving half: keeps this device reachable through the daemon while the gateway link is up."""

    def __init__(self, daemon: Daemon):
        self.daemon = daemon
        self.task: asyncio.Task | None = None
        self.config: dict | None = None
        self.target_port = 0
        #: where else what comes in goes (:meth:`route`)
        self.routes: dict = {"services": {}, "udp_targets": []}
        self.status: dict = {"state": "stopped"}
        self._id = ""
        self._ended: asyncio.Future | None = None
        self._warned: dict[str, float] = {}
        daemon.on_event.append(self._on_event)
        daemon.on_exit.append(self._on_exit)

    @property
    def log_file(self) -> Path | None:
        return self.daemon.agent_log

    def apply(self, config: dict, target_port: int) -> None:
        """Serve with this gateway configuration; the same configuration keeps what is running."""
        if self.task is not None and not self.task.done() and config == self.config and target_port == self.target_port:
            return
        self.config, self.target_port = config, target_port
        if self.task is not None:
            self.task.cancel()  # the daemon replaces the old settings when it gets the new ones
        self.task = asyncio.ensure_future(self._run())

    def route(self, services: dict[str, int], media: list[int]) -> None:
        """The streams of ``services`` go to a loopback port of their own instead of the target's, media packets to the
        process whose session they belong to, one of ``media``'s UDP ports. Takes effect on a running tunnel."""
        routes = {"services": {name: f"127.0.0.1:{port}" for name, port in services.items()},
                  "udp_targets": [f"127.0.0.1:{port}" for port in dict.fromkeys(media)]}
        if routes != self.routes:
            self.routes = routes
            self.daemon.send({"cmd": "targets", **routes})  # not serving: the next serve command says it

    async def _run(self) -> None:
        delay = 2.0
        config = self.config or {}
        while True:
            started = time.monotonic()
            self._id = secrets.token_hex(8)
            self._ended = asyncio.get_running_loop().create_future()
            command = {"cmd": "serve", "id": self._id,
                       "port": _free_port(int(config.get("tunnel_port") or 0) or 45740),
                       "target": f"127.0.0.1:{self.target_port}", "token": config["token"],
                       "control_plane": config["control_plane"], "server_id": config["server_id"],
                       "reflector": ",".join(config.get("reflectors") or [])}
            try:
                await self.daemon.ensure()
                if not self.daemon.send({**command, **self.routes}):
                    raise RuntimeError("直连组件已退出")
                error = await self._ended
            except RuntimeError as exc:
                error = str(exc)
            log.warning("p2p agent stopped: %s; last output: %s", error, self.status.get("last"))
            self.status = {"state": "error", "error": error, "last": self.status.get("last")}
            delay = 2.0 if time.monotonic() - started > 60 else min(delay * 2, 120.0)
            await asyncio.sleep(delay)

    def _on_event(self, event: dict) -> None:
        kind = event.get("event")
        if kind == "serve-log":
            line = str(event.get("text") or "")
            log.debug("p2p agent: %s", line)
            self.status["last"] = line[-200:]
            # Failures to register make the device unreachable directly: say so in the manager log
            # (once per 10 minutes per kind), not only in debug output.
            if "上报失败" in line:
                reason = line.split("：", 1)[-1][:60]
                if time.monotonic() - self._warned.get(reason, -1e9) > 600:
                    self._warned[reason] = time.monotonic()
                    log.warning("p2p agent: %s", line[-300:])
        elif event.get("id") != self._id:
            return
        elif kind == "serving":
            self.status = {"state": "running", "port": event.get("port"), "since": time.time()}
            log.info("p2p agent serving on port %s", event.get("port"))
        elif kind == "serve-ended":
            self._end(str(event.get("error") or "ended"))

    def _on_exit(self) -> None:
        self._end("直连组件已退出")

    def _end(self, reason: str) -> None:
        if self._ended is not None and not self._ended.done():
            self._ended.set_result(reason)

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(BaseException):
                await self.task
        self.daemon.send({"cmd": "unserve"})
        self.status = {"state": "stopped"}


def _udp_bridge(event: dict) -> tuple[int | None, bool]:
    """The datagram bridge a ready tunnel reports: its loopback port and whether it leads into a shared hole
    (``udp_raw``: past QUIC)."""
    port = event.get("udp_port")
    if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536:
        return None, False
    return port, event.get("udp_raw") is True


class _Link:
    """One target's tunnel inside the daemon."""

    def __init__(self, port: int, route: str, udp_port: int | None = None, *, udp_raw: bool = False,
                 ends: tuple[str, str] | None = None, tcp: bool = False):
        self.port, self.route, self.udp_port = port, route, udp_port
        #: a TCP hole, because UDP did not get through. On a long line that loses packets it carries a few hundred
        #: kbit/s and what does not fit piles up (a desktop seconds behind): Connector._seek_udp looks for a better one
        self.tcp = tcp
        #: (this machine's, the peer's) address and port of the connection under the tunnel
        self.ends = ends
        #: the datagram bridge at udp_port goes past QUIC, into the hole they share (both ends 0.8.77 or later)
        self.udp_raw = udp_raw and udp_port is not None
        self.used = time.monotonic()
        self.alive = True


def _link(event: dict) -> _Link:
    """The tunnel a ready event reports."""
    udp_port, udp_raw = _udp_bridge(event)
    local, peer = event.get("local"), event.get("peer")
    return _Link(int(event["port"]), str(event.get("route") or "P2P"), udp_port, udp_raw=udp_raw,
                 ends=(str(local), str(peer)) if local and peer else None, tcp=event.get("tcp") is True)


class Connector:
    """The connecting half: every target's tunnel, all inside the one :class:`Daemon` process."""

    def __init__(self, daemon: Daemon):
        self.daemon = daemon
        self.links: dict[str, _Link] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        #: standing tunnels (relay mesh): never closed for being idle, only when dead
        self.pinned: set[str] = set()
        #: target -> streams using its tunnel now (an open terminal or desktop): never idle meanwhile
        self.held: Counter[str] = Counter()
        self._seeking: dict[str, asyncio.Task] = {}
        self._pending: dict[str, tuple[asyncio.Future, list[str]]] = {}  # req_id -> (fut, [last_progress])
        self._pending_by_target: dict[str, str] = {}  # target -> req_id
        #: called with a target whose tunnel opened, was lost or was closed
        self.on_change: Callable[[str], None] = lambda target: None
        daemon.on_event.append(self._on_event)
        daemon.on_exit.append(self._on_exit)

    def pin(self, target: str) -> None:
        self.pinned.add(target)

    def unpin(self, target: str) -> None:
        self.pinned.discard(target)

    async def port_for(self, config: dict, target: str, headers: dict) -> tuple[int, str]:
        """A loopback port whose connections are streams to ``target``; raises OSError/RuntimeError."""
        return await self.port_for_bound(config, target, headers)

    async def port_for_bound(self, config: dict, target: str, headers: dict, *, diagnostic_generation=None) -> tuple[int, str]:
        lock = self.locks.setdefault(target, asyncio.Lock())
        async with lock:
            self.reap()
            link = self.links.get(target)
            if link is not None and link.alive:
                link.used = time.monotonic()
                return link.port, link.route
            link = await self._open(config, target, headers)
            link.diagnostic_generation = diagnostic_generation
            self.links[target] = link
            self.on_change(target)
            if link.tcp:
                self._seeking[target] = asyncio.get_running_loop().create_task(self._seek_udp(config, target, headers))
            return link.port, link.route

    async def _seek_udp(self, config: dict, target: str, headers: dict) -> None:
        """While the tunnel to ``target`` is a TCP hole that something uses: try UDP again, less and less often.
        The daemon keeps the hole until UDP is through, and then for the streams that are still on it."""
        pause = UDP_RETRY_S
        while True:
            await asyncio.sleep(pause)
            link = self.links.get(target)
            if link is None or not link.alive or not link.tcp:
                return
            if self.held[target] or target in self.pinned:
                self.daemon.send(self._command(config, target, headers, udp_only=True))
                pause = min(pause * 2, UDP_RETRY_MAX_S)

    @staticmethod
    def _command(config: dict, target: str, headers: dict, **fields) -> dict:
        return {"cmd": "open", "target": target, "control_plane": config["control_plane"],
                "reflector": ",".join(config.get("reflectors") or []), "headers": dict(headers), **fields}

    def _on_event(self, event: dict) -> None:
        kind = event.get("event")
        target = str(event.get("target") or "")
        req_id = str(event.get("id") or "")
        if kind == "progress" and event.get("text"):
            text = str(event["text"])[:200]
            log.info("p2p connect %s: %s", target or "daemon", text)
            pending = self._pending.get(req_id or self._pending_by_target.get(target, ""))
            if pending is not None:
                pending[1][0] = text
        elif kind == "ready" and req_id in self._pending:
            fut, _ = self._pending.pop(req_id)
            if not fut.done():
                fut.set_result(_link(event))
        elif kind == "ready" and target in self.links:  # what _seek_udp asked for
            log.info("p2p connect %s: UDP is through, the TCP hole is no longer used", target)
            self.links[target] = _link(event)
            self.on_change(target)
        elif kind == "error" and req_id in self._pending:
            fut, _ = self._pending.pop(req_id)
            if not fut.done():
                fut.set_exception(RuntimeError(str(event.get("error") or "打洞失败")))
        elif kind == "lost" and target in self.links:
            self.links[target].alive = False
            self.on_change(target)

    def _on_exit(self) -> None:
        for fut, last in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(RuntimeError("打洞守护进程退出" + (f"，最后：{last[0]}" if last[0] else "")))
        self._pending.clear()
        self._pending_by_target.clear()
        for target, link in self.links.items():
            link.alive = False
            self.on_change(target)

    async def _open(self, config: dict, target: str, headers: dict) -> _Link:
        process = await self.daemon.ensure()
        req_id = secrets.token_hex(8)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        last = [""]
        self._pending[req_id] = (fut, last)
        self._pending_by_target[target] = req_id
        try:
            if not self.daemon.send(self._command(config, target, headers, id=req_id)):
                raise RuntimeError("打洞守护进程已退出")
            assert process.stdin is not None
            await process.stdin.drain()
            return await asyncio.wait_for(fut, CONNECT_TIMEOUT_S)
        except asyncio.TimeoutError:
            self.daemon.send({"cmd": "close", "target": target})
            raise RuntimeError(f"打洞超时（{CONNECT_TIMEOUT_S:.0f} 秒）" + (f"，停在：{last[0]}" if last[0] else "")) from None
        finally:
            self._pending.pop(req_id, None)
            if self._pending_by_target.get(target) == req_id:
                self._pending_by_target.pop(target, None)

    def reap(self) -> None:
        now = time.monotonic()
        for target, link in list(self.links.items()):
            idle = now - link.used > IDLE_S and target not in self.pinned and not self.held[target]
            if not link.alive or idle:
                self.links.pop(target, None)
                self._close_link(target)

    def _close_link(self, target: str) -> None:
        self.daemon.send({"cmd": "close", "target": target})
        self.on_change(target)

    @contextlib.contextmanager
    def hold(self, target: str):
        """A stream uses ``target``'s tunnel meanwhile: it is not closed for being idle (a terminal
        left open longer than IDLE_S was cut when any other tunnel was asked for)."""
        self.held[target] += 1
        try:
            yield
        finally:
            self.held[target] -= 1
            link = self.links.get(target)
            if link is not None:
                link.used = time.monotonic()

    def udp_port_for(self, target: str) -> int | None:
        """Loopback UDP datagram bridge port on the live P2P QUIC tunnel to ``target``, if supported."""
        link = self.links.get(target)
        return link.udp_port if link is not None and link.alive else None

    def udp_bridge_for(self, target: str) -> tuple[int, bool] | None:
        """The same port, and whether what goes in there shares the tunnel's hole with QUIC."""
        port = self.udp_port_for(target)
        return (port, self.links[target].udp_raw) if port is not None else None

    def forget(self, target: str) -> None:
        if self.links.pop(target, None) is not None:
            self._close_link(target)

    def close(self) -> None:
        for task in self._seeking.values():
            task.cancel()
        links, self.links = self.links, {}
        for target in links:
            self._close_link(target)
