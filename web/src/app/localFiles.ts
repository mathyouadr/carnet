// "On this PC": the local `.carnet` files open in the desktop app. Pure: no DOM, no BOOT import (the info is passed in).
// The info comes from the bootstrap: info.local = {files, server}; a page of a local file has `source: <file key>`.

export type LocalFile = { key: string; name: string; path: string; root: string; missing: boolean };
export type LocalInfo = { files: LocalFile[]; server: boolean };
/** Features that need the server: hidden on local pages when there is no server. */
export type LocalFeature = "ai" | "grammar" | "share" | "markdown";

type Node = { id: string; parent_id: string | null; source?: unknown; title?: string };

/** A file key, not a server folder (`source` is an object for Markdown folders, absent for server pages). */
export function isLocalSource(source: unknown): source is string {
  return typeof source === "string" && source !== "";
}

/** The page is in a local file (looked up in the tree summaries). */
export function isLocalPage(byId: Map<string, { source?: unknown }>, id: string): boolean {
  return isLocalSource(byId.get(id)?.source);
}

/** A local root: a page of a file with no parent. */
export function isLocalRoot(p: Node): boolean {
  return p.parent_id === null && isLocalSource(p.source);
}

/** Which source a page belongs to: its file key, or "" for the server. Moves never cross sources. */
export function sourceKey(source: unknown): string {
  return isLocalSource(source) ? source : "";
}

/** Whether a feature works on a page. Without info.local nothing changes; a local page needs the server. */
export function featureAvailable(_feature: LocalFeature, source: unknown, local: LocalInfo | undefined): boolean {
  if (!local || !isLocalSource(source)) return true;
  return local.server;
}

/** The "On this PC" rows: one per open file, in the file order. The root is absent while the file is missing
 *  or its tree has not loaded yet. */
export type LocalRow<T> = { file: LocalFile; root: T | undefined; missing: boolean };
export function localRows<T extends Node>(files: LocalFile[], tree: T[]): LocalRow<T>[] {
  return files.map((file) => ({
    file,
    root: tree.find((p) => isLocalRoot(p) && p.source === file.key),
    missing: !!file.missing,
  }));
}

/** Page menu entries that depend on where the page lives. */
export type LocalMenu = { saveAsCarnet: boolean; sendToServer: boolean; showInFolder: boolean; closeFile: boolean };
export function localMenu(p: Node & { readonly?: boolean; is_template?: number }, local: LocalInfo | undefined): LocalMenu {
  const none = { saveAsCarnet: false, sendToServer: false, showInFolder: false, closeFile: false };
  if (!local) return none;
  if (isLocalSource(p.source)) {
    const root = isLocalRoot(p);
    return { saveAsCarnet: false, sendToServer: root && local.server, showInFolder: root, closeFile: root };
  }
  // a server page (editable, not a template or a Markdown file): its subtree can be saved as a file
  return { ...none, saveAsCarnet: !p.readonly && !p.is_template };
}
