import { test } from "node:test";
import assert from "node:assert/strict";
import { latestGate } from "../src/page/latest.ts";

test("only the newest request is the latest one", () => {
  const g = latestGate();
  const a = g.start();
  const b = g.start();
  assert.equal(g.isLatest(a), false);
  assert.equal(g.isLatest(b), true);
});

test("a superseded answer is dropped even when it arrives last", () => {
  const g = latestGate();
  const first = g.start();
  const second = g.start();
  // the newer answer lands first and is shown; the older one arrives later and must not replace it
  const shown: string[] = [];
  if (g.isLatest(second)) shown.push("second");
  if (g.isLatest(first)) shown.push("first");
  assert.deepEqual(shown, ["second"]);
});
