import { test } from "node:test";
import assert from "node:assert/strict";
import { readJSON, writeJSON, stringArray, type KV } from "../src/storage.ts";

function memory(init: Record<string, string> = {}): KV & { data: Record<string, string> } {
  const data = { ...init };
  return { data, getItem: (k) => (k in data ? data[k] : null), setItem: (k, v) => { data[k] = v; } };
}

test("readJSON returns the fallback for a missing or broken value", () => {
  assert.deepEqual(readJSON("k", [], stringArray, memory()), []);
  assert.deepEqual(readJSON("k", [], stringArray, memory({ k: "{not json" })), []);
  assert.deepEqual(readJSON("k", [], stringArray, memory({ k: "null" })), []);
  assert.deepEqual(readJSON("k", [], stringArray, memory({ k: "{\"a\":1}" })), []);
});

test("readJSON keeps only the valid entries", () => {
  assert.deepEqual(readJSON("k", [], stringArray, memory({ k: "[\"a\",1,null,\"b\"]" })), ["a", "b"]);
});

test("readJSON survives a store that throws", () => {
  const boom: KV = { getItem() { throw new Error("blocked"); }, setItem() {} };
  assert.deepEqual(readJSON("k", ["x"], stringArray, boom), ["x"]);
  assert.deepEqual(readJSON("k", ["x"], stringArray, null), ["x"]);
});

test("readJSON survives a validator that throws", () => {
  assert.equal(readJSON("k", 7, () => { throw new Error("bad"); }, memory({ k: "1" })), 7);
});

test("writeJSON stores the value, and reports a full store without throwing", () => {
  const m = memory();
  assert.equal(writeJSON("k", ["a"], m), true);
  assert.equal(m.data.k, "[\"a\"]");
  const full: KV = { getItem: () => null, setItem() { throw new Error("QuotaExceededError"); } };
  assert.equal(writeJSON("k", ["a"], full), false);
  assert.equal(writeJSON("k", ["a"], null), false);
});
