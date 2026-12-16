import { useCallback, useEffect, useRef, useState } from "react";
import { ImagePlus, Smile, ChevronRight, FileText, Plus, Link2 } from "lucide-react";
import { api, getCacheState, Page, Property, Schema } from "../api";
import { pagePath, useApp } from "../app/store";
import { relTime, t } from "../i18n";
import { Popover } from "../ui/Popover";
import { CoverPicker, coverStyle, EmojiPicker, GRADIENTS } from "../ui/Pickers";
import { Editor } from "../editor/Editor";
import { SseProvider } from "../collab/provider";
import { Presence } from "../collab/Presence";
import { colorFor, myName } from "../collab/identity";
import { mayPostContent } from "../collab/saveGate";
import { pendingCopy } from "./pendingCopy";
import { DatabaseView, announce, useChanged } from "../db/DatabaseView";
import { PropValue } from "../db/Cell";
import { AddProperty, PropertyMenu } from "../db/Menus";
import { changedPropValues, newId, typeIcon, withOptionsFor } from "../db/model";

export function setSaveState(s: "saving" | "saved" | "error") {
  window.dispatchEvent(new CustomEvent("carnet:save", { detail: s }));
}

/** A reset reload: tries (with a doubling wait from RELOAD_BACKOFF_MS) before the "could not load" screen. */
const RELOAD_TRIES = 4;
const RELOAD_BACKOFF_MS = 1000;

export function usePage(id: string | null) {
  const [page, setPage] = useState<Page | null>(null);
  const [error, setError] = useState<number | null>(null);
  const [version, setVersion] = useState(0);        // bump = remount the editor with fresh content
  const current = useRef(id);
  current.current = id;
  // true while local edits are not on the server yet: a reload must not overwrite them
  const dirty = useRef(false);
  const load = useCallback(async (remount = true, showError = true): Promise<boolean> => {
    if (!id) return false;
    try {
      const p = await api.get<Page>(`/api/pages/${id}`);
      if (current.current !== id || dirty.current) return false;   // another page now, or edits in progress
      setPage(p);
      setError(null);
      if (remount) setVersion((v) => v + 1);
      return true;
    } catch (e: any) {
      if (showError && current.current === id) setError(e.status === 404 ? 404 : -1);
      return false;
    }
  }, [id]);
  useEffect(() => { setPage(null); setError(null); load(); }, [id]);  // eslint-disable-line
  return { page, setPage, error, setError, load, version, setVersion, dirty };
}

const COPY_KEY = (id: string) => `carnet:copy:${id}`;

/** Unsaved text of a page that the server refused (someone else changed it): kept in the browser, never dropped silently. */
function keepCopy(id: string, copy: { title?: string; content?: any[] }) {
  try { localStorage.setItem(COPY_KEY(id), JSON.stringify({ at: new Date().toISOString(), ...copy })); } catch { /* quota: the toast still says so */ }
}

/** The copy kept for a page in an earlier visit (refresh, navigation), or null. */
function readCopy(id: string): { title?: string; content?: any[] } | null {
  try {
    const raw = localStorage.getItem(COPY_KEY(id));
    if (!raw) return null;
    const { at: _at, ...copy } = JSON.parse(raw);
    return Object.keys(copy).length ? copy : null;
  } catch { return null; }
}

export function PageView({ pageId, editable, peek }: { pageId: string; editable: boolean; peek?: boolean }) {
  const app = useApp();
  const { page, setPage, error, setError, load, version, setVersion, dirty } = usePage(pageId);
  const pending = useRef<{ content?: any[]; title?: string } | null>(null);
  const timer = useRef<any>(null);
  const rev = useRef(0);
  const inFlight = useRef(false);
  const saving = useRef<Promise<void>>(Promise.resolve());   // settles when the save in progress has finished
  // live session (Yjs relay): the provider the editor is bound to (null = classic editor), and the handlers its events call
  const liveRef = useRef<SseProvider | null>(null);
  const resetRef = useRef<(reason: string) => void>(() => {});
  const closedRef = useRef<(reason: string) => void>(() => {});
  const resetKey = useRef("");
  const frozen = useRef<SseProvider | null>(null);   // the session that was reset: its text is never saved
  const orphanCopy = useRef<{ content?: any[]; title?: string } | null>(null);   // a copy kept by giveUp or a reset, offered after the reload
  const offeredFor = useRef<string>("");   // page whose stored copy has already been offered in this visit
  const [reloading, setReloading] = useState(false);  // a reset reload is in progress: the editor is read-only
  const filled = useRef<SseProvider | null>(null);   // the session whose document is filled (its editor is ready)
  const collabOff = useRef<string | null>(null);   // page id whose live session was closed: classic from now on
  const [iconPop, setIconPop] = useState<HTMLElement | null>(null);
  const [coverPop, setCoverPop] = useState<HTMLElement | null>(null);
  const titleRef = useRef<HTMLTextAreaElement>(null);
  // refs read by the stable callbacks below (they must not change identity: see the unload effect)
  const pageIdRef = useRef(pageId);
  pageIdRef.current = pageId;
  const appRef = useRef(app);
  appRef.current = app;
  const loadRef = useRef(load);
  loadRef.current = load;
  useEffect(() => { if (page) rev.current = page.rev; }, [page?.id, version]);  // eslint-disable-line

  // a row edited in its database view (peek open) or by another tab
  useChanged(pageId, () => { if (!pending.current) load(); });

  // Sends what is queued. Resolves true when the queue is drained (nothing pending once the save in progress, if any,
  // has finished), false when something is still waiting (a network retry is scheduled). Callers that must not race a
  // save (a reload, the close path) await it.
  const flush = useCallback(async (): Promise<boolean> => {
    clearTimeout(timer.current);
    if (inFlight.current) { await saving.current; return flush(); }   // one save at a time: wait for it, then send the rest
    const p0 = pending.current;
    if (!p0) { dirty.current = false; return true; }
    pending.current = null;
    // a live session: only its saver writes the page JSON, and says which epoch it writes for
    const cp = liveRef.current;
    const p: { content?: any[]; title?: string } = { ...p0 };
    if (p.content !== undefined && !mayPostContent(cp, filled.current === cp, cp === frozen.current)) delete p.content;
    if (p.content === undefined && p.title === undefined) {
      if (!pending.current) { dirty.current = false; setSaveState("saved"); }
      return !pending.current;
    }
    const headers = cp && p.content !== undefined ? { "X-Carnet-Collab": String(cp.epoch) } : undefined;
    let release: () => void = () => {};
    saving.current = new Promise<void>((r) => { release = r; });
    inFlight.current = true;
    const id = pageIdRef.current;
    setSaveState("saving");
    try {
      const body: any = { ...p };
      if (p.content !== undefined && !headers) body.rev = rev.current;   // a collab save skips the conflict check
      const res = await api.post<Page>(`/api/pages/${id}`, body, headers);
      const newer = pending.current as { content?: any[]; title?: string } | null;   // typed while the request was in flight
      if (pageIdRef.current === id) {
        rev.current = res.rev;
        setPage((old) => (old && old.id === id ? {
          ...old, rev: res.rev, updated_at: res.updated_at, backlinks: res.backlinks, children: res.children,
          title: newer?.title !== undefined ? old.title : res.title,
        } : old));
      }
      if (newer?.title === undefined) appRef.current.patchTree(id, { title: res.title, updated_at: res.updated_at });
      if (p.title !== undefined) announce(res.parent_id);
      if (!pending.current) dirty.current = false;
      setSaveState(pending.current ? "saving" : "saved");
    } catch (e: any) {
      if (headers && e.status === 409) {
        // a live save refused: the page was reset elsewhere. Its text is the old log's: reload from the server.
        const cur = pending.current as { content?: any[]; title?: string } | null;
        if (p.title !== undefined && cur?.title === undefined) pending.current = { ...(cur || {}), title: p.title };
        setTimeout(() => resetRef.current("stale"), 0);   // after this save is finished (inFlight is cleared below)
        setSaveState("saved");
      } else if (e.status === 409) {
        // changed elsewhere: keep what we had as a copy, then show the server version
        const copy = { ...p, ...(pending.current || {}) };
        pending.current = null;
        dirty.current = false;
        keepCopy(id, copy);
        setSaveState("saved");
        offeredFor.current = id;   // the toast below offers it: the reload must not offer it again
        appRef.current.toast(t("This page changed elsewhere. Your last edits are kept as a copy."), {
          label: t("Restore my copy"), run: () => restoreCopy(copy),
        });
        await loadRef.current();
      } else if (!e.status || e.status >= 500) {
        // network or server trouble: keep the changes and retry
        pending.current = { ...p, ...(pending.current || {}) };
        setSaveState("error");
        timer.current = setTimeout(flush, 4000);
      } else {
        // refused for good (validation, forbidden…): keep a copy and say so, no retry loop
        keepCopy(pageIdRef.current, { ...p });
        pending.current = null;
        dirty.current = false;
        setSaveState("error");
        appRef.current.toast(t("Your changes could not be saved: {msg}").replace("{msg}", String(e.message)));
      }
    } finally {
      inFlight.current = false;
      release();
    }
    return !pending.current;
  }, [setPage]);  // eslint-disable-line

  // Drains the queue: retries with backoff while a save keeps failing. True when nothing is left to send.
  const drain = async (): Promise<boolean> => {
    for (let i = 0; i < RELOAD_TRIES; i++) {
      if (await flush()) return true;
      await new Promise((r) => setTimeout(r, RELOAD_BACKOFF_MS * 2 ** i));
    }
    return false;
  };

  // The session cannot be drained (saves keep failing): the unsaved text becomes a conflict copy and leaves the queue,
  // and the page shows the "could not load" screen. Retry reloads from the server, then the copy is offered back.
  // Never a remount from the stale JSON while unsaved text is alive.
  const giveUp = (extra: { content?: any[]; title?: string } | null = null) => {
    const copy = { ...(pendingCopy(pending.current) || {}), ...(extra || {}) };
    pending.current = null;
    dirty.current = false;
    clearTimeout(timer.current);
    if (Object.keys(copy).length) {
      keepCopy(pageIdRef.current, copy);
      orphanCopy.current = copy;
    }
    setError(-1);
  };
  // after a reload (a give-up's Retry, a reset, a refresh): the kept copy is offered back. The copy in the browser
  // store is the source of truth; the in-memory one is the same text, offered once.
  useEffect(() => {
    if (!page) return;
    const mem = orphanCopy.current;
    orphanCopy.current = null;
    const copy = mem ?? (offeredFor.current === pageId ? null : readCopy(pageId));
    if (!copy) return;
    offeredFor.current = pageId;
    appRef.current.toast(t("This page changed elsewhere. Your last edits are kept as a copy."), {
      label: t("Restore my copy"), run: () => restoreCopy(copy),
    });
  }, [version]);  // eslint-disable-line

  const queue = useCallback((patch: { content?: any[]; title?: string }, delay = 700) => {
    // a content save only from the saver of a filled session (see saveGate.ts); the classic editor always may
    const cp = liveRef.current;
    if (patch.content !== undefined && !mayPostContent(cp, filled.current === cp, cp === frozen.current)) return;
    pending.current = { ...(pending.current || {}), ...patch };
    dirty.current = true;
    setSaveState("saving");
    clearTimeout(timer.current);
    timer.current = setTimeout(flush, delay);
  }, [flush]);

  // show the copy kept after a conflict: reload the server version, then put the copy's text back and save it.
  // In a live session the document is the Yjs log: the copy replaces it in the editor (its saver then saves it), and
  // the stored copy stays until the editor has taken it.
  const restoreCopy = async (copy: { title?: string; content?: any[] }) => {
    if (liveRef.current) {   // the live editor decides whether it can take the copy (ready, editable)
      const ev = { pageId: pageIdRef.current, blocks: copy.content, applied: false };
      window.dispatchEvent(new CustomEvent("carnet:restore-copy", { detail: ev }));
      if (!ev.applied) { appRef.current.toast(t("The copy could not be restored yet, try again")); return; }
      try { localStorage.removeItem(COPY_KEY(pageIdRef.current)); } catch { /* ignore */ }
      if (copy.title !== undefined) {
        setPage((old) => (old ? { ...old, title: copy.title! } : old));
        appRef.current.patchTree(pageIdRef.current, { title: copy.title });
        queue({ title: copy.title }, 300);
      }
      return;
    }
    try { localStorage.removeItem(COPY_KEY(pageIdRef.current)); } catch { /* ignore */ }
    await loadRef.current();
    setPage((old) => (old ? { ...old, ...(copy.title !== undefined ? { title: copy.title } : {}), ...(copy.content ? { content: copy.content } : {}) } : old));
    setVersion((v) => v + 1);
    queue({ ...copy }, 300);
  };

  // the tab is closing: send what is pending with keepalive (the normal queue would be cut off)
  useEffect(() => {
    const before = () => {
      liveRef.current?.flushNow();
      const p0 = pending.current;
      if (!p0) return;
      clearTimeout(timer.current);
      pending.current = null;
      const cp = liveRef.current;
      const p: { content?: any[]; title?: string } = { ...p0 };
      if (p.content !== undefined && !mayPostContent(cp, filled.current === cp, cp === frozen.current)) delete p.content;
      if (p.content === undefined && p.title === undefined) return;
      const headers = cp && p.content !== undefined ? { "X-Carnet-Collab": String(cp.epoch) } : undefined;
      const body: any = { ...p };
      if (p.content !== undefined && !headers) body.rev = rev.current;
      api.postKeepalive(`/api/pages/${pageIdRef.current}`, body, headers);
    };
    addEventListener("beforeunload", before);
    addEventListener("pagehide", before);
    return () => { removeEventListener("beforeunload", before); removeEventListener("pagehide", before); flush(); };
  }, [flush]);

  // A reset (someone changed the page elsewhere, or the session was rebuilt): the text of the old log is dropped,
  // the page reloads from the server, and a new session starts from its JSON (load bumps the version). While it
  // reloads the editor is read-only. A failed reload is retried with backoff; when it keeps failing the page shows
  // the "could not load" screen (load's own error state), never a live-looking editor that cannot save.
  const collabReset = (_reason: string) => {
    if (resetKey.current === collabKey) return;   // one reload chain per session
    resetKey.current = collabKey;
    frozen.current = liveRef.current;             // the old session writes nothing more, even before the reload lands
    setReloading(true);
    appRef.current.toast(t("This page was changed elsewhere, reloading"));
    const title = pending.current?.title;
    // the old session's unsaved text is not written (the page JSON is the new truth): it becomes a copy, offered back
    const dropped = pending.current?.content !== undefined ? { content: pending.current.content } : null;
    pending.current = title !== undefined ? { title } : null;
    dirty.current = title !== undefined;
    clearTimeout(timer.current);
    if (dropped) {   // persisted like a 409 copy: a refresh or navigation before the reload lands must not lose it
      keepCopy(pageIdRef.current, dropped);
      orphanCopy.current = dropped;
    }
    const pid = pageIdRef.current;
    (async () => {
      if (!(await drain())) { giveUp(dropped); return; }   // not even the title could land: keep the text as a copy, error screen
      dirty.current = false;
      for (let i = 0; i < RELOAD_TRIES; i++) {
        if (await loadRef.current(true, false)) { setReloading(false); return; }
        if (pageIdRef.current !== pid) return;
        await new Promise((r) => setTimeout(r, RELOAD_BACKOFF_MS * 2 ** i));
      }
      resetKey.current = "";                      // a later reset event may start a new chain
      await loadRef.current(true, true);          // shows the "could not load" screen with Retry
    })();
  };
  resetRef.current = collabReset;

  // Live session: one provider per page, editable mode and version (a reset bumps the version: a new session).
  const collabOk = !!page && page.kind !== "database" && !page.readonly && !page.in_trash && !getCacheState().offline && collabOff.current !== pageId;
  const collabKey = `${pageId}:${editable}:${version}`;
  const [collab, setCollab] = useState<{ key: string; provider: SseProvider | null; ready: boolean; readOnly?: boolean }>({ key: "", provider: null, ready: false });
  const live = collab.key === collabKey ? collab.provider : null;
  const liveReady = !!live && collab.ready;
  // editing waits for the connect outcome: before the effect has run (first render) and while connecting
  const connecting = collabOk && (collab.key !== collabKey || (!!live && !liveReady));
  const downgraded = collab.key === collabKey && !!collab.readOnly;
  liveRef.current = live;
  useEffect(() => {
    if (!collabOk) { setCollab({ key: collabKey, provider: null, ready: false }); return; }
    const name = myName();
    const p = new SseProvider(pageId, { name, color: colorFor(name), canWrite: editable });
    let alive = true;
    setCollab({ key: collabKey, provider: p, ready: false });
    const offs = [
      p.on("reset", (info) => { if (alive) resetRef.current(info.reason); }),
      p.on("closed", (reason) => { if (alive) closedRef.current(reason); }),
      p.on("readonly", () => {
        if (!alive) return;
        setCollab((c) => (c.provider === p ? { ...c, readOnly: true } : c));
        appRef.current.toast(t("This link is now read-only"));
      }),
    ];
    p.connect().then((r) => {
      if (!alive) return;
      if (r === "ready") setCollab((c) => (c.provider === p ? { ...c, ready: true } : c));
      else setCollab({ key: collabKey, provider: null, ready: false });   // no live session here: classic editor
    });
    return () => { alive = false; offs.forEach((f) => f()); p.destroy(); };
  }, [collabKey, collabOk]);  // eslint-disable-line

  // the page was (re)loaded: a reset reload is over (a Retry after a failed reload lands here too)
  useEffect(() => { setReloading(false); }, [version]);
  // the editor could not get content for the session: drop it and use the classic editor
  const collabFallback = () => {
    collab.provider?.destroy();
    setCollab({ key: collabKey, provider: null, ready: false });
  };
  // the session was closed by the server (revoked, out of scope, too large): classic editor from now on. The text
  // typed so far goes out first (the save queue is cleared before the reload, or the reload would be refused and the
  // classic editor would save its stale copy over the session's text).
  closedRef.current = (reason: string) => {
    collabOff.current = pageId;
    if (reason === "revoked" || reason === "scope") appRef.current.toast(t("This page is no longer shared"));
    const pid = pageIdRef.current;
    setReloading(true);   // no typing while the queue drains (a read-only editor cannot exhaust the retries)
    (async () => {
      // the save in flight must land before the reload reads the page (drain waits for it)
      if (!(await drain())) { if (pageIdRef.current === pid) giveUp(); return; }
      dirty.current = false;
      if (pageIdRef.current === pid) await loadRef.current();   // remount with the page JSON, without a session
    })();
  };

  const update = async (patch: Record<string, any>) => {
    setPage((p) => (p ? { ...p, ...patch, options: patch.options ? { ...p.options, ...patch.options } : p.options } : p));
    try {
      const res = await api.post<Page>(`/api/pages/${pageId}`, patch);
      rev.current = res.rev;
      setPage((p) => (p ? { ...p, rev: res.rev } : p));
      app.patchTree(pageId, { icon: res.icon, title: res.title });
      announce(res.parent_id);
      return res;
    } catch (e: any) {
      app.toast(t("Your changes could not be saved: {msg}").replace("{msg}", String(e.message)));
      load();
    }
  };

  // auto-grow title
  useEffect(() => {
    const el = titleRef.current;
    if (el) { el.style.height = "auto"; el.style.height = el.scrollHeight + "px"; }
  });

  if (error === 404) return <div className="cn-page-missing"><h2>{t("Page not found")}</h2><button className="cn-btn" onClick={() => app.navigate(null)}>{t("Go home")}</button></div>;
  if (error) return <div className="cn-page-missing"><h2>{t("Could not load the page")}</h2><p>{t("Could not load this page. Check the connection.")}</p><button className="cn-btn" onClick={() => load()}>{t("Retry")}</button></div>;
  if (!page) return <div className="cn-page-loading" />;

  const isDb = page.kind === "database";
  const isRow = !!page.database;
  const o = page.options || {};
  const cls = ["cn-page", o.full_width ? "full" : "", o.small_text ? "small" : "", o.font ? "font-" + o.font : "", peek ? "peek" : "", isDb ? "is-db" : ""].join(" ");
  const referenced = new Set<string>();
  const walk = (bs: any[]) => bs?.forEach((b) => { if (b?.props?.pageId) referenced.add(b.props.pageId); walk(b?.children || []); (Array.isArray(b?.content) ? b.content : []).forEach((c: any) => c?.props?.pageId && referenced.add(c.props.pageId)); });
  walk(page.content);
  const loose = isDb ? [] : app.children(page.id).filter((c) => !referenced.has(c.id) && !c.is_template);

  return (
    <div className={cls}>
      {page.cover && (
        <div className="cn-cover" style={coverStyle(page.cover)}>
          {editable && (
            <div className="cn-cover-btns">
              <button type="button" onClick={(e) => setCoverPop(e.currentTarget)}>{t("Change cover")}</button>
              <button type="button" onClick={() => update({ cover: "" })}>{t("Remove")}</button>
            </div>
          )}
        </div>
      )}
      <div className={`cn-page-inner ${page.cover ? "has-cover" : ""} ${page.icon ? "has-icon" : ""}`}>
        {page.icon && (
          <button type="button" className="cn-page-icon" onClick={(e) => editable && setIconPop(e.currentTarget)}>{page.icon}</button>
        )}
        {editable && (
          <div className="cn-page-addons">
            {!page.icon && <button type="button" onClick={(e) => setIconPop(e.currentTarget)}><Smile size={15} /> {t("Add icon")}</button>}
            {!page.cover && <button type="button" onClick={() => update({ cover: GRADIENTS[Math.floor(Math.random() * 12)] })}><ImagePlus size={15} /> {t("Add cover")}</button>}
          </div>
        )}
        <textarea ref={titleRef} className="cn-title" rows={1} value={page.title} placeholder={t("Untitled")} readOnly={!editable}
          onChange={(e) => { const v = e.target.value.replace(/\n/g, ""); setPage((p) => (p ? { ...p, title: v } : p)); app.patchTree(page.id, { title: v }); queue({ title: v }, 400); }}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              const ed = document.querySelector(`.cn-page[data-page="${page.id}"] .bn-editor, .cn-editor .bn-editor`) as HTMLElement | null;
              ed?.focus();
            }
          }} />
        {liveReady && live && <Presence provider={live} />}
        {page.readonly && (
          <div className="cn-ro-note">{t("Markdown file, read only")} · <code>{page.source?.folder}{page.source?.path ? " / " + page.source.path : ""}</code></div>
        )}
        {isRow && <RowProperties page={page} editable={editable} onPage={setPage} />}
        {isDb ? (
          <DatabaseView dbId={page.id} initial={page} readOnly={!editable} />
        ) : (
          <div data-page={page.id}>
            {/* connecting: the classic content is shown read-only (no blank page); a live session takes over when ready,
                and an unavailable one leaves the classic editor, editable again */}
            <Editor key={page.id + ":" + version + ":" + (live ? (liveReady ? "live" : "wait") : "classic")} page={page}
              editable={editable && !reloading && !connecting && !downgraded}
              collab={liveReady ? live : null} onCollabFail={live ? collabFallback : undefined}
              onCollabFilled={() => { filled.current = liveRef.current; }}
              focusOnLoad={!page.title && !page.content.length} toolbarSlot={peek ? "cn-tb-peek" : "cn-tb-main"} outline={!peek}
              onChange={(blocks) => { if (!liveRef.current || liveRef.current.isSaver) queue({ content: blocks }); }} />
          </div>
        )}
        {loose.length > 0 && (
          <div className="cn-subpages">
            {loose.map((c) => (
              <div key={c.id} className="cn-pagelink" {...app.linkProps(c.id)}>
                <span className="ic">{c.icon || <FileText size={18} />}</span><span className="tx">{c.title || t("Untitled")}</span>
              </div>
            ))}
          </div>
        )}
        {page.backlinks.length > 0 && (
          <details className="cn-backlinks" open>
            <summary><Link2 size={14} /> {t("Backlinks")} ({page.backlinks.length})</summary>
            {page.backlinks.map((b) => (
              <a key={b.id} className="cn-backlink" href={pagePath(b.id)} {...app.linkProps(b.id)}>
                <span className="ic">{b.icon || <FileText size={16} />}</span>
                <span className="bd">
                  <span className="ti">{b.title || t("Untitled")}</span>
                  {b.snippet && <span className="sn">{b.snippet}</span>}
                </span>
                <ChevronRight size={13} />
              </a>
            ))}
          </details>
        )}
        <div className="cn-page-foot">{t("Edited")} {relTime(page.updated_at)}</div>
      </div>
      {iconPop && (
        <Popover anchor={iconPop} onClose={() => setIconPop(null)} width={360}>
          <EmojiPicker onPick={(e) => { update({ icon: e }); setIconPop(null); }} onRemove={page.icon ? () => { update({ icon: "" }); setIconPop(null); } : undefined} />
        </Popover>
      )}
      {coverPop && (
        <Popover anchor={coverPop} onClose={() => setCoverPop(null)} width={420} placement="bottom-end">
          <CoverPicker pageId={page.id} onPick={(c) => { update({ cover: c }); setCoverPop(null); }} onRemove={() => { update({ cover: "" }); setCoverPop(null); }} />
        </Popover>
      )}
    </div>
  );
}

/** The property list under the title of a database row (like Notion). */
function RowProperties({ page, editable, onPage }: { page: Page; editable: boolean; onPage: (p: Page) => void }) {
  const app = useApp();
  const [schema, setSchema] = useState<Schema>(page.database!.schema);
  const [menu, setMenu] = useState<{ el: HTMLElement; prop: Property } | null>(null);
  const [add, setAdd] = useState<HTMLElement | null>(null);
  useEffect(() => setSchema(page.database!.schema), [page.database]);
  const dbId = page.database!.id;
  const fail = (e: any) => app.toast(t("Your changes could not be saved: {msg}").replace("{msg}", String(e?.message || e)));
  const saveSchema = async (given: Schema) => {
    // a property that changed type: this row's value is converted with it (the other rows: see DatabaseView)
    const s = withOptionsFor([page as any], schema, given, () => newId());
    const mine = changedPropValues([page as any], schema, s).find((m) => m.id === page.id);
    setSchema(s);
    if (mine) onPage({ ...page, props: { ...page.props, ...mine.props } });
    try {
      await api.post(`/api/pages/${dbId}`, { schema: s });
      if (mine) await api.post(`/api/pages/${page.id}`, { props: mine.props });
      announce(dbId);
    } catch (e) { fail(e); }
  };
  const row = { ...page, props: page.props, cover: page.cover, has_content: true, preview: "" } as any;
  const setVal = async (p: Property, v: any) => {
    onPage({ ...page, props: { ...page.props, [p.id]: v } });
    try {
      const res = await api.post<Page>(`/api/pages/${page.id}`, { props: { [p.id]: v } });
      onPage({ ...page, props: res.props, rev: res.rev });
      announce(dbId);
    } catch (e) { fail(e); }
  };
  const dummyView = { id: "", name: "", type: "table" as const };
  return (
    <div className="cn-rowprops">
      <a className="cn-rowprops-db" {...app.linkProps(dbId)}>{page.database!.icon || "🗂️"} {page.database!.title || t("Untitled")}</a>
      {schema.properties.map((p) => (
        <div key={p.id} className="cn-rowprop">
          <button type="button" className="cn-rowprop-name" onClick={(e) => editable && setMenu({ el: e.currentTarget, prop: p })}>
            {typeIcon(p.type, 15)}<span>{p.name}</span>
          </button>
          <PropValue prop={p} row={row} schema={schema} mode="panel" readOnly={!editable}
            onChange={(v) => setVal(p, v)} onSchema={(np) => saveSchema({ ...schema, properties: schema.properties.map((x) => (x.id === np.id ? np : x)) })} />
        </div>
      ))}
      {editable && <button type="button" className="cn-rowprop-add" onClick={(e) => setAdd(e.currentTarget)}><Plus size={14} /> {t("Add a property")}</button>}
      {menu && (
        <Popover anchor={menu.el} onClose={() => setMenu(null)} width={260}>
          <PropertyMenu prop={menu.prop} schema={schema} view={dummyView} onSchema={saveSchema} onView={() => {}} onClose={() => setMenu(null)} />
        </Popover>
      )}
      {add && <Popover anchor={add} onClose={() => setAdd(null)} width={240}><AddProperty schema={schema} onSchema={saveSchema} onClose={() => setAdd(null)} /></Popover>}
    </div>
  );
}
