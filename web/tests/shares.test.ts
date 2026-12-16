import test from "node:test";
import assert from "node:assert/strict";
import { dmDate, linkFor, markedIds, ancestorShare, setLink, type ShareRow } from "../src/app/shares.ts";

const row = (id: string, page_id: string, kind: "read" | "edit" = "read"): ShareRow =>
  ({ id, page_id, kind, created_at: "2026-12-16T10:00:00Z", last_seen_at: null });

// root > mid > leaf ; other is a sibling of mid
const PARENT: Record<string, string | null> = { root: null, mid: "root", leaf: "mid", other: "root" };
const parentOf = (id: string) => PARENT[id] ?? null;

test("dmDate prints day/month (French order) then the time", () => {
  assert.equal(dmDate(new Date(2026, 11, 5, 9, 7).toISOString()), "05/12 09:07");
  assert.equal(dmDate(null), "");
});

test("markedIds: a shared page and everything under it, nothing else", () => {
  const m = markedIds([row("s1", "mid")], ["root", "mid", "leaf", "other"], parentOf);
  assert.deepEqual([...m].sort(), ["leaf", "mid"]);
});

test("markedIds: no shares, no markers", () => {
  assert.equal(markedIds([], ["root", "mid"], parentOf).size, 0);
});

test("ancestorShare: the nearest strict ancestor holding a share", () => {
  const rows = [row("s1", "root"), row("s2", "mid")];
  assert.equal(ancestorShare("leaf", rows, parentOf), "mid");
  assert.equal(ancestorShare("mid", rows, parentOf), "root");
  assert.equal(ancestorShare("root", rows, parentOf), null);
  assert.equal(ancestorShare("other", [row("s2", "mid")], parentOf), null);
});

test("share links are kept per share id", () => {
  const store: Record<string, string> = {};
  const st = { getItem: (k: string) => store[k] ?? null, setItem: (k: string, v: string) => { store[k] = v; } };
  assert.equal(linkFor(st, "s1"), null);
  setLink(st, "s1", "https://share.example.org/s/abc");
  setLink(st, "s2", "https://share.example.org/s/def");
  assert.equal(linkFor(st, "s1"), "https://share.example.org/s/abc");
  assert.equal(linkFor(st, "s2"), "https://share.example.org/s/def");
  assert.equal(linkFor(st, "nope"), null);
});
