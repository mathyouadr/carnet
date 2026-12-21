import { useEffect, useState } from "react";
import {
  Menu as MenuIcon, ArrowLeft, Check, ChevronsRight, FileText, Star, MoreHorizontal, Pencil, BookOpen, Copy, CornerUpRight, Trash2, History,
  FileDown, Printer, Lock, Unlock, LayoutTemplate, MoveHorizontal, CaseSensitive, Link2, X, Maximize2, RotateCcw, Type, SpellCheck, ListChecks, Wand2, Share2,
} from "lucide-react";
import { SharePopover } from "./SharePopover";
import { SharesPage } from "./SharesPage";
import { api, BASE, BOOT, Page } from "../api";
import { AppProvider, pagePath, useApp } from "./store";
import { Sidebar } from "./Sidebar";
import { printPage } from "./print";
import { GraphView } from "./GraphView";
import { HistoryModal, Login, MoveDialog, SearchPalette, SettingsModal, TemplatesPanel, TrashPanel } from "./Dialogs";
import { PageView } from "../page/PageView";
import { relTime, t } from "../i18n";
import { MenuItem, MenuLabel, MenuSep, Popover } from "../ui/Popover";
import { seedWelcome } from "./welcome";
import { ErrorBoundary } from "./ErrorBoundary";
import { TabBar } from "./Tabs";
import { getSpellAuto, setSpellAuto } from "../editor/Grammar";
import { guestCaps } from "./guest";
import { featureAvailable, isLocalSource, LocalFeature } from "./localFiles";

const IS_GUEST = !!BOOT.guest;
const CAPS = guestCaps(BOOT);

function useSaveState() {
  const [s, setS] = useState<"saving" | "saved" | "error" | "">("");
  useEffect(() => {
    let h: any;
    const on = (e: Event) => {
      const v = (e as CustomEvent).detail;
      setS(v);
      clearTimeout(h);
      if (v === "saved") h = setTimeout(() => setS(""), 1500);
    };
    addEventListener("carnet:save", on);
    return () => removeEventListener("carnet:save", on);
  }, []);
  return s;
}

function useModeFor(page: { id: string; locked?: boolean } | null, mobile: boolean) {
  const [mode, setMode] = useState<Record<string, "edit" | "read">>({});
  // phones: the mode follows you from page to page (switch to edit once, stay in edit until you leave it)
  const sticky = mobile && sessionStorage.getItem("carnet:mode") === "edit" ? "edit" : "read";
  const def = page?.locked ? "read" : mobile ? sticky : "edit";
  const id = page?.id;
  useEffect(() => {     // the editor's mobile AI button asks for edit mode (Editor.tsx)
    if (!id) return;
    const on = (e: Event) => {
      const m = (e as CustomEvent).detail;
      if (m === "edit" || m === "read") { if (mobile) sessionStorage.setItem("carnet:mode", m); setMode((x) => ({ ...x, [id]: m })); }
    };
    window.addEventListener("carnet:mode", on);
    return () => window.removeEventListener("carnet:mode", on);
  }, [id, mobile]);
  return {
    mode: page ? mode[page.id] || def : "edit",
    set: (m: "edit" | "read") => {
      if (mobile) sessionStorage.setItem("carnet:mode", m);
      if (page) setMode((x) => ({ ...x, [page.id]: m }));
    },
  };
}

/** Phones: one-tap "previous page". Uses the browser history when this session navigated inside Carnet,
 *  otherwise goes up to the parent page (so it still does something after opening a link or reloading). */
function BackButton({ page }: { page: Page | null }) {
  const app = useApp();
  const depth = (history.state?.i as number) || 0;
  const parent = page?.path && page.path.length > 1 ? page.path[page.path.length - 2] : null;
  if (!depth && !parent) return null;
  return (
    <button type="button" className="cn-icon-btn cn-back" title={t("Back")} aria-label={t("Back")}
      onClick={() => { if (depth > 0) history.back(); else if (parent) app.navigate(parent.id); }}>
      <ArrowLeft size={20} />
    </button>
  );
}

function Topbar({ mode, setMode, page, onRestored }: { mode: "edit" | "read"; setMode: (m: "edit" | "read") => void; page: Page | null; onRestored: () => void }) {
  const app = useApp();
  const save = useSaveState();
  const [menu, setMenu] = useState<HTMLElement | null>(null);
  const [spellAuto, setSpellAutoState] = useState(getSpellAuto);
  const [hist, setHist] = useState(false);
  const [move, setMove] = useState(false);
  const [shareAt, setShareAt] = useState<HTMLElement | null>(null);
  const s = page ? app.byId.get(page.id) : undefined;
  // AI, grammar, share and Markdown need the server: on a local page they are hidden when there is none
  const ok = (f: LocalFeature) => featureAvailable(f, s?.source ?? page?.source, app.local);
  const crumbs = page?.path || [];
  const opt = page?.options || {};
  const fail = (e: any) => app.toast(t("Your changes could not be saved: {msg}").replace("{msg}", String(e?.message || e)));
  const setOpt = async (o: Record<string, any>) => {
    if (!page) return;
    try {
      await api.post(`/api/pages/${page.id}`, { options: o });
      onRestored();
    } catch (e) { fail(e); }
  };
  return (
    <header className="cn-top">
      {app.mobile && <BackButton page={page} />}
      {(!app.sidebar || app.mobile) && (
        <button type="button" className="cn-icon-btn" title={t("Open sidebar")} onClick={() => app.setSidebar(true)}>
          {app.mobile ? <MenuIcon size={19} /> : <ChevronsRight size={18} />}
        </button>
      )}
      <nav className="cn-crumbs">
        {crumbs.map((c, i) => (
          <span key={c.id} className="cn-crumb">
            {i > 0 && <span className="sep">/</span>}
            <a {...app.linkProps(c.id)}>{c.icon && <span className="ic">{c.icon}</span>}{(app.byId.get(c.id)?.title ?? c.title) || t("Untitled")}</a>
          </span>
        ))}
      </nav>
      <span className="grow" />
      {page && (
        <>
          <span className={`cn-save ${save}`}>{save === "saving" ? t("Saving…") : save === "error" ? t("Offline: changes kept, retrying…") : save === "saved" ? t("Saved") : !app.mobile ? `${t("Edited")} ${relTime(s?.updated_at || page.updated_at)}` : ""}</span>
          {page.readonly ? (
            <span className="cn-ro-badge" title={typeof page.source === "object" ? page.source.path : ""}><FileText size={14} /> <span>{t("Markdown file · read only")}</span></span>
          ) : !CAPS.edit ? null : (
          app.mobile ? (
            <button type="button" className={`cn-mode-toggle ${mode === "edit" ? "on" : ""}`} onClick={() => setMode(mode === "edit" ? "read" : "edit")}>
              {mode === "edit" ? <><Check size={16} /> <span>{t("Done")}</span></> : <><Pencil size={15} /> <span>{t("Modify")}</span></>}
            </button>
          ) : (
          <div className="cn-mode" role="group">
            <button type="button" className={mode === "edit" ? "on" : ""} onClick={() => setMode("edit")} title="Ctrl+Shift+L"><Pencil size={14} /> <span>{t("Edit")}</span></button>
            <button type="button" className={mode === "read" ? "on" : ""} onClick={() => setMode("read")} title="Ctrl+Shift+L"><BookOpen size={14} /> <span>{t("Read")}</span></button>
          </div>
          )
          )}
          {BOOT.share && ok("share") && !IS_GUEST && !app.mobile && !page.readonly && !page.is_template && (
            <button type="button" className={`cn-share-btn ${shareAt ? "open" : ""}`} onClick={(e) => setShareAt(e.currentTarget)}>{t("Share")}</button>
          )}
          {shareAt && page && <SharePopover page={page} anchor={shareAt} onClose={() => setShareAt(null)} />}
          {!page.readonly && !app.mobile && CAPS.favorites && <button type="button" className={`cn-icon-btn ${s?.favorite ? "fav" : ""}`} title={s?.favorite ? t("Remove from favorites") : t("Add to favorites")}
            onClick={async () => { try { await api.post(`/api/pages/${page.id}`, { favorite: !s?.favorite }); await app.refresh(); } catch (e) { fail(e); } }}>
            <Star size={17} fill={s?.favorite ? "currentColor" : "none"} />
          </button>}
          <button type="button" className="cn-icon-btn" onClick={(e) => setMenu(e.currentTarget)}><MoreHorizontal size={18} /></button>
        </>
      )}
      {menu && page && page.readonly && (
        <Popover anchor={menu} onClose={() => setMenu(null)} width={260} placement="bottom-end">
          <MenuItem icon={<Link2 size={15} />} onClick={() => { navigator.clipboard?.writeText(location.origin + pagePath(page.id)).then(() => app.toast(t("Link copied"))); setMenu(null); }}>{t("Copy link")}</MenuItem>
          <MenuItem icon={<FileDown size={15} />} onClick={() => { location.href = `${BASE}/api/pages/${page.id}/export.md`; setMenu(null); }}>{t("Export as Markdown")}</MenuItem>
          <MenuItem icon={<Printer size={15} />} onClick={() => { setMenu(null); printPage(); }}>{t("Export as PDF")}</MenuItem>
        </Popover>
      )}
      {menu && page && !page.readonly && (
        <Popover anchor={menu} onClose={() => setMenu(null)} width={260} placement="bottom-end">
          {!IS_GUEST && <>
          <MenuLabel>{t("Font")}</MenuLabel>
          <div className="cn-fonts">
            {([["", "Ag", "Default"], ["serif", "Ag", "Serif"], ["mono", "Ag", "Mono"]] as const).map(([k, g, l]) => (
              <button type="button" key={k} className={`f-${k || "default"} ${(opt.font || "") === k ? "on" : ""}`} onClick={() => setOpt({ font: k })}><b>{g}</b><span>{t(l)}</span></button>
            ))}
          </div>
          </>}
          {app.mobile && BOOT.share && ok("share") && !IS_GUEST && !page.is_template && <MenuItem icon={<Share2 size={15} />} onClick={() => { setShareAt(menu); setMenu(null); }}>{t("Share")}</MenuItem>}
          {app.mobile && CAPS.favorites && <MenuItem icon={<Star size={15} fill={s?.favorite ? "currentColor" : "none"} />} onClick={async () => { setMenu(null); try { await api.post(`/api/pages/${page.id}`, { favorite: !s?.favorite }); await app.refresh(); } catch (e) { fail(e); } }}>{s?.favorite ? t("Remove from favorites") : t("Add to favorites")}</MenuItem>}
          {!IS_GUEST && <MenuItem icon={<Type size={15} />} right={<input type="checkbox" readOnly checked={!!opt.small_text} />} onClick={() => setOpt({ small_text: !opt.small_text })}>{t("Small text")}</MenuItem>}
          {!IS_GUEST && <MenuItem icon={<MoveHorizontal size={15} />} right={<input type="checkbox" readOnly checked={opt.full_width !== false} />} onClick={() => setOpt({ full_width: opt.full_width === false })}>{t("Full width")}</MenuItem>}
          {!IS_GUEST && <MenuItem icon={opt.locked ? <Unlock size={15} /> : <Lock size={15} />} onClick={() => { setOpt({ locked: !opt.locked }); setMode(opt.locked ? "edit" : "read"); setMenu(null); }}>{opt.locked ? t("Unlock page") : t("Lock page")}</MenuItem>}
          {BOOT.ai?.enabled && ok("ai") && mode === "edit" && (
            <MenuItem icon={<Wand2 size={15} />} onClick={() => { setMenu(null); window.dispatchEvent(new CustomEvent("carnet:layout")); }}>{t("Auto layout")}</MenuItem>
          )}
          {BOOT.grammar && ok("grammar") && mode === "edit" && <>
            <MenuItem icon={<SpellCheck size={15} />} right={<input type="checkbox" readOnly checked={spellAuto} />} onClick={() => { setSpellAuto(!spellAuto); setSpellAutoState(!spellAuto); }}>{t("Check spelling while typing")}</MenuItem>
            <MenuItem icon={<ListChecks size={15} />} onClick={() => { setMenu(null); window.dispatchEvent(new CustomEvent("carnet:spell-panel")); }}>{t("List of spelling mistakes")}</MenuItem>
          </>}
          <MenuSep />
          <MenuItem icon={<Link2 size={15} />} onClick={() => { navigator.clipboard?.writeText(location.origin + pagePath(page.id)).then(() => app.toast(t("Link copied"))); setMenu(null); }}>{t("Copy link")}</MenuItem>
          {CAPS.edit && <MenuItem icon={<Copy size={15} />} onClick={async () => { setMenu(null); try { const c = await api.post(`/api/pages/${page.id}/duplicate`); await app.refresh(); app.navigate(c.id); } catch (e) { fail(e); } }}>{t("Duplicate")}</MenuItem>}
          {CAPS.edit && !isLocalSource(s?.source ?? page.source) && <MenuItem icon={<CornerUpRight size={15} />} onClick={() => { setMove(true); setMenu(null); }}>{t("Move to")}</MenuItem>}
          {!IS_GUEST && <MenuItem icon={<LayoutTemplate size={15} />} onClick={async () => { setMenu(null); try { await api.post(`/api/pages/${page.id}`, { is_template: !page.is_template }); await app.refresh(); onRestored(); } catch (e) { fail(e); } }}>
            {page.is_template ? t("Stop being a template") : t("Turn into template")}
          </MenuItem>}
          {CAPS.versions && <MenuItem icon={<History size={15} />} onClick={() => { setHist(true); setMenu(null); }}>{t("Page history")}</MenuItem>}
          <MenuSep />
          {CAPS.importExport && ok("markdown") && <MenuItem icon={<FileDown size={15} />} onClick={() => { location.href = `${BASE}/api/pages/${page.id}/export.md`; setMenu(null); }}>{t("Export as Markdown")}</MenuItem>}
          <MenuItem icon={<Printer size={15} />} onClick={() => { setMenu(null); setMode("read"); printPage(); }}>{t("Export as PDF")}</MenuItem>
          {CAPS.edit && <MenuSep />}
          {CAPS.edit && <MenuItem danger icon={<Trash2 size={15} />} onClick={() => { app.trashPage(page.id); setMenu(null); }}>{t("Move to trash")}</MenuItem>}
        </Popover>
      )}
      {hist && page && <HistoryModal pageId={page.id} onClose={() => setHist(false)} onRestored={onRestored} />}
      {move && page && <MoveDialog page={page} onClose={() => setMove(false)} />}
    </header>
  );
}

function Peek() {
  const app = useApp();
  const [mode, setMode] = useState<"edit" | "read">(app.mobile ? "read" : "edit");
  if (!app.peek) return null;
  const p = app.byId.get(app.peek);
  return (
    <>
      <div className="cn-peek-bg" onClick={() => app.setPeek(null)} />
      <aside className="cn-peek">
        <div className="cn-peek-top">
          <button type="button" className="cn-icon-btn" onClick={() => app.setPeek(null)} title={t("Close")}><X size={18} /></button>
          <button type="button" className="cn-icon-btn" onClick={() => app.navigate(app.peek)} title={t("Open in full page")}><Maximize2 size={16} /></button>
          <span className="grow" />
          {CAPS.edit && <div className="cn-mode">
            <button type="button" className={mode === "edit" ? "on" : ""} onClick={() => setMode("edit")}><Pencil size={14} /> <span>{t("Edit")}</span></button>
            <button type="button" className={mode === "read" ? "on" : ""} onClick={() => setMode("read")}><BookOpen size={14} /> <span>{t("Read")}</span></button>
          </div>}
          {p && CAPS.edit && <button type="button" className="cn-icon-btn" title={t("Move to trash")} onClick={async () => { const parent = p.parent_id; await app.trashPage(p.id); app.setPeek(null); window.dispatchEvent(new CustomEvent("carnet:changed", { detail: { id: parent } })); }}><Trash2 size={16} /></button>}
        </div>
        <div id="cn-tb-peek" className="cn-tb-slot" />
        <div className="cn-peek-body">
          <PageView key={app.peek} pageId={app.peek} editable={mode === "edit" && !app.offline && CAPS.edit} peek />
        </div>
      </aside>
    </>
  );
}

/** "Offline · data from 14:32" (or 24/11 14:32 when not from today). */
function OfflineBar({ at }: { at?: number }) {
  const pad = (n: number) => String(n).padStart(2, "0");
  let when = "";
  if (at) {
    const d = new Date(at), hm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    when = d.toDateString() === new Date().toDateString() ? hm : `${pad(d.getDate())}/${pad(d.getMonth() + 1)} ${hm}`;
  }
  return <div className="cn-offline-bar" role="status">{t("Offline · reading only")}{when ? ` · ${t("data from")} ${when}` : ""}</div>;
}

function Toasts() {
  const app = useApp();
  return (
    <div className="cn-toasts">
      {app.toasts.map((x) => (
        <div key={x.id} className="cn-toast">{x.text}{x.action && <button type="button" onClick={x.action.run}><RotateCcw size={13} /> {x.action.label}</button>}</div>
      ))}
    </div>
  );
}

function Main() {
  const app = useApp();
  const [trash, setTrash] = useState<HTMLElement | null>(null);
  const [tpl, setTpl] = useState<HTMLElement | null>(null);
  const [settings, setSettings] = useState(false);
  const [sharesOpen, setSharesOpen] = useState(false);
  const [page, setPage] = useState<Page | null>(null);
  const [reload, setReload] = useState(0);
  const pid = app.pageId;
  const modeFor = useModeFor(page ? { id: page.id, locked: !!page.options?.locked } : null, app.mobile);
  // offline: read-only everywhere (the chosen mode comes back with the network)
  const mode = app.offline || (IS_GUEST && !CAPS.edit) ? "read" : modeFor.mode;
  const setMode = (m: "edit" | "read") => { if (IS_GUEST && !CAPS.edit) return; if (app.offline && m === "edit") app.toast(t("Offline: reading only")); else modeFor.set(m); };

  // home: last page, else the first one, else a welcome page
  useEffect(() => {
    if (IS_GUEST) { if (!pid && BOOT.guest) app.navigate(BOOT.guest.root, { replace: true }); return; }   // a share: the shared page is home
    if (pid || !app.tree.length && !(window as any).__carnetLoaded) return;
    const last = localStorage.getItem("carnet:last");
    const first = app.children(null).find((p) => !p.is_template);
    if (last && app.byId.has(last)) app.navigate(last, { replace: true });
    else if (first) app.navigate(first.id, { replace: true });
  }, [pid, app.tree]);  // eslint-disable-line
  useEffect(() => {
    api.get("/api/bootstrap").then(async (b) => {
      (window as any).__carnetLoaded = true;
      if (!IS_GUEST && !b.tree.length && !localStorage.getItem("carnet:seeded")) {
        localStorage.setItem("carnet:seeded", "1");
        const id = await seedWelcome();
        await app.refresh();
        app.navigate(id, { replace: true });
      }
    }).catch(() => {});
  }, []);  // eslint-disable-line

  // page meta for the top bar (title/breadcrumbs/options)
  useEffect(() => {
    if (!pid) { setPage(null); return; }
    // a late answer for the previous page must not land on the current one
    let live = true;
    api.get<Page>(`/api/pages/${pid}`).then((p) => { if (live) setPage(p); }).catch(() => { if (live) setPage(null); });
    return () => { live = false; };
  }, [pid, reload]);
  useEffect(() => {
    const s = page ? app.byId.get(page.id) : null;
    document.title = (s ? `${s.icon ? s.icon + " " : ""}${s.title || t("Untitled")} · ` : "") + BOOT.title;
  }, [page, app.byId]);

  // shortcuts
  useEffect(() => {
    const on = (e: KeyboardEvent) => {
      const mod = e.ctrlKey || e.metaKey;
      if (mod && CAPS.search && e.key.toLowerCase() === "k") { e.preventDefault(); app.setSearchOpen(true); }
      else if (mod && CAPS.search && e.key.toLowerCase() === "p" && !e.shiftKey) { e.preventDefault(); app.setSearchOpen(true); }
      else if (mod && CAPS.edit && e.altKey && e.key.toLowerCase() === "n") { e.preventDefault(); app.createPage({ title: "" }); }
      else if (mod && e.shiftKey && e.key.toLowerCase() === "l") { e.preventDefault(); setMode(mode === "edit" ? "read" : "edit"); }
      else if (mod && e.key === "\\") { e.preventDefault(); app.setSidebar(!app.sidebar); }
    };
    addEventListener("keydown", on);
    return () => removeEventListener("keydown", on);
  }, [app, mode, setMode]);

  return (
    <div className={`cn-app ${app.sidebar ? "with-side" : ""} ${app.mobile ? "mobile" : ""} mode-${mode}`}>
      {app.mobile && app.sidebar && <div className="cn-side-backdrop" onClick={() => app.setSidebar(false)} />}
      <Sidebar onTrash={(e) => setTrash(e.currentTarget as HTMLElement)} onTemplates={(e) => setTpl(e.currentTarget as HTMLElement)} onSettings={() => setSettings(true)} />
      <main className="cn-main">
        {!app.mobile && <TabBar />}
        <Topbar mode={mode} setMode={setMode} page={page} onRestored={() => { setReload((x) => x + 1); window.dispatchEvent(new CustomEvent("carnet:changed", { detail: { id: pid } })); }} />
        {app.offline && <OfflineBar at={app.offlineAt} />}
        <div id="cn-tb-main" className="cn-tb-slot" />
        <div className="cn-scroll">
          {pid ? <PageView key={pid} pageId={pid} editable={mode === "edit" && !page?.in_trash && !page?.readonly} /> : <div className="cn-page-loading" />}
          {page?.in_trash && CAPS.edit && (
            <div className="cn-trash-banner">{t("This page is in the trash.")}
              <button type="button" className="cn-btn sm" onClick={async () => { try { await api.post(`/api/pages/${page.id}/restore`); await app.refresh(); setReload((x) => x + 1); } catch (e) { app.toast(String((e as any)?.message || e)); } }}>{t("Restore")}</button>
            </div>
          )}
        </div>
      </main>
      {app.mobile && CAPS.edit && page && !page.readonly && !page.in_trash && mode === "read" && !app.peek && !app.sidebar && !app.offline && (
        <button type="button" className="cn-edit-fab" aria-label={t("Modify")} title={t("Modify")} onClick={() => setMode("edit")}><Pencil size={22} /></button>
      )}
      <Peek />
      <Toasts />
      {app.graphOpen && <GraphView onClose={() => app.setGraphOpen(false)} />}
      {app.searchOpen && <SearchPalette onClose={() => app.setSearchOpen(false)} />}
      {trash && <Popover anchor={trash} onClose={() => setTrash(null)} width={380} placement="right-start"><TrashPanel onClose={() => setTrash(null)} /></Popover>}
      {tpl && <Popover anchor={tpl} onClose={() => setTpl(null)} width={340} placement="right-start"><TemplatesPanel onClose={() => setTpl(null)} /></Popover>}
      {settings && <SettingsModal onClose={() => setSettings(false)} onShares={() => { setSettings(false); setSharesOpen(true); }} />}
      {sharesOpen && <SharesPage onClose={() => setSharesOpen(false)} />}
    </div>
  );
}

export function App() {
  if (BOOT.protected && !BOOT.loggedIn) return <Login />;
  return <ErrorBoundary><AppProvider><Main /></AppProvider></ErrorBoundary>;
}
