import test from "node:test";
import assert from "node:assert/strict";
import { guestCaps, inScope } from "../src/app/guest.ts";

const ALL = ["edit", "search", "ai", "settings", "favorites", "graph", "importExport", "versions", "trashEmpty"] as const;

test("a read link has no feature at all", () => {
  const c = guestCaps({ guest: { kind: "read" } });
  for (const k of ALL) assert.equal(c[k], false, k);
});

test("an edit link may only edit", () => {
  const c = guestCaps({ guest: { kind: "edit" } });
  assert.equal(c.edit, true);
  for (const k of ALL.filter((x) => x !== "edit")) assert.equal(c[k], false, k);
});

test("no guest (the owner) has every feature", () => {
  const c = guestCaps({});
  for (const k of ALL) assert.equal(c[k], true, k);
});

test("inScope is false for ids outside the bootstrap tree", () => {
  const tree = new Set(["root", "child"]);
  assert.equal(inScope("child", tree), true);
  assert.equal(inScope("outside", tree), false);
  assert.equal(inScope("", tree), false);
});
