// A reload that a failing request may trigger, at most once per window: a page that reloads into the same failure
// would loop. The last reload time is kept in sessionStorage (survives the reload); without storage, in memory.
import { browserStore, type KV } from "./storage";

const KEY = "carnet:reload-at";
let lastInMemory = 0;

/** Returns true (and records the reload) when no reload happened in the last `windowMs`. */
export function reloadAllowed(now: number, store: KV | null = sessionStore(), windowMs = 10_000): boolean {
  let last = lastInMemory;   // used when the store is missing or blocked
  if (store) {
    try { last = Number(store.getItem(KEY)) || 0; } catch { /* blocked: memory only */ }
  }
  if (last && now - last < windowMs) return false;
  lastInMemory = now;
  try { store?.setItem(KEY, String(now)); } catch { /* full or blocked: the memory copy holds */ }
  return true;
}

function sessionStore(): KV | null {
  try { return typeof sessionStorage !== "undefined" ? sessionStorage : null; } catch { return null; }
}
