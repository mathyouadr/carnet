import { test } from "node:test";
import assert from "node:assert/strict";
import { anonName } from "../src/collab/anon.ts";

test("anonymous names read like Google Docs in both languages and wrap around the list", () => {
  assert.equal(anonName(0, "en"), "Anonymous Otter");
  assert.equal(anonName(0, "fr"), "Loutre anonyme");
  assert.equal(anonName(32, "fr"), anonName(0, "fr"));
  assert.equal(anonName(-1, "en"), anonName(31, "en"));
});
