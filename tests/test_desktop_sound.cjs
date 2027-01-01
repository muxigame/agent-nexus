// What waits to be played of a remote desktop's sound (agent_nexus/static/local/desktop-sound-worklet.js).
const assert = require("node:assert/strict");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const test = require("node:test");

const load = () => import(pathToFileURL(path.join(__dirname, "../agent_nexus/static/local/desktop-sound-worklet.js")));
const BLOCK = 128;

/** packets of a ramp: sample n is n + 1 on the left and -(n + 1) on the right */
function source({ PACKET }) {
  return (number) => [0, 1].map((side) => Float32Array.from({ length: PACKET }, (_, i) => (number * PACKET + i + 1) * (side ? -1 : 1)));
}
function play(queue, samples) {
  const out = [];
  while (out.length < samples) {
    const left = new Float32Array(BLOCK), right = new Float32Array(BLOCK);
    queue.pull(left, right);
    left.forEach((value, i) => { assert.equal(right[i], -value || 0); out.push(value); });
  }
  return out;
}

test("it starts with two packets and plays every sample once", async () => {
  const sound = await load(), queue = new sound.SoundQueue(), packet = source(sound);
  queue.push(7, ...packet(0));
  assert.deepEqual(new Set(play(queue, 512)), new Set([0]));
  let out = [];
  for (let n = 1; n < 20; n++) { queue.push(7 + n, ...packet(n)); out = out.concat(play(queue, sound.PACKET)); }
  const heard = out.filter(Boolean);
  assert.ok(heard.length > 17 * sound.PACKET);
  heard.forEach((value, i) => assert.equal(value, i + 1));
});

test("a lost packet is a gap of its length, and one that comes twice or late is left out", async () => {
  const sound = await load(), queue = new sound.SoundQueue(), packet = source(sound);
  queue.delay = 4 * sound.PACKET;  // so much may wait: nothing is played faster
  for (const n of [0, 1, 3, 3, 2, 4]) queue.push(n, ...packet(n));
  const out = play(queue, 5 * sound.PACKET);
  assert.equal(out[2 * sound.PACKET - 1], 2 * sound.PACKET);
  assert.deepEqual(new Set(out.slice(2 * sound.PACKET, 3 * sound.PACKET)), new Set([0]));
  assert.equal(out[3 * sound.PACKET], 3 * sound.PACKET + 1);
  assert.equal(out[5 * sound.PACKET - 1], 5 * sound.PACKET);
});

test("more waits after the link was late, not after a pause of what plays", async () => {
  const sound = await load(), packet = source(sound);
  for (const [wait, more] of [[5, 1], [60, 0]]) {
    const queue = new sound.SoundQueue(), least = queue.delay;
    for (let n = 0; n < 3; n++) queue.push(n, ...packet(n));
    play(queue, (3 + wait) * sound.PACKET);
    for (let n = 3; n < 5; n++) queue.push(n, ...packet(n));
    assert.equal(queue.delay, least + more * sound.PACKET);
  }
});

test("what has piled up is played a little faster, and far too much is left out", async () => {
  const sound = await load(), queue = new sound.SoundQueue(), packet = source(sound);
  for (let n = 0; n < 6; n++) queue.push(n, ...packet(n));
  const before = queue.length;
  for (let n = 6; n < 56; n++) { play(queue, sound.PACKET); queue.push(n, ...packet(n)); }
  assert.ok(queue.length < before - 100 && queue.length > queue.delay, String(queue.length));
  for (let n = 56; n < 156; n++) queue.push(n, ...packet(n));
  assert.ok(queue.length <= queue.delay + 11 * sound.PACKET, String(queue.length));
});
