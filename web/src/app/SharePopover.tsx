import { useCallback, useEffect, useState } from "react";
import { Copy, Link2, Share2 } from "lucide-react";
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

  const kinds = [["read", "Anyone with the link can read"], ["edit", "Anyone with the link can edit"]] as const;
  return (
    <Popover anchor={anchor} onClose={onClose} width={300} placement="bottom-end">
      <div className="cn-share-pop">
        {kinds.map(([kind, label]) => {
          const mine = own(kind);
          const url = mine ? linkFor(localStorage, mine.id) : null;
          return (
            <div key={kind} className="cn-share-row">
              <label className="cn-share-switch">
                <input type="checkbox" checked={!!mine} disabled={busy} onChange={() => toggle(kind)} />
                <span>{t(label)}</span>
              </label>
              {mine && (
                <button type="button" className="cn-btn cn-share-copy" disabled={busy} onClick={() => copy(kind)}
                  title={url ? t("Copy link") : t("Link not stored here: create a new one to copy it.")}>
                  {url ? <Copy size={14} /> : <Link2 size={14} />} <span>{url ? t("Copy link") : t("New link")}</span>
                </button>
              )}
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
