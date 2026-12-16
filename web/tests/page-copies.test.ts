import test from "node:test";
import assert from "node:assert/strict";
import { MAX_COPIES, copyKey, copyStamp, dropKept, keepCopy, parseCopies, readKept, restorePlan } from "../src/page/copies.ts";

/** an in-memory stand-in for localStorage */
function memStore(init: Record<string, string> = {}) {
  const m = new Map(Object.entries(init));
  return {
    m,
    getItem: (k: string) => (m.has(k) ? m.get(k)! : null),
    setItem: (k: string, v: string) => { m.set(k, v); },
    removeItem: (k: string) => { m.delete(k); },
  };
}

const P = "pg1";
const BLOCKS = [{ id: "b1", type: "paragraph", content: [{ type: "text", text: "hi", styles: {} }], children: [] }];

test("copies are kept under the page's key, newest first, appended not overwritten", () => {
  const s = memStore();
  keepCopy(s, P, { content: BLOCKS }, "2026-12-16T10:00:00.000Z", "a");
  const list = keepCopy(s, P, { title: "T2" }, "2026-12-16T11:00:00.000Z", "b");
  assert.deepEqual(list.map((c) => c.id), ["b", "a"]);
  assert.equal(list[0].title, "T2");
  assert.equal(list[1].content?.length, 1);
  assert.equal(copyKey(P), "carnet:copy:pg1");
  assert.deepEqual(readKept(s, P).map((c) => c.id), ["b", "a"]);
});

test("at most MAX_COPIES per page: the oldest is dropped", () => {
  assert.equal(MAX_COPIES, 5);
  const s = memStore();
  for (let i = 0; i < 7; i++) keepCopy(s, P, { title: "t" + i }, "2026-12-16T10:00:00.000Z", "c" + i);
  const ids = readKept(s, P).map((c) => c.id);
  assert.deepEqual(ids, ["c6", "c5", "c4", "c3", "c2"]);
});

test("a copy of another page is never listed here", () => {
  const s = memStore();
  keepCopy(s, "other", { title: "x" }, "2026-12-16T10:00:00.000Z", "o1");
  assert.deepEqual(readKept(s, P), []);
  assert.equal(readKept(s, "other").length, 1);
});

test("the old single-slot value is migrated into the list on read, and written back", () => {
  const old = JSON.stringify({ at: "2026-12-16T09:00:00.000Z", title: "Old", content: BLOCKS });
  const s = memStore({ [copyKey(P)]: old });
  const list = readKept(s, P);
  assert.equal(list.length, 1);
  assert.equal(list[0].title, "Old");
  assert.equal(list[0].savedAt, "2026-12-16T09:00:00.000Z");
  assert.equal(list[0].pageId, P);
  assert.ok(list[0].id);
  // written back as a list
  assert.ok(Array.isArray(JSON.parse(s.m.get(copyKey(P))!)));
  assert.equal(readKept(s, P)[0].id, list[0].id);
});

test("damaged entries are dropped, the rest is kept", () => {
  const raw = JSON.stringify([{ nope: 1 }, { id: "ok", pageId: P, savedAt: "2026-12-16T10:00:00.000Z", title: "fine" }, "x"]);
  assert.deepEqual(parseCopies(raw, P).map((c) => c.id), ["ok"]);
  assert.deepEqual(parseCopies("{not json", P), []);
  assert.deepEqual(parseCopies(null, P), []);
});

test("dropKept removes one copy by id and leaves the others", () => {
  const s = memStore();
  keepCopy(s, P, { title: "a" }, "2026-12-16T10:00:00.000Z", "a");
  keepCopy(s, P, { title: "b" }, "2026-12-16T10:00:00.000Z", "b");
  assert.deepEqual(dropKept(s, P, "b").map((c) => c.id), ["a"]);
  assert.deepEqual(readKept(s, P).map((c) => c.id), ["a"]);
});

test("a full storage does not throw: the list is still returned", () => {
  const s = memStore();
  s.setItem = () => { throw new Error("quota"); };
  const list = keepCopy(s, P, { title: "t" }, "2026-12-16T10:00:00.000Z", "q");
  assert.equal(list[0].id, "q");
});

test("copyStamp is day/month and 24 h time, local", () => {
  const d = new Date(2026, 0, 5, 7, 3); // 5 Jan 2026 07:03 local
  assert.equal(copyStamp(d.toISOString()), "05/01 07:03");
});

test("restore plan: a heading and the copy's blocks (ids dropped), title untouched", () => {
  const copy = { id: "a", pageId: P, savedAt: new Date(2026, 11, 16, 14, 30).toISOString(), content: BLOCKS };
  const plan = restorePlan(copy, "Restored copy — 16/12 14:30");
  assert.equal(plan.title, undefined);
  assert.equal(plan.insert.length, 2);
  const [h, b] = plan.insert;
  assert.equal(h.type, "heading");
  assert.equal(h.props.level, 3);
  assert.equal(h.content[0].text, "Restored copy — 16/12 14:30");
  assert.equal(b.type, "paragraph");
  assert.equal(b.id, undefined);
  assert.equal(b.content[0].text, "hi");
  // the source blocks are not mutated
  assert.equal(BLOCKS[0].id, "b1");
});

test("restore plan: a title-only copy sets the title and inserts nothing", () => {
  const plan = restorePlan({ id: "t", pageId: P, savedAt: "2026-12-16T10:00:00.000Z", title: "New" }, "x");
  assert.deepEqual(plan, { insert: [], title: "New" });
});

test("restore plan: a copy with both does both; an empty title is still a title", () => {
  const plan = restorePlan({ id: "b", pageId: P, savedAt: "2026-12-16T10:00:00.000Z", title: "", content: BLOCKS }, "x");
  assert.equal(plan.insert.length, 2);
  assert.equal(plan.title, "");
});

test("restore plan: nested children lose their ids too", () => {
  const nested = [{ id: "p", type: "paragraph", content: [], children: [{ id: "c", type: "paragraph", content: [], children: [] }] }];
  const plan = restorePlan({ id: "n", pageId: P, savedAt: "2026-12-16T10:00:00.000Z", content: nested }, "x");
  assert.equal(plan.insert[1].children[0].id, undefined);
});
