// Pure helpers for the collab relay wire format: base64 of the opaque Yjs bytes, SSE event parsing and
// sequence de-duplication. No DOM, no fetch: testable under node (see web/tests/collab-protocol.test.ts).

/** Base64 of raw bytes (chunked, so a 2 MB update does not overflow the argument list). */
export function encodeB64(u8: Uint8Array): string {
  let bin = "";
  for (let i = 0; i < u8.length; i += 0x8000) {
    bin += String.fromCharCode(...u8.subarray(i, i + 0x8000));
  }
  return btoa(bin);
}

export function decodeB64(s: string): Uint8Array {
  const bin = atob(s);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

export type CollabEventType = "hello" | "update" | "awareness" | "saver" | "reset" | "closed";
export type CollabEvent = { type: CollabEventType; data: any };

const isStr = (v: unknown): v is string => typeof v === "string";
const isOptStr = (v: unknown): boolean => v === null || typeof v === "string";

const SHAPES: Record<CollabEventType, (d: any) => boolean> = {
  hello: (d) => isStr(d.client) && typeof d.epoch === "number" && isOptStr(d.saver) && typeof d.empty === "boolean",
  update: (d) => Number.isInteger(d.seq) && isStr(d.data) && isOptStr(d.from),
  awareness: (d) => isStr(d.data) && isOptStr(d.from),
  saver: (d) => isOptStr(d.client),
  reset: (d) => typeof d.epoch === "number" && isStr(d.reason),
  closed: (d) => isStr(d.reason),
};

/** One SSE message -> a typed event. Unknown event names, bad JSON and wrong payload shapes give null. */
export function parseEvent(type: string, raw: string): CollabEvent | null {
  if (!Object.prototype.hasOwnProperty.call(SHAPES, type)) return null;
  const t = type as CollabEventType;
  let data: any;
  try {
    data = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!data || typeof data !== "object" || !SHAPES[t](data)) return null;
  return { type: t, data };
}

/** Accepts each sequence number once and in order of arrival; a replayed backlog after a reconnect is dropped. */
export class SeqTracker {
  last = 0;

  accept(seq: number): boolean {
    if (!(seq > this.last)) return false;
    this.last = seq;
    return true;
  }
}
