// Conflict copies of a page: the text the browser kept when the server refused it (or a live session was reset).
// A page keeps up to MAX_COPIES, newest first, under the key carnet:copy:<pageId>. Pure apart from the storage handed
// in, so the node tests run it with an in-memory store (web/tests/page-copies.test.ts).

export const MAX_COPIES = 5;

export type CopyFields = { title?: string; content?: any[] };
export type Copy = { id: string; pageId: string; savedAt: string; title?: string; content?: any[] };
/** the part of localStorage this module uses */
export type KeptStore = { getItem(k: string): string | null; setItem(k: string, v: string): void; removeItem(k: string): void };

export const copyKey = (pageId: string) => `carnet:copy:${pageId}`;

const newId = () => Math.random().toString(36).slice(2, 10) + Date.now().toString(36);

/** Reads the stored value. A list is validated entry by entry; the old single-slot object becomes one copy. */
export function parseCopies(raw: string | null, pageId: string): Copy[] {
  if (!raw) return [];
  let v: any;
  try { v = JSON.parse(raw); } catch { return []; }
  if (Array.isArray(v)) {
    return v.filter((c) => c && typeof c === "object" && typeof c.id === "string" && typeof c.savedAt === "string")
      .map((c) => {
        const out: Copy = { id: c.id, pageId, savedAt: c.savedAt };
        if (c.title !== undefined) out.title = String(c.title);
        if (Array.isArray(c.content)) out.content = c.content;
        return out;
      })
      .slice(0, MAX_COPIES);
  }
  if (v && typeof v === "object" && typeof v.at === "string") {   // the single-slot value of the earlier builds
    const out: Copy = { id: "legacy", pageId, savedAt: v.at };
    if (v.title !== undefined) out.title = String(v.title);
    if (Array.isArray(v.content)) out.content = v.content;
    return out.title === undefined && out.content === undefined ? [] : [out];
  }
  return [];
}

function write(s: KeptStore | null, pageId: string, list: Copy[]) {
  try {
    if (list.length) s?.setItem(copyKey(pageId), JSON.stringify(list));
    else s?.removeItem(copyKey(pageId));
  } catch { /* quota: the copy is still offered for this visit */ }
}

/** The copies kept for a page, newest first. A value in the old format is migrated and written back. */
export function readKept(s: KeptStore | null, pageId: string): Copy[] {
  let raw: string | null = null;
  try { raw = s ? s.getItem(copyKey(pageId)) : null; } catch { raw = null; }
  const list = parseCopies(raw, pageId);
  if (raw !== null && JSON.stringify(list) !== raw) write(s, pageId, list);
  return list;
}

/** Adds a copy as the newest one of its page (the oldest goes when the page is full). Returns the new list. */
export function keepCopy(s: KeptStore | null, pageId: string, fields: CopyFields, savedAt = new Date().toISOString(), id = newId()): Copy[] {
  const copy: Copy = { id, pageId, savedAt };
  if (fields.title !== undefined) copy.title = fields.title;
  if (fields.content !== undefined) copy.content = fields.content;
  const list = [copy, ...readKept(s, pageId)].slice(0, MAX_COPIES);
  write(s, pageId, list);
  return list;
}

/** Removes one copy (restored or dismissed). Returns the new list. */
export function dropKept(s: KeptStore | null, pageId: string, id: string): Copy[] {
  const list = readKept(s, pageId).filter((c) => c.id !== id);
  write(s, pageId, list);
  return list;
}

/** JJ/MM HH:MM in local time, as the rest of the app writes dates. */
export function copyStamp(iso: string): string {
  const d = new Date(iso);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${p(d.getDate())}/${p(d.getMonth() + 1)} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

/** Block ids come out: the restored blocks get new ids (the same ids may already be in the document). */
function withoutIds(b: any): any {
  const { id: _id, ...rest } = b;
  if (Array.isArray(rest.children)) rest.children = rest.children.map(withoutIds);
  return rest;
}

/**
 * What a restore does: the blocks to append (a heading-3 "Restored copy — …" then the copy's blocks; nothing when the
 * copy has no text), and the title to set (only when the copy has one). A restore never removes text.
 * `headingLabel` is the translated "Restored copy — {date}" with the date already filled in.
 */
export function restorePlan(copy: Copy, headingLabel: string): { insert: any[]; title?: string } {
  const insert: any[] = [];
  if (copy.content && copy.content.length) {
    insert.push({ type: "heading", props: { level: 3 }, content: [{ type: "text", text: headingLabel, styles: {} }], children: [] });
    for (const b of copy.content) insert.push(withoutIds(b));
  }
  return copy.title !== undefined ? { insert, title: copy.title } : { insert };
}
