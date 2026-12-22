/** URL helpers for content that comes from the API (any client can write any block or value). */

const LINK_OK = /^(https?|mailto|tel):/i;

/** A link target for a URL property: web, mail and phone links; a bare "site.fr" becomes https. Else null. */
export function safeHref(value: unknown): string | null {
  const v = String(value ?? "").trim();
  if (!v) return null;
  if (LINK_OK.test(v)) return v;
  if (/^[a-z][a-z0-9+.-]*:/i.test(v)) return null;     // javascript:, data:, vbscript:…
  return "https://" + v.replace(/^\/+/, "");
}

/** What an embed block may load: a web page (cross-origin) or a file uploaded to Carnet. */
export function safeEmbed(url: unknown): boolean {
  return safeFileUrl(url) !== null;
}

/** A stored file path: /files/<id>/<name>, no dot segments (`..`, `.`, `%2e` in any case) and no backslash. */
export function isSafeFilePath(v: string): boolean {
  if (!/^\/files\/[a-z0-9]+\/[^?#\s]+$/i.test(v)) return false;
  if (/%2e/i.test(v) || /[\\]|%5c/i.test(v)) return false;
  return !v.split("/").some((seg) => seg === "." || seg === "..");
}

/** The target of a file block or an embed: a web address (http/https) or a stored file. Else null. */
export function safeFileUrl(url: unknown): string | null {
  const v = String(url ?? "").trim();
  if (/^https?:\/\//i.test(v)) return v;
  return isSafeFilePath(v) ? v : null;
}

/** A block height in px: a finite number clamped to [min, max]; anything else gives the fallback. */
export function clampHeight(v: unknown, fallback: number, min = 60, max = 2000): number {
  const n = typeof v === "number" ? v : Number(v);
  if (typeof v === "boolean" || v === null || v === "" || !Number.isFinite(n)) return fallback;
  return Math.min(max, Math.max(min, Math.round(n)));
}
