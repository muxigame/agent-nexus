"""``anx serve`` for real: the guard, the core it keeps, and a service (agent_nexus/guard.py, core_process.py)."""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import psutil
import pytest

from agent_nexus.child import LinkError
from agent_nexus.core_process import GuardLink, SupervisorLink
from agent_nexus.lifecycle import state_path
from agent_nexus.supervisor import Supervisor, SupervisorError

pytestmark = pytest.mark.real_process
SERVICE = """
import http.server, sys
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b'{"status":"ok"}')
    def log_message(self, *args): pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
"""


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _until(condition, timeout=40.0):
    end = time.monotonic() + timeout
    while not (value := condition()):
        assert time.monotonic() < end, "timed out"
        time.sleep(0.05)
    return value


class Serve:
    def __init__(self, root):
        self.root, self.port, service = root, _free_port(), _free_port()
        folder = root / "plugins" / "fix"
        folder.mkdir(parents=True)
        (folder / "srv.py").write_text(SERVICE, encoding="utf-8")
        (root / "agent-nexus.json").write_text(json.dumps({
            "manager": {"host": "127.0.0.1", "port": self.port}, "builtins": False, "scan": [], "cloud": {"enabled": False},
            "desktop": False, "services": {"fix": {"dir": str(folder), "command": [sys.executable, "srv.py", str(service)],
                                                   "port": service, "health": "/", "autostart": True}}}), encoding="utf-8")
        self.start()

    def start(self):
        self.guard = subprocess.Popen([sys.executable, "-m", "agent_nexus.cli", "--root", str(self.root), "serve"],
                                      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def call(self, path, method="GET"):
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method=method, headers={"X-ANX": "1"})
        try:
            with urllib.request.urlopen(request, timeout=30) as answer:
                return json.loads(answer.read())
        except urllib.error.HTTPError as exc:
            return json.loads(exc.read())
        except OSError:
            return None

    def service(self):
        return (self.call("/api/services/fix") or {}) if self.guard.poll() is None else {}

    def running(self):
        return _until(lambda: (row := self.service()).get("status") == "running" and row["pid"])

    def pid(self):
        """The guard's own: a virtual environment's python.exe on Windows only starts the real one."""
        return json.loads(state_path(self.root).read_text("utf-8"))["pid"]

    def core(self):
        return [p for p in psutil.Process(self.pid()).children(recursive=True) if "__core" in p.cmdline()][-1]

    def end(self):
        if self.guard.poll() is None:
            self.guard.terminate()
        return self.guard.communicate(timeout=40)[0].decode("utf-8", "replace")


@pytest.fixture
def serve(tmp_path):
    made = Serve(tmp_path)
    yield made
    made.end()


def test_a_crash_of_the_core_leaves_the_services_running_and_a_requested_exit_ends_all(serve):
    service = serve.running()
    guard = serve.pid()
    assert serve.call("/api/ping")["pid"] == guard, "whoever watches this process watches everything"
    core = serve.core()
    assert core.pid not in [p.pid for p in psutil.Process(service).parents()]
    if sys.platform != "win32":
        assert guard == serve.guard.pid
    core.kill()
    _until(lambda: not core.is_running())
    _until(lambda: serve.call("/api/ping"))
    assert serve.core().pid != core.pid and serve.service()["pid"] == service

    # what the console does with a service happens in the guard
    done = serve.call("/api/services/fix/restart", "POST")
    assert "fix started" in done["message"] and serve.running() != service
    assert "unknown service" in serve.call("/api/services/nope/start", "POST")["error"]
    # a change of the configuration reaches both
    config = json.loads((serve.root / "agent-nexus.json").read_text("utf-8"))
    config["services"]["more"] = {**config["services"]["fix"], "autostart": False, "port": _free_port()}
    (serve.root / "agent-nexus.json").write_text(json.dumps(config), encoding="utf-8")
    assert [s["name"] for s in serve.call("/api/rescan", "POST")["services"]] == ["fix", "more"]

    service, core = psutil.Process(serve.running()), serve.core()
    serve.call("/api/manager/shutdown", "POST")
    assert serve.guard.wait(40) == 0
    assert not service.is_running() and not core.is_running()
    state = json.loads(state_path(serve.root).read_text("utf-8"))
    assert (state["pid"], state["state"], state["requested"]) == (guard, "exited", True)


def test_the_core_and_the_services_do_not_outlive_a_guard_told_to_stop(serve):
    """POSIX: SIGTERM. Windows has no such thing: there it is killed, and its job takes the services along."""
    service, core = psutil.Process(serve.running()), serve.core()
    serve.end()
    if sys.platform == "win32":
        _until(lambda: not core.is_running() and not service.is_running())
    else:
        assert not core.is_running() and not service.is_running()
        assert json.loads(state_path(serve.root).read_text("utf-8"))["requested"] is False


@pytest.mark.skipif(sys.platform == "win32", reason="there the services are in the guard's kill-on-close job")
def test_the_core_ends_when_the_guard_is_killed(serve):
    serve.running()
    core = serve.core()
    os.kill(serve.guard.pid, signal.SIGKILL)
    _until(lambda: not core.is_running() or core.status() == psutil.STATUS_ZOMBIE)
    serve.guard.communicate(timeout=20)
    first = serve.service
    serve.start()  # the next one takes the service over
    _until(lambda: first().get("status") == "running")


def test_a_core_that_cannot_listen_ends_the_start(tmp_path):
    serve = Serve(tmp_path)
    serve.end()
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", serve.port))
        taken.listen()
        serve.start()
        out = serve.guard.communicate(timeout=40)[0].decode("utf-8", "replace")
    assert serve.guard.returncode != 0 and "the core did not start" in out


def test_the_guard_stays_small(tmp_path):
    """It is one more process on every device: the server framework and the network libraries stay out of it."""
    code = ("import sys, agent_nexus.cli as cli, agent_nexus.guard\ncli.build_parser()\n"
            "print(sorted({'pydantic', 'fastmcp', 'starlette', 'httpx', 'cryptography', 'jsonschema'} & set(sys.modules)))")
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60).stdout.strip() == "[]"


def test_the_core_hears_a_refusal_as_the_supervisors_own_error(tmp_path):
    (tmp_path / "agent-nexus.json").write_text('{"builtins": false, "scan": []}', encoding="utf-8")
    link = GuardLink()

    def answer(error):
        def call(op, timeout=0, **args):
            raise error
        return call
    sup = SupervisorLink(tmp_path, link, 1)
    assert sup.pid == 1 and sup.ticking and not sup.running("nope")
    link.call = answer(SupervisorError("端口被占用"))
    with pytest.raises(SupervisorError, match="端口被占用"):
        sup.start("fix")
    # one interface: everything the core calls exists on both
    for name in ("snapshot", "snapshots", "start", "stop", "restart", "rescan", "tick", "running", "log_path", "spec"):
        assert callable(getattr(Supervisor, name)) and callable(getattr(SupervisorLink, name))


async def test_a_call_to_a_guard_that_is_gone_says_so(tmp_path):
    import asyncio
    link = GuardLink()

    class Gone:
        async def call(self, op, timeout, **args):
            raise LinkError("closed", gone=True)
    link.link = Gone()
    link._start()
    with pytest.raises(SupervisorError, match="守护进程没有回应"):
        await asyncio.to_thread(link.call, "snapshots")
