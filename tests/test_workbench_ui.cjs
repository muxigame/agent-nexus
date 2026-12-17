"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");

test("recent remotes stay local, bounded and isolated by gateway and device", async (t) => {
  const { remoteHistory, rememberRemote } = await import("../agent_nexus/static/local/remote-history.js");
  const storage = new Map();
  const original = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  t.after(() => {
    if (original) Object.defineProperty(globalThis, "localStorage", original);
    else delete globalThis.localStorage;
  });
  Object.defineProperty(globalThis, "localStorage", { configurable: true,
    value: { getItem: (key) => storage.get(key), setItem: (key, value) => storage.set(key, value) } });
  const cloud = { state: "connected", hub: "https://test.example/?token=not-stored", agent_id: "one" };
  for (const id of ["x", "a", "b", "c", "d", "e"]) rememberRemote(cloud, id, "desktop");
  rememberRemote(cloud, "c", "terminal");
  rememberRemote(cloud, "other", "files");
  assert.deepEqual(remoteHistory(cloud).map((r) => [r.id, r.service]),
    [["c", "terminal"], ["e", "desktop"], ["d", "desktop"], ["b", "desktop"], ["a", "desktop"]]);
  assert.deepEqual(remoteHistory({ ...cloud, agent_id: "two" }), []);
  assert.deepEqual(remoteHistory({ ...cloud, hub: "https://demo.example" }), []);
  assert.deepEqual(remoteHistory({ ...cloud, state: "not_joined" }), []);
  assert.ok(!JSON.stringify([...storage]).includes("not-stored"));
  storage.set([...storage.keys()][0], "not json");
  assert.deepEqual(remoteHistory(cloud), []);
  delete globalThis.localStorage;
  assert.doesNotThrow(() => rememberRemote(cloud, "x", "desktop"));
  assert.deepEqual(remoteHistory(cloud), []);
});
