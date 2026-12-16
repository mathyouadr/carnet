import test from "node:test";
import assert from "node:assert/strict";
import { mayPostContent } from "../src/collab/saveGate.ts";

test("classic editor (no live session) may always save content", () => {
  assert.equal(mayPostContent(null, false, false), true);
});

test("a live session that is not the saver never saves content", () => {
  assert.equal(mayPostContent({ isSaver: false }, true, false), false);
});

test("the saver saves only once its document is filled", () => {
  // a freshly remounted editor, before the fill (granted init) or the first update of the epoch: no save
  assert.equal(mayPostContent({ isSaver: true }, false, false), false);
  assert.equal(mayPostContent({ isSaver: true }, true, false), true);
});

test("the session a reset ended never saves, even as saver and filled", () => {
  assert.equal(mayPostContent({ isSaver: true }, true, true), false);
});
