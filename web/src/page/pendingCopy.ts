// The unsaved part of a page's save queue, as the conflict-copy store keeps it (see keepCopy in PageView). Pure, so it
// is testable under node (web/tests/page-pending-copy.test.ts).

export type PendingEdits = { content?: any[]; title?: string };

/** What is still unsaved, or null when nothing is: the queue is dropped after this, so the text must be kept. */
export function pendingCopy(p: PendingEdits | null | undefined): PendingEdits | null {
  if (!p) return null;
  const copy: PendingEdits = {};
  if (p.content !== undefined) copy.content = p.content;
  if (p.title !== undefined) copy.title = p.title;
  return Object.keys(copy).length ? copy : null;
}
