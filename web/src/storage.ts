// localStorage reads and writes that cannot break the page: a stored value that is not JSON, or not the shape the
// code expects, falls back to a default; a full or blocked storage is ignored. Pure apart from the store handed in
// (the node tests pass an in-memory one).

export type KV = { getItem(k: string): string | null; setItem(k: string, v: string): void };

/** The browser's localStorage, or null when storage is blocked (private mode, disabled cookies). */
export function browserStore(): KV | null {
  try { return typeof localStorage !== "undefined" ? localStorage : null; } catch { return null; }
}

/** The stored JSON value, passed through `validate` (returns the cleaned value, or undefined to reject it). */
export function readJSON<T>(key: string, fallback: T, validate: (v: unknown) => T | undefined, store: KV | null = browserStore()): T {
  let raw: string | null = null;
  try { raw = store ? store.getItem(key) : null; } catch { return fallback; }
  if (raw === null) return fallback;
  let v: unknown;
  try { v = JSON.parse(raw); } catch { return fallback; }
  try { return validate(v) ?? fallback; } catch { return fallback; }
}

/** Stores a JSON value. Returns false when storage refused it (full, blocked): the caller keeps working in memory. */
export function writeJSON(key: string, value: unknown, store: KV | null = browserStore()): boolean {
  try { store?.setItem(key, JSON.stringify(value)); return !!store; } catch { return false; }
}

/** An array of strings (anything else in it is dropped). Not an array: undefined. */
export function stringArray(v: unknown): string[] | undefined {
  return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : undefined;
}
