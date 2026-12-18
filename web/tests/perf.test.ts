import { test } from "node:test";
import assert from "node:assert/strict";
import { sharedGet, type InflightTable } from "../src/inflight.ts";
import { skipRootWrite, releaseSelectionGuard } from "../src/app/perfGuards.ts";

test("identical requests in flight share one call, each caller gets its own copy", async () => {
  const t: InflightTable = new Map();
  let calls = 0;
  const run = () => { calls++; return Promise.resolve({ a: [1] }); };
  const p1 = sharedGet("/x", run, t);
  const p2 = sharedGet("/x", run, t);
  const [a, b] = await Promise.all([p1, p2]);
  assert.equal(calls, 1);
  assert.deepEqual(a, b);
  a.a.push(2);
  assert.deepEqual(b.a, [1]);          // a change by one caller is not seen by the other
  assert.equal(t.size, 0);             // done: the next call asks again
  await sharedGet("/x", run, t);
  assert.equal(calls, 2);
});

test("a lone caller gets the answer as is; another path is another request", async () => {
  const t: InflightTable = new Map();
  const obj = { v: 1 };
  let calls = 0;
  const v = await sharedGet("/a", () => { calls++; return Promise.resolve(obj); }, t);
  assert.equal(v, obj);
  await Promise.all([sharedGet("/b", () => { calls++; return Promise.resolve(1); }, t), sharedGet("/c", () => { calls++; return Promise.resolve(2); }, t)]);
  assert.equal(calls, 3);
});

test("a failure reaches every caller and is not kept", async () => {
  const t: InflightTable = new Map();
  const run = () => Promise.reject(new Error("boom"));
  const r = await Promise.allSettled([sharedGet("/x", run, t), sharedGet("/x", run, t)]);
  assert.deepEqual(r.map((x) => x.status), ["rejected", "rejected"]);
  assert.equal(t.size, 0);
});

test("clearing the table (a write) makes the next identical GET a new request", async () => {
  const t: InflightTable = new Map();
  let calls = 0;
  let release!: (v: number) => void;
  const slow = () => { calls++; return new Promise<number>((r) => { release = r; }); };
  const before = sharedGet("/p", slow, t);
  t.clear();
  const after = sharedGet("/p", () => { calls++; return Promise.resolve(2); }, t);
  release(1);
  assert.equal(await before, 1);
  assert.equal(await after, 2);
  assert.equal(calls, 2);
});

test("root style guard: only unchanged or removed --bn-vv-* writes are skipped", () => {
  assert.equal(skipRootWrite("--bn-vv-top", "0px", "0px"), true);
  assert.equal(skipRootWrite("--bn-vv-top", "0px", "12px"), false);
  assert.equal(skipRootWrite("--bn-vv-top", "0px", null), true);
  assert.equal(skipRootWrite("--bn-vv-top", "", "0px"), false);
  assert.equal(skipRootWrite("--cn-top", "0px", "0px"), false);
  assert.equal(skipRootWrite("color", "red", null), false);
  assert.equal(skipRootWrite(undefined, "", null), false);
});

test("releaseSelectionGuard removes ProseMirror's document listener", () => {
  const removed: any[] = [];
  const guard = () => undefined;
  const view: any = { input: { hideSelectionGuard: guard }, dom: { ownerDocument: { removeEventListener: (t: string, f: any) => removed.push([t, f]) } } };
  releaseSelectionGuard(view);
  assert.deepEqual(removed, [["selectionchange", guard]]);
  assert.equal(view.input.hideSelectionGuard, null);
  releaseSelectionGuard(view);           // nothing left: no second removal
  releaseSelectionGuard(null);
  releaseSelectionGuard({});
  assert.equal(removed.length, 1);
});
