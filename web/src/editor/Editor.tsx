import { Component, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { combineByGroup, filterSuggestionItems, insertOrUpdateBlockForSlashMenu } from "@blocknote/core";
import { fr as bnFr, en as bnEn } from "@blocknote/core/locales";
import { BlockNoteView } from "@blocknote/mantine";
import { CollaborationExtension, blocksToYXmlFragment, yXmlFragmentToBlocks } from "@blocknote/core/yjs";
import {
  FormattingToolbar, FormattingToolbarController, SuggestionMenuController, getDefaultReactSlashMenuItems,
  getFormattingToolbarItems, useComponentsContext, useCreateBlockNote,
} from "@blocknote/react";
import type { DefaultReactSuggestionItem } from "@blocknote/react";
import { getMultiColumnSlashMenuItems, multiColumnDropCursor, locales as mcLocales } from "@blocknote/xl-multi-column";
import { syntaxHighlighter } from "@blocknote/code-block";
import { Sigma, SquareFunction, MessageSquareQuote, FileText, Table2, Database, Link2, ListTree, AppWindow, Workflow, PenTool, Plus, Sparkles, MessageCircle } from "lucide-react";
import { api, BOOT, fileUrl, Page } from "../api";
import { useApp } from "../app/store";
import { featureAvailable } from "../app/localFiles";
import { LANG, t } from "../i18n";
import { schema } from "./schema";
import { sanitize } from "./sanitize";
import { AIMenu, aiName, localError } from "./ai/AIMenu";
import { aiStream } from "./ai/stream";
import { collectBlocks, parseLayout, planLayout } from "./layout";
import { ChatPanel } from "./ai/ChatPanel";
import { reportError } from "../app/clientLog";
import { Outline } from "./Outline";
import { GrammarMenu, GrammarPanel, segText, useGrammar } from "./Grammar";
import type { GIssue } from "./Grammar";
import { isSpaceInput } from "./ai/policy";
import { DocsToolbar } from "./DocsToolbar";
import { BlockMenu, BlocksMenu, SelectionMenu } from "./BlockMenu";
import { BlockSelectLayer, useBlockSelect } from "./blockSelect";
import { PageMenu } from "../app/PageMenu";
import { useTheme } from "../app/theme";
import { releaseSelectionGuard } from "../app/perfGuards";
import { rememberHeights } from "./StaticPage";
import type { SseProvider } from "../collab/provider";
import { colorFor, myName } from "../collab/identity";

/** ✨ in BlockNote's selection toolbar (desktop). */
function AIToolbarButton({ onClick }: { onClick: () => void }) {
  const C = useComponentsContext()!;
  return <C.FormattingToolbar.Button className="cn-ai-tb" label={t("Ask {name}").replace("{name}", aiName())}
    mainTooltip={t("Ask {name}").replace("{name}", aiName())} onClick={onClick}>
    <Sparkles size={16} /><span className="cn-ai-tb-tx">{t("Ask AI")}</span>
  </C.FormattingToolbar.Button>;
}

type EditorProps = {
  page: Page; editable: boolean; onChange: (blocks: any[]) => void; focusOnLoad?: boolean; toolbarSlot?: string; strict?: boolean;
  outline?: boolean;   // table of contents tab on the right (not in the side peek)
  /** A live session (Yjs relay): the editor is bound to its fragment. Null = the classic editor from the page JSON. */
  collab?: SseProvider | null;
  /** The live session could not start filling the page (no content came in time): PageView falls back to classic. */
  onCollabFail?: () => void;
  /** Called once the session's document is filled (granted init or the first update of this epoch). */
  onCollabFilled?: () => void;
};

/** A page that cannot be loaded must never blank the whole app: retry in plain-text mode, then show a message. */
class EditorBoundary extends Component<EditorProps, { level: number; key: string }> {
  state = { level: 0, key: this.props.page.id };
  static getDerivedStateFromProps(p: EditorProps, s: { level: number; key: string }) {
    return p.page.id !== s.key ? { level: 0, key: p.page.id } : null;
  }
  componentDidCatch(err: unknown) {
    console.error("Carnet: page content could not be loaded", err);
    reportError("editor", err);
    this.setState(s => ({ level: s.level + 1 }));
  }
  render() {
    if (this.state.level >= 2)
      return <div className="cn-editor-error">{t("This page could not be displayed. Its content is kept: export it as Markdown from the ⋯ menu.")}</div>;
    return <EditorInner key={this.state.level} {...this.props} strict={this.state.level === 1} />;
  }
}

export function Editor(props: EditorProps) {
  return <EditorBoundary {...props} />;
}

/** True when some block holds text (anywhere in its content or children). */
function hasText(x: any): boolean {
  if (Array.isArray(x)) return x.some(hasText);
  if (x && typeof x === "object") return (typeof x.text === "string" && x.text.length > 0) || hasText(x.content) || hasText(x.children);
  return false;
}

function EditorInner({ page, editable, onChange, focusOnLoad, toolbarSlot, strict, outline, collab, onCollabFail, onCollabFilled }: EditorProps) {
  const app = useApp();
  const theme = useTheme();
  const host = useRef<HTMLDivElement>(null);
  // false once this editor unmounts: the teardown of a bound editor may still report a change, which must not be saved.
  // Declared before the editor hook so that its cleanup runs first.
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const dict = LANG === "fr" ? bnFr : bnEn;
  const editor: any = useCreateBlockNote({
    schema,
    dropCursor: multiColumnDropCursor,
    dictionary: {
      ...dict,
      multi_column: LANG === "fr" ? mcLocales.fr : mcLocales.en,
      placeholders: { ...dict.placeholders, default: t("Start writing, or press / for commands"), emptyDocument: t("Start writing, or press / for commands") },
    } as any,
    // with a live session the document lives in the Yjs fragment: the JSON is only the first fill (see below)
    initialContent: !collab && page.content?.length ? sanitize(page.content, strict) : undefined,
    uploadFile: async (file: File) => (await api.upload(file, file.name, page.id)).url,
    resolveFileUrl: async (url: string) => fileUrl(url),
    extensions: collab ? [syntaxHighlighter, CollaborationExtension({
      fragment: collab.fragment,
      user: { name: myName(), color: colorFor(myName()) },
      provider: { awareness: collab.awareness },
      showCursorLabels: "activity",
    })] : [syntaxHighlighter],
    tables: { splitCells: true, cellBackgroundColor: true, cellTextColor: true, headers: true },
    animations: false,
  } as any, [page.id, strict, collab]);

  // A live session shows the editor only once its content is there: the fill (granted to one client) or the first
  // updates of the log. No content in 5 s: the classic editor takes over. Until then nothing can be typed.
  const [ready, setReady] = useState(!collab);
  const readyRef = useRef(!collab);
  // The text the session had when it was filled (its JSON). A live session never saves an empty document over it.
  const fillHadText = useRef(false);
  // Every save of the document goes through here. In a live session the source of truth is the Yjs fragment, not
  // editor.document: the editor can report a change while the fragment is not rendered into it yet (its document is
  // then the empty placeholder), and that placeholder is what the saver used to write over the page.
  const emitBlocks = () => {
    if (!mounted.current || !readyRef.current) return;
    if (!collab) { onChange(editor.document as any[]); return; }
    if (collab.fragment.length === 0) return;                 // nothing in the session yet
    const blocks = yXmlFragmentToBlocks(editor, collab.fragment) as any[];
    if (!hasText(blocks) && fillHadText.current) return;      // a session that began with text never saves an empty one
    onChange(blocks);
  };
  useEffect(() => {
    if (!collab) { readyRef.current = true; setReady(true); return; }
    readyRef.current = false;
    setReady(false);
    fillHadText.current = hasText(page.content || []);
    let done = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const frag = collab.fragment;
    const stop = () => { frag.unobserveDeep(seen); if (timer) clearTimeout(timer); timer = null; };
    const show = () => {
      if (done) return;
      done = true; stop();
      readyRef.current = true;
      setReady(true);
      onCollabFilled?.();
    };
    const fail = () => {
      if (done) return;
      done = true; stop();
      onCollabFail?.();
    };
    function seen() { if (frag.length > 0) show(); }
    frag.observeDeep(seen);
    timer = setTimeout(fail, 5000);
    (async () => {
      if (collab.needsInit && await collab.claimInit()) {
        if (done) return;
        // an empty page still gets one paragraph: the log must not stay empty, or the other participants would wait
        const blocks = sanitize(page.content || [], strict);
        blocksToYXmlFragment(editor, blocks.length ? blocks : [{ type: "paragraph", content: [] }] as any, frag);
        show();
      } else seen();
    })();
    return () => { done = true; stop(); };
  }, [editor, collab]);  // eslint-disable-line

  // The saver writes the page JSON. Becoming the saver, it saves what the session holds now: the previous
  // saver's last text may not have been saved yet.
  useEffect(() => {
    if (!collab) return;
    return collab.on("saver", (isSaver) => {
      if (isSaver) emitBlocks();
    });
  }, [editor, collab]);  // eslint-disable-line

  useEffect(() => {
    if (focusOnLoad && editable) setTimeout(() => editor.focus(), 50);
  }, [editor]);  // eslint-disable-line

  // the view is taken while it is alive: at unmount BlockNote has already torn it down (perfGuards.ts)
  useEffect(() => {
    let view: any = null;
    try { view = editor.prosemirrorView; } catch { /* not mounted */ }
    return () => releaseSelectionGuard(view);
  }, [editor]);

  // the heights of the heavy blocks (inline databases…), for the next opening's preview (StaticPage.tsx).
  // A layout effect: its cleanup runs while the editor is still in the page, so leaving the page measures it.
  useLayoutEffect(() => {
    if (!ready) return;
    const el = host.current;
    let settled = false;   // a page left before its databases have loaded keeps the heights already known
    const save = () => { if (el?.isConnected) rememberHeights(el); };
    const a = setTimeout(() => { settled = true; save(); }, 1500), b = setTimeout(save, 6000);
    return () => { clearTimeout(a); clearTimeout(b); if (settled) save(); };
  }, [ready, editor]);

  // A restore (PageView's restoreCopy): the copy's blocks are appended at the end of the document, under the heading
  // it brings. Nothing already in the page is replaced; a live session syncs the insert as an ordinary edit. Applied
  // only by the first editor that can take it (ready, editable).
  useEffect(() => {
    const f = (e: Event) => {
      const d = (e as CustomEvent<{ pageId: string; blocks?: any[]; applied: boolean }>).detail;
      if (d.applied || d.pageId !== page.id || !editable || !readyRef.current || !Array.isArray(d.blocks) || !d.blocks.length) return;
      const blocks = sanitize(d.blocks, strict);
      if (!blocks.length) return;
      const doc = editor.document;
      editor.insertBlocks(blocks as any, doc[doc.length - 1], "after");
      d.applied = true;
    };
    window.addEventListener("carnet:restore-copy", f);
    return () => window.removeEventListener("carnet:restore-copy", f);
  }, [editor, page.id, strict, editable]);

  // AI assistant: only when configured, on editable pages that are not Markdown files
  const srcOk = (f: "ai" | "grammar") => featureAvailable(f, app.byId.get(page.id)?.source ?? page.source, app.local);
  const aiAvailable = !!BOOT.ai?.enabled && !page.readonly && !page.in_trash && srcOk("ai");
  const aiOn = aiAvailable && editable;
  const [ai, setAI] = useState<{ blockIds: string[]; hasSelection: boolean } | null>(null);
  const [chat, setChat] = useState(false);
  useEffect(() => { setAI(null); setChat(false); }, [page.id]);
  // spelling and grammar (LanguageTool on the server, no AI): one side panel at a time, chat or checker
  const gram = useGrammar(editor, host, !!BOOT.grammar && !BOOT.guest && editable && !page.readonly && !page.in_trash && srcOk("grammar"));
  const gramRef = useRef(gram);
  gramRef.current = gram;
  const [gramMenu, setGramMenu] = useState<{ issue: GIssue; at: DOMRect } | null>(null);
  const spell = gram.enabled ? (only?: string[]) => { setChat(false); gram.check(only); } : undefined;
  // "Spelling and grammar" entry of the page menu (⋯) in the top bar
  const spellRef = useRef(spell);
  spellRef.current = spell;
  useEffect(() => {
    const f = () => spellRef.current?.();
    window.addEventListener("carnet:spell-panel", f);
    return () => window.removeEventListener("carnet:spell-panel", f);
  }, []);
  useEffect(() => { if (chat) gramRef.current.setOpen(false); }, [chat]);
  // "Auto layout" of the page menu (⋯): the AI finds the titles (level + role), the blocks become coloured headings
  const [layoutBusy, setLayoutBusy] = useState<AbortController | null>(null);
  const layoutRef = useRef<AbortController | null>(null);
  const runLayout = useCallback(async () => {
    if (!aiOn || layoutRef.current) return;
    const blocks = collectBlocks(editor.document);
    if (!blocks.length) { app.toast(t("Nothing to lay out on this page")); return; }
    const ctl = new AbortController();
    layoutRef.current = ctl;
    setLayoutBusy(ctl);
    let answer = "";
    try {
      await aiStream({ page_id: page.id, blocks } as any, { onSelection: () => {}, onDelta: (d) => { answer += d; } }, ctl.signal, "/api/ai/layout");
      const titles = parseLayout(answer, new Set(blocks.map((b) => b.id)));
      const nums = new Map(blocks.filter((b) => b.num).map((b) => [b.id, b.num!] as [string, number]));
      const ups = planLayout(titles, (id) => editor.getBlock(id), nums);
      if (!ups.length) { app.toast(t("The layout is already right")); return; }
      editor.transact(() => ups.forEach((u) => editor.updateBlock(u.id, u.after)));
      app.toast(t("{n} titles laid out").replace("{n}", String(ups.length)), {
        label: t("Undo"),
        run: () => editor.transact(() => ups.forEach((u) => { if (editor.getBlock(u.id)) editor.updateBlock(u.id, u.before); })),
      });
    } catch (e: any) {
      if (!ctl.signal.aborted) app.toast(localError(e));
    } finally {
      layoutRef.current = null;
      setLayoutBusy(null);
    }
  }, [editor, page.id, aiOn, app]);
  const layoutFn = useRef(runLayout);
  layoutFn.current = runLayout;
  useEffect(() => {
    const f = () => layoutFn.current();
    window.addEventListener("carnet:layout", f);
    return () => { window.removeEventListener("carnet:layout", f); layoutRef.current?.abort(); };
  }, []);               // a menu belongs to the page it was opened on
  // scope "page": the whole page (toolbar button); "here": the block under the cursor (/ia); default: selection, else cursor
  const openAI = useCallback((scope?: "page" | "here") => {
    const sel = editor.getSelection();
    const ids: string[] = (sel?.blocks || []).map((b: any) => b.id);
    if (ids.length) return setAI({ blockIds: ids, hasSelection: true });
    const cur = editor.getTextCursorPosition().block;
    // text selected inside one block: getSelection() reports nothing for it, but it is a selection all the same
    const inBlock = editor.prosemirrorState?.selection && !editor.prosemirrorState.selection.empty;
    if (inBlock && Array.isArray(cur.content)) return setAI({ blockIds: [cur.id], hasSelection: true });
    const filled = (b: any) => !Array.isArray(b.content) || b.content.length > 0 || (b.children || []).length > 0;
    if (scope === "page") {
      const all: any[] = editor.document;
      if (all.length > 1 || (all[0] && filled(all[0]))) return setAI({ blockIds: all.map((b) => b.id), hasSelection: true });
    }
    if (scope === "here" && filled(cur)) return setAI({ blockIds: [cur.id], hasSelection: true });
    setAI({ blockIds: [cur.id], hasSelection: false });
  }, [editor]);

  // Mobile reading mode: the AI button switches to edit mode, and the menu opens once the page is editable
  useEffect(() => {
    if (!aiOn || sessionStorage.getItem("carnet:ai-open") !== page.id) return;
    sessionStorage.removeItem("carnet:ai-open");
    const timer = setTimeout(() => openAI("page"), 60);
    return () => clearTimeout(timer);
  }, [aiOn, page.id, openAI]);

  // dragging a block (or a file) near the top or bottom edge scrolls the page, as the browser does not here
  useEffect(() => {
    const el = host.current;
    const area = el?.closest(".cn-scroll") as HTMLElement | null;
    if (!el || !area) return;
    let y = 0, raf = 0, on = false;
    const step = () => {
      const r = area.getBoundingClientRect();
      const zone = 90;
      const d = y < r.top + zone ? -(r.top + zone - y) : y > r.bottom - zone ? y - (r.bottom - zone) : 0;
      if (d) area.scrollTop += Math.sign(d) * Math.min(28, 4 + Math.abs(d) / 4);
      raf = on ? requestAnimationFrame(step) : 0;
    };
    const over = (e: DragEvent) => {
      const r = area.getBoundingClientRect();
      if (e.clientX < r.left || e.clientX > r.right) return;
      y = e.clientY;
      if (!on) { on = true; raf = requestAnimationFrame(step); }
    };
    const stop = () => { on = false; cancelAnimationFrame(raf); raf = 0; };
    document.addEventListener("dragover", over, true);
    document.addEventListener("dragend", stop, true);
    document.addEventListener("drop", stop, true);
    return () => { stop(); document.removeEventListener("dragover", over, true); document.removeEventListener("dragend", stop, true); document.removeEventListener("drop", stop, true); };
  }, []);

  // Notion block selection (marquee from the margins, Esc, Shift+arrows)
  const bsel = useBlockSelect(editor, host, editable && !page.readonly, page.id);
  const bselRef = useRef(bsel); bselRef.current = bsel;
  const [multiMenu, setMultiMenu] = useState<DOMRect | null>(null);
  useEffect(() => setMultiMenu(null), [page.id]);
  // right-click on a block (Notion): its own menu, unless text is selected (browser menu: copy, paste)
  const [selMenu, setSelMenu] = useState<DOMRect | null>(null);
  const [pageMenu, setPageMenu] = useState<DOMRect | null>(null);
  const [blockMenu, setBlockMenu] = useState<{ id: string; at: DOMRect } | null>(null);
  useEffect(() => {
    const el = host.current;
    if (!el || !editable) return;
    const area = (el.closest(".cn-scroll") as HTMLElement) || el;
    const idOf = (n: Element | null) => n?.closest?.(".bn-block-outer")?.getAttribute("data-id") || n?.closest?.("[data-node-type=blockContainer]")?.getAttribute("data-id");
    // the block under the pointer, or (margins, below the last block) the one nearest to it vertically
    const blockAt = (y: number) => {
      let best: Element | null = null, bd = Infinity;
      for (const c of Array.from(el.querySelectorAll(".bn-block-content"))) {
        const r = c.getBoundingClientRect();
        const d = y < r.top ? r.top - y : y > r.bottom ? y - r.bottom : 0;
        if (d <= bd) { bd = d; best = c; }
      }
      return bd <= 400 ? best : null;
    };
    const ctx = (e: MouseEvent) => {
      const tg = e.target as HTMLElement;
      if (tg.closest?.("input, textarea:not(.cn-title), select, a[href], .cn-pop")) return;
      if (tg.closest?.("button") && tg.closest?.(".bn-editor")) return;
      const gi = gramRef.current.enabled ? gramRef.current.issueAt(e.clientX, e.clientY) : null;
      if (gi) { e.preventDefault(); setGramMenu({ issue: gi, at: new DOMRect(e.clientX, e.clientY, 0, 0) }); return; }
      const bs = bselRef.current;
      if (bs.active) {                                   // blocks are selected: one menu for all of them
        if (bs.hits(e.clientY)) { e.preventDefault(); setMultiMenu(new DOMRect(e.clientX, e.clientY, 0, 0)); return; }
        bs.clear();
      }
      const sel = window.getSelection();
      if (sel && !sel.isCollapsed && el.querySelector(".bn-editor")?.contains(sel.anchorNode)) {
        e.preventDefault();
        setSelMenu(new DOMRect(e.clientX, e.clientY, 0, 0));
        return;
      }
      let id: string | null | undefined;
      if (tg.closest?.(".bn-editor")) id = idOf(tg);
      if (!id) {
        const first = el.querySelector(".bn-block-content")?.getBoundingClientRect();
        if (!first || e.clientY < first.top) { // title, cover, properties, empty page: the page's own menu
          e.preventDefault();
          setPageMenu(new DOMRect(e.clientX, e.clientY, 0, 0));
          return;
        }
        id = idOf(blockAt(e.clientY));
      }
      if (!id) return;
      e.preventDefault();
      setBlockMenu({ id, at: new DOMRect(e.clientX, e.clientY, 0, 0) });
    };
    area.addEventListener("contextmenu", ctx);
    return () => area.removeEventListener("contextmenu", ctx);
  }, [editable]);

  // Space on an empty line opens the menu (Notion). Android virtual keyboards send no space keydown: the
  // space arrives as a text input instead (beforeinput, or input when the browser does not let us cancel it).
  useEffect(() => {
    const el = host.current;
    if (!el || !aiOn) return;
    const inEditor = (e: Event) => !!(e.target as HTMLElement).closest?.(".bn-editor");
    const emptyLine = () => {
      if (editor.getSelection()) return null;
      const b = editor.getTextCursorPosition().block;
      return b.type === "paragraph" && !(b.content || []).length ? b : null;
    };
    const down = (e: KeyboardEvent) => {
      if (e.key !== " " || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey || e.isComposing) return;
      if (!inEditor(e) || !emptyLine()) return;
      e.preventDefault();
      e.stopPropagation();
      openAI();
    };
    const before = (e: InputEvent) => {
      if (!isSpaceInput(e.data, e.inputType) || !inEditor(e) || !emptyLine()) return;
      e.preventDefault();
      openAI();
    };
    const input = (e: InputEvent) => {
      if (!isSpaceInput(e.data, e.inputType) || !inEditor(e) || editor.getSelection()) return;
      const b = editor.getTextCursorPosition().block;
      if (b.type !== "paragraph" || (b.content || []).length !== 1 || (b.content[0] as any).text !== " ") return;
      editor.updateBlock(b, { content: [] } as any);
      openAI();
    };
    el.addEventListener("keydown", down, true);
    el.addEventListener("beforeinput", before as any, true);
    el.addEventListener("input", input as any, true);
    return () => {
      el.removeEventListener("keydown", down, true);
      el.removeEventListener("beforeinput", before as any, true);
      el.removeEventListener("input", input as any, true);
    };
  }, [editor, aiOn, openAI]);

  const slashItems = useMemo(() => async (query: string): Promise<DefaultReactSuggestionItem[]> => {
    const custom = [
      {
        title: t("Sub-page"), subtext: t("Page"), group: t("Basic blocks"), aliases: ["page", "sous-page", "subpage"],
        icon: <FileText size={18} />,
        onItemClick: async () => {
          const child = await app.createPage({ parent_id: page.id, title: "" }, false);
          insertOrUpdateBlockForSlashMenu(editor, { type: "pageLink", props: { pageId: child.id } } as any);
          app.navigate(child.id);
        },
      },
      {
        title: t("Database - inline"), subtext: t("Table"), group: t("Advanced"), aliases: ["database", "base", "db", "table", "tableau", "kanban"],
        icon: <Table2 size={18} />,
        onItemClick: async () => {
          const db = await app.createPage({ parent_id: page.id, kind: "database", inline: 1, title: "",
            title_name: t("Name"), view_name: t("Table") }, false);
          insertOrUpdateBlockForSlashMenu(editor, { type: "database", props: { pageId: db.id } } as any);
        },
      },
      {
        title: t("Database"), subtext: t("Page"), group: t("Advanced"), aliases: ["database", "base", "db", "full"],
        icon: <Database size={18} />,
        onItemClick: async () => {
          const db = await app.createPage({ parent_id: page.id, kind: "database", title: "", title_name: t("Name"), view_name: t("Table") }, false);
          insertOrUpdateBlockForSlashMenu(editor, { type: "pageLink", props: { pageId: db.id } } as any);
          app.navigate(db.id);
        },
      },
      {
        title: t("Callout"), group: t("Basic blocks"), aliases: ["callout", "encadre", "encadré", "note", "info", "alert"],
        icon: <MessageSquareQuote size={18} />,
        onItemClick: () => insertOrUpdateBlockForSlashMenu(editor, { type: "callout" } as any),
      },
      {
        title: t("Formula"), group: t("Advanced"), aliases: ["math", "latex", "equation", "formule", "katex", "tex"],
        icon: <SquareFunction size={18} />,
        onItemClick: () => insertOrUpdateBlockForSlashMenu(editor, { type: "math" } as any),
      },
      {
        title: t("Inline formula"), group: t("Advanced"), aliases: ["math", "latex", "inline", "formule", "$"],
        icon: <Sigma size={18} />,
        onItemClick: () => editor.insertInlineContent([{ type: "inlineMath", props: { latex: "x^2" } } as any, " "]),
      },
      {
        title: t("Mention a page"), group: t("Basic blocks"), aliases: ["link", "lien", "mention", "@", "[["],
        icon: <Link2 size={18} />,
        onItemClick: () => editor.insertInlineContent("@"),
      },
      {
        title: t("Table of contents"), group: t("Advanced"), aliases: ["toc", "sommaire", "table des matieres", "contents"],
        icon: <ListTree size={18} />,
        onItemClick: () => insertOrUpdateBlockForSlashMenu(editor, { type: "toc" } as any),
      },
      {
        title: t("Diagram"), group: t("Advanced"), aliases: ["diagram", "diagramme", "schema", "schéma", "mermaid", "flowchart", "organigramme", "roadmap"],
        icon: <Workflow size={18} />,
        onItemClick: () => insertOrUpdateBlockForSlashMenu(editor, { type: "diagram" } as any),
      },
      {
        title: t("Whiteboard"), group: t("Advanced"), aliases: ["whiteboard", "tableau blanc", "excalidraw", "dessin", "draw", "schema", "schéma"],
        icon: <PenTool size={18} />,
        onItemClick: () => insertOrUpdateBlockForSlashMenu(editor, { type: "whiteboard" } as any),
      },
      {
        title: t("Embed"), group: t("Media"), aliases: ["embed", "iframe", "youtube", "integration", "intégration", "maps", "pdf"],
        icon: <AppWindow size={18} />,
        onItemClick: () => insertOrUpdateBlockForSlashMenu(editor, { type: "embed" } as any),
      },
    ];
    // "Ask AI" first, in its own group, like Notion
    const aiItems: any[] = aiOn ? [{
      title: t("Ask {name}").replace("{name}", aiName()), subtext: t("Write, edit, summarize…"), group: t("AI"),
      aliases: ["ai", "ia", "assistant", "hermes", aiName().toLowerCase()],
      icon: <Sparkles size={18} />,
      onItemClick: () => setTimeout(() => openAI("here"), 0),
    }] : [];
    const chatItems: any[] = aiAvailable ? [{
      title: t("Chat"), subtext: t("Ask questions about this page"), group: t("AI"),
      aliases: ["chat", "chatbot", "discuter", "question"],
      icon: <MessageCircle size={18} />,
      onItemClick: () => setTimeout(() => setChat(true), 0),
    }] : [];
    const defaults = getDefaultReactSlashMenuItems(editor);
    return filterSuggestionItems([...aiItems, ...chatItems, ...combineByGroup(defaults, getMultiColumnSlashMenuItems(editor), custom as any)] as any, query) as any;
  }, [editor, page.id, app, aiOn, aiAvailable, openAI]);

  const mentionItems = useMemo(() => async (query: string): Promise<DefaultReactSuggestionItem[]> => {
    const q = query.toLowerCase();
    const pages = app.tree.filter((p) => p.id !== page.id && !p.is_template && (p.title || "").toLowerCase().includes(q)).slice(0, 12);
    const items: any[] = pages.map((p) => ({
      title: p.title || t("Untitled"), icon: <span className="cn-sugg-ic">{p.icon || "📄"}</span>,
      subtext: app.byId.get(p.parent_id || "")?.title || "",
      onItemClick: () => editor.insertInlineContent([{ type: "pageMention", props: { pageId: p.id, title: p.title } } as any, " "]),
    }));
    if (query.trim()) {
      items.push({
        title: `${t("New page")} « ${query} »`, icon: <Plus size={16} />,
        onItemClick: async () => {
          const np = await app.createPage({ parent_id: page.id, title: query.trim() }, false);
          editor.insertInlineContent([{ type: "pageMention", props: { pageId: np.id, title: np.title } } as any, " "]);
        },
      });
    }
    return items;
  }, [editor, app.tree, page.id]);

  return (
    <div ref={host} className={`cn-editor ${editable ? "edit" : "read"}`}>
      <BlockSelectLayer rects={bsel.rects} box={bsel.box} />
      {editable && <DocsToolbar editor={editor} pageId={page.id} slot={toolbarSlot} onAI={aiOn ? () => openAI("page") : undefined} onChat={aiAvailable ? () => setChat((c) => !c) : undefined}
        onSpell={spell ? () => (gram.open ? gram.setOpen(false) : spell()) : undefined} />}
      <BlockNoteView editor={editor} editable={editable && ready} theme={theme} onChange={() => emitBlocks()}
        slashMenu={false} formattingToolbar={!app.mobile && !aiOn} sideMenu={editable && !app.mobile} emojiPicker>
        {aiOn && !app.mobile && (
          <FormattingToolbarController formattingToolbar={() => (
            <FormattingToolbar>
              <AIToolbarButton key="ai" onClick={openAI} />
              {...getFormattingToolbarItems()}
            </FormattingToolbar>
          )} />
        )}
        <SuggestionMenuController triggerCharacter="/" getItems={slashItems} />
        <SuggestionMenuController triggerCharacter="@" getItems={mentionItems} />
      </BlockNoteView>
      {aiAvailable && !editable && app.mobile && (
        <button type="button" aria-label={t("Ask AI")} title={t("Ask AI")}
          className="cn-btn cn-ai-fab" style={{ position: "fixed", right: 16, zIndex: 30, display: "flex", alignItems: "center", gap: 6, borderRadius: 999, boxShadow: "0 2px 10px rgba(0,0,0,.18)" }}
          onClick={() => {
            sessionStorage.setItem("carnet:ai-open", page.id);
            window.dispatchEvent(new CustomEvent("carnet:mode", { detail: "edit" }));   // App.tsx switches to edit mode
          }}>
          <Sparkles size={18} /><span className="cn-ai-fab-tx">{t("Ask AI")}</span>
        </button>
      )}
      {aiAvailable && !editable && app.mobile && !chat && (
        <button type="button" aria-label={t("Chat")} title={t("Chat")}
          className="cn-btn cn-ai-fab cn-chat-fab" style={{ position: "fixed", right: 16, zIndex: 30, display: "flex", alignItems: "center", gap: 6, borderRadius: 999, boxShadow: "0 2px 10px rgba(0,0,0,.18)" }}
          onClick={() => setChat(true)}>
          <MessageCircle size={18} /><span className="cn-ai-fab-tx">{t("Chat")}</span>
        </button>
      )}
      {pageMenu && <PageMenu page={page} anchor={pageMenu} onClose={() => setPageMenu(null)} />}
      {selMenu && <SelectionMenu editor={editor} at={selMenu} onAI={aiOn ? openAI : undefined} onSpell={spell} onClose={() => setSelMenu(null)} />}
      {multiMenu && <BlocksMenu editor={editor} sel={bsel} at={multiMenu} onAI={aiOn ? openAI : undefined} onSpell={spell} onClose={() => setMultiMenu(null)} />}
      {blockMenu && <BlockMenu editor={editor} blockId={blockMenu.id} at={blockMenu.at} onAI={aiOn ? openAI : undefined} onSpell={spell} onClose={() => setBlockMenu(null)} />}
      {gramMenu && <GrammarMenu g={gram} issue={gramMenu.issue} at={gramMenu.at} onClose={() => setGramMenu(null)} />}
      {gram.open && !chat && <GrammarPanel g={gram} readText={(i) => segText(host.current, i)} />}
      {layoutBusy && (
        <div className="cn-layout-busy" role="status">
          <Sparkles size={15} /> <span>{t("{name} is laying out the page…").replace("{name}", aiName())}</span>
          <button type="button" onClick={() => layoutBusy.abort()}>{t("Stop")}</button>
        </div>
      )}
      {outline && <Outline key={page.id} editor={editor} host={host} mobile={app.mobile} hidden={(chat && aiAvailable) || gram.open} />}
      {chat && aiAvailable && <ChatPanel key={page.id} editor={editor} pageId={page.id} canInsert={editable} onClose={() => setChat(false)} />}
      {ai && <AIMenu key={page.id} editor={editor} pageId={page.id} blockIds={ai.blockIds} hasSelection={ai.hasSelection} onClose={() => setAI(null)} />}
    </div>
  );
}
