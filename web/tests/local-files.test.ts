import { test } from "node:test";
import assert from "node:assert/strict";
import { isLocalSource, isLocalPage, isLocalRoot, sourceKey, featureAvailable, localRows, localMenu } from "../src/app/localFiles.ts";

const files = [
  { key: "f1", name: "a.carnet", path: "/x/a.carnet", root: "r1", missing: false },
  { key: "f2", name: "b.carnet", path: "/x/b.carnet", root: "r2", missing: true },
];
const tree = [
  { id: "r1", parent_id: null, source: "f1", title: "A" },
  { id: "c1", parent_id: "r1", source: "f1", title: "child" },
  { id: "s1", parent_id: null, source: undefined, title: "server" },
  { id: "m1", parent_id: null, source: { folder: "md", path: "x.md" }, title: "md" },
];

test("source: only a non-empty string is a local file key", () => {
  assert.equal(isLocalSource("f1"), true);
  assert.equal(isLocalSource(""), false);
  assert.equal(isLocalSource(undefined), false);
  assert.equal(isLocalSource({ folder: "md", path: "x" }), false);
  assert.equal(sourceKey("f1"), "f1");
  assert.equal(sourceKey({ folder: "md", path: "x" }), "");
});

test("isLocalPage looks the page up in the tree", () => {
  const byId = new Map(tree.map((p) => [p.id, p]));
  assert.equal(isLocalPage(byId, "c1"), true);
  assert.equal(isLocalPage(byId, "s1"), false);
  assert.equal(isLocalPage(byId, "m1"), false);
  assert.equal(isLocalPage(byId, "unknown"), false);
});

test("a local root has no parent; a sub-page of a file is not a root", () => {
  assert.equal(isLocalRoot(tree[0]), true);
  assert.equal(isLocalRoot(tree[1]), false);
  assert.equal(isLocalRoot(tree[2]), false);
});

test("features need the server on local pages only", () => {
  const noServer = { files, server: false };
  const server = { files, server: true };
  for (const f of ["ai", "grammar", "share", "markdown"] as const) {
    assert.equal(featureAvailable(f, "f1", noServer), false, f);
    assert.equal(featureAvailable(f, "f1", server), true, f);
    assert.equal(featureAvailable(f, undefined, noServer), true, f);          // server page: unchanged
    assert.equal(featureAvailable(f, { folder: "md", path: "x" }, noServer), true, f);  // md folder: unchanged
  }
  assert.equal(featureAvailable("ai", "f1", undefined), true);                // no info.local: unchanged
});

test("the section: one row per file, a missing file has no tree", () => {
  const rows = localRows(files, tree);
  assert.deepEqual(rows.map((r) => r.file.key), ["f1", "f2"]);
  assert.equal(rows[0].root?.id, "r1");
  assert.equal(rows[0].missing, false);
  assert.equal(rows[1].root, undefined);
  assert.equal(rows[1].missing, true);
  assert.deepEqual(localRows([], tree), []);
});

test("page menu: local roots get the file actions, sub-pages none, server pages can be saved", () => {
  const noServer = { files, server: false };
  const server = { files, server: true };
  assert.deepEqual(localMenu(tree[0], server), { saveAsCarnet: false, sendToServer: true, showInFolder: true, closeFile: true });
  assert.deepEqual(localMenu(tree[0], noServer), { saveAsCarnet: false, sendToServer: false, showInFolder: true, closeFile: true });
  assert.deepEqual(localMenu(tree[1], server), { saveAsCarnet: false, sendToServer: false, showInFolder: false, closeFile: false });
  assert.equal(localMenu(tree[2], server).saveAsCarnet, true);
  assert.equal(localMenu({ ...tree[2], readonly: true }, server).saveAsCarnet, false);
  assert.equal(localMenu({ ...tree[2], is_template: 1 }, server).saveAsCarnet, false);
  assert.equal(localMenu(tree[2], undefined).saveAsCarnet, false);          // no local files: no entry
});
