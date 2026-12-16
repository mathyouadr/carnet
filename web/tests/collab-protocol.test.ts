import test from "node:test";
import assert from "node:assert/strict";
import * as Y from "yjs";
import {
  encodeB64, decodeB64, parseEvent, SeqTracker, applySequenced, ReconnectPolicy, ResetGate,
} from "../src/collab/protocol.ts";

// Deterministic PRNG (mulberry32): every run sees the same bytes, edits and orders.
function rng(seed: number): () => number {
  let a = seed >>> 0;
  return () => {
    a = (a + 0x6d2b79f5) >>> 0;
    let t = a;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function randBytes(n: number, rand: () => number): Uint8Array {
  const u = new Uint8Array(n);
  for (let i = 0; i < n; i++) u[i] = Math.floor(rand() * 256);
  return u;
}

test("base64 known vector and round-trip on bytes (0, 1, 1000, 70000)", () => {
  assert.equal(encodeB64(new Uint8Array([104, 105])), "aGk=");
  const rand = rng(1);
  for (const n of [0, 1, 1000, 70_000]) {
    const u = randBytes(n, rand);
    const back = decodeB64(encodeB64(u));
    assert.equal(back.length, n);
    assert.deepEqual(back, u);
  }
});

test("parseEvent ignores unknown event types and bad JSON", () => {
  assert.equal(parseEvent("ping", "{}"), null);
  assert.equal(parseEvent("message", JSON.stringify({ seq: 1 })), null);
  assert.equal(parseEvent("update", "{not json"), null);
  assert.equal(parseEvent("hello", "null"), null);
});

test("parseEvent returns each well-formed event with exactly its payload", () => {
  const cases: [string, unknown][] = [
    ["hello", { client: "c1", epoch: 4, saver: null, empty: true }],
    ["update", { seq: 3, data: "AA==", from: null }],
    ["awareness", { data: "AQ==", from: "c2" }],
    ["saver", { client: "c2" }],
    ["reset", { epoch: 2, reason: "api" }],
    ["closed", { reason: "slow" }],
  ];
  for (const [type, data] of cases) {
    assert.deepEqual(parseEvent(type, JSON.stringify(data)), { type, data }, type);
  }
});

test("parseEvent rejects payloads with the wrong shape", () => {
  assert.equal(parseEvent("update", JSON.stringify({ seq: "3", data: "AA==", from: null })), null);
  assert.equal(parseEvent("update", JSON.stringify({ seq: 1.5, data: "AA==", from: null })), null);
  assert.equal(parseEvent("hello", JSON.stringify({ client: "c", epoch: 1, saver: null })), null);
  assert.equal(parseEvent("closed", JSON.stringify({})), null);
});

test("SeqTracker accepts 1,2,3, rejects duplicates and a replay after reconnect, accepts 4", () => {
  const t = new SeqTracker();
  assert.equal(t.accept(1), true);
  assert.equal(t.accept(2), true);
  assert.equal(t.accept(3), true);
  assert.equal(t.accept(2), false);
  for (const s of [1, 2, 3]) assert.equal(t.accept(s), false);
  assert.equal(t.accept(4), true);
  assert.equal(t.last, 4);
});

test("applySequenced: a duplicate is skipped and never applied", () => {
  const t = new SeqTracker();
  let calls = 0;
  assert.equal(applySequenced(t, 1, () => { calls++; }), "applied");
  assert.equal(applySequenced(t, 1, () => { calls++; }), "duplicate");
  assert.equal(calls, 1);
  assert.equal(t.last, 1);
});

test("applySequenced: a failed apply does not consume the seq (corrupt, retry possible)", () => {
  const t = new SeqTracker();
  assert.equal(applySequenced(t, 1, () => { throw new Error("bad bytes"); }), "corrupt");
  assert.equal(t.last, 0);
  assert.equal(applySequenced(t, 1, () => undefined), "applied");
  assert.equal(t.last, 1);
});

test("applySequenced: undecodable Yjs bytes are reported as corrupt, the doc keeps no garbage", () => {
  const doc = new Y.Doc();
  const t = new SeqTracker();
  const garbage = new Uint8Array([255, 255, 255, 255, 9, 9, 9, 9, 9, 9, 9, 9]);
  assert.equal(applySequenced(t, 1, () => Y.applyUpdate(doc, garbage)), "corrupt");
  assert.equal(t.last, 0);
  assert.equal(doc.getText("t").toString(), "");
});

test("ReconnectPolicy: failures back off 1 s -> 15 s and never go below 1 s without settling", () => {
  const p = new ReconnectPolicy();
  const delays = [];
  for (let i = 0; i < 7; i++) delays.push(p.failure("network"));
  assert.deepEqual(delays, [1000, 2000, 4000, 8000, 15000, 15000, 15000]);
});

test("ReconnectPolicy: a 404 retries at once once, then waits like any failure", () => {
  const p = new ReconnectPolicy();
  assert.equal(p.failure("notfound"), 0);
  assert.equal(p.failure("notfound"), 1000);
  assert.equal(p.failure("notfound"), 2000);
  p.success();
  assert.equal(p.failure("notfound"), 0);
});

test("ReconnectPolicy: hello/open cycles that never settle cannot loop tightly", () => {
  // open -> hello -> POST fails -> reconnect, many times. Only settled() (backlog applied) restarts the backoff.
  const p = new ReconnectPolicy();
  let total = 0;
  for (let cycle = 0; cycle < 10; cycle++) {
    const d = p.failure("server");
    assert.ok(d >= 1000, `cycle ${cycle} waited ${d} ms`);
    total += d;
  }
  assert.equal(total, 1000 + 2000 + 4000 + 8000 + 15000 * 6);
  p.settled();
  assert.equal(p.failure("network"), 1000);
});

test("ResetGate: a 409 announces the reset once, the stream's reset for that epoch is silent", () => {
  const g = new ResetGate();
  assert.equal(g.onStale(5), true);
  assert.equal(g.blocked, true);
  assert.equal(g.onStale(5), false, "a second 409 does not emit again");
  assert.equal(g.onReset(5), false, "the stream's reset for the same epoch is silent");
  assert.equal(g.blocked, false);
});

test("ResetGate: a plain reset emits, and a 409 for a different epoch emits again", () => {
  const g = new ResetGate();
  assert.equal(g.onReset(2), true);
  assert.equal(g.blocked, false);
  assert.equal(g.onStale(3), true);
  assert.equal(g.onReset(4), true, "a reset to another epoch than announced still reaches listeners");
});

test("two Y.Docs fed each other's updates in seeded random order converge", () => {
  const rand = rng(42);
  const a = new Y.Doc();
  const b = new Y.Doc();
  const ua: Uint8Array[] = [];
  const ub: Uint8Array[] = [];
  a.on("update", (u: Uint8Array) => ua.push(u));
  b.on("update", (u: Uint8Array) => ub.push(u));
  const ta = a.getText("t");
  const tb = b.getText("t");
  for (let i = 0; i < 30; i++) {
    ta.insert(Math.floor(rand() * (ta.length + 1)), `a${i} `);
    tb.insert(Math.floor(rand() * (tb.length + 1)), `b${i} `);
    if (i % 7 === 3 && ta.length > 4) ta.delete(0, 2);
    if (i % 5 === 2 && tb.length > 4) tb.delete(1, 2);
  }
  const shuffle = <T,>(xs: T[]): T[] => {
    const out = [...xs];
    for (let i = out.length - 1; i > 0; i--) {
      const j = Math.floor(rand() * (i + 1));
      [out[i], out[j]] = [out[j], out[i]];
    }
    return out;
  };
  for (const u of shuffle(ua)) Y.applyUpdate(b, u);
  for (const u of shuffle(ub)) Y.applyUpdate(a, u);
  assert.deepEqual(a.toJSON(), b.toJSON());
  assert.equal(ta.toString(), tb.toString());
});
