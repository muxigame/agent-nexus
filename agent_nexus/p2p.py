"""Client side of the P2P tunnels (muxi-p2p, ``p2p/1``).

Every device runs ``muxi-p2p-agent`` as a sidecar: it registers with the gateway's signaling
(``<gateway>/p2p``) under the device's id and answers hole punching, carrying the streams it
accepts to this device's :class:`~agent_nexus.remote_hub.RemoteHub`.

A device that opens a terminal or desktop on another one starts ``muxi-p2p-agent connect``:
direct routes first (IPv6, LAN, a router mapping), then UDP + QUIC and TCP hole punching. It
listens on a loopback port; each connection to it is one stream to the other device. One
connect process per target device is kept while in use (and a few minutes after).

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
from pathlib import Path

from . import paths

log = logging.getLogger(__name__)
FEATURE = "p2p/1"
EXE = "muxi-p2p-agent.exe" if sys.platform == "win32" else "muxi-p2p-agent"
CONNECT_TIMEOUT_S = 25.0
IDLE_S = 1800.0
NO_WINDOW = getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0)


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


class AgentSidecar:
    """Keeps ``muxi-p2p-agent`` running for this device while the gateway link is up."""

    def __init__(self, exe: str, log_file: Path | None = None):
        self.exe = exe
        #: the agent's own log (both halves of a punch are needed to debug it; its stdout only
        #: reaches our debug log)
        self.log_file = log_file
        self.process: asyncio.subprocess.Process | None = None
        self.task: asyncio.Task | None = None
        self.config: dict | None = None
        self.target_port = 0
        self.udp_target_port: int | None = None
        self.status: dict = {"state": "stopped"}

    def apply(self, config: dict, target_port: int, *, udp_target_port: int | None = None) -> None:
        """(Re)start with this gateway configuration; same configuration keeps the running agent."""
        if (self.task is not None and not self.task.done() and config == self.config
                and target_port == self.target_port and udp_target_port == self.udp_target_port):
            return
        self.config, self.target_port, self.udp_target_port = config, target_port, udp_target_port
        if self.task is not None:
            self.task.cancel()
        self.task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        delay = 2.0
        warned: dict[str, float] = {}
        config = self.config or {}
        args = [self.exe, "--port", str(_free_port(int(config.get("tunnel_port") or 0) or 45740)),
                "--target", f"127.0.0.1:{self.target_port}",
                "--control-plane", config["control_plane"], "--server-id", config["server_id"],
                "--reflector", ",".join(config.get("reflectors") or [])]
        if self.udp_target_port:
            args += ["--udp-target", f"127.0.0.1:{self.udp_target_port}"]
        env = {**child_env(self.exe), "MUXI_TUNNEL_TOKEN": config["token"], "MUXI_TCP_PUNCH": "1"}
        if self.log_file is not None:
            env["MUXI_AGENT_LOG"] = str(self.log_file)
        while True:
            started = time.monotonic()
            try:
                self.process = await asyncio.create_subprocess_exec(
                    *args, env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT, creationflags=NO_WINDOW)
                self.status = {"state": "running", "pid": self.process.pid, "since": time.time()}
                log.info("p2p agent started (pid %s)", self.process.pid)
                assert self.process.stdout is not None
                tail: list[str] = []
                async for raw in self.process.stdout:
                    line = raw.decode("utf-8", "replace").rstrip()
                    if line:
                        log.debug("p2p agent: %s", line)
                        self.status["last"] = line[-200:]
                        tail = (tail + [line[-300:]])[-12:]
                        # Failures to register make the device unreachable directly: say so in
                        # the manager log (once per 10 minutes per kind), not only in debug output.
                        if "上报失败" in line or "Unhandled exception" in line:
                            kind = line.split("：", 1)[-1][:60]
                            if time.monotonic() - warned.get(kind, -1e9) > 600:
                                warned[kind] = time.monotonic()
                                log.warning("p2p agent: %s", line[-300:])
                code = await self.process.wait()
                log.warning("p2p agent exited (%s); last output:\n  %s", code, "\n  ".join(tail))
                self.status = {"state": "exited", "code": code, "last": self.status.get("last")}
            except asyncio.CancelledError:
                await self.stop_process()
                raise
            except OSError as exc:
                log.warning("p2p agent could not start: %s", exc)
                self.status = {"state": "error", "error": str(exc)}
            delay = 2.0 if time.monotonic() - started > 60 else min(delay * 2, 120.0)
            await asyncio.sleep(delay)

    async def stop_process(self) -> None:
        process, self.process = self.process, None
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(process.wait(), 5)

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(BaseException):
                await self.task
        await self.stop_process()
        self.status = {"state": "stopped"}


def _udp_bridge(event: dict) -> tuple[int | None, bool]:
    """The datagram bridge a ready tunnel reports: its loopback port and whether it is plain UDP."""
    port = event.get("udp_port")
    if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536:
        return None, False
    return port, event.get("udp_raw") is True


class _Link:
    def __init__(self, process: asyncio.subprocess.Process | None, port: int, route: str,
                 udp_port: int | None = None, *, udp_raw: bool = False, daemon: bool = False):
        self.process, self.port, self.route, self.udp_port = process, port, route, udp_port
        #: the datagram bridge at udp_port is plain UDP next to QUIC in one hole (both ends 0.8.77 or later)
        self.udp_raw = udp_raw and udp_port is not None
        self.daemon = daemon
        self.used = time.monotonic()
        self.lost = False
        #: streams using the tunnel now (an open terminal or desktop): never idle meanwhile
        self.streams = 0

    @property
    def alive(self) -> bool:
        if self.lost:
            return False
        if self.daemon:
            return True
        return self.process is not None and self.process.returncode is None


def _safe_name(target: str) -> str:
    """A device id as a file name (ids are already tame; this only guards the path)."""
    return "".join(c if c.isalnum() or c in "-._" else "_" for c in target)[:80] or "target"


class Connector:
    """P2P tunnel connector: multiplexes all target tunnels inside ONE ``muxi-p2p-agent connect-daemon``
    process (~35 MB total instead of ~40 MB per target), falling back to legacy per-target ``connect``
    only if an older binary does not support ``connect-daemon``."""

    def __init__(self, exe: str, log_dir: Path | None = None):
        self.exe = exe
        #: one file per target (legacy) or ``connect-daemon.log`` (multiplexed) with punch diagnostics.
        self.log_dir = log_dir
        self.links: dict[str, _Link] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        #: standing tunnels (relay mesh): never closed for being idle, only when dead
        self.pinned: set[str] = set()
        self._daemon: asyncio.subprocess.Process | None = None
        self._daemon_lock: asyncio.Lock | None = None
        self._daemon_reader: asyncio.Task | None = None
        self._daemon_supported: bool | None = None  # None: untested, True/False once probed
        self._pending: dict[str, tuple[asyncio.Future, list[str]]] = {}  # req_id -> (fut, [last_progress])
        self._pending_by_target: dict[str, str] = {}  # target -> req_id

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
            return link.port, link.route

    async def _ensure_daemon(self) -> asyncio.subprocess.Process | None:
        if self._daemon_supported is False:
            return None
        if self._daemon_lock is None:
            self._daemon_lock = asyncio.Lock()
        async with self._daemon_lock:
            if self._daemon is not None and self._daemon.returncode is None:
                return self._daemon
            if self._daemon_supported is False:
                return None
            env = {**child_env(self.exe), "MUXI_TCP_PUNCH": "1"}
            stderr = subprocess.DEVNULL
            if self.log_dir is not None:
                env["MUXI_LOG_FILE"] = str(self.log_dir / "connect-daemon.log")
                with contextlib.suppress(OSError):
                    self.log_dir.mkdir(parents=True, exist_ok=True)
                    stderr = open(self.log_dir / "connect-daemon.stderr.log", "wb")
            try:
                proc = await asyncio.create_subprocess_exec(
                    self.exe, "connect-daemon", env=env,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=stderr,
                    creationflags=NO_WINDOW)
            except OSError:
                return None
            finally:
                if stderr is not subprocess.DEVNULL:
                    stderr.close()
            assert proc.stdout is not None
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), 5.0)
                event = json.loads(raw) if raw else {}
            except Exception:
                event = {}
            if event.get("event") != "daemon-ready":
                # Older muxi-p2p-agent binary without connect-daemon: fall back cleanly to per-target connect.
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                self._daemon_supported = False
                log.info("p2p: binary does not support connect-daemon; falling back to per-target connect")
                return None
            self._daemon_supported = True
            self._daemon = proc
            self._daemon_reader = asyncio.ensure_future(self._read_daemon(proc))
            log.info("p2p connect-daemon started (pid %s)", proc.pid)
            return proc

    async def _read_daemon(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            async for raw in proc.stdout:
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                kind = event.get("event")
                target = str(event.get("target") or "")
                req_id = str(event.get("id") or "")
                if kind == "progress" and event.get("text"):
                    text = str(event["text"])[:200]
                    log.info("p2p connect %s: %s", target or "daemon", text)
                    rid = req_id or self._pending_by_target.get(target, "")
                    if rid in self._pending:
                        self._pending[rid][1][0] = text
                elif kind == "ready" and req_id in self._pending:
                    fut, _ = self._pending.pop(req_id)
                    if not fut.done():
                        fut.set_result((int(event["port"]), str(event.get("route") or "P2P"), *_udp_bridge(event)))
                elif kind == "error" and req_id in self._pending:
                    fut, _ = self._pending.pop(req_id)
                    if not fut.done():
                        fut.set_exception(RuntimeError(str(event.get("error") or "打洞失败")))
                elif kind == "lost" and target:
                    link = self.links.get(target)
                    if link is not None and link.daemon:
                        link.lost = True
        except Exception:
            pass
        # Daemon exited: fail any pending opens and mark all daemon-backed links as lost.
        if self._daemon is proc:
            self._daemon = None
        for fut, last in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(RuntimeError("打洞守护进程退出" + (f"，最后：{last[0]}" if last[0] else "")))
        self._pending.clear()
        self._pending_by_target.clear()
        for link in self.links.values():
            if link.daemon:
                link.lost = True

    def _daemon_send(self, payload: dict) -> bool:
        proc = self._daemon
        if proc is None or proc.returncode is not None or proc.stdin is None:
            return False
        try:
            proc.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
            return True
        except Exception:
            return False

    async def _open(self, config: dict, target: str, headers: dict) -> _Link:
        proc = await self._ensure_daemon()
        if proc is not None:
            return await self._open_via_daemon(proc, config, target, headers)
        return await self._open_legacy(config, target, headers)

    async def _open_via_daemon(self, proc: asyncio.subprocess.Process, config: dict, target: str, headers: dict) -> _Link:
        req_id = secrets.token_hex(8)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        last = [""]
        self._pending[req_id] = (fut, last)
        self._pending_by_target[target] = req_id
        cmd = {
            "cmd": "open",
            "id": req_id,
            "target": target,
            "control_plane": config["control_plane"],
            "reflector": ",".join(config.get("reflectors") or []),
            "headers": dict(headers),
        }
        try:
            if not self._daemon_send(cmd):
                raise RuntimeError("打洞守护进程已退出")
            assert proc.stdin is not None
            await proc.stdin.drain()
            port, route, udp_port, udp_raw = await asyncio.wait_for(fut, CONNECT_TIMEOUT_S)
            return _Link(None, port, route, udp_port=udp_port, udp_raw=udp_raw, daemon=True)
        except asyncio.TimeoutError:
            self._daemon_send({"cmd": "close", "target": target})
            raise RuntimeError(f"打洞超时（{CONNECT_TIMEOUT_S:.0f} 秒）" + (f"，停在：{last[0]}" if last[0] else "")) from None
        finally:
            self._pending.pop(req_id, None)
            if self._pending_by_target.get(target) == req_id:
                self._pending_by_target.pop(target, None)

    async def _open_legacy(self, config: dict, target: str, headers: dict) -> _Link:
        env = {**child_env(self.exe), "MUXI_TCP_PUNCH": "1",
               "MUXI_CONTROL_PLANE_HEADERS": "\n".join(f"{k}: {v}" for k, v in headers.items())}
        # the forwarder's own log (MUXI_LOG_FILE), and its stderr next to it: a native abort
        # (e.g. a crypto library that does not load) writes there and nowhere else
        stderr = subprocess.DEVNULL
        if self.log_dir is not None:
            env["MUXI_LOG_FILE"] = str(self.log_dir / f"{_safe_name(target)}.log")
            with contextlib.suppress(OSError):
                self.log_dir.mkdir(parents=True, exist_ok=True)
                stderr = open(self.log_dir / f"{_safe_name(target)}.stderr.log", "wb")
        try:
            process = await asyncio.create_subprocess_exec(
                self.exe, "connect", "--control-plane", config["control_plane"], "--server-id", target,
                "--reflector", ",".join(config.get("reflectors") or []), env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=stderr,
                creationflags=NO_WINDOW)
        finally:
            if stderr is not subprocess.DEVNULL:
                stderr.close()  # the child has its own copy
        assert process.stdout is not None
        deadline = time.monotonic() + CONNECT_TIMEOUT_S
        last = ""  # the forwarder's last progress line: where it was when it gave up
        try:
            while True:
                remaining = deadline - time.monotonic()
                try:
                    if remaining <= 0:
                        raise asyncio.TimeoutError
                    raw = await asyncio.wait_for(process.stdout.readline(), remaining)
                except asyncio.TimeoutError:
                    raise RuntimeError(f"打洞超时（{CONNECT_TIMEOUT_S:.0f} 秒）" + (f"，停在：{last}" if last else "")) from None
                if not raw:
                    raise RuntimeError("打洞进程退出" + (f"，最后：{last}" if last else ""))
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if event.get("event") == "progress" and event.get("text"):
                    last = str(event["text"])[:200]
                    log.info("p2p connect %s: %s", target, last)
                if event.get("event") == "ready":
                    udp_port, udp_raw = _udp_bridge(event)
                    link = _Link(process, int(event["port"]), str(event.get("route") or "P2P"), udp_port=udp_port,
                                 udp_raw=udp_raw)
                    asyncio.ensure_future(self._watch(link))
                    return link
                if event.get("event") == "error":
                    raise RuntimeError(str(event.get("error") or "打洞失败"))
        except BaseException:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            raise

    async def _watch(self, link: _Link) -> None:
        assert link.process.stdout is not None
        with contextlib.suppress(Exception):
            async for raw in link.process.stdout:
                if b'"lost"' in raw:
                    link.lost = True
        link.lost = True

    def reap(self) -> None:
        now = time.monotonic()
        for target, link in list(self.links.items()):
            idle = now - link.used > IDLE_S and target not in self.pinned and link.streams <= 0
            if not link.alive or idle:
                self.links.pop(target, None)
                self._close_link(target, link)

    def _close_link(self, target: str, link: _Link) -> None:
        if link.daemon:
            self._daemon_send({"cmd": "close", "target": target})
            return
        self._kill(link)

    @staticmethod
    def _kill(link: _Link) -> None:
        if link.process is not None and link.process.returncode is None:
            with contextlib.suppress(Exception):
                if link.process.stdin is not None:
                    link.process.stdin.close()  # the forwarder exits when its stdin closes
            with contextlib.suppress(ProcessLookupError):
                link.process.terminate()

    @contextlib.contextmanager
    def hold(self, target: str):
        """A stream uses ``target``'s tunnel meanwhile: it is not closed for being idle (a terminal
        left open longer than IDLE_S was cut when any other tunnel was asked for)."""
        link = self.links.get(target)
        if link is not None:
            link.streams += 1
        try:
            yield
        finally:
            if link is not None:
                link.streams -= 1
                link.used = time.monotonic()

    def udp_port_for(self, target: str) -> int | None:
        """Loopback UDP datagram bridge port on the live P2P QUIC tunnel to ``target``, if supported."""
        link = self.links.get(target)
        return link.udp_port if link is not None and link.alive else None

    def udp_bridge_for(self, target: str) -> tuple[int, bool] | None:
        """The same port, and whether what goes in there travels as plain UDP."""
        port = self.udp_port_for(target)
        return (port, self.links[target].udp_raw) if port is not None else None

    def forget(self, target: str) -> None:
        link = self.links.pop(target, None)
        if link is not None:
            self._close_link(target, link)

    def close(self) -> None:
        for target, link in list(self.links.items()):
            self._close_link(target, link)
        self.links.clear()
        proc, self._daemon = self._daemon, None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                if proc.stdin is not None:
                    proc.stdin.close()
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
