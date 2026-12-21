import assert from "node:assert/strict";
import test from "node:test";
import {InlineCommitGaps,outerLegBounds} from "../agent_nexus/static/local/desktop-commit-gaps.js";
globalThis.window={console};
const {default:Display}=await import("../agent_nexus/static/vendor/novnc/core/display.js");
function rig(){
  let t=0, targets=0;
  const g=new InlineCommitGaps(()=>t), d=Object.create(Display.prototype);
  Object.assign(d,{_renderQ:[],_flushPromise:null,_damageBounds:{left:65535,top:65535,right:0,bottom:0},
    _viewportLoc:{x:0,y:0,w:100,h:100},_targetCtx:{drawImage(){targets++}},_drawCtx:{drawImage(){}},
    _backbuffer:{},_anxCommitObserver:g});
  g.take();
  function enqueue(blank=false, ready=true) {
    let resolve;
    const frame={codedWidth:100,codedHeight:100,close(){}};
    const f={ready,blank,inlineH264:true,anxCommitEpoch:d._anxCommitObserver.token(),frame,promise:new Promise(r=>{resolve=r})};
    d.videoFrame(0,0,100,100,f);d.flip();
    return ()=>{f.ready=true;resolve()};
  }
  function frame(blank=false) {enqueue(blank)}
  return {g,d,frame,enqueue,at:x=>t=x,targets:()=>targets};
}
test("real noVNC successful dirty video target blit; cursor / redraw / blank are not video commits",()=>{
 const {d,g,frame,targets}=rig();frame();frame(true);d._damage(0,0,10,10);d.flip();d.flip();
 assert.equal(targets(),3);assert.deepEqual(g.take(),[g.window,1,[]]);assert.equal(g.take(),null);
});
test("no completed draw on canvas exception, cropped dirty area or pending flip",()=>{
 const {d,g,frame}=rig(); d._targetCtx.drawImage=()=>{throw Error("synthetic")};assert.throws(()=>frame());assert.equal(g.take(),null);
 const x=rig();x.d._viewportLoc.x=150;x.frame();assert.equal(x.g.take(),null);
 const z=rig();z.d._renderQ=[{type:"frame",frame:{ready:false,promise:new Promise(()=>{})}}]; z.d.flip();assert.equal(z.g.take(),null);
});
test("2-second active gaps 5 seconds apart, not just one global maximum; reporting doesn't reset epoch",()=>{
 const {g,frame,at}=rig();frame();
 for(const start of [1000,6000,11000]) {
   if(start===1000){at(500);frame()} else {for(let t=start-2800;t<start;t+=200){at(t);frame()}}
   at(start);frame(); for(let t=start+100;t<=start+2000;t+=100){at(t);g.input()} frame();
   assert.deepEqual(g.take()[2],[[2000,start===1000?-1:5000,2]]);
 }
});
test("idle not falsely classified as motion; sparse burst doesn't cover 2s; explicit boundaries",()=>{
 const {g,frame,at}=rig();frame();at(2100);frame();at(4100);g.input();frame();
 assert.deepEqual(g.take()[2],[[2100,-1,0],[2000,2100,1]]);
 g.visibility(false);at(30000);g.input();frame();assert.deepEqual(g.take(),[g.window,0,[]]);assert.equal(g.take(),null);
 g.visibility(true);at(31000);frame();assert.deepEqual(g.take(),[g.window,1,[]]);
 for(const kind of ["resize","fullscreen","route","window"]){g.reset();at(90000);frame();assert.deepEqual(g.take(),[g.window,1,[]])}
});
test("fixed ring; no raw values, pixels or user-provided strings in report",()=>{
 const {g,frame,at}=rig();for(let t=0;t<21000;t+=1000){at(t);frame()}let [,n,rows]=g.take();
 assert.equal(n,21);assert.equal(rows.length,8);assert(rows.every(r=>r.length===3&&r.every(Number.isInteger)));
});
const A=[0,10003,10003,10];  // 3 forward, 0 local, 7 return; arbitrary clock offset
const row=(h,f,p,b)=>[h,h+10000+f,h+10000+f+p,h+f+p+b];
function inside(range,truth){assert(range[0]<=truth&&range[1]>=truth,range+" / "+truth)}
for(const [label,f,p,b] of [["sender queue",1903,0,7],["delayed browser dispatch",1903,0,7],["return / host receive",3,0,1907],["browser parser wait",3,1900,7],["balanced",953,0,957]]){
 test("bounded outer legs: "+label,()=>{const out=outerLegBounds(A,row(5000,f,p,b),true,true);
 inside(out.forward,f);inside(out.reverse,b);assert(out.forward[1]-out.forward[0]<=45);assert(out.reverse[1]-out.reverse[0]<=45)});
}
test("host-write queue and browser dispatch stalls produce identical boundary samples",()=>{
 const from=(queue,toBrowser,dispatch)=>row(4500,queue+toBrowser+dispatch,0,4);
 assert.deepEqual(from(1800,25,0),from(0,25,1800));
});
test("600 ppm drift, independent rounding and large offset inside bounds",()=>{
 const view=h=>Math.round(h*1.0006+7888321.17), a=[0,view(3),view(4),11];
 const s=[5250,view(5250+1943),view(5250+1945),5250+1945+4];const out=outerLegBounds(a,s,true,true);
 inside(out.forward,1943);inside(out.reverse,4);
});
test("missing epoch/rate assurance, 11s interval, long anchor or impossible timing -> unknown",()=>{
 for(const args of [[A,row(2000,5,0,5),false,true],[A,row(2000,5,0,5),true,false],
 [A,row(11000,5,0,5),true,true],[row(0,205,0,4),row(1000,5,0,5),true,true],
 [A,[20,503,502,50],true,true]]) assert.equal(outerLegBounds(...args),null);
});

test("negotiated same-Fence viewer-clock rows are capped numeric intervals, origin resets", async()=>{
 const {ViewerFenceProbe}=await import("../agent_nexus/static/local/desktop-fence-probe.js");
 let t=949232.25;const p=new ViewerFenceProbe(0,()=>t);p.receive(8);p.echoed("00000005",0,t);assert.equal(p.takeClockRows(),null);
 p.clockBoundary(); t+=3;p.receive(8);t+=8;p.echoed("00000006",0,t);assert.deepEqual(p.takeClockRows(),[1,[[6,3,11]]]);
 p.receive(8);t+=16;p.clockBoundary();p.echoed("00000007",0,t);assert.equal(p.takeClockRows(),null);
 for(let i=100;i<250;i++){t+=6;p.receive(8);p.echoed(i.toString(16).padStart(8,"0"),0,t);}
 const [epoch,rows]=p.takeClockRows();assert.equal(epoch,2);assert.equal(rows.length,64);
 assert.deepEqual(rows[0],[186,522,522]);assert.equal(p.takeClockRows(),null);
});

test("real negotiated hello, actual onExt and outgoing feedback -- new/new only, no legacy/lane payload",async()=>{
 const {ExtState}=await import("../agent_nexus/static/local/desktop-ext.js");
 const {ViewerFenceProbe}=await import("../agent_nexus/static/local/desktop-fence-probe.js");
 const {readFile}=await import("node:fs/promises");const vm=await import("node:vm");
 const src=await readFile(new URL("../agent_nexus/static/local/desktop.js",import.meta.url),"utf8");
 const onHello=src.slice(src.indexOf('        if (ext.has("commit-gaps/1") && session._display'),src.indexOf("        drawClip(); sendChroma();",src.indexOf("function onExt")));
 const start=src.indexOf("          const fenceProbe =");const feedback=src.slice(start,src.indexOf("          if (!lane) {",start));
 for(const [newHost,lane] of [[true,false],[false,false],[true,true]]) {
  let t=5000;const ext=new ExtState();ext.receive({t:"hello",video:newHost?["feedback","commit-gaps/1"]:["feedback"]});
  const session={_display:{},anxDecoder:{},_sock:{_anxFenceProbe:new ViewerFenceProbe(0,()=>t)}};
  const message={t:"fb"};const env={ext,session,lane,message,InlineCommitGaps,commitBoundary:()=>session._sock._anxFenceProbe.clockBoundary()};
  vm.runInNewContext(onHello,env); const visual=session._display._anxCommitObserver;
  assert.equal(Boolean(visual),newHost);
  visual?.commit(visual.token());t+=4;const p=session._sock._anxFenceProbe;p.receive(8);p.echoed("0000000a",0,t);
  vm.runInNewContext(feedback,env);
  assert.equal(Boolean(message.commitGaps),newHost&&!lane);
  assert.equal(Boolean(message.viewerFenceClock),newHost&&!lane);
  if(newHost&&!lane){assert.deepEqual(message.commitGaps,[0,1,[]]);assert.deepEqual(message.viewerFenceClock,[1,[[10,4,4]]]);}
 }
});

test("actual noVNC pending frame from an old observer window paints but cannot seed the new timeline",async()=>{
 for(const boundary of ["hide/show","hidden enqueue","resize", "route", "decode reset", "observer replaced"]){
  const {d,g,frame,enqueue,at,targets}=rig();
  let fresh=g;
  if(boundary==="hidden enqueue") g.visibility(false);
  const unfreeze=enqueue(false,false);
  if(boundary==="hide/show"){g.visibility(false);g.visibility(true)}
  else if(boundary==="hidden enqueue")g.visibility(true);
  else if(boundary==="observer replaced"){fresh=new InlineCommitGaps(()=>2000);d._anxCommitObserver=fresh}
  else g.reset();
  at(5000);unfreeze();await Promise.resolve();
  assert.equal(targets(),1,boundary+" old frame paints");
  assert.deepEqual(fresh.take(),[fresh.window,0,[]],boundary+" old frame contributes zero commits or gap baselines");
  at(7000);frame();
  assert.deepEqual(fresh.take(),[fresh.window,1,[]],boundary+" first new frame does not close an old gap");
 }
});
test("stale inline backbuffer and failed positive blit never seed a later commit",()=>{
 const {d,g,at,targets}=rig();
 const fresh=g.token();d.drawImage({width:100,height:100},0,0);d._anxInlineEpoch=fresh;
 g.reset();at(5000);d.flip();
 assert.equal(targets(),1);assert.deepEqual(g.take(),[g.window,0,[]]);
 d.drawImage({width:100,height:100},0,0);d._anxInlineEpoch=g.token();
 const original=d._targetCtx.drawImage;d._targetCtx.drawImage=()=>{throw Error("synthetic target blit")};
 assert.throws(()=>d.flip());d._targetCtx.drawImage=original;at(7000);d.flip();
 assert.equal(g.take(),null);
});
test("decoder admission tags epoch before output and uses new epoch immediately after full reset",async()=>{
 const {g,d,at}=rig();const {SteadyH264Decoder}=await import("../agent_nexus/static/local/desktop-h264.js");
 const decoder=new SteadyH264Decoder({}, {}, ()=>0);
 let accepts=[];decoder.context=()=>({decode:()=>{const f={ready:false,blank:false,promise:new Promise(()=>{})};accepts.push(f);return f;}});
 const sock=(flags)=>{const words=[1,flags];return {rQwait:()=>false,rQshift32:()=>words.shift(),rQshiftBytes:()=>new Uint8Array([0])}};
 decoder.decodeRect(0,0,100,100,sock(0),d);assert.equal(accepts[0].anxCommitEpoch,g.token());
 const old=g.token();at(100);decoder.decodeRect(0,0,100,100,sock(2),d);assert.notEqual(g.token(),old);
 assert.equal(accepts[0].anxCommitEpoch,old);assert.equal(accepts[1].anxCommitEpoch,g.token());
});
test("reject backward renderer clock and physically incompatible ordered leg difference",()=>{
 assert.equal(outerLegBounds([0,1000,1000,10],[1000,500,500,2940],true,true),null);
 assert.equal(outerLegBounds([0,1000,1000,10],[1000,1100,1100,2940],true,true),null);
});
