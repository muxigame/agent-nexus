"""The server desktop (system/1): what its operations read, how they get administrator rights, and both ways to a device."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import stat
import sys
import types
from pathlib import Path

import pytest

from agent_nexus import remote_hub as rh
from agent_nexus import sysdesk
from agent_nexus.sysdesk import containers, core, files, link, network, services, software, system

posix = pytest.mark.skipif(os.name != "posix", reason="commands of a POSIX system")


@pytest.fixture
def programs(tmp_path, monkeypatch):
    """A folder of stand-in programs, found before the system's: ``programs(name, script)``."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setattr(core, "PATH", f"{folder}:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin")

    def add(name: str, script: str) -> None:
        path = folder / name
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return add


@pytest.fixture
def desk(tmp_path):
    return sysdesk.ServerDesktop(history=tmp_path / "state" / "history.jsonl")


async def ok(desk, op, sudo=None, **args):
    answer = await desk.call({"op": op, "args": args, "sudo": sudo}, "pc-a")
    assert "ok" in answer, answer
    return answer["ok"]


async def finished(desk, started: dict) -> dict:
    for _ in range(100):
        job = await ok(desk, "job.read", id=started["job"]["id"], wait=1)
        if job["state"] != "running":
            return job
    raise AssertionError("the job never ended")


# -- what the parsers make of real output

def test_counters_of_the_kernel_become_numbers():
    assert system.cpu_times("cpu  10 0 5 80 5 0 0 0 0 0\ncpu0 10 0 5 80 5 0 0 0 0 0\nintr 1") == [[15, 100], [15, 100]]
    assert system.meminfo("MemTotal:       1024 kB\nHugePages_Total:       3\n") == {"MemTotal": 1048576, "HugePages_Total": 3}
    disks = "   8  0 sda 1 0 10 0 1 0 20 0 0 0 0\n   8  1 sda1 1 0 10 0 1 0 20 0 0 0 0\n 259 0 nvme0n1 1 0 2 0 1 0 4 0 0 0 0\n 7 0 loop0 1 0 2 0 1 0 4 0 0 0 0"
    assert system.disk_io(disks) == {"sda": [5120, 10240], "nvme0n1": [1024, 2048]}
    nets = "h\nh\n  lo: 5 0 0 0 0 0 0 0 5 0\n eth0: 100 1 0 0 0 0 0 0 200 1\nvethab: 1 0 0 0 0 0 0 0 1 0"
    assert system.net_io(nets) == {"eth0": [100, 200]}


def test_a_network_share_is_never_asked_for_its_size():
    text = "/dev/sda1 / ext4 rw 0 0\n192.0.2.5:/x /mnt nfs4 rw 0 0\n/dev/loop3 /snap squashfs ro 0 0\n/dev/sda1 /again ext4 rw 0 0\n/dev/sdb1 /my\\040disk xfs rw 0 0"
    assert [row["path"] for row in system.mounts(text)] == ["/", "/my disk"]


def test_name_servers_are_read_without_their_labels():
    text = "Global:\nLink 2 (eth0): 192.0.2.1 2001:db8::1\n               fe80::1%2\nLink 3 (docker0):\n"
    assert system.resolvers(text) == ["192.0.2.1", "2001:db8::1", "fe80::1%2"]


def test_units_that_are_off_are_listed_too():
    rows = services.unit_rows("● nginx.service loaded failed failed A web server\nssh.service loaded active running OpenBSD Secure Shell",
                              "nginx.service enabled enabled\ncups.service disabled enabled")
    assert [(r["name"], r["active"], r["enabled"]) for r in rows] == [
        ("cups.service", "inactive", "disabled"), ("nginx.service", "failed", "enabled"), ("ssh.service", "active", "")]


def test_a_journal_line_of_bytes_is_still_text():
    lines = json.dumps({"__CURSOR": "c1", "__REALTIME_TIMESTAMP": "1500000", "MESSAGE": [104, 105, 255], "PRIORITY": "3"}) + "\nnot json\n"
    assert services.journal_rows(lines) == [{"cursor": "c1", "at": 1.5, "level": 3, "unit": "", "from": "", "pid": "", "message": "hi\ufffd"}]


def test_a_crontab_keeps_what_is_switched_off():
    text = "# comment\nMAILTO=a\n*/5 * * * * /bin/a b\n#~ 0 3 * * 1 /bin/weekly\n@reboot /bin/c\n"
    assert [(r["line"], r["when"], r["command"], r["on"]) for r in services.cron_rows(text)] == [
        (2, "*/5 * * * *", "/bin/a b", True), (3, "0 3 * * 1", "/bin/weekly", False), (4, "@reboot", "/bin/c", True)]
    assert services.cron_rows("17 * * * * root cd / && run", with_user=True)[0]["user"] == "root"


def test_ports_rules_and_updates():
    ports = network.listeners('tcp LISTEN 0 511 0.0.0.0:80 0.0.0.0:* users:(("nginx",pid=7,fd=6))\n'
                              'tcp LISTEN 0 128 [::]:22 [::]:*\nudp UNCONN 0 0 127.0.0.53%lo:53 0.0.0.0:*')
    assert [(p["port"], p["address"], p["program"], p["pid"]) for p in ports] == [(22, "::", "", None), (53, "127.0.0.53", "", None),
                                                                                 (80, "0.0.0.0", "nginx", 7)]
    rules = network.rules("Status: active\n[ 1] 22/tcp                     ALLOW IN    Anywhere                   # ssh\n"
                          "[12] 80,443/tcp (v6)            DENY IN     192.0.2.0/24")
    assert [(r["number"], r["to"], r["action"], r["from"], r["note"], r["v6"]) for r in rules] == [
        (1, "22/tcp", "ALLOW", "Anywhere", "ssh", False), (12, "80,443/tcp (v6)", "DENY", "192.0.2.0/24", "", True)]
    assert software.upgrades("Listing...\ncurl/jammy-updates,jammy-security 7.81.0-1.21 amd64 [upgradable from: 7.81.0-1.20]")[0]["security"]


def test_a_site_and_a_service_are_written_from_a_form():
    text = network.site_text({"names": "example.com www.example.com", "kind": "proxy", "target": "http://127.0.0.1:3000"})
    facts = network.site_facts(text)
    assert facts["names"] == ["example.com", "www.example.com"] and facts["proxy"] == "http://127.0.0.1:3000" and not facts["tls"]
    for bad in ({"names": "a;b", "root": "/srv"}, {"names": "a.com", "kind": "static", "root": "/srv; }"},
                {"names": "a.com", "kind": "proxy", "target": "http://x; }"}):
        with pytest.raises(core.OpError):
            network.site_text(bad)
    unit = services.service_text({"name": "app.service", "exec": "/usr/bin/node /srv/app.js", "env": 'A=1\nB=say "hi"', "user": "web"})
    assert "ExecStart=/usr/bin/node /srv/app.js" in unit and 'Environment="B=say \\"hi\\""' in unit and "User=web" in unit
    with pytest.raises(core.OpError):
        services.service_text({"name": "x", "exec": "node app.js"})
    with pytest.raises(core.OpError):
        services.service_text({"name": "x", "exec": "/bin/a\nExecStartPre=/bin/b"})


def test_a_container_form_becomes_arguments():
    assert containers.run_command({"image": "nginx:1.27", "name": "web", "ports": ["8080:80"], "volumes": ["/srv/a:/data:ro"], "env": ["A=b c"],
                                   "command": "sh -c 'x y'"}) == [
        "run", "-d", "--restart", "unless-stopped", "--name", "web", "-p", "8080:80", "-v", "/srv/a:/data:ro", "-e", "A=b c", "nginx:1.27",
        "sh", "-c", "x y"]
    for bad in ({"image": "--privileged"}, {"image": "a", "ports": ["80"]}, {"image": "a", "name": "-x"}):
        with pytest.raises(core.OpError):
            containers.run_command(bad)


# -- running commands

@posix
async def test_an_unknown_operation_and_a_missing_program_say_so(desk):
    assert (await desk.call({"op": "sys.nothing"}))["code"] == "unknown_op"

    @core.op("test.missing")
    async def missing(call, args):
        return await call.text("no-such-program-anywhere")
    try:
        assert (await desk.call({"op": "test.missing"}))["code"] == "missing"
    finally:
        del core.OPS["test.missing"]


@posix
async def test_sudo_is_asked_for_checked_and_never_written_down(desk, programs, tmp_path):
    """A wrong password is refused, a right one runs the command; it appears neither in the history nor in an argument."""
    programs("sudo", f"""echo "$@" >> {tmp_path}/args
if [ "$1" = -n ] || [ "$2" = -n ]; then echo 'a password is required' >&2; exit 1; fi
read -r p; [ "$p" = right-one ] || {{ echo 'Sorry, try again.' >&2; exit 1; }}
while [ "$1" != -- ] && [ $# -gt 0 ]; do last=$1; shift; done; [ "$1" = -- ] && shift; [ $# -gt 0 ] || exit 0; exec "$@" """)
    programs("systemctl", f"echo \"$@\" >> {tmp_path}/units")
    desk.account = lambda: types.SimpleNamespace(uid=os.geteuid() or 12345, home=str(tmp_path), name="web", env=lambda: dict(os.environ),
                                                 popen_args=lambda: {})
    if os.geteuid() == 0:
        pytest.skip("runs as root: nothing to ask")
    ask = {"op": "svc.act", "args": {"name": "nginx.service", "action": "restart"}}
    assert (await desk.call(ask))["code"] == "sudo"
    wrong = await desk.call({**ask, "sudo": "wrong"})
    assert wrong["code"] == "sudo" and wrong["wrong"] is True
    assert await ok(desk, "svc.act", sudo="right-one", name="nginx.service", action="restart") == {}
    assert (tmp_path / "units").read_text().strip() == "restart nginx.service"
    assert "right-one" not in (tmp_path / "args").read_text() and "right-one" not in desk.history.read_text()
    entries = (await ok(desk, "history"))["entries"]
    assert entries[0]["op"] == "svc.act" and entries[0]["by"] == "pc-a" and "error" not in entries[0]
    assert "sudo systemctl restart nginx.service" in entries[0]["commands"]
    assert all(str(key[-1]) != "right-one" for key in desk._sudo)


@posix
async def test_a_password_sent_on_never_becomes_the_commands_input(desk, programs, tmp_path):
    if os.geteuid() == 0:
        pytest.skip("runs as root: nothing to ask")
    programs("sudo", """case "$*" in *-n*) exit 1;; esac
read -r p; while [ "$1" != -- ] && [ $# -gt 0 ]; do shift; done; shift; [ $# -gt 0 ] || exit 0; exec "$@" """)
    programs("systemctl", "exit 0")

    @core.op("test.write")
    async def write(call, args):
        await call.sh('cat > "$1"', str(tmp_path / "out"), root=True, stdin=b"content")
    try:
        await ok(desk, "test.write", sudo="secret")
    finally:
        del core.OPS["test.write"]
    assert (tmp_path / "out").read_bytes() == b"content"


@posix
async def test_a_job_is_read_while_it_runs_and_can_be_stopped(desk):
    @core.op("test.job")
    async def job(call, args):
        return await call.job("count", "sh", "-c", "echo one; sleep 30; echo two", wait=0.3)
    try:
        started = await ok(desk, "test.job")
        assert started["job"]["state"] == "running" and desk.busy()
        read = await ok(desk, "job.read", id=started["job"]["id"])
        assert read["text"] == "one\n"
        await ok(desk, "job.stop", id=started["job"]["id"])
        assert (await finished(desk, started))["state"] == "stopped" and not desk.busy()
        assert (await ok(desk, "job.read", id=started["job"]["id"], offset=read["offset"]))["text"] == ""
    finally:
        del core.OPS["test.job"]


# -- files, for real (GNU find and stat: only where the desktop runs)

gnu = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="GNU tools")


@gnu
async def test_files_are_listed_changed_and_brought_back(desk, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    desk.account = lambda: types.SimpleNamespace(uid=os.geteuid(), home=str(home), name="me", env=lambda: dict(os.environ), popen_args=lambda: {})
    await ok(desk, "fs.make", path="~", name="资料 夹", dir=True)
    await ok(desk, "fs.make", path="~", name="a'b.txt")
    odd = "new\nline"
    (home / odd).write_text("x")
    names = [row["name"] for row in (await ok(desk, "fs.list", path="~"))["entries"]]
    assert names[0] == "资料 夹" and set(names) == {"资料 夹", "a'b.txt", odd}
    written = await ok(desk, "fs.write", path=str(home / "a'b.txt"), text="第一行\n")
    read = await ok(desk, "fs.read", path=str(home / "a'b.txt"))
    assert read["text"] == "第一行\n" and read["mtime"] == written["mtime"]
    refused = await desk.call({"op": "fs.write", "args": {"path": str(home / "a'b.txt"), "text": "x", "mtime": 5}})
    assert refused["code"] == "changed" and (home / "a'b.txt").read_text() == "第一行\n"
    assert (await desk.call({"op": "fs.rename", "args": {"path": str(home / odd), "name": "a'b.txt"}}))["code"] == "failed"
    for _ in range(2):
        await finished(desk, await ok(desk, "fs.place", paths=[str(home / "a'b.txt")], to=str(home / "资料 夹")))
    assert sorted(p.name for p in (home / "资料 夹").iterdir()) == ["a'b (2).txt", "a'b.txt"]
    assert (await desk.call({"op": "fs.place", "args": {"paths": [str(home / "资料 夹")], "to": str(home / "资料 夹")}}))["code"] == "failed"
    await finished(desk, await ok(desk, "fs.trash", paths=[str(home / "资料 夹"), str(home / "a'b.txt")]))
    entries = (await ok(desk, "fs.bin"))["entries"]
    assert {e["path"] for e in entries} == {str(home / "资料 夹"), str(home / "a'b.txt")}
    folder = next(e for e in entries if e["dir"])
    await ok(desk, "fs.restore", id=folder["id"], path=folder["path"])
    assert (home / "资料 夹" / "a'b.txt").exists()
    await finished(desk, await ok(desk, "fs.empty"))
    assert (await ok(desk, "fs.bin"))["entries"] == []
    await finished(desk, await ok(desk, "fs.compress", paths=[str(home / "资料 夹")], name="p.tar.gz"))
    await finished(desk, await ok(desk, "fs.extract", path=str(home / "p.tar.gz"), to=str(home / "out")))
    assert (home / "out" / "资料 夹" / "a'b.txt").exists()
    assert [e["path"] for e in (await ok(desk, "fs.search", path="~", query="A'B"))["entries"]]
    assert (await desk.call({"op": "fs.delete", "args": {"paths": ["/etc"]}}))["code"] == "failed"
    assert (await desk.call({"op": "fs.delete", "args": {"paths": ["/"]}}))["code"] == "failed"


@pytest.fixture
def home(desk, tmp_path):
    folder = tmp_path / "home"
    folder.mkdir()
    desk.account = lambda: types.SimpleNamespace(uid=os.geteuid(), home=str(folder), name="me", env=lambda: dict(os.environ), popen_args=lambda: {})
    return folder


@gnu
async def test_the_desktop_is_a_folder_of_the_account_made_when_something_goes_there(desk, home):
    desktop = (await ok(desk, "sys.hello"))["desktop"]
    assert desktop == str(home / "Desktop") and not (home / "Desktop").exists(), "looking changes nothing"
    assert (await desk.call({"op": "fs.list", "args": {"path": desktop}}))["code"] == "missing_path"
    (home / "a.txt").write_text("a")
    await finished(desk, await ok(desk, "fs.place", paths=[str(home / "a.txt")], to=desktop))
    await finished(desk, await ok(desk, "fs.place", paths=[str(home / "a.txt")], to=desktop, link=True))
    assert (home / "Desktop" / "a.txt").read_text() == "a" and os.readlink(home / "Desktop" / "a (2).txt") == str(home / "a.txt")
    (home / ".config").mkdir()
    (home / ".config" / "user-dirs.dirs").write_text('# made by xdg-user-dirs\nXDG_DESKTOP_DIR="$HOME/桌面"\nXDG_MUSIC_DIR="$HOME/音乐"\n')
    desktop = (await ok(desk, "sys.hello"))["desktop"]
    assert desktop == str(home / "桌面")
    await ok(desk, "fs.make", path=desktop, name="新建.txt")
    assert (home / "桌面" / "新建.txt").exists()
    for nothing in ('XDG_DESKTOP_DIR="$HOME/"', 'XDG_DESKTOP_DIR="$HOME"', 'XDG_DESKTOP_DIR=""', "XDG_MUSIC_DIR=x"):
        (home / ".config" / "user-dirs.dirs").write_text(nothing + "\n")
        assert (await ok(desk, "sys.hello"))["desktop"] == str(home / "Desktop"), nothing


@gnu
async def test_a_folder_on_the_page_is_told_to_have_changed_and_no_other(desk, home):
    before = (await ok(desk, "fs.list", path="~"))["changed"]
    now = (await ok(desk, "sys.stats", watch=[str(home), "/etc", 7]))["folders"]
    assert now == {str(home): before} and before > 0
    os.utime(home, ns=(before * 1000, before * 1000 + 5_000_000))
    assert (await ok(desk, "sys.stats", watch=[str(home)]))["folders"][str(home)] == before + 5000
    assert "folders" not in await ok(desk, "sys.stats")
    home.rename(home.with_name("gone"))
    assert (await ok(desk, "sys.stats", watch=[str(home)]))["folders"] == {str(home): 0}


@posix
async def test_the_folders_of_an_upload_go_beside_what_is_there(desk, home):
    into = home / "Desktop"
    assert await ok(desk, "fs.tree", path=str(into), dirs=[]) == {"tops": {}}
    (into / "资料").mkdir()
    (into / "资料" / "own.txt").write_text("own")
    (into / "-rf").write_text("a file")
    made = await ok(desk, "fs.tree", path=str(into), dirs=[["资料"], ["资料", "a b"], ["资料", "a b", "$(x)"], ["-rf"], ["new\nline", "d"], [" b ", "c "]])
    assert made["tops"] == {"资料": "资料 (2)", "-rf": "-rf (2)", "new\nline": "new\nline", " b ": " b "}
    assert (into / "资料 (2)" / "a b" / "$(x)").is_dir() and (into / "new\nline" / "d").is_dir() and (into / "-rf (2)").is_dir() and (into / " b " / "c ").is_dir()
    assert os.listdir(into / "资料") == ["own.txt"]
    for bad in ([[".."]], [["a", ".."]], [["a/b"]], [[]], ["a"], "a"):
        assert (await desk.call({"op": "fs.tree", "args": {"path": str(into), "dirs": bad}}))["code"] == "failed", bad


# -- both ways to a device

class Slow:
    """A desk whose answers take as long as they are told."""

    def __init__(self):
        self.calls = []

    async def call(self, body, caller=""):
        self.calls.append((body["op"], caller))
        await asyncio.sleep((body.get("args") or {}).get("wait", 0))
        return {"ok": {"text": (body.get("args") or {}).get("text", ""), "op": body["op"]}}


@pytest.fixture
async def hub():
    served = rh.RemoteHub(None, system=Slow())
    await served.start()
    yield served
    await served.close()


async def open_link(hub, resume=True) -> link.Link:
    ticket = (await hub.issue({"service": "system", "from": "pc-a"}))["ticket"]
    return await link.Link("直连").open(rh.Path(hub.port, resume=resume), ticket)


@pytest.mark.parametrize("sealed", [True, False])
async def test_a_large_answer_does_not_hold_up_a_small_one(hub, sealed):
    one = await open_link(hub, sealed)
    text = os.urandom(600_000).hex()
    slow = asyncio.create_task(one.call({"op": "slow", "args": {"wait": 0.3}}))
    large, small = await asyncio.gather(one.call({"op": "large", "args": {"text": text}}), one.call({"op": "small"}))
    assert large["ok"]["text"] == text and small["ok"]["op"] == "small" and not slow.done()
    assert (await slow)["ok"]["op"] == "slow" and hub.system.calls[0] == ("slow", "pc-a")
    assert hub.active["system"] == 1
    one.close()


async def test_a_device_without_the_desktop_gives_no_ticket():
    assert "error" in await rh.RemoteHub(None).issue({"service": "system"})


async def test_a_change_is_never_sent_twice(hub, tmp_path, monkeypatch):
    """The stream breaks while a call runs: reading is asked again on a new one, a change is reported as unsure."""
    async def connect(device_id):
        ticket = (await hub.issue({"service": "system", "from": "pc-a"}))["ticket"]
        return rh.Path(hub.port, resume=True), "直连", ticket
    links = link.SystemLinks(tmp_path, connect, lambda device_id: contextlib.nullcontext())

    async def cut():
        await asyncio.sleep(0.15)
        links.links["pc-b"].messages.writer.close()
    try:
        answer, _ = await asyncio.gather(links.call("pc-b", {"op": "svc.act", "args": {"wait": 0.5}}), cut())
        assert answer["code"] == "interrupted" and len(hub.system.calls) == 1
        answer, _ = await asyncio.gather(links.call("pc-b", {"op": "sys.stats", "args": {"wait": 0.5}}), cut())
        assert answer["ok"]["op"] == "sys.stats" and answer["route"] == "直连" and len(hub.system.calls) == 3
    finally:
        await links.close()


async def test_without_a_tunnel_the_gateway_carries_the_call(tmp_path, monkeypatch):
    asked = []

    async def connect(device_id):
        asked.append(device_id)
        raise ConnectionError("no way through")
    links = link.SystemLinks(tmp_path, connect, lambda device_id: contextlib.nullcontext())

    async def gateway(device_id, body):
        return {"ok": {"by": "gateway"}}
    monkeypatch.setattr(links, "_gateway", gateway)
    first, second = await links.call("pc-b", {"op": "sys.stats"}), await links.call("pc-b", {"op": "sys.stats"})
    assert first["ok"] == second["ok"] == {"by": "gateway"} and first["route"].startswith("网关中转") and len(asked) == 1
    await links.close()


def test_the_gateway_passes_an_operation_on(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    from agent_nexus.cloud import build_cloud_app
    from test_console_m16 import ORIGIN
    from test_files_bridge import FileDevice
    from test_remote_m19 import AS_A, TOKEN_A, TOKEN_B, connect, network_config
    with TestClient(build_cloud_app(network_config(tmp_path, monkeypatch), tmp_path), base_url=ORIGIN) as client:
        a, b = connect(client, "pc-a", TOKEN_A, []), connect(client, "pc-b", TOKEN_B, ["system/1"])
        device, seen = FileDevice(b, tmp_path), []

        async def sys_call(params):
            seen.append(params)
            return {"ok": {"cpu": 1}}
        device.handlers["sys_call"] = sys_call
        device.thread.start()
        try:
            devices = {d["device_id"]: d for d in client.get("/api/network/devices", headers=dict(AS_A)).json()["devices"]}
            assert devices["pc-b"]["server_desktop"] is True and devices["pc-a"]["server_desktop"] is False
            body = {"op": "sys.stats", "args": {}, "by": "someone else"}
            assert client.post("/api/devices/pc-b/system", json=body).status_code == 401
            answer = client.post("/api/devices/pc-b/system", json=body, headers=dict(AS_A))
            assert answer.status_code == 200 and answer.json() == {"ok": {"cpu": 1}} and seen[0]["by"] == "pc-a"
            assert client.post("/api/devices/pc-a/system", json=body, headers=dict(AS_A)).status_code == 409
            assert client.post("/api/devices/pc-b/system", json=[], headers=dict(AS_A)).status_code == 400
        finally:
            for ws in (a, b):
                with contextlib.suppress(Exception):
                    ws.__exit__(None, None, None)


def test_every_operation_of_the_pages_exists_and_every_change_has_words():
    """The pages and this package are written apart: an operation renamed on one side is a button that never works."""
    import re

    from agent_nexus.sysdesk import containers, files, network, services, software, system  # noqa: F401 -- they fill OPS
    from agent_nexus.sysdesk.core import OPS

    pages = Path(__file__).parent.parent / "agent_nexus" / "static" / "ui"
    asked = {name for page in pages.glob("sd-*.js")
             for name in re.findall(r'\bcall\(\s*"([a-z]+(?:\.[a-z_]+)?)"', page.read_text(encoding="utf-8"))}
    assert len(asked) > 60
    assert asked <= set(OPS), sorted(asked - set(OPS))
    words = set(re.findall(r'"([a-z]+\.[a-z_]+)":', (pages / "sd-history.js").read_text(encoding="utf-8")))
    changes = {name for name, (_, changing) in OPS.items() if changing}
    assert changes <= words, sorted(changes - words)
    assert words <= set(OPS), sorted(words - set(OPS))
