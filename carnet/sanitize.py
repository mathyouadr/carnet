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
_HTTP = re.compile(r"^https?://", re.I)
_MAILTO = re.compile(r"^mailto:", re.I)


def safe_url(u) -> str:
    """The URL unchanged if it may be stored (http, https, mailto, or a /files/ path); "" otherwise."""
    if not isinstance(u, str):
        return ""
    v = u.strip()
    if not v or _CONTROL.search(v):
        return ""
    if _HTTP.match(v) or _MAILTO.match(v):
        return v
    if v.startswith("/files/") and "\\" not in v and ".." not in v.split("/"):
        return v
    return ""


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


def _inline(nodes) -> list:
    out: list = []
    if not isinstance(nodes, list):
        return out
    for n in nodes:
        if not isinstance(n, dict):
            continue
        t = n.get("type")
        if t == "text":
            txt = n.get("text")
            out.append({"type": "text", "text": txt if isinstance(txt, str) else "", "styles": _styles(n.get("styles"))})
        elif t == "link":
            inner = [x for x in _inline(n.get("content")) if x["type"] == "text"]
            href = safe_url(n.get("href"))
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


def _block(b: dict) -> list:
    t = b.get("type")
    if t not in BLOCK_PROPS:            # unknown block: dropped, its children move up
        return _blocks(b.get("children"))
    props = _props(b.get("props"), BLOCK_PROPS[t])
    if t in _URL_BLOCKS and "url" in props:
        props["url"] = safe_url(props["url"])
    out: dict = {"type": t, "props": props}
    if isinstance(b.get("id"), str):
        out["id"] = b["id"]
    if t in _INLINE_BLOCKS and "content" in b:
        out["content"] = _inline(b["content"])
    elif t == "table" and "content" in b:
        c = _table(b["content"])
        if c is not None:
            out["content"] = c
    out["children"] = _blocks(b.get("children"))
    return [out]


def _blocks(items) -> list:
    if items is None:
        return []
    if not isinstance(items, list):
        raise Invalid("blocks must be a list")
    out: list = []
    for b in items:
        if not isinstance(b, dict):
            raise Invalid("each block must be an object")
        out.extend(_block(b))
    return out


def clean_blocks(blocks: list) -> list:
    """A copy of `blocks` with only what Carnet's editor can produce; raises Invalid on bad structure."""
    if not isinstance(blocks, list):
        raise Invalid("blocks must be a list")
    return _blocks(blocks)
