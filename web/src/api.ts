// API client. Every path is relative to the app base (<base href> is injected by the server).
import { sharedGet, type InflightTable } from "./inflight";
import { keepaliveFits } from "./keepalive";
import { reloadAllowed } from "./reloadGuard";
export const BOOT: {
  base: string; protected: boolean; loggedIn: boolean; version: string; title: string; lang: string;
  theme: string; maxUploadMb: number; ai?: { enabled: boolean; name: string; models?: string[] }; grammar?: boolean;
  offline?: boolean; share?: boolean; ownerName?: string;
  guest?: { kind: "read" | "edit"; root: string; share_id: string };
} = (window as any).CARNET || { base: "", protected: false, loggedIn: true, version: "dev", title: "Carnet", lang: "", theme: "", maxUploadMb: 50 };

export const BASE = BOOT.base || "";

export class ApiError extends Error {
  status: number;
  data: any;
  constructor(status: number, message: string, data?: any) {
    super(message);
    this.status = status;
    this.data = data;
  }
}

// Offline state: no answer from the server, or an answer the service worker took from its cache (X-Cached-At).
// `at` = age of the cached data shown (oldest copy seen since going offline).
export type CacheState = { offline: boolean; at?: number };
let cacheState: CacheState = { offline: false };
const cacheListeners = new Set<(s: CacheState) => void>();
export function getCacheState(): CacheState { return cacheState; }
export function onCacheState(fn: (s: CacheState) => void): () => void { cacheListeners.add(fn); return () => { cacheListeners.delete(fn); }; }
function setCacheState(offline: boolean, at?: number) {
  const next: CacheState = offline ? { offline, at: at && cacheState.at ? Math.min(at, cacheState.at) : at || cacheState.at } : { offline: false };
  if (next.offline === cacheState.offline && next.at === cacheState.at) return;
  cacheState = next;
  cacheListeners.forEach((fn) => fn(next));
}

// Writes go out one at a time, in order: a new select option must reach the server before the row using it.
let queue: Promise<unknown> = Promise.resolve();

// Identical GETs in flight at the same time share one request (opening a page asked for the bootstrap and the page
// twice: the top bar and the page view each fetch it). Each caller gets its own copy of the answer. A write clears
// the table: a GET issued after a write never takes an answer that may predate it.
const inflight: InflightTable = new Map();

function call<T = any>(method: string, path: string, body?: any, headers?: Record<string, string>): Promise<T> {
  if (method === "GET") return headers ? send<T>(method, path, body, headers) : sharedGet<T>(path, () => send<T>(method, path, body), inflight);
  inflight.clear();
  const p = queue.then(() => send<T>(method, path, body, headers));
  queue = p.catch(() => undefined);
  return p;
}

/** A request that does not answer in time fails (instead of hanging the save queue). Uploads get longer. */
export const TIMEOUT_MS = 30_000;
export const UPLOAD_TIMEOUT_MS = 10 * 60_000;

async function timed<T>(ms: number, run: (signal: AbortSignal) => Promise<T>): Promise<T> {
  const ctl = new AbortController();
  const h = setTimeout(() => ctl.abort(), ms);
  try {
    return await run(ctl.signal);
  } catch (e: any) {
    if (ctl.signal.aborted) throw new ApiError(0, "timeout");
    throw e;
  } finally {
    clearTimeout(h);
  }
}

async function send<T = any>(method: string, path: string, body?: any, headers?: Record<string, string>): Promise<T> {
  return timed(TIMEOUT_MS, async (signal) => {
    let res: Response;
    try {
      res = await fetch(BASE + path, {
        method,
        headers: { ...(body !== undefined ? { "Content-Type": "application/json" } : {}), ...headers },
        body: body !== undefined ? JSON.stringify(body) : undefined,
        credentials: "same-origin",
        signal,
      });
    } catch (e: any) {
      if (method === "GET") setCacheState(true);
      throw new ApiError(0, e?.message || "network error");     // status 0: no answer from the server
    }
    const cachedAt = Number(res.headers.get("X-Cached-At") || 0);
    if (cachedAt) setCacheState(true, cachedAt);
    else if (res.status < 500) setCacheState(false);
    if (res.status === 204) return undefined as T;
    let data: any = null;
    try { data = await res.json(); } catch { /* empty */ }
    if (!res.ok) {
      if (res.status === 401 && BOOT.protected && reloadAllowed(Date.now())) location.reload();   // once per 10 s: no loop
      throw new ApiError(res.status, data?.error || res.statusText, data);
    }
    return data as T;
  });
}

export const api = {
  get: <T = any>(p: string) => call<T>("GET", p),
  post: <T = any>(p: string, b: any = {}, headers?: Record<string, string>) => call<T>("POST", p, b, headers),
  del: <T = any>(p: string, b?: any) => call<T>("DELETE", p, b),
  async upload(file: File | Blob, name: string, pageId?: string): Promise<{ url: string }> {
    return timed(UPLOAD_TIMEOUT_MS, async (signal) => {
      const res = await fetch(BASE + "/api/files", {
        method: "POST", body: file, credentials: "same-origin", signal,
        headers: { "X-Carnet-Upload": "1", "X-Filename": encodeURIComponent(name), "Content-Type": (file as File).type || "application/octet-stream", ...(pageId ? { "X-Page-Id": pageId } : {}) },
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new ApiError(res.status, data.error || "upload failed");
      return data;
    });
  },
  async importFile(file: File, parentId: string | null, databases: boolean) {
    const q = new URLSearchParams();
    if (parentId) q.set("parent_id", parentId);
    if (!databases) q.set("databases", "0");
    return timed(UPLOAD_TIMEOUT_MS, async (signal) => {
      const res = await fetch(BASE + "/api/import?" + q, {
        method: "POST", body: file, credentials: "same-origin", signal,
        headers: { "X-Carnet-Upload": "1", "X-Filename": encodeURIComponent(file.name), "Content-Type": "application/octet-stream" },
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new ApiError(res.status, data.error || "import failed");
      return data;
    });
  },
  /** A save sent as the page closes: keepalive lets the browser finish it after the unload. Bypasses the queue.
   *  Returns false, and sends nothing, when the body is too big for keepalive (the caller keeps its copy). */
  postKeepalive(path: string, body: any, headers?: Record<string, string>): boolean {
    const json = JSON.stringify(body);
    if (!keepaliveFits(json)) return false;
    fetch(BASE + path, {
      method: "POST", headers: { "Content-Type": "application/json", ...headers }, body: json,
      credentials: "same-origin", keepalive: true,
    }).catch(() => undefined);
    return true;
  },
};

/** Raw-bytes POST for the collab relay. Not queued: live updates must not wait behind content saves.
 *  No answer at all (network failure or timeout) rejects with ApiError status 0; any HTTP answer resolves. */
export async function postRaw(path: string, bytes: Uint8Array, headers: Record<string, string> = {}): Promise<Response> {
  try {
    return await timed(TIMEOUT_MS, (signal) => fetch(BASE + path, {
      method: "POST", body: bytes as BodyInit, credentials: "same-origin", signal,
      headers: { "Content-Type": "application/octet-stream", ...headers },
    }));
  } catch (e: any) {
    if (e instanceof ApiError) throw e;
    throw new ApiError(0, e?.message || "network error");
  }
}

/** Logout: drop the offline copy of the pages and files (the app shell stays, it holds no data). */
export async function forgetOffline(): Promise<void> {
  // the service worker drops its caches on this message (carnet/sw.js, "forget")
  try { navigator.serviceWorker?.controller?.postMessage({ type: "forget" }); } catch { /* no service worker */ }
  try { await Promise.all([caches.delete("carnet-data"), caches.delete("carnet-files")]); } catch { /* no Cache API */ }
}

/** Stored file URLs are "/files/<id>/<name>": make them absolute for the current base. */
export function fileUrl(url: string): string {
  if (!url) return url;
  if (url.startsWith("/files/")) return BASE + url;
  return url;
}

// ------------------------------------------------------------------ types
export type Summary = {
  id: string; parent_id: string | null; kind: "page" | "database"; title: string; icon: string;
  position: number; favorite: number | null; is_template: number; inline: number; updated_at: string;
  created_at: string; is_row?: boolean;
  /** page read from a Markdown folder (CARNET_MD_FOLDERS): shown, never edited */
  readonly?: boolean; source?: { folder: string; path: string };
};

export type PropType = "text" | "number" | "select" | "multi_select" | "status" | "date" | "checkbox" | "url" |
  "email" | "phone" | "relation" | "created_time" | "edited_time";

export type Option = { id: string; name: string; color: string; group?: "todo" | "doing" | "done" };
export type Property = { id: string; name: string; type: PropType; options?: Option[]; database_id?: string; format?: string; time?: boolean };
export type Schema = { title_name: string; properties: Property[] };
export type Filter = { prop: string; op: string; value?: any };
export type Sort = { prop: string; dir: "asc" | "desc" };
export type View = {
  id: string; name: string; type: "table" | "board" | "list" | "gallery" | "calendar";
  filters?: Filter[]; filter_mode?: "and" | "or"; sorts?: Sort[]; hidden?: string[]; widths?: Record<string, number>;
  group_by?: string; date_prop?: string; card_cover?: "cover" | "content" | "none"; card_size?: "small" | "medium" | "large";
  wrap?: boolean; order?: string[]; collapsed?: string[];
  /** shown only through a linked view block, not in the database's own tabs */
  embed_only?: boolean;
};
export type Row = Summary & { props: Record<string, any>; cover: string; has_content: boolean; preview: string };

export type Page = Summary & {
  cover: string; content: any[]; props: Record<string, any>; options: Record<string, any>; rev: number;
  trashed_at: string | null; in_trash: boolean; path: { id: string; title: string; icon: string; kind: string }[];
  schema?: Schema; views?: View[]; rows?: Row[];
  database?: { id: string; title: string; icon: string; schema: Schema };
  backlinks: (Summary & { snippet?: string })[]; children: Summary[];
};