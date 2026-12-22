import { test } from "node:test";
import assert from "node:assert/strict";
import { reloadAllowed } from "../src/reloadGuard.ts";
import type { KV } from "../src/storage.ts";

function memory(): KV {
  const d: Record<string, string> = {};
  return { getItem: (k) => (k in d ? d[k] : null), setItem: (k, v) => { d[k] = v; } };
}

test("the first reload is allowed, a second within 10 s is refused", () => {
  const s = memory();
  assert.equal(reloadAllowed(1_000_000, s), true);
  assert.equal(reloadAllowed(1_004_000, s), false);
  assert.equal(reloadAllowed(1_009_999, s), false);
});

test("a reload after the window is allowed again", () => {
  const s = memory();
  assert.equal(reloadAllowed(1_000_000, s), true);
  assert.equal(reloadAllowed(1_010_000, s), true);
});

test("a blocked store still refuses the second reload (memory copy)", () => {
  const broken: KV = { getItem() { throw new Error("blocked"); }, setItem() { throw new Error("blocked"); } };
  assert.equal(reloadAllowed(2_000_000, broken), true);
  assert.equal(reloadAllowed(2_001_000, broken), false);
});
