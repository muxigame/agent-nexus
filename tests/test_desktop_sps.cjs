"use strict";
// agent_nexus/static/local/desktop-sps.js: an SPS that does not say "no picture is reordered" gets the
// statement (a hardware decoder otherwise keeps several pictures back); anything else goes through untouched.
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");
const load = (rel) => import(pathToFileURL(path.join(__dirname, "../agent_nexus/static", rel)).href);

const hex = (text) => Uint8Array.from(Buffer.from(text.replace(/\s/g, ""), "hex"));
// real sequence headers, 1920x1080: VideoToolbox at 1 Mbps (no VUI) and at 8 Mbps, libx264 zerolatency
const VT_SLOW = "27640028ac5680780227e540";
const VT_FAST = "27640028ac1314501e0089f966a0404040f0804258";
const X264 = "6742c02891a01e0089f9610000030001000003003c8f1832a0";
const unit = (sps, start = "00000001") => hex(`${start}${sps}00000001 68ee3cb0 00000001 65888421a0`);

/** A small independent reader: what the SPS says about reordering. */
function reads(data) {
  let at = 0;
  while (!(data[at] === 0 && data[at + 1] === 0 && data[at + 2] === 1 && (data[at + 3] & 31) === 7)) at++;
  const bytes = [];
  for (let i = at + 4, zeros = 0; i < data.length; i++) {
    if (data[i] === 0 && data[i + 1] === 0 && (data[i + 2] === 1 || (data[i + 2] === 0 && data[i + 3] === 1))) break;
    if (zeros >= 2 && data[i] === 3) { zeros = 0; continue; }
    bytes.push(data[i]);
    zeros = data[i] === 0 ? zeros + 1 : 0;
  }
  const text = bytes.map((b) => b.toString(2).padStart(8, "0")).join("");
  let p = 0;
  const u = (n) => { p += n; return parseInt(text.slice(p - n, p) || "0", 2); };
  const ue = () => { let n = 0; while (u(1) === 0) n++; return n ? 2 ** n - 1 + u(n) : 0; };
  const out = { profile: u(8) };
  u(16); ue();
  if (out.profile === 100) { ue(); ue(); ue(); u(1); assert.equal(u(1), 0); }
  ue();
  if (ue() === 0) ue();
  out.references = ue();
  u(1);
  out.width = (ue() + 1) * 16;
  ue();
  if (!u(1)) u(1);
  u(1);
  if (u(1)) { ue(); ue(); ue(); ue(); }
  out.vui = u(1);
  if (!out.vui) return out;
  if (u(1) && u(8) === 255) u(32);
  if (u(1)) u(1);
  if (u(1)) { u(4); if (u(1)) u(24); }
  if (u(1)) { ue(); ue(); }
  if (u(1)) { u(32); u(32); u(1); }
  assert.equal(u(1) + u(1), 0, "no HRD in these");
  u(1);
  out.restriction = u(1);
  if (!out.restriction) return out;
  u(1); ue(); ue(); ue(); ue();
  out.reorder = ue();
  out.buffering = ue();
  out.rest = text.slice(p);
  return out;
}

test("an SPS without VUI states that nothing is reordered, and says the rest as before", async () => {
  const { withoutReordering } = await load("local/desktop-sps.js");
  for (const start of ["00000001", "000001"]) {
    const before = unit(VT_SLOW, start);
    assert.equal(reads(before).vui, 0);
    const after = withoutReordering(before);
    const said = reads(after);
    assert.deepEqual([said.profile, said.width, said.references], [100, 1920, reads(before).references]);
    assert.deepEqual([said.vui, said.restriction, said.reorder], [1, 1, 0]);
    assert.equal(said.buffering, Math.max(1, said.references), "room for every reference picture");
    assert.match(said.rest, /^10{0,7}$/, "closed properly");
    const tail = "00000001 68ee3cb0 00000001 65888421a0";
    assert.deepEqual([...after.slice(-hex(tail).length)], [...hex(tail)], "the picture itself is untouched");
    assert.equal(withoutReordering(after), after, "nothing left to do the second time");
  }
});

test("an SPS that says so already, a delta, and rubbish go through as they are", async () => {
  const { withoutReordering } = await load("local/desktop-sps.js");
  for (const data of [unit(VT_FAST), unit(X264), hex("00000001 419a02"), hex("00000001 6764"), hex("00000001 67"), hex(""), hex("000001")]) {
    const copy = data.slice();
    assert.equal(withoutReordering(data), data);
    assert.deepEqual([...data], [...copy]);
  }
});

test("a reordering depth that our hosts never use becomes 0", async () => {
  const { withoutReordering } = await load("local/desktop-sps.js");
  // VT_FAST's own VUI with max_num_reorder_frames 0 (bit 1) made 1 (bits 010)
  const said = reads(unit(VT_FAST));
  const bytes = Buffer.from(VT_FAST, "hex");
  let text = [...bytes].map((b) => b.toString(2).padStart(8, "0")).join("");
  const buffering = (said.buffering + 1).toString(2);
  const field = "0".repeat(buffering.length - 1) + buffering;
  const end = text.lastIndexOf("1");  // the closing bit
  const cut = end - field.length - 1;
  assert.equal(text.slice(cut, end), "1" + field);
  text = text.slice(0, cut) + "010" + field + "1";
  text = text.padEnd(Math.ceil(text.length / 8) * 8, "0");
  const changed = unit(Buffer.from(text.match(/.{8}/g).map((b) => parseInt(b, 2))).toString("hex"));
  assert.equal(reads(changed).reorder, 1);
  const after = reads(withoutReordering(changed));
  assert.deepEqual([after.reorder, after.buffering], [0, said.buffering]);
});

test("the viewer's decoder gets the completed SPS", async () => {
  const { SteadyH264Decoder } = await load("local/desktop-h264.js");
  globalThis.window = globalThis.window || { console };
  const { H264Parser } = await load("vendor/novnc/core/decoders/h264.js");
  const chunks = [];
  class VideoDecoder { configure() { this.state = "configured"; } decode(chunk) { chunks.push(chunk); } close() { this.state = "closed"; } }
  const decoder = new SteadyH264Decoder({ Parser: H264Parser, VideoDecoder, EncodedVideoChunk: class { constructor(init) { Object.assign(this, init); } } });
  decoder.context(0, 0, 1920, 1080, true).decode(unit(VT_SLOW));
  assert.equal(chunks.length, 1);
  assert.equal(reads(chunks[0].data).reorder, 0);
});
