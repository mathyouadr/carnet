// Who the live-edit cursors and the presence row say you are. The name is kept in this browser only.
import { t } from "../i18n";

const KEY = "carnet:collab-name";

/** The name shown to the other participants: the stored one, or "You" (translated) when none is stored. */
export function myName(): string {
  try {
    const n = localStorage.getItem(KEY)?.trim();
    if (n) return n;
  } catch { /* storage blocked: the default name */ }
  return t("You");
}

/** True when a name was stored in this browser (the guest name prompt is skipped then). */
export function hasMyName(): boolean {
  try { return !!localStorage.getItem(KEY)?.trim(); } catch { return false; }
}

/** Stores the name for this browser. An empty name removes it (back to the default). */
export function setMyName(n: string): void {
  try {
    const v = n.trim();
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
