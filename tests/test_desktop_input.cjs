"use strict";
// What a remote desktop's host gets of this keyboard and wheel (agent_nexus/static/local/desktop-input.js).
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const { pathToFileURL } = require("node:url");

const load = (rel) => import(pathToFileURL(path.join(__dirname, "../agent_nexus/static", rel)).href);
const CTRL = 0xFFE3, SUPER = 0xFFEB, ALT = 0xFFE9, ALT_GR = 0xFE03;
const PASTE = [[CTRL, "ControlLeft"], [0x76, "KeyV"]], MAC_PASTE = [[SUPER, "MetaLeft"], [0x76, "KeyV"]];

test("a Mac's modifiers arrive as themselves, other computers' as noVNC has them", async () => {
  const { HostKeys } = await load("local/desktop-input.js");
  const mac = new HostKeys(true);
  assert.deepEqual(mac.press(ALT, "MetaLeft", true), [SUPER, "MetaLeft"]);  // noVNC makes an Alt of ⌘
  assert.deepEqual(mac.press(ALT, "MetaLeft", false), [SUPER, "MetaLeft"]);
  assert.deepEqual(mac.press(0xFF7E, "AltLeft", true), [ALT, "AltLeft"]);
  assert.deepEqual(mac.press(0xE5, "KeyA", true), [0x61, "KeyA"]);  // ⌥A, "å" here
  mac.press(0xE5, "KeyA", false);
  mac.press(ALT, "AltLeft", false);
  assert.deepEqual(mac.press(0xE5, "KeyA", true), [0xE5, "KeyA"]);
  const pc = new HostKeys();
  assert.deepEqual(pc.press(ALT, "MetaLeft", true), [ALT, "MetaLeft"], "swapped by its own system");
  assert.deepEqual(pc.press(ALT_GR, "AltRight", true), [ALT_GR, "AltRight"]);
});

test("Ctrl and ⌘ / Win change places, and a key held meanwhile is let go as it was pressed", async () => {
  const { HostKeys } = await load("local/desktop-input.js");
  const keys = new HostKeys();
  keys.swap = true;
  assert.deepEqual(keys.press(CTRL, "ControlLeft", true), [SUPER, "MetaLeft"]);
  assert.deepEqual(keys.press(SUPER + 1, "MetaRight", true), [CTRL + 1, "ControlRight"]);
  assert.deepEqual(keys.press(0x63, "KeyC", true), [0x63, "KeyC"]);
  keys.swap = false;
  assert.deepEqual(keys.press(CTRL, "ControlLeft", false), [SUPER, "MetaLeft"]);
  assert.deepEqual(keys.press(CTRL, "ControlLeft", true), [CTRL, "ControlLeft"]);
});

test("the paste shortcut is the host's, whatever is held here", async () => {
  const { HostKeys } = await load("local/desktop-input.js");
  const pasted = (held, chord, mac = false) => {
    const keys = new HostKeys(mac), sent = [];
    if (held) keys.press(...held, true);
    keys.paste(chord, (keysym, _code, down) => sent.push(`${down ? "+" : "-"}${{ [CTRL]: "ctrl", [SUPER]: "super", 0x76: "v" }[keysym]}`));
    return sent.join(" ");
  };
  assert.equal(pasted(null, PASTE), "+ctrl +v -v -ctrl");  // let go long ago: a file was uploaded first
  assert.equal(pasted([CTRL, "ControlLeft"], PASTE), "+v -v");
  // Ctrl is still held here, so it goes down again: Ctrl+V, Ctrl+Z
  assert.equal(pasted([CTRL, "ControlLeft"], MAC_PASTE), "+super -ctrl +v -v -super +ctrl");
  // a Win key that is let go, or goes down again, by itself would open the Start menu
  assert.equal(pasted([ALT, "MetaLeft"], PASTE, true), "+ctrl -super +v -v -ctrl");
});

test("the wheel's speed and direction", async () => {
  const { wheelTurns } = await load("local/desktop-input.js");
  let stopped = 0;
  const event = { deltaX: 0, deltaY: 120, deltaMode: 0, clientX: 3, clientY: 4, buttons: 1, stopPropagation() { stopped += 1; }, preventDefault() { stopped += 1; } };
  const turns = (how) => wheelTurns(event, how).map((turn) => turn.deltaY);
  assert.deepEqual(turns(), [120]);
  assert.deepEqual(turns({ speed: 4, reversed: true }), [-120, -120, -120, -120]);
  assert.deepEqual(turns({ speed: 0.4 }), [48]);
  assert.deepEqual(turns({ speed: undefined, reversed: false }), [120]);
  const [turn] = wheelTurns(event, {});
  turn.stopPropagation();
  turn.preventDefault();
  assert.deepEqual([turn.clientX, turn.clientY, turn.buttons, stopped], [3, 4, 1, 2]);
});
