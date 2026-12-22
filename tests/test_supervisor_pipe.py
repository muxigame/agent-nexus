from __future__ import annotations

import asyncio
import sys

import pytest

from agent_nexus.supervisor_pipe import MAX_LINE, PipeClient, WorkerUnavailable, decode, encode


def test_strict_framing():
    assert decode(encode({"ok":True})) == {"ok":True}
    for raw in (b'{}', b'false\n', b'{bad}\n'):
        with pytest.raises(WorkerUnavailable):
            decode(raw)
    with pytest.raises(WorkerUnavailable):
        encode({"value":"x"*MAX_LINE})


@pytest.mark.asyncio
async def test_slow_process_does_not_block_and_timed_out_call_not_replayed():
    code = """
import json,sys,time
msg=json.loads(sys.stdin.readline())
time.sleep(.45)
print(json.dumps(dict(id=msg['id'],ok=True,result=123)),flush=True)
"""
    p=await asyncio.create_subprocess_exec(sys.executable,"-B","-c",code,
        stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,limit=MAX_LINE)
    try:
        client=PipeClient(p)
        beats=[]
        async def heartbeat():
            count=0
            for _ in range(12):
                await asyncio.sleep(.02)
                count+=1
                beats.append(count)
            return count
        pulse=asyncio.create_task(heartbeat())
        with pytest.raises(WorkerUnavailable,match="outcome may be unknown"):
            await client.call("start",{"name":"synthetic"},.32)
        assert len(beats)>=5
        assert await asyncio.wait_for(pulse,1)==12
        assert client.failed
        with pytest.raises(WorkerUnavailable,match="unavailable or busy"):
            await client.call("start",{"name":"synthetic"})
    finally:
        if p.returncode is None:
            p.terminate()
        await p.wait()


@pytest.mark.asyncio
async def test_process_can_return_a_result():
    code = """
import json,sys
msg=json.loads(sys.stdin.readline())
print(json.dumps(dict(id=msg['id'],ok=True,result=msg['args'])),flush=True)
"""
    p=await asyncio.create_subprocess_exec(sys.executable,"-B","-c",code,
        stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,limit=MAX_LINE)
    try:
        assert await PipeClient(p).call("hello",{"protocol":1}) == {"protocol":1}
    finally:
        await asyncio.wait_for(p.wait(),4)


def test_owner_lifecycle_and_bad_request():
    import io
    from agent_nexus.supervisor_pipe import serve_pipe

    events=[]
    def open_owner():
        events.append("open")
        return {"start":lambda name:events.append(name)},lambda:events.append("close")

    def req(number,op,args):
        return encode({"id":number,"op":op,"args":args})

    good=req(1,"hello",{"protocol":1})+req(2,"start",{"name":"owned"})
    with pytest.raises(WorkerUnavailable):
        serve_pipe(io.BytesIO(req(1,"start",{})), io.BytesIO(), open_owner=open_owner)
    assert not events
    with pytest.raises(WorkerUnavailable):
        serve_pipe(io.BytesIO(good+req(2,"start",{"name":"duplicate"})),io.BytesIO(),open_owner=open_owner)
    assert events==["open","owned","close"]
    events.clear()
    serve_pipe(io.BytesIO(good),io.BytesIO(),open_owner=open_owner)
    assert events==["open","owned","close"]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Windows root lease")
async def test_real_supervisor_single_owner_and_replacement(tmp_path):
    code = ("import sys; from pathlib import Path; "
            "from agent_nexus.supervisor_owner import own; "
            "own(Path(sys.argv[1]),sys.stdin.buffer,sys.stdout.buffer)")
    async def launch():
        p=await asyncio.create_subprocess_exec(sys.executable,"-B","-c",code,str(tmp_path),
            stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,limit=MAX_LINE)
        return p,PipeClient(p)
    children=[]
    try:
        owner,client=await launch()
        children.append(owner)
        assert await client.call("hello",{"protocol":1},5)=={"protocol":1}
        assert isinstance(await client.call("snapshot",{},5),list)
        duplicate,shadow=await launch()
        children.append(duplicate)
        with pytest.raises(WorkerUnavailable):
            await shadow.call("hello",{"protocol":1},5)
        assert await asyncio.wait_for(duplicate.wait(),5)!=0
        owner.stdin.close()
        assert await asyncio.wait_for(owner.wait(),8)==0
        again,replacement=await launch()
        children.append(again)
        assert await replacement.call("hello",{"protocol":1},5)=={"protocol":1}
        await replacement.call("close",{},5)
        assert await asyncio.wait_for(again.wait(),8)==0
    finally:
        for p in children:
            if p.returncode is None:
                p.terminate()
            await p.wait()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows trial owner")
def test_real_serve_trial():
    import json
    from pathlib import Path
    import socket
    import subprocess
    import tempfile
    import time
    from urllib.request import build_opener, ProxyHandler

    opener=build_opener(ProxyHandler({}))
    with tempfile.TemporaryDirectory(prefix="anx-owner-trial-") as folder:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
        Path(folder,"agent-nexus.json").write_text(json.dumps({
            "manager":{"host":"127.0.0.1","port":port},
            "cloud":{"enabled":False,"workspaces":{}},"builtins":False,"plugins":{}
        }))
        proc=subprocess.Popen([sys.executable,"-B","-m","agent_nexus.cli","--root",folder,
                               "serve","--no-autostart","--qa-supervisor-owner"],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            limit=time.monotonic()+12
            while time.monotonic()<limit and proc.poll() is None:
                try:
                    with opener.open(f"http://127.0.0.1:{port}/api/services",timeout=.8) as f:
                        state=json.load(f)
                    if state["ready"]:
                        assert state["service_count"]==0
                        break
                except OSError:
                    time.sleep(.15)
            else:
                pytest.fail("real serve did not report the child-owned snapshot")
            assert proc.wait(timeout=30)==0
            with pytest.raises(OSError):
                opener.open(f"http://127.0.0.1:{port}/api/ping",timeout=.8)
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Windows worker process")
async def test_trial_serves_during_owner_delay_and_recovers_after_child_exit():
    import json
    from pathlib import Path
    import socket
    import tempfile
    from types import SimpleNamespace
    import httpx
    from agent_nexus.supervisor_trial import exercise

    with socket.socket() as check:
        check.bind(("127.0.0.1",0))
        port=check.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="anx-owner-trial-") as folder:
        root=Path(folder)
        (root/"agent-nexus.json").write_text(json.dumps({"builtins":False,"plugins":{}}))
        cfg=SimpleNamespace(root=root,port=port)
        entered=asyncio.Event()
        go=asyncio.Event()
        spawned=[]
        async def spawn(*args,**kwargs):
            if not spawned:
                entered.set()
                await go.wait()
            else:
                assert spawned[-1].returncode is not None, "overlapping owner"
            child=await asyncio.create_subprocess_exec(*args,**kwargs)
            spawned.append(child)
            return child
        trial=asyncio.create_task(exercise(cfg,20,spawn=spawn))
        try:
            await asyncio.wait_for(entered.wait(),3)
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}",timeout=.7,trust_env=False) as web:
                async def until(path, predicate):
                    for _ in range(65):
                        try:
                            r=await web.get(path)
                            if predicate(r):
                                return r
                        except httpx.TransportError:
                            pass
                        await asyncio.sleep(.08)
                    pytest.fail(f"{path} did not reach expected state")
                await until("/api/services",lambda r:r.status_code==503)
                assert (await web.get("/api/ping")).status_code==200
                go.set()
                await until("/api/services",lambda r:r.status_code==200)
                spawned[0].terminate()
                await until("/api/services",lambda r:r.status_code==503)
                assert (await web.get("/api/ping")).status_code==200
                await until("/api/services",lambda r:r.status_code==200 and len(spawned)==2)
        finally:
            trial.cancel()
            with pytest.raises(asyncio.CancelledError):
                await trial
            assert all(child.returncode is not None for child in spawned)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Windows adopted process")
async def test_replacement_adopts_same_owned_listener_after_unclean_exit(tmp_path):
    import json
    import shutil
    import psutil

    fixture="""import json,os,socket,sys
with socket.socket() as s:
    s.bind(('127.0.0.1',0))
    s.listen(8)
    print(json.dumps([os.getpid(),s.getsockname()[1]]),flush=True)
    sys.stdin.read()
"""
    target=await asyncio.create_subprocess_exec(sys._base_executable,"-B","-c",fixture,
            stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE)
    owners=[]
    folder=tmp_path/"synthetic-config"
    try:
        pid,port=json.loads(await asyncio.wait_for(target.stdout.readline(),4))
        assert pid==target.pid
        epoch=psutil.Process(pid).create_time()
        folder.mkdir()
        (folder/"scan").mkdir()
        state=folder/".anx"/"run"
        state.mkdir(parents=True)
        (state/"fixture-owner.json").write_text(json.dumps({"pid":pid,"create_time":epoch}))
        (folder/"agent-nexus.json").write_text(json.dumps({
            "builtins":False,"plugin_paths":["scan"],
            "plugins":{"fixture-owner":{"dir":"scan","command":["fixture-never-spawn"],
                "host":"127.0.0.1","port":port,"enabled":True,"autostart":False,"autorestart":False}}
        }))
        code=("import sys; from pathlib import Path; from agent_nexus.supervisor_owner import own; "
              "own(Path(sys.argv[1]),sys.stdin.buffer,sys.stdout.buffer)")
        async def launch():
            owner=await asyncio.create_subprocess_exec(sys.executable,"-B","-c",code,str(folder),
                stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,limit=MAX_LINE)
            owners.append(owner)
            client=PipeClient(owner)
            await client.call("hello",{"protocol":1},6)
            rows=await client.call("snapshot",{},6)
            found=[row for row in rows if row["name"]=="fixture-owner"]
            assert len(found)==1 and found[0]["pid"]==pid and found[0]["status"]=="running"
            assert psutil.Process(pid).create_time()==epoch
            return owner, client
        primary,_=await launch()
        primary.terminate()
        await asyncio.wait_for(primary.wait(),5)
        assert target.returncode is None
        restored,_=await launch()
        assert target.returncode is None
        restored.stdin.close()
        assert await asyncio.wait_for(restored.wait(),10)==0
        assert target.returncode is None and psutil.Process(pid).create_time()==epoch
        final,final_client=await launch()
        await final_client.call("close",{},8)
        assert await asyncio.wait_for(final.wait(),10)==0
        await asyncio.wait_for(target.wait(),5)
    finally:
        for p in [*owners,target]:
            if p.returncode is None:
                p.terminate()
            await p.wait()
        if folder.exists():
            shutil.rmtree(folder)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows product trial owner")
def test_product_serve_status_and_manual_lifecycle():
    import json
    from pathlib import Path
    import socket
    import subprocess
    import tempfile
    import time
    import httpx
    import psutil

    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        port=sock.getsockname()[1]
    with tempfile.TemporaryDirectory(prefix="anx-owner-trial-") as folder:
        root=Path(folder)
        (root/"scan").mkdir()
        icon = b'<svg xmlns="http://www.w3.org/2000/svg" />'
        (root/"scan"/"icon.svg").write_bytes(icon)
        (root/"agent-nexus.json").write_text(json.dumps({
            "manager":{"host":"127.0.0.1","port":port},"builtins":False,"plugin_paths":["scan"],
            "plugins":{"fixture-owner":{"dir":"scan","command":[sys._base_executable,"-B","-c",
                "import time; time.sleep(15)"],"enabled":True,"autostart":False,"autorestart":False,
                "icon":"icon.svg"}}
        }))
        with (root/"trial.log").open("wb") as log:
            proc=subprocess.Popen([sys.executable,"-B","-m","agent_nexus.cli","--root",folder,
                                  "serve","--no-autostart","--qa-supervisor-product"],stdout=log,stderr=log)
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{port}",timeout=6,trust_env=False) as web:
                    deadline=time.monotonic()+12
                    while time.monotonic()<deadline and proc.poll() is None:
                        try:
                            ready=web.get("/api/services")
                            if ready.status_code==200:
                                break
                        except httpx.TransportError:
                            pass
                        time.sleep(.1)
                    else:
                        pytest.fail((root/"trial.log").read_text(errors="replace")[-2500:])
                    sv="/api/services/fixture-owner"
                    assert web.get(sv).json()["pid"] is None
                    owner_icon = web.get(sv+"/icon")
                    assert owner_icon.status_code == 200 and owner_icon.content == icon
                    assert owner_icon.headers["x-content-type-options"] == "nosniff"
                    assert "sandbox" in owner_icon.headers["content-security-policy"]
                    assert web.get("/api/services/no-such-fixture/icon").status_code == 404
                    assert web.get(sv+"/logs",params={"source":"missing"}).status_code == 404
                    selected = web.get(sv+"/logs").json()
                    log_file = Path(selected["path"])
                    assert log_file.is_relative_to(root.resolve())
                    log_file.parent.mkdir(parents=True,exist_ok=True)
                    log_file.write_text("synthetic line\n")
                    assert web.get("/api/plugins/fixture-owner/logs").json()["text"] == "synthetic line"
                    with web.stream("GET",sv+"/logs/stream") as stream:
                        assert stream.status_code == 200
                        assert "synthetic line" in next(stream.iter_lines())
                    assert web.get("/api/services/no-such-fixture").status_code==404
                    assert web.post(sv+"/start").status_code==403
                    start=web.post(sv+"/start",headers={"X-ANX":"1"})
                    assert start.status_code==200,start.text
                    pid=start.json()["service"]["pid"]
                    actual=psutil.Process(pid)
                    assert actual.ppid()!=proc.pid
                    assert web.get(sv).json()["pid"]==pid
                    restart=web.post(sv+"/restart",headers={"X-ANX":"1"})
                    assert restart.status_code==200,restart.text
                    next_pid=restart.json()["service"]["pid"]
                    assert next_pid!=pid and not actual.is_running()
                    actual=psutil.Process(next_pid)
                    stop=web.post(sv+"/stop",headers={"X-ANX":"1"})
                    assert stop.status_code==200,stop.text
                    assert stop.json()["service"]["pid"] is None
                    assert not actual.is_running()
                    endpoint=sv+"/config"
                    assert web.put(endpoint,json={"enabled":False}).status_code==403
                    assert web.put(endpoint,json={"command":["wrong"]},headers={"X-ANX":"1"}).status_code==400
                    from concurrent.futures import ThreadPoolExecutor
                    with ThreadPoolExecutor(2) as pool:
                        replies=list(pool.map(lambda body:web.put(endpoint,json=body,headers={"X-ANX":"1"}),
                                              ({"autostart":True},{"autorestart":True})))
                    assert [r.status_code for r in replies]==[200,200]
                    current=web.get(sv).json()
                    assert current["autostart"] and current["autorestart"] and current["pid"] is None
                    plug="/api/plugins/fixture-owner"
                    protected={"X-ANX":"1"}
                    assert web.get(plug).json()["plugin"]["installed"]
                    assert len(web.get("/api/plugins").json()["plugins"])==1
                    assert web.post(plug+"/enable").status_code==403
                    enabled=web.post(plug+"/enable",headers=protected)
                    assert enabled.status_code==200,enabled.text
                    plugin=enabled.json()["plugin"]
                    assert plugin["enabled"] and plugin["pid"] is not None
                    running=psutil.Process(plugin["pid"])
                    assert web.get(sv).json()["pid"]==running.pid
                    rejected=web.post("/api/plugins/missing-fixture/enable",headers=protected)
                    assert rejected.status_code==404
                    assert running.is_running()
                    disabled=web.post(plug+"/disable",headers=protected)
                    assert disabled.status_code==200,disabled.text
                    assert disabled.json()["plugin"]["pid"] is None
                    assert not running.is_running()
                    assert not web.get(plug).json()["plugin"]["enabled"]
                    bulk="/api/plugins/enable"
                    assert web.post(bulk,json={"names":["fixture-owner"]}).status_code==403
                    assert web.post(bulk,headers=protected,json={"names":[1]}).status_code==400
                    result=web.post(bulk,headers=protected,json={
                        "names":["missing-fixture","fixture-owner","fixture-owner"]})
                    assert result.status_code==200,result.text
                    pieces=result.json()
                    assert [e["name"] for e in pieces["errors"]]==["missing-fixture"]
                    assert [r["name"] for r in pieces["plugins"]]==["fixture-owner","fixture-owner"]
                    one,two=[r["pid"] for r in pieces["plugins"]]
                    assert one is not None and one==two
                    assert web.get(sv).json()["pid"]==one
                    assert web.post(plug+"/disable",headers=protected).status_code==200
                    assert not psutil.pid_exists(one)
                    assert web.post("/api/plugins/install",headers=protected,json={"source":"git","url":"https://invalid.invalid"}).status_code==503
                    import io, zipfile, hashlib
                    with socket.socket() as dummy:
                        dummy.bind(("127.0.0.1",0))
                        fixture_port=dummy.getsockname()[1]
                    zipped=io.BytesIO()
                    with zipfile.ZipFile(zipped,"w") as z:
                        z.writestr("mcp-service.json",json.dumps({
                            "name":"archive-owner-test","version":"1.0.0",
                            "command":[sys._base_executable,"server.py",str(fixture_port)],
                            "port":fixture_port,"health":{"path":"/","interval":5,"startup_timeout_s":3},
                            "autostart":False,"autorestart":False}))
                        z.writestr("server.py","import sys; from http.server import BaseHTTPRequestHandler, HTTPServer\n"
                            "class H(BaseHTTPRequestHandler):\n def do_GET(self): self.send_response(200); self.end_headers()\n"
                            "HTTPServer(('127.0.0.1',int(sys.argv[1])),H).serve_forever()\n")
                    payload=zipped.getvalue()
                    upload=web.post("/api/plugins/uploads?filename=fixture.zip",headers=protected,content=payload)
                    assert upload.status_code==200,upload.text
                    body={"source":"archive","upload_id":upload.json()["upload_id"],
                          "sha256":hashlib.sha256(payload).hexdigest(),"enable":True}
                    started=web.post("/api/plugins/install",headers=protected,json=body)
                    assert started.status_code==202,started.text
                    assert web.post("/api/plugins/install",headers=protected,json=body).status_code in (400,409)
                    jobpath="/api/plugins/jobs/"+started.json()["job_id"]
                    limit=time.monotonic()+10
                    while time.monotonic()<limit:
                        assert web.get("/api/ping").status_code==200
                        job=web.get(jobpath).json()
                        if job["state"]!="running":
                            break
                        time.sleep(.1)
                    assert job["state"]=="done",json.dumps(job,ensure_ascii=False)
                    installed=job["plugin"]
                    assert installed["name"]=="archive-owner-test" and installed["pid"] is not None
                    assert job["result"]["state"]=="running"
                    assert psutil.pid_exists(installed["pid"])
                    stopped=web.post("/api/plugins/archive-owner-test/disable",headers=protected)
                    assert stopped.status_code==200,stopped.text
                    data=json.loads((root/"agent-nexus.json").read_text())
                    assert data["plugins"]["fixture-owner"]["autostart"]
                    assert data["plugins"]["fixture-owner"]["autorestart"]
                    assert not data["plugins"]["fixture-owner"]["enabled"]
                assert proc.wait(timeout=25)==0
            finally:
                if proc.poll() is None:
                    proc.wait(timeout=26)


def test_synthetic_account_save_failure_keeps_preimage(tmp_path,monkeypatch):
    import json
    from pathlib import Path
    from agent_nexus import accounts

    cfg=tmp_path/"agent-nexus.json"
    before=b'{"accounts":{"default":"fixture-old","mcp":"fixture-old"},"unrelated":true}'
    cfg.write_bytes(before)
    monkeypatch.setattr(accounts,"local_users",lambda:[{"name":"fixture-old"},{"name":"fixture-new"}])
    # Real config save; identity catalogue and write failure are synthetic.
    with pytest.raises(ValueError):
        accounts.save(tmp_path,{"default":"fixture-new","mcp":"fixture-absent"})
    assert cfg.read_bytes()==before

    def refuse_replace(self,dest):
        assert Path(dest)==cfg
        raise OSError("synthetic rename failure")
    with monkeypatch.context() as scope:
        scope.setattr(Path,"replace",refuse_replace)
        with pytest.raises(OSError):
            accounts.save(tmp_path,{"mcp":"fixture-new"})
    assert cfg.read_bytes()==before
    cfg.with_suffix(".json.accounts.tmp").unlink(missing_ok=True)
    accounts.save(tmp_path,{"mcp":"fixture-new"})
    assert json.loads(cfg.read_text())=={
        "accounts":{"default":"fixture-old","mcp":"fixture-new"},"unrelated":True}


@pytest.mark.asyncio
@pytest.mark.parametrize("supported",[False,True])
@pytest.mark.skipif(sys.platform != "win32", reason="Windows owner and synthetic account catalogue")
async def test_product_terminal_account_intent_isolated(supported):
    import json
    from pathlib import Path
    import socket
    import tempfile
    from types import SimpleNamespace
    import httpx
    from agent_nexus.registry import load_manager_config
    from agent_nexus.supervisor_trial import exercise

    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0))
        port=sock.getsockname()[1]
    code="""import sys
from pathlib import Path
from agent_nexus import accounts
from agent_nexus.supervisor_owner import own
accounts.switching_supported=lambda: sys.argv[2]=='True'
accounts.local_users=lambda:[{'name':'fixture-old'},{'name':'fixture-new'}]
own(Path(sys.argv[1]),sys.stdin.buffer,sys.stdout.buffer)
"""
    with tempfile.TemporaryDirectory(prefix="anx-owner-trial-") as folder:
        root=Path(folder)
        path=root/"agent-nexus.json"
        path.write_text(json.dumps({"manager":{"host":"127.0.0.1","port":port},"builtins":False,
            "accounts":{"default":"fixture-old","mcp":"fixture-old","terminal":"fixture-old"},
            "unrelated":True}))
        before=path.read_bytes()
        async def spawn(*unused,**kw):
            return await asyncio.create_subprocess_exec(sys.executable,"-B","-c",code,folder,str(supported),**kw)
        runner=asyncio.create_task(exercise(load_manager_config(root),20,product=True,account_probe=True,spawn=spawn))
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}",timeout=2,trust_env=False) as web:
                for _ in range(70):
                    try:
                        if (await web.get("/api/services")).status_code==200:
                            break
                    except httpx.TransportError:
                        pass
                    await asyncio.sleep(.08)
                else:
                    pytest.fail("owner did not become ready")
                target="/api/accounts"
                state=(await web.get(target)).json()
                revision=state["revision"]
                assert state["supported"] is supported
                def body(changes,rev=revision):
                    return {"expected_revision":rev,"changes":changes}
                assert (await web.put(target,json=body({"terminal":"fixture-new"}))).status_code==403
                headers={"X-ANX":"1"}
                if not supported:
                    denied=await web.put(target,headers=headers,json=body({"terminal":"fixture-new"}))
                    assert denied.status_code==409
                    assert path.read_bytes()==before
                else:
                    rejected=await web.put(target,headers=headers,json=body({"terminal":"fixture-new","mcp":"fixture-new"}))
                    assert rejected.status_code==409
                    bad=await web.put(target,headers=headers,json=body({"terminal":"fixture-absent"}))
                    assert bad.status_code==400
                    assert path.read_bytes()==before
                    okay=await web.put(target,headers=headers,json=body({"terminal":"fixture-new"}))
                    assert okay.status_code==200,okay.text
                    d=json.loads(path.read_text())
                    assert d["accounts"]=={"default":"fixture-old","mcp":"fixture-old","terminal":"fixture-new"}
                    assert d["unrelated"] is True
                    changed=okay.json()["revision"]
                    first,second=await asyncio.gather(
                        web.put(target,headers=headers,json=body({"terminal":None},changed)),
                        web.put(target,headers=headers,json=body({"terminal":"fixture-old"},changed)))
                    assert sorted([first.status_code,second.status_code])==[200,409]
                    reset=next(result for result in (first,second) if result.status_code==200)
                    assert reset.json()["accounts"]["terminal"]=="fixture-old"
                    assert (await web.put(target,headers=headers,json=body({"terminal":"fixture-new"},changed))).status_code==409
                    assert (await web.get("/api/services")).json()["services"]==[]
                    scan=await web.post("/api/rescan",headers=headers)
                    assert scan.status_code==200 and scan.json()["services"]==[]
        finally:
            runner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await runner
