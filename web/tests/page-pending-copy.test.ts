import test from "node:test";
import assert from "node:assert/strict";
import { pendingCopy } from "../src/page/pendingCopy.ts";

test("nothing queued: nothing to keep", () => {
  assert.equal(pendingCopy(null), null);
  assert.equal(pendingCopy(undefined), null);
  assert.equal(pendingCopy({}), null);
});

test("queued content or title is kept as a copy, and only those fields", () => {
  const blocks = [{ type: "paragraph", content: [] }];
  assert.deepEqual(pendingCopy({ content: blocks }), { content: blocks });
  assert.deepEqual(pendingCopy({ title: "T" }), { title: "T" });
  assert.deepEqual(pendingCopy({ content: blocks, title: "" }), { content: blocks, title: "" });
});
