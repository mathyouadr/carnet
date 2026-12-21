import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import {
  ChevronRight, Network, ChevronsLeft, Plus, Search, Trash2, Settings, MoreHorizontal, FileText,
  Table2, LayoutTemplate, SquarePen, Link2, HardDrive, FolderOpen, FilePlus, FileWarning, X,
} from "lucide-react";
import { api, BOOT, Summary } from "../api";
import { markedIds, ShareRow } from "./shares";
import { pagePath, useApp } from "./store";
import { t } from "../i18n";
import { PageMenu, MenuAnchor, useContextTrigger } from "./PageMenu";
import { guestCaps } from "./guest";
import { isLocalSource, localRows, sourceKey } from "./localFiles";
import { locateFile, forgetFile, newFile, openFile } from "./localActions";

const EXP_KEY = "carnet:expanded";

function useExpanded() {
  const [set, setSet] = useState<Set<string>>(() => new Set(JSON.parse(localStorage.getItem(EXP_KEY) || "[]")));
  const toggle = (id: string, v?: boolean) => setSet((s) => {
    const n = new Set(s);
    if (v ?? !n.has(id)) n.add(id); else n.delete(id);
    localStorage.setItem(EXP_KEY, JSON.stringify([...n].slice(-500)));
    return n;
  });
  return { has: (id: string) => set.has(id), toggle };
}

type DropPos = { id: string; where: "before" | "inside" | "after" } | null;

export function Sidebar({ onTrash, onSettings, onTemplates }: { onTrash: (e: React.MouseEvent) => void; onSettings: () => void; onTemplates: (e: React.MouseEvent) => void }) {
  const app = useApp();
  const exp = useExpanded();
  const [menu, setMenu] = useState<{ el: MenuAnchor; p: Summary } | null>(null);
  const [drop, setDrop] = useState<DropPos>(null);
  const [dragId, setDragId] = useState<string | null>(null);
  const roots = BOOT.guest ? [app.byId.get(BOOT.guest.root)].filter((p): p is Summary => !!p) : app.children(null).filter((p) => !p.is_template && !p.readonly && !isLocalSource(p.source));
  // "On this PC": the open .carnet files (only in the desktop app); a file's tree is its root's children
  const local = BOOT.guest ? undefined : app.local;
  const lrows = local ? localRows(local.files, app.tree) : [];
  // without a server, the server's own pages and templates do not exist: no creation there
  const noServer = !!local && !local.server;
  const mdRoots = BOOT.guest ? [] : app.children(null).filter((p) => p.readonly);
  const caps = guestCaps(BOOT);
  // shared markers: a shared page and the pages under it (owner only; the share list is the owner's)
  const [shares, setShares] = useState<ShareRow[]>([]);
  useEffect(() => {
    if (!BOOT.share || BOOT.guest) return;
    const load = () => api.get<{ results: ShareRow[] }>("/api/shares").then((r) => setShares(r.results)).catch(() => {});
    load();
    addEventListener("carnet:shares-changed", load);
    return () => removeEventListener("carnet:shares-changed", load);
  }, []);
  const parentOf = (id: string) => app.byId.get(id)?.parent_id ?? null;
  const marks = useMemo(() => markedIds(shares, app.tree.map((p) => p.id), parentOf), [shares, app.tree]);  // eslint-disable-line
  const favs = useMemo(() => (BOOT.guest ? [] : app.tree.filter((p) => p.favorite).sort((a, b) => (a.favorite || 0) - (b.favorite || 0))), [app.tree]);

  // keep the current page visible: expand its ancestors
  useEffect(() => {
    let cur = app.pageId ? app.byId.get(app.pageId) : undefined;
    let guard = 0;
    while (cur?.parent_id && guard++ < 50) {
      if (!exp.has(cur.parent_id)) exp.toggle(cur.parent_id, true);
      cur = app.byId.get(cur.parent_id);
    }
  }, [app.pageId, app.tree.length]);  // eslint-disable-line

  const addChild = async (parent: Summary | null) => {
    if (parent) exp.toggle(parent.id, true);
    if (parent?.kind === "database") await app.createPage({ parent_id: parent.id, title: "" });
    else await app.createPage({ parent_id: parent?.id ?? null, title: "" });
  };

  const fileDo = (run: () => Promise<{ root: string } | null>) => async () => {
    try {
      const r = await run();
      await app.refresh();
      if (r) app.navigate(r.root);
    } catch (err: any) { app.toast(String(err.message)); }
  };

  const onDrop = async (e: React.DragEvent) => {
    e.preventDefault();
    const id = e.dataTransfer.getData("text/carnet-page");
    const d = drop;
    setDrop(null);
    setDragId(null);
    if (!id || !d || id === d.id) return;
    const target = app.byId.get(d.id);
    if (!target) return;
    try {
      if (d.where === "inside") {
        await api.post(`/api/pages/${id}/move`, { parent_id: target.id });
        exp.toggle(target.id, true);
      } else {
        const sibs = app.children(target.parent_id).filter((s) => s.id !== id);
        const idx = sibs.findIndex((s) => s.id === target.id) + (d.where === "after" ? 1 : 0);
        await api.post(`/api/pages/${id}/move`, { parent_id: target.parent_id, index: idx });
      }
      await app.refresh();
    } catch (err: any) { app.toast(String(err.message)); }
  };

  const ctxOpen = useRef<Summary | null>(null);
  const ctxT = useContextTrigger((at) => ctxOpen.current && setMenu({ el: at, p: ctxOpen.current }));
  const ctx = (p: Summary) => ({ ...ctxT, onContextMenu: (e: React.MouseEvent) => { ctxOpen.current = p; ctxT.onContextMenu(e); }, onTouchStart: (e: React.TouchEvent) => { ctxOpen.current = p; ctxT.onTouchStart(e); } });

  const renderNode = (p: Summary, depth: number): React.ReactNode => {
    const kids = app.children(p.id).filter((c) => !c.is_template);
    const open = exp.has(p.id);
    const active = app.pageId === p.id;
    const isRowParent = p.kind === "database";
    const shown = isRowParent ? kids.slice(0, 50) : kids;
    const dp = drop?.id === p.id ? drop.where : null;
    return (
      <Fragment key={p.id}>
        <div className={`cn-node ${active ? "active" : ""} ${dp ? "drop-" + dp : ""} ${dragId === p.id ? "dragging" : ""}`}
          style={{ paddingLeft: 6 + depth * 14 }}
          draggable={!p.readonly && caps.edit}
          onDragStart={(e) => { e.dataTransfer.setData("text/carnet-page", p.id); e.dataTransfer.effectAllowed = "move"; setDragId(p.id); }}
          onDragEnd={() => { setDragId(null); setDrop(null); }}
          onDragOver={(e) => {
            if (!dragId || dragId === p.id || p.readonly || !caps.edit) return;
            const dragged = app.byId.get(dragId);
            if (sourceKey(dragged?.source) !== sourceKey(p.source)) return;   // a page never moves between the server and a file
            e.preventDefault();
            const r = (e.currentTarget as HTMLElement).getBoundingClientRect();
            const y = (e.clientY - r.top) / r.height;
            const canInside = !(p.kind === "database" && dragged?.kind === "database");
            const where = y < 0.28 ? "before" : y > 0.72 || !canInside ? "after" : "inside";
            if (drop?.id !== p.id || drop.where !== where) setDrop({ id: p.id, where });
          }}
          onDrop={onDrop}
          {...ctx(p)}
          {...app.linkProps(p.id)}>
          {kids.length ? (
            <button type="button" className={`cn-node-tog ${open ? "open" : ""}`} onClick={(e) => { e.stopPropagation(); exp.toggle(p.id); }}>
              <ChevronRight size={14} />
            </button>
          ) : <span className="cn-node-tog ph" />}
          <span className="cn-node-ic">{p.icon || (p.kind === "database" ? <Table2 size={15} /> : <FileText size={15} />)}</span>
          <a className="cn-node-tx" href={pagePath(p.id)} onClick={(e) => e.preventDefault()} draggable={false}>{p.title || t("Untitled")}</a>
          {marks.has(p.id) && <Link2 className="cn-node-shared" size={12} aria-label={t("Shared")} />}
          <span className="cn-node-act">
            <button type="button" title={t("More")} onClick={(e) => { e.stopPropagation(); setMenu({ el: e.currentTarget, p }); }}><MoreHorizontal size={15} /></button>
            {!p.readonly && caps.edit && (!noServer || isLocalSource(p.source)) && <button type="button" title={t("Add a sub-page")} onClick={(e) => { e.stopPropagation(); addChild(p); }}><Plus size={15} /></button>}
          </span>
        </div>
        {open && shown.map((c) => renderNode(c, depth + 1))}
        {open && isRowParent && kids.length > 50 && <div className="cn-node-empty" style={{ paddingLeft: 26 + depth * 14 }}>+{kids.length - 50}…</div>}
      </Fragment>
    );
  };

  return (
    <aside className={`cn-sidebar ${app.sidebar ? "open" : ""}`}>
      <div className="cn-side-head">
        <span className="cn-ws-ic">{(BOOT.title || "C")[0]}</span>
        <span className="cn-ws-name">{BOOT.title}</span>
        <button type="button" className="cn-icon-btn" title={t("Close sidebar")} onClick={() => app.setSidebar(false)}><ChevronsLeft size={17} /></button>
        {!BOOT.guest && !noServer && <button type="button" className="cn-icon-btn" title={t("New page")} onClick={() => addChild(null)}><SquarePen size={16} /></button>}
      </div>
      <div className="cn-side-nav">
        {caps.search && <button type="button" className="cn-side-item" onClick={() => { if (app.mobile) app.setSidebar(false); app.setSearchOpen(true); }}><Search size={16} /> <span>{t("Search")}</span>{!app.mobile && <kbd>Ctrl K</kbd>}</button>}
        {caps.graph && <button type="button" className="cn-side-item" onClick={() => { if (app.mobile) app.setSidebar(false); app.setGraphOpen(true); }}><Network size={16} /> <span>{t("Graph view")}</span></button>}
      </div>
      <div className="cn-side-scroll" onDragLeave={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node)) setDrop(null); }}>
        {favs.length > 0 && (
          <div className="cn-side-sec">
            <div className="cn-side-label">{t("Favorites")}</div>
            {favs.map((p) => (
              <div key={"f" + p.id} className={`cn-node ${app.pageId === p.id ? "active" : ""}`} style={{ paddingLeft: 6 }} {...ctx(p)} {...app.linkProps(p.id)}>
                <span className="cn-node-tog ph" />
                <span className="cn-node-ic">{p.icon || <FileText size={15} />}</span>
                <span className="cn-node-tx">{p.title || t("Untitled")}</span>
              </div>
            ))}
          </div>
        )}
        {(!noServer || roots.length > 0) && <div className="cn-side-sec">
          <div className="cn-side-label">{t("Pages")}
            {!BOOT.guest && !noServer && <button type="button" className="cn-icon-btn" title={t("Add a page")} onClick={() => addChild(null)}><Plus size={14} /></button>}
          </div>
          {roots.map((p) => renderNode(p, 0))}
          {!BOOT.guest && !noServer && <button type="button" className="cn-side-item muted" onClick={() => addChild(null)}><Plus size={15} /> <span>{t("Add a page")}</span></button>}
        </div>}
        {local && (
          <div className="cn-side-sec" key="local-files">
            <div className="cn-side-label"><span><HardDrive size={13} /> {t("On this PC")}</span></div>
            {lrows.map((row) => row.root && !row.missing ? renderNode(row.root, 0) : (
              <div key={"lf" + row.file.key} className={`cn-node ${row.missing ? "missing" : ""}`} style={{ paddingLeft: 6 }}
                title={row.missing ? `${t("Missing: it was moved, renamed or deleted.")}\n${row.file.path}` : row.file.path}>
                <span className="cn-node-tog ph" />
                <span className="cn-node-ic">{row.missing ? <FileWarning size={15} /> : <FileText size={15} />}</span>
                <span className="cn-node-tx">{row.file.name}</span>
                {row.missing ? (
                  <span className="cn-node-miss">
                    <button type="button" className="cn-node-miss-btn" title={t("Locate…")} onClick={fileDo(() => locateFile(row.file.key))}><FolderOpen size={13} /> <span>{t("Locate…")}</span></button>
                    <button type="button" className="cn-node-miss-btn" title={t("Remove")} onClick={fileDo(async () => { await forgetFile(row.file.key); return null; })}><X size={13} /> <span>{t("Remove")}</span></button>
                  </span>
                ) : <span className="cn-node-miss-tag">{t("Loading…")}</span>}
              </div>
            ))}
            {local.files.length === 0 && <div className="cn-node-empty" style={{ paddingLeft: 26 }}>{t("No file open")}</div>}
            <button type="button" className="cn-side-item muted" onClick={fileDo(openFile)}><FolderOpen size={15} /> <span>{t("Open…")}</span></button>
            <button type="button" className="cn-side-item muted" onClick={fileDo(newFile)}><FilePlus size={15} /> <span>{t("New file…")}</span></button>
          </div>
        )}
        {mdRoots.map((r) => (
          <div className="cn-side-sec" key={"md" + r.id}>
            <div className="cn-side-label" title={t("Markdown files, read only")}>{r.icon ? r.icon + " " : ""}{r.title} <span className="cn-side-ro">.md</span></div>
            {app.children(r.id).map((p) => renderNode(p, 0))}
          </div>
        ))}
      </div>
      <div className="cn-side-foot">
        {!BOOT.guest && !noServer && <button type="button" className="cn-side-item" onClick={onTemplates}><LayoutTemplate size={16} /> <span>{t("Templates")}</span></button>}
        {caps.edit && <button type="button" className="cn-side-item" onClick={onTrash}><Trash2 size={16} /> <span>{t("Trash")}</span></button>}
        {caps.settings && <button type="button" className="cn-side-item" onClick={onSettings}><Settings size={16} /> <span>{t("Settings")}</span></button>}
      </div>
      {menu && <PageMenu page={menu.p} anchor={menu.el} onClose={() => setMenu(null)} />}
    </aside>
  );
}
