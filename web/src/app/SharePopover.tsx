import { useCallback, useEffect, useState } from "react";
import { Copy, Eye, Globe, Pencil, Share2 } from "lucide-react";
import { api, Page } from "../api";
import { useApp } from "./store";
import { t } from "../i18n";
import { MenuSep, Popover } from "../ui/Popover";
import { ancestorShare, linkFor, setLink, ShareRow } from "./shares";

/** Owner-side Share popover of a page: read/edit switches, copy link, and the ancestor share that already covers it. */
export function SharePopover({ page, anchor, onClose }: { page: Page; anchor: HTMLElement; onClose: () => void }) {
  const app = useApp();
  const [rows, setRows] = useState<ShareRow[] | null>(null);
  const [busy, setBusy] = useState(false);
  const parentOf = useCallback((id: string) => app.byId.get(id)?.parent_id ?? null, [app.byId]);

  const load = useCallback(async () => {
    const r = await api.get<{ results: ShareRow[] }>("/api/shares");
    setRows(r.results);
    window.dispatchEvent(new CustomEvent("carnet:shares-changed"));
  }, []);

  useEffect(() => { load().catch((e) => app.toast(String(e?.message || e))); }, [load]); // eslint-disable-line

  if (!rows) return <Popover anchor={anchor} onClose={onClose} width={300} placement="bottom-end"><div className="cn-share-pop" /></Popover>;

  const own = (kind: "read" | "edit") => rows.find((r) => r.page_id === page.id && r.kind === kind) || null;
  const above = ancestorShare(page.id, rows, parentOf);
  const aboveTitle = above ? (app.byId.get(above)?.title || t("Untitled")) : "";

  const fail = (e: any) => app.toast(t("Your changes could not be saved: {msg}").replace("{msg}", String(e?.message || e)));
  const create = async (kind: "read" | "edit") => {
    const r = await api.post<{ share: ShareRow; url: string }>("/api/shares", { page_id: page.id, kind });
    setLink(localStorage, r.share.id, r.url);
    return r;
  };
  const toggle = async (kind: "read" | "edit") => {
    if (busy) return;
    setBusy(true);
    try {
      const mine = own(kind);
      if (mine) await api.del(`/api/shares/${mine.id}`);
      else await create(kind);
      await load();
    } catch (e) { fail(e); } finally { setBusy(false); }
  };
  const copy = async (kind: "read" | "edit") => {
    if (busy) return;
    setBusy(true);
    try {
      const mine = own(kind);
      let url = mine ? linkFor(localStorage, mine.id) : null;
      if (!mine || !url) {                              // no stored link: revoke and create a fresh one
        if (mine) await api.del(`/api/shares/${mine.id}`);
        url = (await create(kind)).url;
        await load();
      }
      await navigator.clipboard?.writeText(url);
      app.toast(t("Link copied"));
    } catch (e) { fail(e); } finally { setBusy(false); }
  };

  const kinds = [
    ["read", "Anyone with the link can read", "View only, no account needed", Eye],
    ["edit", "Anyone with the link can edit", "Edit the page together, live", Pencil],
  ] as const;
  return (
    <Popover anchor={anchor} onClose={onClose} width={400} placement="bottom-end">
      <div className="cn-share-pop">
        <div className="cn-share-head"><Globe size={15} /> <span>{t("Share to the web")}</span></div>
        {kinds.map(([kind, label, hint, Icon]) => {
          const mine = own(kind);
          const url = mine ? linkFor(localStorage, mine.id) : null;
          return (
            <div key={kind} className="cn-share-row">
              <div className="cn-share-line">
                <span className="cn-share-ic"><Icon size={16} /></span>
                <span className="cn-share-txt"><b>{t(label)}</b><small>{t(hint)}</small></span>
                <button type="button" role="switch" aria-checked={!!mine} aria-label={t(label)} disabled={busy}
                  className={`cn-switch ${mine ? "on" : ""}`} onClick={() => toggle(kind)}><i /></button>
              </div>
              {mine && (url ? (
                <div className="cn-share-link">
                  <input readOnly value={url} onFocus={(e) => e.currentTarget.select()} onClick={(e) => e.currentTarget.select()} aria-label={t("Link")} />
                  <button type="button" className="cn-icon-btn" disabled={busy} onClick={() => copy(kind)} title={t("Copy link")}><Copy size={14} /></button>
                </div>
              ) : (
                <div className="cn-share-link miss">
                  <span>{t("Link not stored here: create a new one to copy it.")}</span>
                  <button type="button" disabled={busy} onClick={() => copy(kind)}>{t("New link")}</button>
                </div>
              ))}
            </div>
          );
        })}
        {above && !own("read") && !own("edit") && (
          <>
            <MenuSep />
            <button type="button" className="cn-share-above" onClick={() => { onClose(); app.navigate(above); }}>
              <Share2 size={14} /> <span>{t("Shared via {name}").replace("{name}", aboveTitle)}</span>
            </button>
          </>
        )}
      </div>
    </Popover>
  );
}
