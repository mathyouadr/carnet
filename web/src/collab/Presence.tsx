// Who is on the page right now: coloured initials and names, from the awareness states of the live session.
import { useEffect, useState } from "react";
import type { SseProvider } from "./provider";
import { t } from "../i18n";

type Who = { id: number; name: string; color: string; reading: boolean; self: boolean };

function initials(name: string): string {
  const parts = name.trim().split(/\s+/).filter(Boolean);
  const s = parts.length > 1 ? parts[0][0] + parts[parts.length - 1][0] : (parts[0] || "?").slice(0, 2);
  return s.toUpperCase();
}

export function Presence({ provider }: { provider: SseProvider }) {
  const [, bump] = useState(0);
  useEffect(() => {
    const f = () => bump((n) => n + 1);
    provider.awareness.on("update", f);
    return () => { provider.awareness.off("update", f); };
  }, [provider]);

  const me = provider.awareness.clientID;
  const who: Who[] = [];
  for (const [id, st] of provider.awareness.getStates()) {
    const u = (st as any).user;
    if (!u) continue;
    who.push({ id, name: String(u.name || "?"), color: String(u.color || "#888"), reading: (st as any).canWrite === false, self: id === me });
  }
  who.sort((a, b) => Number(b.self) - Number(a.self) || a.id - b.id);
  if (!who.length) return null;

  return (
    <div className="cn-presence" aria-label={t("Who is on this page")}>
      {who.map((w) => (
        <span key={w.id} className="cn-presence-who" title={w.name}>
          <span className="cn-presence-av" style={{ background: w.color }}>{initials(w.name)}</span>
          <span className="cn-presence-name">{w.name}{w.reading ? <span className="cn-presence-ro"> · {t("reading")}</span> : null}</span>
        </span>
      ))}
    </div>
  );
}
