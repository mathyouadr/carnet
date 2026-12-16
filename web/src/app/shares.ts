// Owner share helpers. Pure: no DOM, no BOOT import (the share links live in localStorage, passed in).

export type ShareRow = { id: string; page_id: string; kind: "read" | "edit"; created_at: string; last_seen_at: string | null };

const LINKS_KEY = "carnet:share-links";
type Store = { getItem(k: string): string | null; setItem(k: string, v: string): void };

function readLinks(st: Store): Record<string, string> {
  try { return JSON.parse(st.getItem(LINKS_KEY) || "{}") || {}; } catch { return {}; }
}

/** The copyable URL of a share, if this browser created it (the token is only ever sent once). */
export function linkFor(st: Store, shareId: string): string | null {
  return readLinks(st)[shareId] ?? null;
}

export function setLink(st: Store, shareId: string, url: string): void {
  st.setItem(LINKS_KEY, JSON.stringify({ ...readLinks(st), [shareId]: url }));
}

/** Day/month then time, French order (JJ/MM HH:MM), in local time. */
export function dmDate(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(/(Z|[+-]\d\d:?\d\d)$/.test(iso) ? iso : iso.replace(" ", "T") + "Z");
  const p = (n: number) => String(n).padStart(2, "0");
  return `${p(d.getDate())}/${p(d.getMonth() + 1)} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

/** The page ids (among `ids`) that show a share marker: a shared page and every page under it. */
export function markedIds(rows: ShareRow[], ids: string[], parentOf: (id: string) => string | null): Set<string> {
  const shared = new Set(rows.map((r) => r.page_id));
  const out = new Set<string>();
  for (const id of ids) {
    if (shared.has(id) || ancestorShare(id, rows, parentOf)) out.add(id);
  }
  return out;
}

/** The nearest strict ancestor of a page that holds a share (the page that grants access), or null. */
export function ancestorShare(pageId: string, rows: ShareRow[], parentOf: (id: string) => string | null): string | null {
  const shared = new Set(rows.map((r) => r.page_id));
  let cur = parentOf(pageId);
  for (let guard = 0; cur && guard < 200; guard++) {
    if (shared.has(cur)) return cur;
    cur = parentOf(cur);
  }
  return null;
}
