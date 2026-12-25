"use strict";
const test=require("node:test"),assert=require("node:assert/strict"),path=require("node:path");
const {pathToFileURL}=require("node:url"),{performance}=require("node:perf_hooks");
globalThis.window={console};
const MiB=1024*1024,cap=40*MiB;
const load=()=>import(pathToFileURL(path.join(__dirname,"../agent_nexus/static/vendor/novnc/core/websock.js")).href);
function seed(ws,capacity,unread) {
  ws._rQbufferSize=capacity;ws._rQ=new Uint8Array(capacity);
  ws._rQi=capacity-unread;ws._rQlen=capacity;
  for(let i=0;i<unread;i+=4096)ws._rQ[ws._rQi+i]=(i/4096)%251;
}
test("at the cap compact without reallocating; preserve every retained byte and appended order",async()=>{
  const {default:Websock}=await load();
  let ws=new Websock();const unread=6*MiB, incoming=new Uint8Array(MiB).fill(173);
  seed(ws,cap,unread);
  const original=ws._rQ.buffer,expected=Buffer.from(ws._rQ.subarray(ws._rQi));
  const t=performance.now();ws._recvMessage({data:incoming.buffer});const elapsed=performance.now()-t;
  assert.equal(ws._rQbufferSize,cap);assert.equal(ws._rQi,0);assert.equal(ws._rQlen,unread+incoming.length);
  assert.deepEqual(Buffer.from(ws._rQ.subarray(0,unread)),expected);
  assert.deepEqual(Buffer.from(ws._rQ.subarray(unread,unread+incoming.length)),Buffer.from(incoming));
  if(process.env.ANX_EXPECT_REALLOC==="1")assert.notEqual(ws._rQ.buffer,original);
  else assert.equal(ws._rQ.buffer,original);
  console.log(JSON.stringify({case:"cap",reallocated:ws._rQ.buffer!==original,elapsed_ms:elapsed,unread_bytes:unread,append_bytes:incoming.length}));
});
test("five bounded repeated cap compactions track actual allocation count",async()=>{
  const {default:Websock}=await load();const ws=new Websock(),unread=6*MiB;
  seed(ws,cap,unread);const tail=Buffer.from(ws._rQ.subarray(ws._rQi)),incoming=new Uint8Array(MiB).fill(23);let allocations=0;const times=[];
  for(let i=0;i<5;i++){
    ws._rQi=cap-unread;ws._rQlen=cap;ws._rQ.set(tail,ws._rQi);
    const before=ws._rQ.buffer,t=performance.now();
    ws._recvMessage({data:incoming.buffer});
    times.push(performance.now()-t);if(ws._rQ.buffer!==before)allocations++;
    assert.deepEqual(Buffer.from(ws._rQ.subarray(0,unread)),tail);
    assert.deepEqual(Buffer.from(ws._rQ.subarray(unread,unread+incoming.length)),Buffer.from(incoming));
  }
  assert.equal(allocations,process.env.ANX_EXPECT_REALLOC==="1"?5:0);
  console.log(JSON.stringify({case:"repeated",allocations,iterations:5,total_ms:times.reduce((a,b)=>a+b,0),max_ms:Math.max(...times)}));
});
test("grow below cap only when required and reject over-cap input",async()=>{
  const {default:Websock}=await load();const ws=new Websock();
  seed(ws,4*MiB,2*MiB);const original=ws._rQ.buffer;const expected=Buffer.from(ws._rQ.subarray(ws._rQi));
  ws._expandCompactRQ(MiB);assert.notEqual(ws._rQ.buffer,original);assert.equal(ws._rQbufferSize,24*MiB);
  assert.deepEqual(Buffer.from(ws._rQ.subarray(0,2*MiB)),expected);
  seed(ws,cap,39*MiB);assert.throws(()=>ws._expandCompactRQ(2*MiB),/exceeded/);
});
test("in-place small compact retains exact order and capacity",async()=>{
  const {default:Websock}=await load();const ws=new Websock();seed(ws,4*MiB,64*1024);
  const original=ws._rQ.buffer,expected=Buffer.from(ws._rQ.subarray(ws._rQi));
  ws._expandCompactRQ(64*1024);assert.equal(ws._rQ.buffer,original);assert.equal(ws._rQbufferSize,4*MiB);
  assert.deepEqual(Buffer.from(ws._rQ.subarray(0,64*1024)),expected);
});
