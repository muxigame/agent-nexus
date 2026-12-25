// Local-only actual Edge WebSocket, noVNC H.264 decoder and Canvas fixture.
// Manual Windows QA: node tests/fixtures/qa_media_return_browser.cjs (requires Edge, ffmpeg and Node 22).
const assert=require("node:assert/strict"),http=require("node:http"),crypto=require("node:crypto"),
 fs=require("node:fs"),path=require("node:path"),os=require("node:os"),{spawn,spawnSync,execFileSync}=require("node:child_process");
const staticRoot=path.resolve(__dirname,"../../agent_nexus/static"),fixture=path.join(__dirname,"desktop_inline_browser.js");
const edge=[process.env["ProgramFiles(x86)"],process.env.ProgramFiles].filter(Boolean).map(x=>path.join(x,"Microsoft/Edge/Application/msedge.exe")).find(fs.existsSync);
assert(edge&&typeof WebSocket==="function");
const width=2560,height=1440,count=6;
const encoded=execFileSync("ffmpeg",["-hide_banner","-loglevel","error","-f","lavfi","-i","testsrc2=size=2560x1440:rate=50",
 "-frames:v",String(count),"-threads","1","-c:v","libx264","-pix_fmt","yuv420p","-profile:v","baseline","-preset","ultrafast","-tune","zerolatency",
 "-x264-params","aud=1:keyint=6:min-keyint=6:scenecut=0","-f","h264","pipe:1"],{maxBuffer:32*1024*1024,timeout:30000});
const nal=[];for(let i=0;i+4<encoded.length;){if(encoded[i]===0&&encoded[i+1]===0&&(encoded[i+2]===1||(encoded[i+2]===0&&encoded[i+3]===1))){
 const end=i+(encoded[i+2]===1?3:4);nal.push({i,end,type:encoded[end]&31});i=end+1;
}else i++;}
const aud=nal.filter(x=>x.type===9).map(x=>x.i);aud.push(encoded.length);
assert.equal(aud.length,count+1);assert.equal(aud[0],0);
const sps=nal.find(x=>x.type===7);const codec="avc1."+encoded.subarray(sps.end+1,sps.end+4).toString("hex");
const frames=aud.slice(0,-1).map((start,i)=>{let data=encoded.subarray(start,aud[i+1]),head=Buffer.alloc(24);head.writeUInt16BE(1,2);head.writeUInt16BE(width,8);head.writeUInt16BE(height,10);head.writeInt32BE(50,12);head.writeUInt32BE(data.length,16);head.writeUInt32BE(i===0?1:0,20);return Buffer.concat([head,data]);});
function wsFrame(data){let head;if(data.length<126){head=Buffer.from([0x82,data.length])}else if(data.length<=65535){head=Buffer.alloc(4);head[0]=0x82;head[1]=126;head.writeUInt16BE(data.length,2)}else{head=Buffer.alloc(10);head[0]=0x82;head[1]=127;head.writeBigUInt64BE(BigInt(data.length),2)}return Buffer.concat([head,data]);}
const timers=new Set(),sockets=new Set(),sleep=ms=>new Promise(r=>setTimeout(r,ms));
const srv=http.createServer((req,res)=>{
 let file=null;
 if(req.url==="/"){res.setHeader("Content-Type","text/html");return res.end("<!doctype html><body></body>");}
 if(req.url==="/fixture.js")file=fixture;
 else if(/^\/(vendor|local)\/[\w/.\-]+\.js$/.test(req.url)&&!req.url.includes(".."))file=path.resolve(staticRoot,req.url.slice(1));
 if(file&&fs.existsSync(file)){res.setHeader("Content-Type","text/javascript");return res.end(fs.readFileSync(file));}
 res.statusCode=404;res.end();
});
srv.on("connection",s=>{sockets.add(s);s.on("close",()=>sockets.delete(s));});
srv.on("upgrade",(req,s)=>{
 if(!["/media-normal","/media-delayed"].includes(req.url)){s.destroy();return;}
 s.on("error",()=>{});
 const accept=crypto.createHash("sha1").update(req.headers["sec-websocket-key"]+"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
 s.write("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: "+accept+"\r\nSec-WebSocket-Protocol: binary\r\n\r\n");
 const delayed=req.url==="/media-delayed";
 function send(i){if(i>=frames.length||s.destroyed)return;
   const next=()=>{let t=setTimeout(()=>{timers.delete(t);send(i+1)},200);timers.add(t);};
   if(i===1){ // same real H264 AU fragmented across two actual WebSocket messages
     s.write(wsFrame(frames[i].subarray(0,28)));
     let t=setTimeout(()=>{timers.delete(t);if(!s.destroyed){s.write(wsFrame(frames[i].subarray(28)));next();}},delayed?120:5);timers.add(t);
   }else{s.write(wsFrame(frames[i]));next();}
 }
 const t=setTimeout(()=>{timers.delete(t);send(0)},50);timers.add(t);
});
let profile,child,ws,seq=0;
(async()=>{
 await new Promise((ok,bad)=>{srv.once("error",bad);srv.listen(0,"127.0.0.1",ok);});
 const origin="http://127.0.0.1:"+srv.address().port;
 profile=fs.mkdtempSync(path.join(os.tmpdir(),"anx-media-return-fixture-"));
 child=spawn(edge,["--headless=new","--no-first-run","--disable-background-networking","--remote-debugging-port=0","--remote-debugging-address=127.0.0.1","--user-data-dir="+profile,"about:blank"],{stdio:"ignore",windowsHide:true});
 let target;for(let i=0;i<80&&!target;i++){try{const port=+fs.readFileSync(path.join(profile,"DevToolsActivePort"),"utf8").split(/\r?\n/)[0];const all=await(await fetch("http://127.0.0.1:"+port+"/json/list",{signal:AbortSignal.timeout(750)})).json();target=all.find(x=>x.type==="page"&&x.url==="about:blank");}catch{}await sleep(100);}
 assert(target);ws=new WebSocket(target.webSocketDebuggerUrl);await new Promise((ok,bad)=>{const t=setTimeout(()=>bad(Error("CDP open timeout")),3000);ws.addEventListener("open",()=>{clearTimeout(t);ok()},{once:true});});
 function call(method,params={}){let id=++seq;return new Promise((ok,bad)=>{let timer=setTimeout(()=>{ws.removeEventListener("message",on);bad(Error("CDP timeout"))},10000);function on(e){let v=JSON.parse(e.data);if(v.id!==id)return;clearTimeout(timer);ws.removeEventListener("message",on);v.error?bad(Error("CDP failed")):ok(v.result);}ws.addEventListener("message",on);ws.send(JSON.stringify({id,method,params}));});}
 const reports=[];
 for(const delayed of [false,true]){
   await call("Page.navigate",{url:origin});
   for(let i=0;i<60;i++){let r=await call("Runtime.evaluate",{expression:"location.origin",returnByValue:true});if(r.result.value===origin)break;await sleep(50);}
   let params=["ws://127.0.0.1:"+srv.address().port+"/media-"+(delayed?"delayed":"normal"),codec,width,height,count,delayed];
   const r=await call("Runtime.evaluate",{expression:"(async()=>{let m=await import('/fixture.js');return m.wireSocket(..."+JSON.stringify(params)+")})()",awaitPromise:true,returnByValue:true});
   if(r.exceptionDetails)throw Error(r.exceptionDetails.exception?.description||"fixture failed");
   const result=r.result.value;
   assert(result.supported,"real WebCodecs H.264 not available");
   assert.equal(result.trace.count,count);assert.equal(result.trace.dropped,0);assert.equal(result.faults,0);
   assert.equal(result.decoded,count);assert(result.last&&result.last.ordinal===count);
   let offset=0;
   for(let i=0;i<count;i++){
     const row=result.trace.rows[i], end=offset+frames[i].length;
     assert.equal(row.ws_start,offset+16);assert.equal(row.ws_end,end);assert.equal(row.mapping,"exact");
     assert(row.arrival_first_ms<=row.arrival_last_ms&&row.arrival_last_ms<=row.admit_ms&&row.admit_ms<=row.submit_ms&&row.submit_ms<=row.output_ms);
     if(row.status==="committed")assert(row.output_ms<=row.draw_ms&&row.draw_ms<=row.commit_ms);
     else assert(["skipped","drawn"].includes(row.status),JSON.stringify(row));
     offset=end;
   }
   const second=result.trace.rows[1],third=result.trace.rows[2];
   const arrivalSpread=second.arrival_last_ms-second.arrival_first_ms;
   const decodeResidence=third.output_ms-third.submit_ms;
   if(delayed){assert(arrivalSpread>=100);assert(decodeResidence>=100);}
   reports.push({delayed,arrivalSpread,decodeResidence,decoded:result.decoded,committed:result.trace.rows.filter(x=>x.status==="committed").length,last:result.last});
 }
 console.log(JSON.stringify({actualEdge:true,actualWebSocket:true,actualWebCodecs:true,synthetic1440p:true,reports}));
 await call("Browser.close").catch(()=>{});
})().catch(e=>{console.error(e.message);process.exitCode=1;}).finally(async()=>{for(const t of timers)clearTimeout(t);for(const s of sockets)s.destroy();srv.close();try{ws?.close()}catch{}for(let i=0;i<10&&child?.exitCode===null;i++)await sleep(100);if(child?.exitCode===null)spawnSync("taskkill",["/pid",String(child.pid),"/t","/f"],{stdio:"ignore",windowsHide:true});if(profile){try{fs.rmSync(profile,{recursive:true,force:true,maxRetries:10,retryDelay:100})}catch{process.exitCode=2;}console.log(JSON.stringify({profile_removed:!fs.existsSync(profile)}));}});
