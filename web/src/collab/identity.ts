// Who the live-edit cursors and the presence row say you are, like Google Docs: the owner shows their name
// (CARNET_OWNER_NAME), everyone else a random anonymous animal kept in this browser ("Anonymous Otter").
import { BOOT } from "../api";
import { LANG } from "../i18n";
import { ANIMALS, anonName } from "./anon";

const KEY = "carnet:collab-name";
/** The longest name sent and shown (code points): a longer one would bloat every awareness update and the URL. */
export const NAME_MAX = 64;
export function limitName(n: string): string {
  return Array.from(n.trim()).slice(0, NAME_MAX).join("");
}
const ANON = "carnet:collab-anon";

function anonIndex(): number {
  try {
    const v = Number(localStorage.getItem(ANON));
    if (Number.isInteger(v) && v >= 0) return v;
    const i = Math.floor(Math.random() * ANIMALS.length);
    localStorage.setItem(ANON, String(i));
    return i;
  } catch { return Math.floor(Math.random() * ANIMALS.length); }
}

/** The name shown to the other participants: a name set in this browser, else the owner's configured name
 *  (owner only), else this browser's anonymous animal. */
export function myName(): string {
  try {
    const n = localStorage.getItem(KEY)?.trim();
    if (n) return limitName(n);
  } catch { /* storage blocked */ }
  if (!BOOT.guest && BOOT.ownerName) return BOOT.ownerName;
  return anonName(anonIndex(), LANG);
}

/** Stores a chosen name for this browser. An empty name removes it (back to the default). */
export function setMyName(n: string): void {
  try {
    const v = limitName(n);
    if (v) localStorage.setItem(KEY, v);
    else localStorage.removeItem(KEY);
  } catch { /* storage blocked: the name lasts for this page only */ }
}

/** A stable colour for a name (the same name always gets the same colour on every screen). */
export function colorFor(name: string): string {
  let h = 0;
  for (const c of name) h = (h * 31 + (c.codePointAt(0) ?? 0)) >>> 0;
  return `hsl(${h % 360} 65% 45%)`;
}
