"""Windows, on a throwaway machine only (CI): the core's desktop helper really starts as LocalSystem inside the
login at the screen, connects back and sends a picture.

The unit tests stand in for Windows here, and that hid a whole broken path: from 0.8.72 to 0.8.77 the helper refused
to run as SYSTEM, so no service installation could share its desktop. This does what the service does -- a one-off
SYSTEM task (session 0) runs ``SessionRegistry``, a viewer connects to it, and the first picture must arrive from a
helper in another session, started once, as SYSTEM. Then a file "of another computer" goes onto that login's clipboard
(clip_share.py): this process serves it, the login may read it and another program does. And the picture once more through the process the core has for it
(``anx __desktop``), as a tunnel's stream reaches it::

    uv run python scripts/session_helper_smoke.py            # CI: creates, runs and deletes the task
    python scripts/session_helper_smoke.py --inner OUT.json  # what the task runs
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TASK = "AnxSessionHelperSmoke"
WAIT_S = 90
TASK_S = 2 * WAIT_S


async def first_picture(reader, writer) -> dict:
    """The least an RFB viewer does: READY, the handshake, one full raw update. The sizes, never the pixels."""
    from agent_nexus import remote_hub as rh
    kind, body = await rh.read_frame(reader)
    if kind != rh.READY:
        raise RuntimeError(f"the desktop was refused: {body!r}")
    version = await reader.readexactly(12)
    writer.write(version)
    kinds = await reader.readexactly((await reader.readexactly(1))[0])
    if 1 not in kinds:
        raise RuntimeError(f"no security type None in {list(kinds)}")
    writer.write(b"\x01")
    if struct.unpack(">I", await reader.readexactly(4))[0]:
        raise RuntimeError("the handshake was refused")
    writer.write(b"\x01")  # shared
    width, height = struct.unpack(">HH", await reader.readexactly(4))
    await reader.readexactly(16)
    await reader.readexactly(struct.unpack(">I", await reader.readexactly(4))[0])
    writer.write(struct.pack(">BxHi", 2, 1, 0))  # SetEncodings: raw
    writer.write(struct.pack(">BBHHHH", 3, 0, 0, 0, width, height))
    while (message := (await reader.readexactly(1))[0]) != 0:
        if message == 2:  # bell
            continue
        if message != 3:
            raise RuntimeError(f"unexpected server message {message}")
        await reader.readexactly(3)
        await reader.readexactly(struct.unpack(">I", await reader.readexactly(4))[0])
    await reader.readexactly(1)
    rects = struct.unpack(">H", await reader.readexactly(2))[0]
    _x, _y, w, h, encoding = struct.unpack(">HHHHi", await reader.readexactly(12))
    got = len(await reader.readexactly(w * h * 4)) if encoding == 0 else 0
    return {"rfb": version.decode("ascii").strip(), "screen": [width, height], "rects": rects, "first": [w, h, encoding],
            "pixel_bytes": got}


def rights(path: Path) -> str:
    return subprocess.run(["icacls", str(path)], capture_output=True, text=True, errors="replace").stdout


SIZE = 1_000_000
READER = """import shutil, sys, tempfile
with tempfile.TemporaryDirectory() as folder:
    shutil.copy2(sys.argv[1], folder + '/copy')
    print(open(folder + '/copy', 'rb').read().count(b'x'))"""


async def read_as_login(session: int, path: str, out: Path) -> int | str:
    """What a program of the login copies of ``path``: how much, or its error. A program in the service's own session would
    not do: Windows lets none there have such a file fetched."""
    from agent_nexus import winsession
    argv = [sys.executable, "-c", READER, path]
    with out.open("wb") as log:
        process = (winsession.spawn(session, argv, ROOT, winsession.environment(session), log) if winsession.is_system() else
                   subprocess.Popen(argv, stdout=log, stderr=log))
        try:
            await asyncio.to_thread(process.wait, 30)
        except subprocess.TimeoutExpired:
            process.kill()
            return "timed out"
    said = out.read_text(encoding="utf-8", errors="replace").strip()
    return int(said) if said.isdigit() else said[-600:]


async def clipboard(registry, root: Path) -> dict:
    """A file on the shelf, for the login at the screen: on its clipboard, its to read, and copied by a program of its own."""
    from agent_nexus import winsession
    from agent_nexus.clip_shelf import Shelf
    from agent_nexus.clip_source import DiskSource
    from agent_nexus.file_share import FileShare
    (root / "far.bin").write_bytes(b"x" * SIZE)
    shelf = Shelf(root)
    try:
        shelf.owner = (await registry.clip("login", {})).get("ok")
        _tree, paths = await shelf.put(DiskSource(FileShare(), [str(root / "far.bin")]), "far", {})
        put = (await registry.clip("files", {"paths": paths})).get("ok") == {} and (await registry.clip("look", {})).get("ok", {}).get("paths") == paths
        session = winsession.process_session(int(registry.helpers[0].hello["pid"]))
        read = await read_as_login(session, paths[0], root / "read.txt")
        _domain, user = winsession.session_user(session)
        return {"put": put, "read": read, "readable": bool(user) and f"\\{user}:".lower() in rights(paths[0]).lower()}
    finally:
        await shelf.close()


async def inner(launch=None) -> dict:
    """The service's half: a registry of our own, and a viewer's stream handed to it."""
    from agent_nexus import session_helper, winsession
    starts = []

    def start(root, active, as_user=False):
        starts.append("user" if as_user else "system")
        return (launch or session_helper.launch_helper)(root, active, as_user=as_user)

    root = Path(tempfile.mkdtemp(prefix="anx-helper-smoke-"))
    registry = session_helper.SessionRegistry(root=root, launch=start)
    await registry.start()
    accepted: asyncio.Queue = asyncio.Queue()
    server = await asyncio.start_server(lambda r, w: accepted.put_nowait((r, w)), "127.0.0.1", 0)
    try:
        viewer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        serving = asyncio.create_task(registry.serve({}, *await accepted.get()))
        try:
            picture = await asyncio.wait_for(first_picture(*viewer), WAIT_S - 20)
        finally:
            viewer[1].close()
            serving.cancel()
        pids = [int(helper.hello["pid"]) for helper in registry.helpers]
        report = {"active": session_helper.active_desktop_session(), "service_session": winsession.process_session(os.getpid()),
                  "system": winsession.is_system(), "starts": starts, "picture": picture,
                  "helper_sessions": [winsession.process_session(pid) for pid in pids], "clipboard": await clipboard(registry, root)}
        for helper in registry.helpers:
            helper.writer.write(json.dumps({"exit": True}).encode() + b"\n")
        await asyncio.sleep(1)
        return report
    finally:
        server.close()
        await registry.stop()


async def through_the_process() -> dict:
    """The first picture as another device gets it: the core's ticket, then a stream to the remote desktop process."""
    from agent_nexus import remote_hub as rh
    from agent_nexus.desktop_process import DesktopProcess
    root = Path(tempfile.mkdtemp(prefix="anx-desktop-smoke-"))
    desktop = DesktopProcess(root, name="smoke", service="helpers", host="127.0.0.1", console_port=8399,
                             lane=lambda: {"mode": "off", "setting": "off", "reflectors": []}, connector=lambda: None,
                             routes_changed=lambda: None, stderr=root / "stderr.log")
    try:
        issued = await desktop.ticket({"service": "desktop", "from": "smoke"})
        if "ticket" not in issued:
            raise RuntimeError(f"no ticket: {issued}")
        reader, writer = await rh.Path(desktop.ports["desktop"]).open("desktop", issued["ticket"])
        try:
            return {"pid": desktop.child.pid, "picture": await asyncio.wait_for(first_picture(reader, writer), WAIT_S - 20)}
        finally:
            writer.close()
    finally:
        await desktop.stop()
        print((root / "stderr.log").read_text(encoding="utf-8", errors="replace") if (root / "stderr.log").is_file() else "")


def check(report: dict) -> list[str]:
    """What is wrong with the task's report; [] when the helper did its work."""
    if report.get("error"):
        return [report["error"]]
    problems = []
    if report["system"] is not True or report["service_session"] != 0:
        problems.append("the registry did not run as SYSTEM in session 0")
    if report["starts"] != ["system"]:
        problems.append(f"the helper did not come up as SYSTEM at the first try: {report['starts']}")
    if not report["helper_sessions"] or 0 in report["helper_sessions"]:
        problems.append(f"no helper in the login's session: {report['helper_sessions']}")
    if min(report["picture"]["screen"]) < 1 or not report["picture"]["rects"]:
        problems.append(f"no picture: {report['picture']}")
    if report.get("clipboard") != {"put": True, "read": SIZE, "readable": True}:
        problems.append(f"a file for the login's clipboard did not get there: {report.get('clipboard')}")
    through = (report.get("process") or {}).get("picture") or {}
    if not through.get("rects") or through["screen"] != report["picture"]["screen"]:
        problems.append(f"no picture through the remote desktop process: {report.get('process')}")
    return problems


def run_task(out: Path) -> dict:
    command = out.with_suffix(".cmd")
    command.write_text(f'@cd /d "{ROOT}"\r\n@"{sys.executable}" "{Path(__file__).resolve()}" --inner "{out}" > "{out}.log" 2>&1\r\n',
                       encoding="utf-8")
    subprocess.run(["schtasks", "/Create", "/TN", TASK, "/TR", f'"{command}"', "/SC", "ONCE", "/ST", "00:00",
                    "/RU", "SYSTEM", "/RL", "HIGHEST", "/F"], check=True)
    try:
        subprocess.run(["schtasks", "/Run", "/TN", TASK], check=True)
        deadline = time.monotonic() + TASK_S
        while time.monotonic() < deadline and not out.is_file():
            time.sleep(0.5)
    finally:
        subprocess.run(["schtasks", "/End", "/TN", TASK], check=False, capture_output=True)
        subprocess.run(["schtasks", "/Delete", "/TN", TASK, "/F"], check=False)
        log = Path(f"{out}.log")
        if log.is_file():
            print(log.read_text(encoding="utf-8", errors="replace")[-6000:])
    if not out.is_file():
        return {"error": f"the SYSTEM task left no report within {TASK_S}s"}
    return json.loads(out.read_text(encoding="utf-8"))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--inner", type=Path, metavar="OUT")
    args = parser.parse_args(argv)
    if args.inner:
        import logging
        logging.basicConfig(level=logging.INFO)
        sys.path.insert(0, str(ROOT))
        try:
            report = asyncio.run(inner())
            report["process"] = asyncio.run(through_the_process())
        except Exception as error:
            logging.exception("inner")
            report = {"error": f"{type(error).__name__}: {error}"}
        temporary = args.inner.with_suffix(".tmp")
        temporary.write_text(json.dumps(report), encoding="utf-8")
        temporary.replace(args.inner)
        return 0
    if sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true":
        print("only on a throwaway Windows machine: it creates a task that runs as SYSTEM", file=sys.stderr)
        return 2
    report = run_task(Path(tempfile.mkdtemp(prefix="anx-helper-")) / "report.json")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    problems = check(report)
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
