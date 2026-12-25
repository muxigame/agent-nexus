"""Optional Windows Edge smoke for the in-chat MCP Apps player, using only synthetic audio."""
import base64
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.request import urlopen
import wave
from websockets.sync.client import connect

html = (Path(__file__).resolve().parents[1] / "agent_nexus/static/mcp_audio_preview.html").read_text()
file = io.BytesIO()
with wave.open(file, "wb") as w:
    w.setparams((1, 2, 16000, 0, "NONE", "not compressed")); w.writeframes(b"\0\0"*16000)
data = base64.b64encode(file.getvalue()).decode()
with tempfile.TemporaryDirectory(prefix="anx-mcp-app-") as folder:
    root=Path(folder)
    parent=root/"test.html"
    parent.write_text("""
        <iframe sandbox="allow-scripts" id="view" width="500" height="200"></iframe>
        <script>
        const f = document.querySelector("iframe");
        let ready=false;
        addEventListener("message", (e) => {
           if(e.source !== f.contentWindow) return;
           if(e.data?.method==="ui/initialize")
              f.contentWindow.postMessage({jsonrpc:"2.0",id:e.data.id,result:{protocolVersion:"2026-01-26",hostInfo:{name:"isolated-test-host",version:"1"},hostCapabilities:{}}},"*");
           if(e.data?.method==="ui/notifications/initialized") {
              f.contentWindow.postMessage({jsonrpc:"2.0",method:"ui/notifications/tool-input",params:{arguments:{}}},"*");
              f.contentWindow.postMessage({jsonrpc:"2.0",method:"ui/notifications/tool-result",params:{content:[{type:"audio",mimeType:"audio/wav",data:AUDIO}]}}, "*");
              ready=true;
           }
        });
        f.srcdoc=HTML;
        </script>""".replace("AUDIO", json.dumps(data)).replace("HTML", json.dumps(html).replace("<","\\u003c")))
    edge = Path(os.environ["ProgramFiles(x86)"])/"Microsoft"/"Edge"/"Application"/"msedge.exe"
    args=[str(edge),"--headless=new","--disable-gpu","--mute-audio","--no-first-run","--disable-background-networking",
          "--disable-component-update","--no-default-browser-check","--remote-debugging-port=0",
          "--remote-debugging-address=127.0.0.1",f"--user-data-dir={root/'profile'}",parent.as_uri()]
    p=subprocess.Popen(args,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        portfile=root/"profile"/"DevToolsActivePort"
        for t in range(150):
            if portfile.exists(): break
            time.sleep(.05)
        port=int(portfile.read_text().splitlines()[0])
        pages=[x for x in json.load(urlopen(f"http://127.0.0.1:{port}/json/list",timeout=2)) if x["type"]=="page" and x["url"]==parent.as_uri()]
        with connect(pages[0]["webSocketDebuggerUrl"],open_timeout=5) as ws:
            n=0
            def cmd(method, session=None, **params):
                global n
                n+=1; ws.send(json.dumps(dict(id=n,method=method,params=params,**({"sessionId":session} if session else {}))))
                while True:
                    d=json.loads(ws.recv(timeout=7))
                    if d.get("id")==n:
                        if "error" in d: raise RuntimeError(d["error"])
                        return d["result"]
            def eval_(expression, **scope):
                return cmd("Runtime.evaluate",expression=expression,returnByValue=True,**scope)["result"].get("value")
            for t in range(100):
                if eval_("ready"): break
                time.sleep(.05)
            assert eval_("ready")
            targets=cmd("Target.getTargets")["targetInfos"]
            iframe=next(t for t in targets if t["type"]=="iframe")
            session=cmd("Target.attachToTarget",targetId=iframe["targetId"],flatten=True)["sessionId"]
            scope={"session":session}
            assert eval_("document.getElementById('status').textContent",**scope)=="Audio ready. Press Play to listen."
            for typ in ("mousePressed","mouseReleased"):
                cmd("Input.dispatchMouseEvent",type=typ,x=40,y=34,button="left",clickCount=1)
            for t in range(120):
                status=eval_("document.getElementById('status').textContent",**scope)
                if status=="Playing audio.": break
                time.sleep(.05)
            assert status=="Playing audio.",status
            for t in range(120):
                status=eval_("document.getElementById('status').textContent",**scope)
                if status=="Audio finished.": break
                time.sleep(.05)
            assert status=="Audio finished.",status
            print("synthetic sandboxed Edge: MCP Apps handshake, real click, playback started and ended; muted")
            cmd("Browser.close")
    finally:
        if p.poll() is None: p.terminate()
        p.wait(timeout=10)
