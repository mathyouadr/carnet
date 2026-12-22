// A request sent with keepalive (during page unload) is refused by the browser above 64 KiB in total. A body past
// the limit is not sent at all, so the caller keeps its own copy instead of losing the text silently.

/** Under the 64 KiB keepalive limit, with headroom for the URL and headers. */
export const KEEPALIVE_MAX_BYTES = 60_000;

/** True when a JSON or text body is small enough to be sent with keepalive. */
export function keepaliveFits(body: string | Uint8Array): boolean {
  const n = typeof body === "string" ? new TextEncoder().encode(body).length : body.byteLength;
  return n <= KEEPALIVE_MAX_BYTES;
}
