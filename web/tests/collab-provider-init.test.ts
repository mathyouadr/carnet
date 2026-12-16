import test from "node:test";
import assert from "node:assert/strict";

// api.ts reads the boot data from window at import time: give it an empty one under node.
(globalThis as any).window ??= {};
const { SseProvider } = await import("../src/collab/provider.ts");

test("claimInit is sent once per provider and every caller gets the grant (StrictMode runs effects twice)", async () => {
  let calls = 0;
  (globalThis as any).fetch = async () => {
    calls++;
    return new Response(JSON.stringify({ granted: true }), { status: 200, headers: { "Content-Type": "application/json" } });
  };
  const p = new SseProvider("abcd1234", { name: "a", color: "red", canWrite: true });
  (p as any).online = true;
  (p as any).clientId = "c1";
  p.needsInit = true;
  try {
    const [a, b] = await Promise.all([p.claimInit(), p.claimInit()]);
    assert.deepEqual([a, b], [true, true]);
    assert.equal(calls, 1);
  } finally {
    p.destroy();
  }
});

test("claimInit is not attempted (and not cached) when the stream is not up yet", async () => {
  let calls = 0;
  (globalThis as any).fetch = async () => {
    calls++;
    return new Response(JSON.stringify({ granted: true }), { status: 200, headers: { "Content-Type": "application/json" } });
  };
  const p = new SseProvider("abcd1234", { name: "a", color: "red", canWrite: true });
  p.needsInit = true;
  try {
    assert.equal(await p.claimInit(), false);
    assert.equal(calls, 0);
  } finally {
    p.destroy();
  }
});

test("a 403 on a write downgrades the provider and its presence state says reading", async () => {
  (globalThis as any).fetch = async () => new Response("{}", { status: 403, headers: { "Content-Type": "application/json" } });
  const p = new SseProvider("abcd1234", { name: "a", color: "red", canWrite: true });
  (p as any).online = true;
  (p as any).clientId = "c1";
  try {
    assert.equal(p.canWrite, true);
    await (p as any).postUpdate(new Uint8Array([0]));
    assert.equal(p.canWrite, false);
    assert.equal((p.awareness.getLocalState() as any).canWrite, false);
  } finally {
    p.destroy();
  }
});
