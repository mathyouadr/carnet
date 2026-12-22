import { test } from "node:test";
import assert from "node:assert/strict";
import { anonName } from "../src/collab/anon.ts";

test("anonymous names read like Google Docs in both languages and wrap around the list", () => {
  assert.equal(anonName(0, "en"), "Anonymous Otter");
  assert.equal(anonName(0, "fr"), "Loutre anonyme");
  assert.equal(anonName(32, "fr"), anonName(0, "fr"));
  assert.equal(anonName(-1, "en"), anonName(31, "en"));
});

test("a name is limited to 64 characters (code points), never split", async () => {
  (globalThis as any).window ??= {};   // api.ts reads the boot data from window at import time
  const { limitName, NAME_MAX } = await import("../src/collab/identity.ts");
  assert.equal(NAME_MAX, 64);
  assert.equal(limitName("a".repeat(100)).length, 64);
  assert.equal(limitName("  Léa  "), "Léa");
  assert.equal(Array.from(limitName("😀".repeat(70))).length, 64);
});
