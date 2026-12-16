"""Server-side allowlist for page content written by guests and live co-editing.

Mirrors the browser's own rules (web/src/safe.ts, web/src/editor/sanitize.ts) so that anything Carnet's
editor produces survives, and anything else (unknown block types, unknown props, script-capable URLs)
is dropped before it is stored.
"""

from __future__ import annotations

import re

from .store import Invalid

_BASE = frozenset({"backgroundColor", "textColor", "textAlignment"})
_MEDIA = frozenset({"backgroundColor", "textAlignment", "name", "url", "caption", "showPreview", "previewWidth"})

# Block type -> props Carnet's editor may carry (BlockNote 0.57 defaults, xl-multi-column, and
# web/src/editor/schema.tsx + Diagram.tsx + Whiteboard.tsx). Inline types are listed too.
BLOCK_PROPS: dict[str, set[str]] = {
    "paragraph": set(_BASE),
    "heading": set(_BASE) | {"level", "isToggleable"},
    "quote": set(_BASE),
    "bulletListItem": set(_BASE),
    "numberedListItem": set(_BASE) | {"start"},
    "checkListItem": set(_BASE) | {"checked"},
    "toggleListItem": set(_BASE),
    "codeBlock": {"language"},
    "table": set(_BASE),
    "image": set(_MEDIA),
    "video": set(_MEDIA),
    "audio": set(_MEDIA),
    "file": set(_MEDIA),
    "divider": set(),
    "column": {"width"},
    "columnList": set(),
    "math": {"latex"},
    "callout": set(_BASE) | {"emoji", "color"},
    "pageLink": {"pageId"},
    "database": {"pageId", "viewId"},
    "embed": {"url", "height"},
    "toc": set(),
    "diagram": {"code"},
    "whiteboard": {"data"},
    "pageMention": {"pageId", "title"},
    "inlineMath": {"latex"},
}

# Block types whose `content` is an inline-content list.
_INLINE_BLOCKS = frozenset({"paragraph", "heading", "quote", "bulletListItem", "numberedListItem", "checkListItem",
                            "toggleListItem", "codeBlock", "callout"})
_URL_BLOCKS = frozenset({"image", "video", "audio", "file", "embed"})
_MARKS = frozenset({"bold", "italic", "underline", "strike", "code"})
_COLORS = frozenset({"textColor", "backgroundColor"})
_CELL_PROPS = frozenset({"backgroundColor", "textColor", "textAlignment", "colspan", "rowspan"})
_TABLE_KEYS = frozenset({"type", "columnWidths", "headerRows", "headerCols", "rows"})

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
MAX_DEPTH = 64                                           # block nesting limit (guards recursion)
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.I)      # what safe.ts calls a scheme
_LINK_OK = re.compile(r"^(https?|mailto|tel):", re.I)   # safe.ts LINK_OK
_HTTP = re.compile(r"^https?://", re.I)                  # safe.ts safeEmbed (web part)
_EMBED_FILE = re.compile(r"^/files/[a-z0-9]+/")          # safe.ts safeEmbed (file part)
_MEDIA_FILE = re.compile(r"^/files/[A-Za-z0-9_-]+/")


def _trimmed(u):
    """The value without surrounding whitespace, or None if it is not a usable string."""
    if not isinstance(u, str):
        return None
    v = u.strip()
    if not v or _CONTROL.search(v):
        return None
    return v


def safe_href(u) -> str:
    """A link target, following safe.ts safeHref: a scheme must be http, https, mailto or tel.
    Schemeless values (bare "site.fr", "pic.png", "/files/…") are kept unchanged: the web resolves them.
    Returns the value as stored, or "" when refused."""
    v = _trimmed(u)
    if v is None:
        return ""
    if _SCHEME.match(v) and not _LINK_OK.match(v):
        return ""
    return u


def safe_url(u, embed: bool = False) -> str:
    """A media or file URL (image, video, audio, file), or an embed URL when `embed` (safeEmbed rules).
    http(s) and /files/<id>/… are kept, schemeless relative paths too (Markdown imports), any other scheme
    is refused. Returns the value as stored, or "" when refused."""
    v = _trimmed(u)
    if v is None:
        return ""
    if _HTTP.match(v):
        return u
    if v.startswith("/files/"):
        rx = _EMBED_FILE if embed else _MEDIA_FILE
        return u if rx.match(v) and ".." not in v.split("/") else ""
    if embed:                                  # embeds load iframes: web or Carnet files only
        return ""
    if _SCHEME.match(v) or v.startswith("//") or "\\" in v:
        return ""
    return u


def _props(p, allowed) -> dict:
    if not isinstance(p, dict):
        return {}
    return {k: v for k, v in p.items() if k in allowed}


def _styles(s) -> dict:
    if not isinstance(s, dict):
        return {}
    if s.get("code") is True:           # BlockNote's code mark excludes every other mark
        return {"code": True}
    out = {k: True for k in _MARKS if s.get(k) is True}
    out.update({k: s[k] for k in _COLORS if isinstance(s.get(k), str)})
    return out


def _text_node(n: dict) -> dict:
    txt = n.get("text")
    return {"type": "text", "text": txt if isinstance(txt, str) else "", "styles": _styles(n.get("styles"))}


def _inline(nodes) -> list:
    out: list = []
    if not isinstance(nodes, list):
        return out
    for n in nodes:
        if not isinstance(n, dict):
            continue
        t = n.get("type")
        if not isinstance(t, str):
            continue
        if t == "text":
            out.append(_text_node(n))
        elif t == "link":
            src = n.get("content") if isinstance(n.get("content"), list) else []
            inner = [_text_node(x) for x in src if isinstance(x, dict) and x.get("type") == "text"]
            href = safe_href(n.get("href"))
            if href:
                out.append({"type": "link", "href": href, "content": inner or [{"type": "text", "text": href, "styles": {}}]})
            else:                       # a refused link keeps its text
                out.extend(inner)
        elif t in ("pageMention", "inlineMath"):
            out.append({"type": t, "props": _props(n.get("props"), BLOCK_PROPS[t])})
    return out


def _table(c):
    if not isinstance(c, dict) or c.get("type") != "tableContent":
        return None
    rows = c.get("rows", [])
    if not isinstance(rows, list):
        raise Invalid("table rows must be a list")
    out_rows = []
    for r in rows:
        if not isinstance(r, dict):
            raise Invalid("table row must be an object")
        cells = r.get("cells", [])
        if not isinstance(cells, list):
            raise Invalid("table cells must be a list")
        out_cells = []
        for cell in cells:
            if isinstance(cell, list):
                out_cells.append(_inline(cell))
            elif isinstance(cell, dict):
                nc = {"type": "tableCell", "content": _inline(cell.get("content"))}
                if isinstance(cell.get("props"), dict):
                    nc["props"] = _props(cell["props"], _CELL_PROPS)
                out_cells.append(nc)
        out_rows.append({"cells": out_cells})
    out = {k: v for k, v in c.items() if k in _TABLE_KEYS}
    out["type"] = "tableContent"
    out["rows"] = out_rows
    return out


def _block(b: dict, depth: int) -> list:
    t = b.get("type")
    if not isinstance(t, str) or t not in BLOCK_PROPS:   # unknown block: dropped, its children move up
        return _blocks(b.get("children"), depth + 1)
    props = _props(b.get("props"), BLOCK_PROPS[t])
    if t in _URL_BLOCKS and "url" in props:
        props["url"] = safe_url(props["url"], embed=(t == "embed"))
    out: dict = {"type": t, "props": props}
    if isinstance(b.get("id"), str):
        out["id"] = b["id"]
    if t in _INLINE_BLOCKS and "content" in b:
        out["content"] = _inline(b["content"])
    elif t == "table" and "content" in b:
        c = _table(b["content"])
        if c is not None:
            out["content"] = c
    out["children"] = _blocks(b.get("children"), depth + 1)
    return [out]


def _blocks(items, depth: int = 0) -> list:
    if depth > MAX_DEPTH:
        raise Invalid("blocks nested too deeply")
    if items is None:
        return []
    if not isinstance(items, list):
        raise Invalid("blocks must be a list")
    out: list = []
    for b in items:
        if not isinstance(b, dict):
            raise Invalid("each block must be an object")
        out.extend(_block(b, depth))
    return out


def blank_content(blocks) -> bool:
    """True when the document holds nothing but empty paragraphs (or no blocks): what a wiped live session saves."""
    def has_text(x):
        if isinstance(x, list):
            return any(has_text(i) for i in x)
        if isinstance(x, dict):
            return bool(x.get("text")) or has_text(x.get("content")) or has_text(x.get("children"))
        return isinstance(x, str) and x != ""
    if not isinstance(blocks, list):
        return False
    return all(isinstance(b, dict) and b.get("type") == "paragraph" and not has_text(b) for b in blocks)


def clean_blocks(blocks: list) -> list:
    """A copy of `blocks` with only what Carnet's editor can produce; raises Invalid on bad structure."""
    if not isinstance(blocks, list):
        raise Invalid("blocks must be a list")
    return _blocks(blocks, 0)

