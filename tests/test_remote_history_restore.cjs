const assert = require("node:assert/strict");
const { readFile } = require("node:fs/promises");
const path = require("node:path");
const test = require("node:test");

test("center history reloads the saved target only for the same reconnected enrollment", async () => {
  const code = await readFile(path.join(__dirname, "../agent_nexus/static/local/remote-history.js"), "utf8");
  const moduleUrl = "data:text/javascript;base64," + Buffer.from(code).toString("base64");
  const disk = new Map();
  const storage = globalThis.localStorage;
  globalThis.localStorage = {
    getItem: (key) => disk.get(key) ?? null,
    setItem: (key, value) => disk.set(key, value),
  };
  try {
    const first = await import(moduleUrl + "#before");
    const center = { url: "wss://center.example.test", agent_id: "saved-enrollment", state: "connected" };
    first.rememberRemote(center, "saved-target", "terminal");

    const reloaded = await import(moduleUrl + "#after");
    assert.deepEqual(reloaded.remoteHistory({ ...center, state: "disconnected" }), []);
    const recovered = reloaded.remoteHistory({ ...center, state: "connected" });
    assert.equal(recovered.length, 1);
    assert.equal(recovered[0].id, "saved-target");
    assert.equal(recovered[0].service, "terminal");
    assert.deepEqual(Object.keys(recovered[0]).sort(), ["at", "id", "service"]);

    assert.deepEqual(reloaded.remoteHistory({ ...center, url: "wss://other-center.example.test" }), []);
    assert.deepEqual(reloaded.remoteHistory({ ...center, agent_id: "other-enrollment" }), []);
  } finally {
    if (storage === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = storage;
  }
});
