import test from "node:test";
import assert from "node:assert/strict";
import * as Y from "yjs";
import { encodeB64, decodeB64, parseEvent, SeqTracker } from "../src/collab/protocol.ts";

function randBytes(n: number): Uint8Array {
  const u = new Uint8Array(n);
  for (let i = 0; i < n; i++) u[i] = Math.floor(Math.random() * 256);
  return u;
}

test("base64 known vector and round-trip on random bytes (0, 1, 1000, 70000)", () => {
  assert.equal(encodeB64(new Uint8Array([104, 105])), "aGk=");
  for (const n of [0, 1, 1000, 70_000]) {
    const u = randBytes(n);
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

test("parseEvent keeps well-formed events and rejects wrong shapes", () => {
  const upd = { seq: 3, data: "AA==", from: null };
  assert.deepEqual(parseEvent("update", JSON.stringify(upd)), { type: "update", data: upd });
  assert.equal(parseEvent("update", JSON.stringify({ seq: "3", data: "AA==", from: null })), null);
  assert.equal(parseEvent("reset", JSON.stringify({ epoch: 2, reason: "api" })) !== null, true);
  assert.equal(parseEvent("saver", JSON.stringify({ client: null })) !== null, true);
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

test("two Y.Docs fed each other's updates in random order converge", () => {
  const a = new Y.Doc();
  const b = new Y.Doc();
  const ua: Uint8Array[] = [];
  const ub: Uint8Array[] = [];
  a.on("update", (u: Uint8Array) => ua.push(u));
  b.on("update", (u: Uint8Array) => ub.push(u));
  const ta = a.getText("t");
  const tb = b.getText("t");
  for (let i = 0; i < 30; i++) {
    ta.insert(Math.floor(Math.random() * (ta.length + 1)), `a${i} `);
    tb.insert(Math.floor(Math.random() * (tb.length + 1)), `b${i} `);
    if (i % 7 === 3 && ta.length > 4) ta.delete(0, 2);
    if (i % 5 === 2 && tb.length > 4) tb.delete(1, 2);
  }
  const shuffle = <T,>(xs: T[]): T[] => {
    const out = [...xs];
    for (let i = out.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [out[i], out[j]] = [out[j], out[i]];
    }
    return out;
  };
  for (const u of shuffle(ua)) Y.applyUpdate(b, u);
  for (const u of shuffle(ub)) Y.applyUpdate(a, u);
  assert.deepEqual(a.toJSON(), b.toJSON());
  assert.equal(ta.toString(), tb.toString());
});
