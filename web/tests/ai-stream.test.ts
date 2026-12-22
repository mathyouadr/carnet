import { test } from "node:test";
import assert from "node:assert/strict";
// api.ts reads the page boot data from window at import time: a stub is enough here
(globalThis as any).window = { CARNET: { base: "", protected: false, loggedIn: true, version: "test", title: "Carnet", lang: "", theme: "", maxUploadMb: 1 } };
const { aiStream, AIError } = await import("../src/editor/ai/stream.ts");

const noop = () => {};
const req = { page_id: "p", command: "fix", selection: [], context: [] };

test("a failed fetch (server unreachable) is reported as unreachable", async () => {
  const real = globalThis.fetch;
  globalThis.fetch = (async () => { throw new TypeError("fetch failed"); }) as any;
  try {
    await assert.rejects(aiStream(req, { onSelection: noop, onDelta: noop }, new AbortController().signal),
      (e: any) => e instanceof AIError && e.code === "unreachable");
  } finally { globalThis.fetch = real; }
});

test("an aborted request is not reported as unreachable", async () => {
  const real = globalThis.fetch;
  const ctl = new AbortController();
  globalThis.fetch = (async () => { ctl.abort(); throw new DOMException("aborted", "AbortError"); }) as any;
  try {
    await assert.rejects(aiStream(req, { onSelection: noop, onDelta: noop }, ctl.signal),
      (e: any) => !(e instanceof AIError) && e.name === "AbortError");
  } finally { globalThis.fetch = real; }
});
