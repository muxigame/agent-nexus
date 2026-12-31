"""One muxi-p2p-agent process per device: it serves this device and holds every tunnel to the others."""
from __future__ import annotations

import asyncio
import json
import sys

import pytest

from agent_nexus import p2p

#: speaks the daemon's side of the protocol; every start and command is written to a file
FAKE = """
import json, os, sys
log = open(os.environ["FAKE_LOG"], "a", encoding="utf-8")
def note(what): log.write(json.dumps(what) + "\\n"); log.flush()
def emit(**event): print(json.dumps(event), flush=True)
note({"start": sys.argv[1:], "agent_log": os.environ.get("MUXI_AGENT_LOG")})
emit(event="daemon-ready", pid=os.getpid())
port = 41000
for line in sys.stdin:
    msg = json.loads(line)
    note(msg)
    if msg["cmd"] == "open":
        if msg["target"] == "crash":
            sys.stderr.write("native abort\\n"); sys.stderr.flush(); os._exit(3)
        port += 2
        emit(event="ready", id=msg["id"], target=msg["target"], port=port, udp_port=port + 1,
             udp_raw=msg["target"] == "dev-a", route="P2P-QUIC")
    elif msg["cmd"] == "serve":
        emit(event="serve-log", text="[00:00:00.000] \\u4e0a\\u62a5\\u5931\\u8d25\\uff1aHTTP 500")
        if msg["control_plane"].endswith("/bad"): emit(event="serve-ended", id=msg["id"], error="no socket")
        else: emit(event="serving", id=msg["id"], port=msg["port"])
"""


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    fake, notes = tmp_path / "fake.py", tmp_path / "notes"
    fake.write_text(FAKE, encoding="utf-8")
    monkeypatch.setenv("FAKE_LOG", str(notes))
    monkeypatch.setattr(p2p, "child_env", lambda exe: {**__import__("os").environ})
    real = asyncio.create_subprocess_exec

    async def spawn(exe, *args, **kwargs):
        return await real(sys.executable, str(fake), *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    made = p2p.Daemon(sys.executable, log_dir=tmp_path / "logs", agent_log=tmp_path / "p2p-agent.log")
    made.notes = lambda: [json.loads(line) for line in notes.read_text("utf-8").splitlines()]
    return made


CONFIG = {"control_plane": "http://127.0.0.1:1", "reflectors": ["r1", "r2"], "server_id": "me", "token": "t", "tunnel_port": 0}


async def _until(condition, timeout=10.0):
    end = asyncio.get_running_loop().time() + timeout
    while not condition():
        assert asyncio.get_running_loop().time() < end
        await asyncio.sleep(0.02)


async def _finish(daemon):
    process = daemon.process
    daemon.close()
    if process is not None:
        await asyncio.wait_for(process.wait(), 5)
        await asyncio.sleep(0.05)  # its pipes close before the loop does


def test_serving_and_every_tunnel_share_one_process(daemon, tmp_path):
    async def scenario():
        prepared, changed = [], []
        daemon.prepare = lambda: prepared.append(1) or 1 / 0  # the firewall rule: it failing stops nothing
        sidecar, connector = p2p.AgentSidecar(daemon), p2p.Connector(daemon)
        sidecar.route({"desktop": 5002, "resume": 5002}, [5001, 5003, 5001])
        sidecar.apply(CONFIG, 5000)
        # the serving half and three devices at once: they must not each start a process
        ports = [port for port, _ in await asyncio.gather(*(connector.port_for(CONFIG, f"dev-{n}", {}) for n in "abc"))]
        await _until(lambda: sidecar.status.get("state") == "running")
        assert len(set(ports)) == 3 and prepared == [1]
        assert connector.udp_bridge_for("dev-a")[1] is True and connector.udp_bridge_for("dev-b")[1] is False
        sidecar.apply(CONFIG, 5000)  # unchanged: nothing is restarted
        sidecar.route({"desktop": 5004}, [5001])  # a process behind it started again: said without serving anew
        connector.on_change = changed.append
        connector.forget("dev-b")
        assert changed == ["dev-b"]
        assert connector.udp_port_for("dev-b") is None
        sidecar.apply(CONFIG, 6000)  # another port behind it: the same process serves again
        await _until(lambda: sum(n.get("cmd") == "serve" for n in daemon.notes()) == 2)
        await _until(lambda: sidecar.status.get("state") == "running")
        await sidecar.stop()
        await _until(lambda: daemon.notes()[-1] == {"cmd": "unserve"})
        assert connector.links["dev-a"].alive, "no longer serving does not end the tunnels"
        await _finish(daemon)
        return daemon.notes()

    notes = asyncio.run(scenario())
    assert [n for n in notes if "start" in n] == [{"start": ["connect-daemon"], "agent_log": str(tmp_path / "p2p-agent.log")}]
    first, second = (n for n in notes if n.get("cmd") == "serve")
    assert first["target"] == "127.0.0.1:5000"
    assert first["services"] == {"desktop": "127.0.0.1:5002", "resume": "127.0.0.1:5002"}
    assert first["udp_targets"] == ["127.0.0.1:5001", "127.0.0.1:5003"]
    now = {"services": {"desktop": "127.0.0.1:5004"}, "udp_targets": ["127.0.0.1:5001"]}
    assert [n for n in notes if n.get("cmd") == "targets"] == [{"cmd": "targets", **now}]
    assert first["token"] == "t" and first["server_id"] == "me" and first["reflector"] == "r1,r2" and first["port"] > 0
    assert second["target"] == "127.0.0.1:6000" and second.items() >= now.items()
    assert {"cmd": "close", "target": "dev-b"} in notes


def test_a_crash_is_reported_and_both_halves_come_back(daemon, monkeypatch, caplog):
    sleep = asyncio.sleep
    monkeypatch.setattr(p2p.asyncio, "sleep", lambda seconds: sleep(min(seconds, 0.05)))

    async def scenario():
        sidecar, connector = p2p.AgentSidecar(daemon), p2p.Connector(daemon)
        sidecar.apply(CONFIG, 5000)
        await connector.port_for(CONFIG, "dev-a", {})
        await _until(lambda: sidecar.status.get("state") == "running")
        with pytest.raises(RuntimeError, match="退出"):
            await connector.port_for(CONFIG, "crash", {})
        assert connector.udp_port_for("dev-a") is None, "its tunnels are gone with it"
        await connector.port_for(CONFIG, "dev-a", {})
        await _until(lambda: sum(n.get("cmd") == "serve" for n in daemon.notes()) == 2)
        await _until(lambda: sidecar.status.get("state") == "running")
        assert connector.udp_port_for("dev-a") is not None
        await sidecar.stop()
        await _finish(daemon)
        return sum("start" in n for n in daemon.notes())

    assert asyncio.run(scenario()) == 2
    assert "native abort" in caplog.text
    assert caplog.text.count("上报失败") == 1, "a failure to register is a warning, once"


def test_serving_that_fails_is_tried_again(daemon, monkeypatch):
    sleep = asyncio.sleep
    monkeypatch.setattr(p2p.asyncio, "sleep", lambda seconds: sleep(min(seconds, 0.05)))

    async def scenario():
        sidecar = p2p.AgentSidecar(daemon)
        sidecar.apply({**CONFIG, "control_plane": "http://127.0.0.1:1/bad"}, 5000)
        await _until(lambda: sum(n.get("cmd") == "serve" for n in daemon.notes()) >= 2 if daemon.process else False)
        await sidecar.stop()
        await _finish(daemon)
        return sum("start" in n for n in daemon.notes())

    assert asyncio.run(scenario()) == 1


def test_a_program_that_does_not_answer_is_an_error_not_a_second_kind_of_process(daemon, monkeypatch, tmp_path):
    (tmp_path / "fake.py").write_text("import time; time.sleep(30)", encoding="utf-8")
    monkeypatch.setattr(p2p, "START_TIMEOUT_S", 0.3)

    async def scenario():
        with pytest.raises(RuntimeError, match="没有启动"):
            await p2p.Connector(daemon).port_for(CONFIG, "dev-a", {})
        await asyncio.sleep(0.2)

    asyncio.run(scenario())
    assert daemon.process is None
