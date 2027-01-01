// This computer's game pads for a remote desktop's host (agent_nexus/static/local/desktop-pads.js).
const assert = require("node:assert/strict");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const test = require("node:test");

const load = () => import(pathToFileURL(path.join(__dirname, "../agent_nexus/static/local/desktop-pads.js")));
const pad = (index, pressed = {}, axes = [0, 0, 0, 0]) => ({ index, connected: true, axes,
  buttons: Array.from({ length: 17 }, (_, i) => ({ pressed: Boolean(pressed[i]), value: pressed[i] || 0 })) });

test("a pad as XInput has it", async () => {
  const { padState } = await load();
  assert.deepEqual(padState(pad(0)), [0, 0, 0, 0, 0, 0, 0]);
  assert.deepEqual(padState(pad(0, { 0: 1, 6: 0.5, 7: 1, 9: 1, 12: 1, 16: 1 }, [1, 1, -1, -0.5])), [0x1000 | 0x10 | 1 | 0x400, 128, 255, 32767, -32767, -32767, 16384]);
  assert.deepEqual(padState({ buttons: [{ pressed: true, value: 1 }], axes: [2] }), [0x1000, 0, 0, 32767, 0, 0, 0]);  // one with less
});

test("the host hears of a pad when it is used here, and of every change once", async () => {
  const { HostPads } = await load();
  const said = [];
  const pads = new HostPads((message) => said.push(message));
  pads.tell([null, pad(1, { 0: 1 })], false);
  assert.deepEqual(said, []);  // not for this host
  pads.tell([null, pad(1, { 0: 1 })], true);
  pads.tell([null, pad(1, { 0: 1 })], true);
  assert.deepEqual(said.splice(0), [{ t: "pad", i: 1, s: [0x1000, 0, 0, 0, 0, 0, 0] }]);
  pads.tell([null, pad(1, { 0: 1 })], false);  // another window is in front: nothing is pressed there
  pads.tell([null, pad(1, { 0: 1 })], false);
  assert.deepEqual(said.splice(0), [{ t: "pad", i: 1, s: [0, 0, 0, 0, 0, 0, 0] }]);
  pads.tell([null, { ...pad(1), connected: false }], true);
  pads.tell([], true);
  assert.deepEqual(said.splice(0), [{ t: "pad", i: 1, s: null }]);
  pads.tell([pad(0)], true);
  pads.connected();
  pads.tell([pad(0)], true);
  assert.equal(said.length, 2);  // a new connection is told again
});

test("names and motors", async () => {
  const { padName, rumble } = await load();
  assert.equal(padName("Xbox Wireless Controller (STANDARD GAMEPAD Vendor: 045e Product: 0b13)"), "Xbox Wireless Controller");
  assert.equal(padName("45e-b13-Xbox Wireless Controller"), "Xbox Wireless Controller");
  assert.equal(padName("Xbox 360 Controller (XInput STANDARD GAMEPAD)"), "Xbox 360 Controller");
  assert.equal(padName(""), "手柄");
  const ran = [];
  const motors = { playEffect: async (...args) => { ran.push(args); }, reset: async () => { ran.push("reset"); } };
  rumble({ vibrationActuator: motors }, 255, 51);
  rumble({ vibrationActuator: motors }, 0, 0);
  rumble(null, 1, 1);
  assert.deepEqual(ran, [["dual-rumble", { duration: 5000, strongMagnitude: 1, weakMagnitude: 0.2 }], "reset"]);
});
