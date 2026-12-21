import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";
import { ViewerFenceProbe } from "../agent_nexus/static/local/desktop-fence-probe.js";

// Execute actual vendor method bodies against memory-only test doubles. No transports or UI.
const root = new URL("../agent_nexus/static/vendor/novnc/core/", import.meta.url);
const rfb = await readFile(new URL("rfb.js", root), "utf8");
const web = await readFile(new URL("websock.js", root), "utf8");
function method(source, name, env = {}) {
  const start = source.indexOf("\n    " + name + "(");
  assert.ok(start >= 0);
  const end = source.indexOf("\n    }", start) + "\n    }".length;
  return vm.runInNewContext("({" + source.slice(start, end) + "})", env)[name];
}

test("tail follows exact chunk across physical compaction, header rewind, fragmentation, same-time sibling, and seq wrap", () => {
  let t = 1;
  const p = new ViewerFenceProbe(2, () => t);
  p.receive(10); t = 10; p.receive(10); t = 15; p.receive(5);
  t = 18;
  // physical storage may have compacted; logical unread is the only parser input.
  p.echoed("fffffffe", 15, 17);
  assert.deepEqual(p.take(), [1, 0, [0xfffffffe, 16, 1, 0, 0]]);
  p.echoed("00000000", 5, 18);
  assert.deepEqual(p.take(), [1, 0, [0, 8, 0, 0, 0]]);
  // Attachment below logical floor is unknown rather than fabricated as the earliest chunk.
  p.echoed("00000001", 26, 18);
  assert.deepEqual(p.take(), [1, 1, null]);
});

test("bounded history eviction and reconnect floor; arbitrary vendor echo isn't recorded", () => {
  let t = 0; const p = new ViewerFenceProbe(0, () => t);
  for (let i = 0; i < 65; ++i) { t++; p.receive(1); }
  p.echoed("00000000", 64, t);
  p.echoed("clipboard payload", 0, t);
  assert.deepEqual(p.take(), [1, 1, null]);
  p.echoed("00000001", 63, t);
  assert.deepEqual(p.take(), [1, 0, [1, 63, 0, 0, 0]]);
  assert.equal(p.ends.length, 64);
  const newSession = new ViewerFenceProbe(0, () => t);
  assert.equal(newSession.take(), null);
});

test("actual queue callback timestamps before parsing; no double counting on a compacted backing buffer", () => {
  const recv = method(web, "_recvMessage", { Log: { Debug() {} } });
  let t = 1; const p = new ViewerFenceProbe(0, () => t);
  const s = { _rQlen: 0, _rQi: 0, _rQbufferSize: 12, _rQ: new Uint8Array(12), _anxFenceProbe: p,
    _eventHandlers: { message() {} }, _expandCompactRQ() {
      const n = this._rQlen - this._rQi;
      this._rQ.copyWithin(0, this._rQi, this._rQlen); this._rQlen=n; this._rQi=0;
    } };
  recv.call(s, {data: new Uint8Array(10)}); s._rQi=8; t=11;
  recv.call(s, {data: new Uint8Array(8)}); s._rQi=2; t=20;
  p.echoed("00000001", s._rQlen-s._rQi, t);
  assert.deepEqual(p.take(), [1,0,[1,19,0,0,0]]);
});

test("real framebuffer gate holds parser; ACK remains exactly once and byte-identical with probe on/off", async () => {
  for (const kind of [1,2,3]) for (const observed of [false,true]) {
    let t = 0, release, consumed = false;
    const events = [], promise = new Promise(r => {release=r;});
    const p = observed ? new ViewerFenceProbe(0, () => t) : null;
    const sock = {_anxFenceProbe:p, rQwait:()=>false, rQskipBytes(){}, rQshift16:()=>kind===3 ? 2 : 1,
      rQshift32:()=>0x80000000,rQshift8:()=>8,rQshiftStr:()=> "fffffffe",rQlen:()=>0};
    const bytes = [];
    Object.assign(sock,{sQpush8:b=>bytes.push(b),sQpush32:b=>bytes.push((b>>>24)&255,(b>>>16)&255,(b>>>8)&255,b&255),
      sQpushString:s=>bytes.push(...Buffer.from(s)),flush:()=>{events.push(Buffer.from(bytes).toString("hex")); t+=2;}});
    const handle = method(rfb,"_handleServerFenceMsg",{RFB:{messages:{clientFence:method(rfb,"clientFence")}}});
    const frame = method(rfb,"_framebufferUpdate");
    const session={_sock:sock,_FBU:{rects:0},_display:{pending:()=>true,flush:()=>promise},
      _framebufferReadAhead:()=> kind===2?promise:false,
      _handleMessage(){consumed = handle.call(session);}};
    p?.receive(12);
    t=10;
    assert.equal(frame.call(session),false);
    p?.receive(5); // Fence tail enters JS AFTER gate opened.
    assert.deepEqual(events,[]);
    t=2020; release(); await promise; await Promise.resolve();
    assert.equal(consumed,true); assert.equal(session._flushing,false);
    assert.deepEqual(events,["f800000000000000086666666666666665"]);
    if (p) assert.deepEqual(p.take(),[1,0,[0xfffffffe,2010,2,kind,2010]]);
  }
});

test("stale gates do not attach to later fences; mixed fast windows and zero timers are valid", () => {
  let t=0; const p=new ViewerFenceProbe(0,()=>t);
  p.gateBegin(); t=99; p.gateEnd(1); t=100;
  p.receive(10); p.echoed("00000009",5,t); t=700;
  p.echoed("0000000a",0,699);
  assert.deepEqual(p.take(),[2,0,[10,599,1,0,0]]);
  assert.equal(p.take(),null);
});

test("partial ServerFence rewinds at header then payload; timestamp is the final chunk; old session probe detaches", async () => {
  globalThis.window = {console};
  const {default: WS} = await import("../agent_nexus/static/vendor/novnc/core/websock.js");
  const {withH264} = await import("../agent_nexus/static/local/desktop-rfb.js");
  let t=1;
  const sock=Object.create(WS.prototype);
  Object.assign(sock,{_rQ:new Uint8Array(128),_rQbufferSize:128,_rQlen:0,_rQi:0,_eventHandlers:{message(){}}});
  class Fake { constructor(){this._sock=sock;} _socketClose(){return 12;} disconnect(){} }
  const Custom=withH264(Fake, null), viewer=new Custom();
  const p=new ViewerFenceProbe(0,()=>t); sock._anxFenceProbe=p;
  const sent=[];
  const handle=method(rfb,"_handleServerFenceMsg",{RFB:{messages:{clientFence(_s,_flags,payload){sent.push(payload);}}}});
  const data=Uint8Array.from([248,0,0,0,128,0,0,0,8,...Buffer.from("0000000c")]);
  const process=()=>{assert.equal(sock.rQshift8(),248);return handle.call(viewer);};
  sock._recvMessage({data:data.subarray(0,5)}); assert.equal(process(),false);
  assert.equal(sock._rQi,0);
  t=12; sock._recvMessage({data:data.subarray(5,16)}); assert.equal(process(),false);
  assert.equal(sock._rQi,0); assert.equal(p.take(),null);
  t=20; sock._recvMessage({data:data.subarray(16)}); t=30; assert.equal(process(),true);
  assert.deepEqual(sent,["0000000c"]); assert.deepEqual(p.take(),[1,0,[12,10,0,0,0]]);
  assert.equal(viewer._socketClose({code:1000}),12); assert.equal(sock._anxFenceProbe,null);
  const viewer2=new Custom(); assert.notEqual(sock._anxFenceProbe,p);
  assert.equal(sock._anxFenceProbe.take(),null); viewer2.disconnect();
  assert.equal(sock._anxFenceProbe,null);
});
