// Pure helpers for the collab relay wire format and its state rules: base64 of the opaque Yjs bytes, SSE event
// parsing, sequence de-duplication, reconnect backoff and the reset gate. No DOM, no fetch: testable under node
// (see web/tests/collab-protocol.test.ts).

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

  fresh(seq: number): boolean {
    return seq > this.last;
  }

  accept(seq: number): boolean {
    if (!this.fresh(seq)) return false;
    this.last = seq;
    return true;
  }
}

export type ApplyResult = "applied" | "duplicate" | "corrupt";

/** Applies one sequenced update. A duplicate is skipped. If `apply` throws (undecodable bytes) the seq is NOT
 *  consumed, so the caller can treat the stream as broken instead of silently diverging. */
export function applySequenced(tracker: SeqTracker, seq: number, apply: () => void): ApplyResult {
  if (!tracker.fresh(seq)) return "duplicate";
  try {
    apply();
  } catch {
    return "corrupt";
  }
  tracker.accept(seq);
  return "applied";
}

export const BACKOFF_MIN_MS = 1000;
export const BACKOFF_MAX_MS = 15000;

export type FailureKind = "network" | "server" | "notfound";

/** Delay before the next attempt after a failure: 1 s doubling to 15 s. A 404 (the subscriber is gone) gets one
 *  immediate retry per run of successful POSTs; after that it waits like any other failure. The backoff only
 *  starts over when the backlog has been applied (`settled`), never on a bare hello, so a stream that opens and
 *  then keeps failing cannot reconnect in a tight loop. */
export class ReconnectPolicy {
  private delay = BACKOFF_MIN_MS;
  private freeRetry = true;

  failure(kind: FailureKind): number {
    if (kind === "notfound" && this.freeRetry) {
      this.freeRetry = false;
      return 0;
    }
    const d = this.delay;
    this.delay = Math.min(this.delay * 2, BACKOFF_MAX_MS);
    return d;
  }

  /** A POST was accepted: the stream works, so the next 404 may retry at once again. */
  success(): void {
    this.freeRetry = true;
  }

  /** The backlog of a stream has been applied: the backoff starts over. */
  settled(): void {
    this.delay = BACKOFF_MIN_MS;
  }
}

/** Decides when a reset reaches the listeners, once per epoch. A 409 on a POST announces the new epoch and blocks
 *  sending; the stream's own reset (or the next hello with that epoch) for the same epoch is then silent. */
export class ResetGate {
  private stale = false;
  private announced: number | null = null;

  /** Sending is blocked until the page's reset arrives. */
  get blocked(): boolean {
    return this.stale;
  }

  /** A POST got 409 for `epoch`. True when listeners must be told now (only the first time for that epoch). */
  onStale(epoch: number): boolean {
    this.stale = true;
    if (this.announced === epoch) return false;
    this.announced = epoch;
    return true;
  }

  /** The log was reset to `epoch` (stream reset or a hello with a new epoch). True when listeners must be told. */
  onReset(epoch: number): boolean {
    const silent = this.announced === epoch;
    this.announced = null;
    this.stale = false;
    return !silent;
  }
}
