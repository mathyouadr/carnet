// The rule for writing the page JSON during a live session. Pure, so it can be tested under node (see
// web/tests/collab-savegate.test.ts). The server cannot tell a collab save from an outside write except by the epoch
// header, so the client must never send content it did not build from its own filled document.

/** Content may be saved (queued or sent) only when there is no live session (the classic editor), or when the
 *  session is the saver, its document is filled (init granted and filled, or the first update of this epoch has
 *  arrived) and the session is not the one a reset ended. */
export function mayPostContent(
  live: { isSaver: boolean } | null,
  filled: boolean,
  frozen: boolean,
): boolean {
  if (!live) return true;
  return live.isSaver && filled && !frozen;
}
