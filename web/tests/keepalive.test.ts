import { test } from "node:test";
import assert from "node:assert/strict";
import { keepaliveFits, KEEPALIVE_MAX_BYTES } from "../src/keepalive.ts";

test("small bodies are sent with keepalive", () => {
  assert.equal(keepaliveFits("{\"content\":[]}"), true);
  assert.equal(keepaliveFits(new Uint8Array(1000)), true);
});

test("a body over the limit is not sent with keepalive", () => {
  assert.equal(keepaliveFits("a".repeat(KEEPALIVE_MAX_BYTES + 1)), false);
  assert.equal(keepaliveFits(new Uint8Array(KEEPALIVE_MAX_BYTES + 1)), false);
});

test("the limit counts UTF-8 bytes, not characters", () => {
  // 25 000 three-byte characters: 25 000 characters but 75 000 bytes
  assert.equal(keepaliveFits("€".repeat(25_000)), false);
  assert.equal(keepaliveFits("é".repeat(20_000)), true);   // 40 000 bytes
});
