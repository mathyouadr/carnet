// Small guards against costly behaviours of the editor libraries (BlockNote, ProseMirror).

/** BlockNote's virtual-keyboard hook writes five `--bn-vv-*` custom properties on <html> each time an editor mounts,
 *  and removes them when the last one unmounts. A custom property on the root restyles the whole document, so each
 *  page opening paid about ten full style recalculations for values that had not changed. Pure: true when the write
 *  can be skipped (the same value is already there, or a removal of a `--bn-vv-*` value: a stale viewport size is
 *  harmless, the next real change rewrites it). */
export function skipRootWrite(name: unknown, current: string, next: string | null): boolean {
  if (typeof name !== "string" || !name.startsWith("--bn-vv-")) return false;
  if (next === null) return true;
  return current === String(next);
}

let installed = false;
/** Installs the `--bn-vv-*` guard on <html>'s inline style. Other elements and properties are untouched. */
export function installRootStyleGuard(): void {
  if (installed || typeof CSSStyleDeclaration === "undefined") return;
  installed = true;
  const root = document.documentElement.style;
  const proto = CSSStyleDeclaration.prototype;
  const set = proto.setProperty;
  const remove = proto.removeProperty;
  proto.setProperty = function (this: CSSStyleDeclaration, name: string, value: string | null, priority?: string) {
    if (this === root && skipRootWrite(name, this.getPropertyValue(name), value == null ? "" : String(value))) return;
    return set.call(this, name, value, priority);
  };
  proto.removeProperty = function (this: CSSStyleDeclaration, name: string) {
    if (this === root && skipRootWrite(name, this.getPropertyValue(name), null)) return this.getPropertyValue(name);
    return remove.call(this, name);
  };
}

/** ProseMirror (prosemirror-view ≤ 1.44) adds a `selectionchange` listener on the document while a node selection is
 *  shown (a database or divider block selected, which is the initial selection of a page that starts with one) and
 *  only removes it on the next selection change. Destroying the view leaves it there, and it keeps the whole old
 *  editor alive (its DOM, its database views, their listeners): memory and listeners grew with every page opened.
 *  Call with the view of an editor that is going away. */
export function releaseSelectionGuard(view: any): void {
  const guard = view?.input?.hideSelectionGuard;
  if (!guard) return;
  try { (view.dom?.ownerDocument || document).removeEventListener("selectionchange", guard); } catch { /* gone */ }
  view.input.hideSelectionGuard = null;
}
