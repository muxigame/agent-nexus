import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";
import { ExtState } from "../agent_nexus/static/local/desktop-ext.js";
import { FENCE_ROWS_CAP, ViewerFenceProbe } from "../agent_nexus/static/local/desktop-fence-probe.js";

test("keeps the exact fast sequence next to the legacy maximum", () => {
  let t = 0;
  const p = new ViewerFenceProbe(0, () => t);
  p.receive(10); p.gateBegin();
  t = 37; p.gateEnd(1);
  p.echoed("00000002", 0, 37);
  t = 50; p.receive(10);
  t = 54; p.echoed("00000003", 0, 54);
  assert.deepEqual(p.take(), [2, 0, [2, 37, 0, 1, 37]]);
  assert.deepEqual(p.takeRows(), [[2, 37, 0, 1, 37], [3, 4, 0, 0, 0]]);
  assert.deepEqual(p.takeRows(), []);
});

test("slow JS frame caps sequence history and eviction does not erase legacy counters", () => {
  let t = 0;
  const p = new ViewerFenceProbe(0, () => t);
  for (let i = 0; i < FENCE_ROWS_CAP + 20; i++) {
    p.receive(10);
    t++;
    p.echoed(i.toString(16).padStart(8, "0"), 0, t);
  }
  const r = p.takeRows(), old = p.take();
  assert.equal(r.length, FENCE_ROWS_CAP);
  assert.equal(r[0][0], 20);
  assert.equal(old[0], FENCE_ROWS_CAP + 20);
  assert.equal(old[1], 0);
  assert.deepEqual(old[2], [0, 1, 0, 0, 0]);
  t++;
  p.echoed("00000000", -1, t); // not a trusted chunk tail
  assert.deepEqual(p.take(), [1, 1, null]);
  assert.deepEqual(p.takeRows(), []);
});

test("the absolute upper bound stays 2325 bytes per regular feedback", () => {
  const max = Array(FENCE_ROWS_CAP).fill([0xffffffff, 600000, 600000, 3, 600000]);
  assert.equal(JSON.stringify({viewerFenceRows: max}).length, 2325);
});

test("production hello and existing feedback attach rows only for a capable inline host", async () => {
  const desktop = await readFile(new URL("../agent_nexus/static/local/desktop.js", import.meta.url), "utf8");
  const start = desktop.indexOf("          const fenceProbe =");
  const end = desktop.indexOf("          if (!lane) {", start);
  assert.ok(start >= 0 && end > start);
  const action = desktop.slice(start, end);
  const fields = (video, lane) => {
    const ext = new ExtState();
    ext.receive({t:"hello", video, features:[]});
    const message = {t:"fb"};
    const session = {_sock:{_anxFenceProbe:{take:()=>[1,0,[1,2,0,0,0]],takeRows:()=>[[1,2,0,0,0]]}}};
    vm.runInNewContext(action, {message, session, ext, lane});
    return Object.keys(message);
  };
  assert.deepEqual(fields(["feedback"],false), ["t","viewerFence"]);
  assert.deepEqual(fields(["feedback","fence-join/1"],false), ["t","viewerFence","viewerFenceRows"]);
  assert.deepEqual(fields(["feedback","fence-join/1"],true), ["t"]);
});
