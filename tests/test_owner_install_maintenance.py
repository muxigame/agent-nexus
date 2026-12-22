from __future__ import annotations

import asyncio
import sys

import pytest

from agent_nexus.plugins import install_interlock
from agent_nexus.plugins.installer import InstallError, Installer, Source, read_entry, read_lock
from agent_nexus.supervisor_pipe import MAX_LINE, PipeClient, WorkerUnavailable
from agent_nexus.supervisor_root import RootOwnerUnavailable, exclusive_root
from test_plugins_m8 import make_plugin

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows root maintenance gate")


def test_existing_installer_only_clears_positive_terminal_records(tmp_path):
    root=tmp_path/"root"
    plugin=make_plugin(tmp_path/"src"/"fixture")
    fence=install_interlock.TransactionFence(root)
    with exclusive_root(root):
        actual=Installer(root,install_fence=fence).install(Source("path",path=str(plugin)),enable=False)
        assert actual.name=="fixture" and actual.state=="disabled"
        assert read_lock(root)["fixture"]["version"]=="1.0.0"
        assert read_entry(root,"fixture")["enabled"] is False
        assert (root/"plugins"/"fixture"/"current").read_text().strip()=="1.0.0"
        fence.assert_available()
    with exclusive_root(root):
        pass


def test_interrupted_rollback_never_clears_or_repeats(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from agent_nexus import cli
    from agent_nexus.registry import load_manager_config

    root=tmp_path/"root"
    plugin=make_plugin(tmp_path/"src"/"fixture")
    fence=install_interlock.TransactionFence(root)
    class Failure(Installer):
        def _place(self,*args):
            self.install_fence.assert_available()
            raise InstallError("fixture_apply_failed")
    with exclusive_root(root):
        with pytest.raises(InstallError,match="fixture_apply_failed"):
            Failure(root,install_fence=fence).install(Source("path",path=str(plugin)),enable=False)
        with pytest.raises(install_interlock.InstallRecoveryRequired):
            fence.assert_available()
    with pytest.raises(RootOwnerUnavailable):
        with exclusive_root(root):
            pytest.fail("interrupted rollback admitted a new local writer")
    monkeypatch.setattr(cli.Api,"alive",lambda _:False)
    def never(*args):
        pytest.fail("unavailable Manager must not fall back to a local writer")
    monkeypatch.setattr(cli,"Supervisor",never)
    with pytest.raises(RootOwnerUnavailable):
        cli.cmd_lifecycle(SimpleNamespace(cmd="start",service="fixture"),load_manager_config(root))


@pytest.mark.asyncio
async def test_real_interrupted_install_refuses_owner_before_supervisor_or_recovery(tmp_path):
    root=tmp_path/"root"
    plugin=make_plugin(tmp_path/"src"/"fixture")
    code="""
from pathlib import Path
import os,sys
from agent_nexus.plugins.install_interlock import TransactionFence
from agent_nexus.plugins.installer import Installer,Source
from agent_nexus.supervisor_root import exclusive_root
class Interrupted(Installer):
    def _running(self,name):
        assert (self.root/".anx/install-pending-v1.json").is_file()
        self.install_fence.assert_available()
        os._exit(43)
root=Path(sys.argv[1])
with exclusive_root(root):
    Interrupted(root,install_fence=TransactionFence(root)).install(Source("path",path=sys.argv[2]),enable=False)
"""
    run=await asyncio.create_subprocess_exec(sys.executable,"-B","-c",code,str(root),str(plugin))
    try:
        assert await asyncio.wait_for(run.wait(),10)==43
    finally:
        if run.returncode is None:
            run.terminate()
            await asyncio.wait_for(run.wait(),5)
    path=root/".anx"/"install-pending-v1.json"
    marker=path.read_bytes()
    assert not (root/"plugins"/"fixture"/"current").exists()
    owner_code="""
import sys
from pathlib import Path
from agent_nexus.supervisor_owner import own
own(Path(sys.argv[1]),sys.stdin.buffer,sys.stdout.buffer)
"""
    owner=await asyncio.create_subprocess_exec(sys.executable,"-B","-c",owner_code,str(root),
        stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,limit=MAX_LINE)
    try:
        with pytest.raises(WorkerUnavailable):
            await PipeClient(owner).call("hello",{"protocol":1},5)
        assert await asyncio.wait_for(owner.wait(),5)!=0
    finally:
        if owner.returncode is None:
            owner.terminate()
            await asyncio.wait_for(owner.wait(),5)
    assert not (root/".anx"/"supervisor-intent.json").exists()
    assert path.read_bytes()==marker


@pytest.mark.asyncio
async def test_maintenance_keeps_main_http_available_and_never_launches_owner_state():
    import socket
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace
    import httpx
    from agent_nexus.supervisor_trial import exercise

    with socket.socket() as s:
        s.bind(("127.0.0.1",0))
        port=s.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="anx-owner-trial-") as directory:
        root=Path(directory).resolve()
        with exclusive_root(root):
            install_interlock.begin(root,"a"*32,"fixture")
        children=[]
        async def spawn(*args,**kwargs):
            proc=await asyncio.create_subprocess_exec(*args,**kwargs)
            children.append(proc)
            return proc
        trial=asyncio.create_task(exercise(SimpleNamespace(root=root,port=port),20,spawn=spawn))
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}",timeout=.5,trust_env=False) as client:
                count=0
                async with asyncio.timeout(6):
                    while count<3 or not children or children[0].returncode is None:
                        try:
                            assert (await client.get("/api/ping")).status_code==200
                            assert (await client.get("/api/services")).status_code==503
                            count+=1
                        except httpx.TransportError:
                            pass
                        await asyncio.sleep(.1)
                assert (root/".anx"/"install-pending-v1.json").is_file()
                assert not (root/".anx"/"supervisor-intent.json").exists()
        finally:
            trial.cancel()
            with pytest.raises(asyncio.CancelledError):
                await trial
            assert all(proc.returncode is not None for proc in children)
