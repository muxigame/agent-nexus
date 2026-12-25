const test=require("node:test"),assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path");
const src=fs.readFileSync(path.join(__dirname,"../agent_nexus/static/local/desktop-media-wire.js"),"utf8");
const modulePromise=import("data:text/javascript;base64,"+Buffer.from(src).toString("base64"));
test("exact admission spans, output/drop and genuine visible commit are distinct",async()=>{
  const {ViewerMediaWireTrace}=await modulePromise; let now=0;
  const t=new ViewerMediaWireTrace(0,()=>++now,3,3);
  t.receive(10);t.receive(12);
  let a=t.admit(8,19);assert.equal(a.mapping,"exact");assert.equal(a.arrival_first_ms,1);assert.equal(a.arrival_last_ms,2);
  t.submit(a);t.output(a,true);t.commit(a);assert.equal(t.latestCommit(),null);
  t.draw(a);t.commit(a);assert.equal(t.latestCommit().ordinal,1);
  let b=t.admit(19,22);t.notSubmitted(b);assert.equal(b.status,"not_submitted");
  let c=t.admit(0,8);t.submit(c);t.output(c,false);assert.equal(c.status,"decoder_dropped");
  let d=t.admit(1,2);t.skip(d);assert.equal(d.status,"skipped");
  const s=t.snapshot();assert.equal(s.count,4);assert.equal(s.dropped,1);assert.equal(s.rows.length,3);
  t.boundary();assert.equal(t.latestCommit(),null);assert.equal(t.admit(8,19),null);
});
test("evicted chunk and already queued bytes cannot become exact arrivals",async()=>{
  const {ViewerMediaWireTrace}=await modulePromise; const t=new ViewerMediaWireTrace(6,()=>0,3,2);
  t.receive(5);t.receive(7);t.receive(8);
  assert.equal(t.admit(5,12).mapping,"ambiguous");
  assert.equal(t.admit(11,24).mapping,"exact");
  assert.equal(t.admit(24,28),null);
});