// Calls behind "On this PC" and the page menu entries. Each returns the route's answer, or null when the user
// cancelled the native dialog (the desktop side answers with no key/root then).
import { api } from "../api";

export type LocalOpened = { key: string; root: string };

const opened = (r: any): LocalOpened | null => (r && r.key && r.root ? { key: r.key, root: r.root } : null);

export async function openFile(): Promise<LocalOpened | null> {
  return opened(await api.post("/api/local/open", {}));
}

export async function newFile(): Promise<LocalOpened | null> {
  return opened(await api.post("/api/local/new", {}));
}

/** A missing file is found again: pick it, then drop the old entry (the file is the same, its root id too). */
export async function locateFile(oldKey: string): Promise<LocalOpened | null> {
  const r = await openFile();
  if (r && r.key !== oldKey) await api.post("/api/local/forget", { key: oldKey });
  return r;
}

export async function closeFile(key: string): Promise<void> {
  await api.post("/api/local/close", { key });
}

export async function forgetFile(key: string): Promise<void> {
  await api.post("/api/local/forget", { key });
}

export async function revealFile(key: string): Promise<void> {
  await api.post("/api/local/reveal", { key });
}

/** A server page's subtree → a new .carnet file, opened. */
export async function saveAsCarnet(pageId: string): Promise<LocalOpened | null> {
  return opened(await api.post("/api/local/export", { page_id: pageId }));
}

/** A local file's subtree → new pages on the server. Returns the new server root. */
export async function sendToServer(key: string): Promise<string | null> {
  const r = await api.post("/api/local/send", { key });
  return r && r.root ? r.root : null;
}
