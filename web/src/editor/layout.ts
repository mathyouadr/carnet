// "Auto layout" (page menu ⋯): the AI tells which blocks are titles, with a level and a role; this module turns the
// answer into block updates. Only the type, the level and the colour of a block change, never its text.
// Pure, tested by tests/layout.test.ts.

export type LayoutRole = "chapter" | "section" | "subsection" | "definition" | "theorem" | "example" | "method" | "remark" | "exercise";
export type LayoutTitle = { id: string; level: 1 | 2 | 3 | 4; role: LayoutRole };
export type LayoutBlock = { id: string; type: string; level?: number; bold?: boolean; num?: number; text: string };
export type LayoutUpdate = { id: string; before: { type: string; props: any; content: any }; after: { type: string; props: any; content: any } };

/** Colour of each role (BlockNote text colours). "default" = the theme's text colour. */
// Vivid shades for these names on headings: styles.css ("auto layout colours").
export const ROLE_COLORS: Record<LayoutRole, string> = {
  chapter: "red",
  section: "blue",
  subsection: "purple",
  definition: "green",
  theorem: "pink",
  example: "orange",
  method: "yellow",
  remark: "brown",
  exercise: "gray",
};

const ROLES = new Set(Object.keys(ROLE_COLORS));
// blocks that can become a heading: their inline content is kept as is
const CAN_BE_TITLE = new Set(["paragraph", "heading", "bulletListItem", "numberedListItem", "toggleListItem"]);
const MAX_TITLE_CHARS = 160;

function inlineText(content: any): string {
  if (!Array.isArray(content)) return "";
  return content.map((c: any) => {
    if (c?.type === "text") return c.text || "";
    if (c?.type === "link") return inlineText(c.content);
    if (c?.type === "pageMention") return c.props?.title || "";
    return "";
  }).join("");
}

function allBold(content: any): boolean {
  const parts: any[] = [];
  const walk = (cs: any[]) => cs.forEach((c) => (c?.type === "link" ? walk(c.content || []) : parts.push(c)));
  walk(Array.isArray(content) ? content : []);
  return parts.length > 0 && parts.every((c) => c?.type === "text" && (c.styles?.bold || !(c.text || "").trim()));
}

/** What the model reads: every block with text, in document order (children of toggles and columns included). */
export function collectBlocks(blocks: any[]): LayoutBlock[] {
  const out: LayoutBlock[] = [];
  const visit = (bs: any[]) => {
    let num = 0;                                          // number shown by a numbered list item (as BlockNote counts)
    for (const b of bs || []) {
      if (!b?.id) continue;
      num = b.type === "numberedListItem" ? (num && !b.props?.start ? num + 1 : Number(b.props?.start) || 1) : 0;
      if (Array.isArray(b.content)) {
        const text = inlineText(b.content).replace(/\s+/g, " ").trim();
        if (text) {
          const item: LayoutBlock = { id: b.id, type: b.type, text: num ? `${num}) ${text}` : text };
          if (num) item.num = num;
          if (b.type === "heading") item.level = Number(b.props?.level) || 1;
          if (allBold(b.content)) item.bold = true;
          out.push(item);
        }
      }
      if (b.type !== "table") visit(b.children || []);
    }
  };
  visit(blocks);
  return out;
}

/** The titles of the model's answer: JSON (fenced or with chatter around it is tolerated), unknown ids and roles dropped. */
export function parseLayout(answer: string, ids: Set<string>): LayoutTitle[] {
  const start = answer.indexOf("{"), end = answer.lastIndexOf("}");
  if (start < 0 || end <= start) throw new Error("malformed");
  let data: any;
  try { data = JSON.parse(answer.slice(start, end + 1)); } catch { throw new Error("malformed"); }
  const list = Array.isArray(data?.titles) ? data.titles : null;
  if (!list) throw new Error("malformed");
  const seen = new Set<string>();
  const out: LayoutTitle[] = [];
  for (const t of list) {
    const id = String(t?.id ?? "");
    if (!ids.has(id) || seen.has(id)) continue;
    const role = ROLES.has(t?.role) ? (t.role as LayoutRole) : "subsection";
    const level = Math.min(Math.max(Math.round(Number(t?.level) || 3), 1), 4) as 1 | 2 | 3 | 4;
    seen.add(id);
    out.push({ id, level, role });
  }
  return out;
}

/** Bold removed (a heading is already bold): "**Définition**" would otherwise stay in bold inside an H3. */
function unbold(content: any[]): any[] {
  return content.map((c: any) => {
    if (c?.type === "text" && c.styles?.bold) {
      const { bold, ...styles } = c.styles;
      return { ...c, styles };
    }
    if (c?.type === "link") return { ...c, content: unbold(c.content || []) };
    return c;
  });
}

/** Block updates for `titles`; blocks already right are left out. `find(id)` gives the current block, `nums` the
 * number of numbered list items (collectBlocks), kept in the title text: "1) Les protocoles…". */
export function planLayout(titles: LayoutTitle[], find: (id: string) => any, nums: Map<string, number> = new Map()): LayoutUpdate[] {
  const out: LayoutUpdate[] = [];
  for (const t of titles) {
    const b = find(t.id);
    if (!b || !CAN_BE_TITLE.has(b.type) || !Array.isArray(b.content)) continue;
    const text = inlineText(b.content).replace(/\s+/g, " ").trim();
    if (!text || (b.type !== "heading" && text.length > MAX_TITLE_CHARS)) continue;
    const color = ROLE_COLORS[t.role];
    let content = unbold(b.content);
    const n = b.type === "numberedListItem" ? nums.get(b.id) : undefined;
    if (n) content = [{ type: "text", text: `${n}) `, styles: {} }, ...content];
    // only props a heading knows (a list item's "start" or "checked" would be refused by the editor)
    const keep: any = {};
    for (const k of ["textAlignment", "backgroundColor", ...(b.type === "heading" ? ["isToggleable"] : [])])
      if (b.props && k in b.props) keep[k] = b.props[k];
    const props = { ...keep, level: t.level, textColor: color };
    if (b.type === "heading" && Number(b.props?.level || 1) === t.level && (b.props?.textColor || "default") === color
        && JSON.stringify(content) === JSON.stringify(b.content)) continue;
    out.push({
      id: b.id,
      before: { type: b.type, props: b.props || {}, content: b.content },
      after: { type: "heading", props, content },
    });
  }
  return out;
}
