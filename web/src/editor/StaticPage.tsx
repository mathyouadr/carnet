// A light, read-only rendering of a page's blocks, shown while the live session connects.
//
// Opening a page used to build two full BlockNote editors: a read-only one from the page JSON (so the page is not
// blank while the live session connects), then the live one bound to the Yjs session (BlockNote binds Yjs at
// creation, so the first editor cannot be reused). The first one cost almost as much as the second: code
// highlighting, KaTeX, inline databases loaded and drawn. This renders the same DOM structure and classes as
// BlockNote's own (so the same CSS applies and the switch does not jump), with plain React and no editor.
// Heavy blocks (inline databases, diagrams, whiteboards, embeds) are placeholders: the editor draws them.
import { Fragment, useMemo, type ReactNode } from "react";
import type React from "react";
import { FileText, Table2 } from "lucide-react";
import { useApp } from "../app/store";
import { useTheme } from "../app/theme";
import { t } from "../i18n";
import { fileUrl } from "../api";
import { safeFileUrl, safeHref, clampHeight } from "../safe";
import { readJSON, writeJSON } from "../storage";
import { renderTex } from "./schema";
import { sanitize } from "./sanitize";

type Block = { id?: string; type: string; props?: Record<string, any>; content?: any; children?: Block[] };

const def = (v: any, d: any) => v !== undefined && v !== null && v !== d;

// Blocks the preview does not draw (inline databases, diagrams…) take the height the editor last gave them, so the
// switch to the editor does not move the page. Kept per block id in localStorage, bounded.
const HEIGHTS_KEY = "carnet:blockHeights";
const HEIGHTS_MAX = 400;
export const HEAVY = new Set(["database", "diagram", "whiteboard", "embed", "file", "video", "audio", "toc"]);
/** The stored heights: an object of block id to a height in px. Anything else in it is dropped. */
export function validHeights(v: unknown): Record<string, number> | undefined {
  if (!v || typeof v !== "object" || Array.isArray(v)) return undefined;
  const out: Record<string, number> = {};
  for (const [k, h] of Object.entries(v as Record<string, unknown>)) {
    if (typeof h === "number" && Number.isFinite(h) && h > 0 && h <= 5000) out[k] = Math.round(h);
  }
  return out;
}
function readHeights(): Record<string, number> {
  return readJSON<Record<string, number>>(HEIGHTS_KEY, {}, validHeights);
}
/** Records the drawn height of the heavy blocks under `root` (called by the editor once its content has settled). */
export function rememberHeights(root: HTMLElement | null): void {
  if (!root) return;
  const seen: Record<string, number> = {};
  root.querySelectorAll<HTMLElement>(".bn-block[data-id]").forEach((b) => {
    const c = b.querySelector<HTMLElement>(":scope > .bn-block-content, :scope > .react-renderer > .bn-block-content");
    if (!c || !HEAVY.has(c.dataset.contentType || "")) return;
    const h = Math.round(c.getBoundingClientRect().height);
    if (h > 0) seen[b.dataset.id!] = h;
  });
  if (!Object.keys(seen).length) return;
  const all = { ...readHeights() };
  for (const k of Object.keys(seen)) delete all[k];
  const merged = Object.entries({ ...all, ...seen });     // the newest last: the oldest go first past the cap
  writeJSON(HEIGHTS_KEY, Object.fromEntries(merged.slice(-HEIGHTS_MAX)));
}

/** BlockNote's data attributes for the default props, only when not default (as BlockNote does). */
function propAttrs(p: Record<string, any> = {}): Record<string, string> {
  const a: Record<string, string> = {};
  if (def(p.textColor, "default")) a["data-text-color"] = String(p.textColor);
  if (def(p.backgroundColor, "default")) a["data-background-color"] = String(p.backgroundColor);
  if (def(p.textAlignment, "left")) a["data-text-alignment"] = String(p.textAlignment);
  return a;
}

function Inline({ items }: { items: any[] }) {
  const { byId } = useApp();
  return <>{(items || []).map((c, i) => <InlineItem key={i} c={c} byId={byId} />)}</>;
}

function InlineItem({ c, byId }: { c: any; byId: Map<string, any> }): ReactNode {
  if (!c || typeof c !== "object") return null;
  if (c.type === "link") return <a href={safeHref(c.href) ?? undefined} target="_blank" rel="noopener noreferrer nofollow">{(c.content || []).map((x: any, i: number) => <InlineItem key={i} c={x} byId={byId} />)}</a>;
  if (c.type === "inlineMath") {
    const latex = String(c.props?.latex || "");
    const out = renderTex(latex, false);
    return <span className="cn-imath">{latex && !out.error ? <span dangerouslySetInnerHTML={{ __html: out.html }} /> : <span className="cn-muted">{latex || "∑"}</span>}</span>;
  }
  if (c.type === "pageMention") {
    const p = byId.get(String(c.props?.pageId || ""));
    return (
      <a className={`cn-mention ${p ? "" : "gone"}`} href={p ? `p/${p.id}` : undefined} data-open={p?.id}>
        <span className="ic">{p?.icon || <FileText size={13} />}</span>
        <span className="tx">{p ? p.title || t("Untitled") : c.props?.title || t("Page not found")}</span>
      </a>
    );
  }
  if (c.type !== "text") return null;
  const s = c.styles || {};
  let n: ReactNode = c.text;
  if (s.code) n = <code>{n}</code>;
  if (s.bold) n = <strong>{n}</strong>;
  if (s.italic) n = <em>{n}</em>;
  if (s.underline) n = <u>{n}</u>;
  if (s.strike) n = <s>{n}</s>;
  if (s.textColor) n = <span data-style-type="textColor" data-value={s.textColor}>{n}</span>;
  if (s.backgroundColor) n = <span data-style-type="backgroundColor" data-value={s.backgroundColor}>{n}</span>;
  return n;
}

const plain = (items: any) => (Array.isArray(items) ? items.map((c) => (c?.type === "text" ? c.text : "")).join("") : "");

function Cell({ cell, head }: { cell: any; head: boolean }) {
  const content = Array.isArray(cell) ? cell : cell?.content || [];
  const p = (!Array.isArray(cell) && cell?.props) || {};
  const Tag = head ? "th" : "td";
  return <Tag colSpan={p.colspan || 1} rowSpan={p.rowspan || 1} {...propAttrs(p)}><p><Inline items={content} /></p></Tag>;
}

/** The block's content element (what BlockNote puts in .bn-block-content), or null for a placeholder. */
function Content({ b, index, heights }: { b: Block; index?: number; heights: Record<string, number> }) {
  const { byId } = useApp();
  const p = b.props || {};
  const inline = Array.isArray(b.content) ? b.content : [];
  const base = { className: "bn-block-content", "data-content-type": b.type, ...propAttrs(p) } as any;
  switch (b.type) {
    case "paragraph": return <div {...base}><p className="bn-inline-content">{inline.length ? <Inline items={inline} /> : <br className="ProseMirror-trailingBreak" />}</p></div>;
    case "heading": {
      const lv = Math.min(6, Math.max(1, Number(p.level) || 1));
      const H = `h${lv}` as any;
      return <div {...base} {...(lv !== 1 ? { "data-level": String(lv) } : {})}><H className="bn-inline-content"><Inline items={inline} /></H></div>;
    }
    case "bulletListItem": return <div {...base}><p className="bn-inline-content"><Inline items={inline} /></p></div>;
    case "numberedListItem": return <div {...base} data-index={String(index || 1)}><p className="bn-inline-content"><Inline items={inline} /></p></div>;
    case "checkListItem":
      return <div {...base} {...(p.checked ? { "data-checked": "true" } : {})}>
        <div><input type="checkbox" checked={!!p.checked} readOnly disabled /></div>
        <p className="bn-inline-content"><Inline items={inline} /></p></div>;
    case "toggleListItem": return <div {...base}><p className="bn-inline-content"><Inline items={inline} /></p></div>;
    case "quote": return <div {...base}><blockquote className="bn-inline-content"><Inline items={inline} /></blockquote></div>;
    case "divider": return <div {...base}><hr /></div>;
    case "codeBlock": return <div {...base} data-language={p.language || "text"}>
      <div contentEditable={false}><select disabled value="l" onChange={() => undefined}><option value="l">{p.language || "text"}</option></select></div><pre><code className="bn-inline-content">{plain(inline)}{plain(inline).endsWith("\n") && <br className="ProseMirror-trailingBreak" />}</code></pre></div>;
    case "table": {
      const tc = b.content || {};
      const rows: any[] = tc.rows || [];
      const heads = Number(tc.headerRows) || 0;
      const widths: (number | null)[] = tc.columnWidths || (rows[0]?.cells || []).map(() => null);
      const minW = widths.reduce((a: number, w) => a + (w || 120), 0);
      const fixed = widths.every((w) => w);
      return <div {...base}><div className="tableWrapper"><div className="tableWrapper-inner">
        <table style={{ ["--default-cell-min-width" as any]: "120px", ...(fixed ? { width: minW } : { minWidth: minW }) }}>
        <colgroup>{widths.map((w, i) => <col key={i} style={w ? { width: w } : undefined} />)}</colgroup><tbody>
        {rows.map((r, i) => <tr key={i}>{(r.cells || []).map((c: any, j: number) => <Cell key={j} cell={c} head={i < heads} />)}</tr>)}
      </tbody></table></div></div></div>;
    }
    case "callout":
      return <div className="react-renderer node-callout bn-react-node-view-renderer">
        <div {...base} data-emoji={p.emoji} data-color={p.color || "gray"}>
          <div className={`cn-callout bg-${p.color || "gray"}`}>
            <button type="button" className="cn-callout-emoji" tabIndex={-1}>{p.emoji || "💡"}</button>
            <div className="bn-inline-content inline-content cn-callout-text"><Inline items={inline} /></div>
          </div></div></div>;
    case "math": {
      const latex = String(p.latex || "");
      const out = renderTex(latex, true);
      return <div className="react-renderer node-math bn-react-node-view-renderer"><div {...base}>
        <div className="cn-math">{latex ? (out.error ? <span className="cn-err">{out.error}</span> : <span dangerouslySetInnerHTML={{ __html: out.html }} />) : null}</div>
      </div></div>;
    }
    case "pageLink": {
      const pg = byId.get(String(p.pageId || ""));
      return <div className="react-renderer node-pageLink bn-react-node-view-renderer"><div {...base}>
        <div className="cn-pagelink" data-open={pg?.id}><span className="ic">{pg?.icon || (pg?.kind === "database" ? <Table2 size={18} /> : <FileText size={18} />)}</span>
          <span className={`tx ${pg ? "" : "gone"}`}>{pg ? pg.title || t("Untitled") : t("Page not found")}</span></div>
      </div></div>;
    }
    case "image":
      return p.url ? <div {...base}><div className="bn-file-block-content-wrapper" style={{ width: p.previewWidth ? `${p.previewWidth}px` : undefined }}>
        <img className="bn-visual-media" src={fileUrl(String(p.url))} alt={p.caption || p.name || ""} loading="lazy" style={{ maxWidth: "100%" }} />
      </div></div> : null;
    default: {
      // inline databases, diagrams, whiteboards, embeds, files…: a reserved space, drawn by the editor
      const h = (b.id && heights[b.id]) || (b.type === "database" ? 220 : b.type === "diagram" || b.type === "whiteboard" ? 260 : b.type === "embed" ? clampHeight(p.height, 420) : 48);
      return <div {...base} style={{ height: h, boxSizing: "border-box" }}><div className="cn-preview-ph" style={{ height: "100%" }} /></div>;
    }
  }
}

function Blocks({ blocks, heights }: { blocks: Block[]; heights: Record<string, number> }) {
  let n = 0;
  return (
    <div className="bn-block-group" data-node-type="blockGroup">
      {blocks.map((b, i) => {
        if (b.type === "numberedListItem") n = i > 0 && blocks[i - 1].type === "numberedListItem" ? n + 1 : Number(b.props?.start) || 1;
        return <BlockOuter key={b.id || i} b={b} index={n} heights={heights} />;
      })}
    </div>
  );
}

function BlockOuter({ b, index, heights }: { b: Block; index: number; heights: Record<string, number> }) {
  if (b.type === "columnList") {
    return <div className="bn-block-column-list" data-node-type="columnList" style={{ display: "flex", flexDirection: "row" }}>
      {(b.children || []).map((col, i) => (
        <div key={col.id || i} className="bn-block-column" data-node-type="column" style={{ flexGrow: Number(col.props?.width) || 1, flexBasis: 0, minWidth: 0 }}>
          {(col.children || []).map((c, j) => <BlockOuter key={c.id || j} b={c} index={1} heights={heights} />)}
        </div>
      ))}
    </div>;
  }
  const kids = b.type === "toggleListItem" ? [] : b.children || [];   // a toggle starts closed
  return (
    <div className="bn-block-outer" data-node-type="blockOuter" data-id={b.id}>
      <div className="bn-block" data-node-type="blockContainer" data-id={b.id}>
        <Content b={b} index={index} heights={heights} />
        {kids.length > 0 && <Blocks blocks={kids} heights={heights} />}
      </div>
    </div>
  );
}

/** The page's blocks, read-only, with BlockNote's structure. */
export function StaticPage({ content, strict }: { content: any[]; strict?: boolean }) {
  const theme = useTheme();
  const { open } = useApp();
  // a page link or mention opens in the app, as in the editor (no full page load)
  const onClick = (e: React.MouseEvent) => {
    const a = (e.target as HTMLElement).closest("[data-open]") as HTMLElement | null;
    if (a) { e.preventDefault(); open(a.dataset.open!, e); }
  };
  const blocks = useMemo(() => sanitize(content || [], strict) as Block[], [content, strict]);
  const heights = useMemo(readHeights, []);
  return (
    <div className="cn-editor read cn-static" aria-busy="true" onClick={onClick}>
      <div className={`bn-root bn-container bn-mantine ${theme === "dark" ? "dark" : ""}`} data-color-scheme={theme}>
        <div className="tiptap ProseMirror bn-editor bn-default-styles">
          {blocks.length ? <Blocks blocks={blocks} heights={heights} /> : <Fragment />}
        </div>
      </div>
    </div>
  );
}
