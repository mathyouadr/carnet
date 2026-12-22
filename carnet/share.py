"""The share entry: the only listener meant for the Internet, so its router is an allowlist.

Anything that is not a route below answers 404. A guest reaches a page only through a share link whose page is
the shared page or one of its descendants: every guest route starts with ``ShareAPI.guard``. Writes run through
the owner's own ``Handler._api_out`` (page lock, collab rules, scope closing); guest content is cleaned on the way
in, and each page is narrowed to the tree on the way out (``ShareAPI.view``).
"""
from __future__ import annotations

import html
import json
import logging
import re
import secrets
import threading
import time
import urllib.parse
from http import HTTPStatus

from . import __version__
from . import grammar
from . import markdown as md
from . import server as srv
from .api import dumps
from .sanitize import clean_blocks, safe_href
from .store import Invalid, _loads

log = logging.getLogger("carnet")
MB = 1024 * 1024
MAX_GUEST_JSON = 8 * MB                       # a guest's JSON body (page content included)
GUEST_GRAMMAR_MAX = 20_000                    # characters a guest may spell-check in one request
GRAMMAR_SLOTS = threading.Semaphore(2)       # guest spelling checks running at once (one shared grammar server)
PAGE_REF_TYPES = ("pageMention", "pageLink", "database")   # content nodes that point at a page by props.pageId


def _hide_in_view(view: dict, visible: set) -> dict:
    """A view of a database outside the tree, minus every reference to a property the guest can't see (a sort or
    filter on it, a grouping, a width, a hidden entry). ``__title`` and other ``__`` keys are not properties."""
    def hid(x) -> bool:
        return isinstance(x, str) and not x.startswith("__") and x not in visible
    out = dict(view)
    for key in ("filters", "sorts"):
        if isinstance(out.get(key), list):
            out[key] = [f for f in out[key] if not (isinstance(f, dict) and hid(f.get("prop")))]
    if isinstance(out.get("hidden"), list):
        out["hidden"] = [h for h in out["hidden"] if not hid(h)]
    for key in ("group_by", "date_prop", "card_cover"):
        if hid(out.get(key)):
            out.pop(key)
    if isinstance(out.get("widths"), dict):
        out["widths"] = {k: w for k, w in out["widths"].items() if not hid(k)}
    return out


def _ref_nodes(node):
    """Every content node that points at a page (see PAGE_REF_TYPES), at any depth."""
    if isinstance(node, list):
        for x in node:
            yield from _ref_nodes(x)
    elif isinstance(node, dict):
        if node.get("type") in PAGE_REF_TYPES:
            yield node
        for v in node.values():
            if isinstance(v, (list, dict)):
                yield from _ref_nodes(v)
TOKEN_RX = re.compile(r"/s/([A-Za-z0-9_-]{22})(/.*)?")
TOKEN_IN_LOG = re.compile(r"/s/[A-Za-z0-9_-]{22}")
PAGE_ROUTE = re.compile(r"/p/[a-z0-9]{4,32}")
FILE_ROUTE = re.compile(r"/files/([A-Za-z0-9]{1,64})/[^/]+")
PID = r"([a-z0-9]{4,32})"
FORCED = {"X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY"}
_FORCED = {k.lower(): k for k in FORCED}
CREATE_KEYS = ("title", "icon", "cover", "content", "parent_id", "kind", "props", "schema", "views", "options")
UPDATE_KEYS = ("title", "icon", "cover", "content", "props", "schema", "views", "options", "rev")
ROW_KEYS = ("title", "icon", "cover", "content", "props")


def redact(text) -> str:
    """Log lines never carry a share token (it is the secret in the URL)."""
    return TOKEN_IN_LOG.sub("/s/<token>", str(text))


LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def check_config(cfg) -> None:
    """At start: a share listener reachable from elsewhere with no trusted proxy set. Behind a reverse proxy, every
    guest then arrives from the proxy's address, and one guesser's lockout would cover all of them."""
    if cfg.share_host not in LOOPBACK and not cfg.share_trusted_proxy:
        log.warning("CARNET_SHARE_TRUSTED_PROXY is not set but the share listener is on %s. If a reverse proxy "
                    "sits in front of it, every guest appears at the proxy's address: set CARNET_SHARE_TRUSTED_PROXY "
                    "to that proxy's address (or 127.0.0.1 when the proxy runs on this host).", cfg.share_host)


class Refuse(Exception):
    """A guest request that is refused: the status and the message the client gets."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class RateLimiter:
    """In-memory limits of the share entry, keyed on the client address: a token bucket per address, lockout after
    failed tokens, and caps on open event streams. Every table is capped at MAX_KEYS entries (oldest first) and swept
    now and then, so memory stays bounded whatever the traffic."""

    MAX_KEYS = 10_000
    BAD_TOKENS = 10          # unknown tokens within BAD_WINDOW seconds before the lockout
    BAD_WINDOW = 600
    LOCK_FOR = 900
    SSE_PER_IP = 40          # a whole class can sit behind one school address
    SSE_PER_PAGE = 60

    def __init__(self, rate: float = 60.0, burst: int = 400, clock=time.monotonic):
        self.rate, self.burst, self.clock = rate, burst, clock
        self._lock = threading.Lock()
        self._buckets: dict[str, list[float]] = {}      # ip -> [tokens, last seen]
        self._bad: dict[str, list[float]] = {}          # ip -> times of recent unknown tokens
        self._locked: dict[str, float] = {}             # ip -> locked until
        self._sse_ip: dict[str, int] = {}
        self._sse_page: dict[str, int] = {}
        self._calls = 0

    def _cap(self, table: dict) -> None:
        while len(table) > self.MAX_KEYS:
            del table[next(iter(table))]

    def _tick(self, now: float) -> None:
        self._calls += 1
        if self._calls % 256:
            return
        for ip in [ip for ip, until in self._locked.items() if until <= now]:
            del self._locked[ip]
        for ip in [ip for ip, ts in self._bad.items() if not ts or now - ts[-1] >= self.BAD_WINDOW]:
            del self._bad[ip]
        idle = self.burst / self.rate                     # an idle bucket is full again: same as a new one
        for ip in [ip for ip, (_, last) in self._buckets.items() if now - last >= idle]:
            del self._buckets[ip]

    def allow(self, ip: str) -> bool:
        with self._lock:
            now = self.clock()
            self._tick(now)
            b = self._buckets.get(ip)
            if b is None:
                b = self._buckets[ip] = [float(self.burst), now]
                self._cap(self._buckets)
            b[0] = min(float(self.burst), b[0] + (now - b[1]) * self.rate)
            b[1] = now
            if b[0] < 1:
                return False
            b[0] -= 1
            return True

    def bad_token(self, ip: str) -> None:
        with self._lock:
            now = self.clock()
            self._tick(now)
            recent = [t for t in self._bad.get(ip, []) if now - t < self.BAD_WINDOW] + [now]
            if len(recent) >= self.BAD_TOKENS:
                self._locked[ip] = now + self.LOCK_FOR
                self._cap(self._locked)
                self._bad.pop(ip, None)
            else:
                self._bad[ip] = recent
                self._cap(self._bad)

    def locked(self, ip: str) -> bool:
        with self._lock:
            until = self._locked.get(ip)
            if until is None:
                return False
            if self.clock() >= until:
                del self._locked[ip]
                return False
            return True

    def open_stream(self, ip: str, page_id: str) -> bool:
        with self._lock:
            if self._sse_ip.get(ip, 0) >= self.SSE_PER_IP or self._sse_page.get(page_id, 0) >= self.SSE_PER_PAGE:
                return False
            self._sse_ip[ip] = self._sse_ip.get(ip, 0) + 1
            self._sse_page[page_id] = self._sse_page.get(page_id, 0) + 1
            return True

    def close_stream(self, ip: str, page_id: str) -> None:
        with self._lock:
            for table, key in ((self._sse_ip, ip), (self._sse_page, page_id)):
                n = table.get(key, 0) - 1
                if n > 0:
                    table[key] = n
                else:
                    table.pop(key, None)


class UploadQuota:
    """Bytes reserved by uploads in flight, per share. An upload reserves its declared Content-Length under one lock,
    checked against the stored total plus what is already reserved; the reservation is released once the file row
    exists (and so counts in the stored total) or the upload failed."""

    def __init__(self):
        self._lock = threading.Lock()
        self._inflight: dict[str, int] = {}

    def reserve(self, share_id: str, size: int, stored, quota: int) -> bool:
        with self._lock:
            held = self._inflight.get(share_id, 0)
            if stored() + held + size > quota:
                return False
            self._inflight[share_id] = held + size
            return True

    def release(self, share_id: str, size: int) -> None:
        with self._lock:
            left = self._inflight.get(share_id, 0) - size
            if left > 0:
                self._inflight[share_id] = left
            else:
                self._inflight.pop(share_id, None)


class TouchThrottle:
    """When each share was last recorded in the store, in memory: the store hears about a share at most once a
    minute, not on every request. Bounded like the limiter."""

    INTERVAL = 60
    MAX_KEYS = 10_000

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}

    def due(self, share_id: str) -> bool:
        with self._lock:
            now = self.clock()
            last = self._last.get(share_id)
            if last is not None and now - last < self.INTERVAL:
                return False
            self._last[share_id] = now
            while len(self._last) > self.MAX_KEYS:
                del self._last[next(iter(self._last))]
            return True


class ScopeCache:
    """The guest scope of each shared root (tree + linked pages), reused while the store is not written to. The
    store's single connection counts its changes (``total_changes``): any write since an entry was made makes it
    stale, so no write is ever served from an old scope. Bounded. Tokens are never cached (see _dispatch)."""

    MAX_KEYS = 256

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: dict = {}                      # root -> (version, store, scope)

    def get(self, store, root: str, compute):
        version = store.db.total_changes              # read before computing: a write meanwhile leaves it stale
        with self._lock:
            hit = self._entries.get(root)
            if hit is not None and hit[0] == version and hit[1] is store:
                return hit[2]
        value = compute()
        with self._lock:
            self._entries[root] = (version, store, value)
            while len(self._entries) > self.MAX_KEYS:
                del self._entries[next(iter(self._entries))]
        return value


_SCOPE_CACHE_LOCK = threading.Lock()


def scope_cache(app) -> ScopeCache:
    """One cache per App (the App is the one store)."""
    with _SCOPE_CACHE_LOCK:
        cache = vars(app).get("share_scope")
        if cache is None:
            cache = vars(app)["share_scope"] = ScopeCache()
        return cache


class ShareAPI:
    """The guest subset of the API, for one request. The routes are the allowlist. Every route starts with
    ``guard``; writes go through the owner's handler (``_api_out``) and their answers are narrowed with ``view``."""

    ROUTES = [  # method, path pattern, method name
        ("GET", r"/api/bootstrap", "bootstrap"),
        ("GET", r"/api/trash", "trash"),
        ("GET", rf"/api/pages/{PID}", "get_page"),
        ("POST", r"/api/pages", "create_page"),
        ("POST", rf"/api/pages/{PID}", "update_page"),
        ("POST", rf"/api/pages/{PID}/move", "move_page"),
        ("POST", rf"/api/pages/{PID}/duplicate", "duplicate_page"),
        ("POST", rf"/api/pages/{PID}/restore", "restore_page"),
        ("DELETE", rf"/api/pages/{PID}", "trash_page"),
        ("GET", rf"/api/databases/{PID}/rows", "db_rows"),
        ("POST", rf"/api/databases/{PID}/rows", "add_row"),
        ("POST", rf"/api/templates/{PID}/use", "use_template"),
    ]
    _RX = [(m, re.compile(p), name) for m, p, name in ROUTES]

    def __init__(self, handler, share: dict):
        self.h = handler
        self.app = handler.app
        self.s = handler.app.store
        self.share = share
        self.root = share["page_id"]
        self._ids: set[str] | None = None
        self._tree: set[str] | None = None
        self._shown: list | None = None

    # ------------------------------------------------------------------ scope
    def ids(self) -> set[str]:
        if self._ids is None:
            self._ids = scope_cache(self.app).get(self.s, self.root,
                                                  lambda: frozenset(self.tree() | self.s.linked_ids(self.root)))
        return self._ids

    def tree(self) -> set[str]:
        """Only the pages really under the shared page (writable with an edit link)."""
        if self._tree is None:
            self._tree = self.s.tree_ids(self.root)
        return self._tree

    def shown_blocks(self) -> list:
        """(database id, view id) of every database block of the tree: what the shared pages show from outside."""
        if self._shown is None:
            out = []
            for pid in self.tree():
                r = self.s.q1("SELECT content FROM pages WHERE id=? AND trashed_at IS NULL", (pid,))
                stack = _loads(r["content"], []) if r else []
                stack = stack if isinstance(stack, list) else []
                while stack:
                    b = stack.pop()
                    if not isinstance(b, dict):
                        continue
                    stack.extend(b.get("children") or [])
                    props = b.get("props") if isinstance(b.get("props"), dict) else {}
                    if b.get("type") == "database" and isinstance(props.get("pageId"), str):
                        out.append((props["pageId"], props.get("viewId")))
            self._shown = out
        return self._shown

    def visible_props(self, db_id) -> set | None:
        """The property ids of a database a guest may see. None: all of them (the database is in the tree, or a
        shown block shows it with no view). Otherwise the properties no shown view hides, fail closed: no shown
        block means none."""
        if not db_id or db_id in self.tree():
            return None
        db = self.s.q1("SELECT * FROM pages WHERE id=? AND kind='database'", (db_id,))
        if db is None:
            return set()
        views = {v["id"]: v for v in _loads(db["views"], []) if isinstance(v, dict) and isinstance(v.get("id"), str)}
        names = {p["id"] for p in self.s.schema_of(db)["properties"]}
        out: set = set()
        for target, view_id in self.shown_blocks():
            if target != db_id:
                continue
            if not view_id:
                return None
            v = views.get(view_id) if isinstance(view_id, str) else None
            if v is None:
                continue
            hidden = {h for h in v.get("hidden") or [] if isinstance(h, str)} if isinstance(v.get("hidden"), list) else set()
            out |= names - hidden
        return out

    def guard(self, pid, write: bool = False, trashed: bool = False) -> None:
        """The one scope check of the share entry. The page must exist, be in the shared tree and, unless
        ``trashed``, not be in the trash. A write needs an edit link. Unknown or outside: 404. A read link asking
        for a write on a page in the tree: 403."""
        if not isinstance(pid, str) or not pid or self.app.folders.has(pid) \
                or self.s.q1("SELECT 1 FROM pages WHERE id=?", (pid,)) is None or not (self.s.in_tree(self.root, pid) or (not write and pid in self.ids())):
            raise Refuse(404, "not found")
        if not trashed and self.s._in_trash(pid):
            raise Refuse(404, "not found")
        if write and self.share["kind"] != "edit":
            raise Refuse(403, "this link is read-only")

    # ------------------------------------------------------------------ router
    def handle(self, method: str, path: str, query: dict, body: dict) -> tuple[int, object]:
        try:
            return self._route(method, path, query, body)
        except Refuse as e:
            return e.status, {"error": e.message}
        except Invalid as e:
            return 400, {"error": str(e)}
        except RecursionError:                          # content nested too deep for the sanitiser or the walk
            return 400, {"error": "invalid request (nested too deeply)"}
        except (ValueError, TypeError, KeyError) as e:
            return 400, {"error": f"invalid request ({e})"}

    def _route(self, method, path, query, body):
        matched = False
        for m, rx, name in self._RX:
            mt = rx.fullmatch(path)
            if mt is None:
                continue
            matched = True
            if m == method:
                return getattr(self, name)(query, body, *mt.groups())
        if matched:
            return 405, {"error": "method not allowed"}
        return 404, {"error": "not found"}

    # ------------------------------------------------------------------ narrowing (guest view of the data)
    def _cut(self, path: list) -> list:
        """The breadcrumb from the shared root down: nothing above the link."""
        i = next((n for n, p in enumerate(path) if p["id"] == self.root), None)
        return path[i:] if i is not None else []

    def _tidy(self, summary: dict, ids: set) -> dict:
        d = dict(summary)
        if d.get("parent_id") not in ids:
            d["parent_id"] = None
        return d

    def _schema(self, schema: dict, ids: set, visible: set | None = None) -> dict:
        """``visible``: for a database outside the tree, only its shown properties, and no title column name."""
        props = []
        for p in schema.get("properties") or []:
            if visible is not None and p.get("id") not in visible:
                continue                                 # hidden by every shown view: name and options stay here
            p = dict(p)
            if p.get("type") == "relation" and p.get("database_id") not in ids:
                p["database_id"] = ""                    # the target database is outside the tree
            props.append(p)
        out = {**schema, "properties": props}
        if visible is not None:
            out["title_name"] = ""
        return out

    def _props(self, props: dict, schema: dict, visible: set | None = None) -> dict:
        """Relation values that point outside the tree are removed; ``visible`` keeps only the shown properties."""
        rel = {p["id"] for p in (schema or {}).get("properties", []) if p.get("type") == "relation"}
        ids = self.ids()
        out = {}
        for k, v in (props or {}).items():
            if visible is not None and k not in visible:
                continue
            if k in rel:
                if not isinstance(v, list):
                    continue
                v = [x for x in v if x in ids]
                if not v:
                    continue
            out[k] = v
        return out

    def view(self, page: dict) -> dict:
        """A page as a guest may see it: content through the sanitiser, links and children limited to the tree,
        the path cut at the root, relation values and targets outside the tree removed."""
        ids = self.ids()
        out = dict(page)
        if "content" in out:
            out["content"] = clean_blocks(out["content"])
            self._blank_refs(out["content"], ids)
        if "database" in page:                           # a row: its own database's schema
            own_id = page["database"].get("id")
            own = page["database"].get("schema") or {}
        else:
            own_id = page.get("id") if page.get("kind") == "database" else None
            own = page.get("schema") or {} if page.get("kind") == "database" else {}
        vis = self.visible_props(own_id)
        out["backlinks"] = [{**b, "snippet": md.ref_snippet(self._stored_blocks(b["id"]), page["id"])}
                            for b in page.get("backlinks", []) if b["id"] in ids]
        out["children"] = [c for c in page.get("children", []) if c["id"] in ids]
        out["path"] = self._cut(page.get("path") or [])
        out = self._tidy(out, ids)
        if "props" in out:
            out["props"] = self._props(out["props"], own, vis)
        if "schema" in out:
            out["schema"] = self._schema(out["schema"], ids, vis)
        if "database" in out:
            if out["database"].get("id") in ids:
                d = dict(out["database"])
                d["schema"] = self._schema(d.get("schema") or {}, ids, vis)
                out["database"] = d
            else:                                        # the database is outside: its schema is not shared
                out["database"] = {"id": None, "title": "", "icon": "",
                                   "schema": {"title_name": "", "properties": []}}
                out.pop("props", None)                   # the row's values mean what that schema says
        if "rows" in out:
            out["rows"] = [self._narrow_row(r, own, vis) for r in out["rows"] if r.get("id") in ids]
        if "views" in out:
            if vis is None:
                out["views"] = self._narrow_views(out["views"], ids)
            else:                                        # outside database: only the views the shared blocks use
                shown = {v for t, v in self.shown_blocks() if t == own_id and isinstance(v, str)}
                out["views"] = [v for v in self._narrow_views(out["views"], ids, vis) if v.get("id") in shown]
        return out

    def _blank_refs(self, node, ids) -> None:
        """Titles of pages outside the tree are blanked wherever a block or inline node points at one. The node and
        its pageId stay, so the web app can grey the reference out."""
        for n in _ref_nodes(node):
            props = n.get("props") if isinstance(n.get("props"), dict) else {}
            if props.get("pageId") not in ids:
                if "title" in props:
                    props["title"] = ""
                if "title" in n:
                    n["title"] = ""

    def _stored_blocks(self, pid) -> list:
        """A page's stored content as a guest may see it: sanitised, outside titles blanked. Snippets and previews
        are computed from this, never from the stored text column."""
        r = self.s.q1("SELECT content FROM pages WHERE id=?", (pid,))
        try:
            blocks = clean_blocks(_loads(r["content"], [])) if r else []
        except Invalid:
            return []
        self._blank_refs(blocks, self.ids())
        return blocks

    def _narrow_row(self, r: dict, schema: dict, visible: set | None = None) -> dict:
        return {**r, "props": self._props(r.get("props") or {}, schema, visible),
                "preview": md.to_text(self._stored_blocks(r["id"]))[:240]}

    def _fill_outside_titles(self, blocks) -> None:
        """Guest writes: a mention of a page outside the tree takes its title from the store, whatever the client
        sent (the guest saw it blank). Other page-pointing nodes carry no title."""
        ids = self.ids()
        for n in _ref_nodes(blocks):
            props = n.get("props") if isinstance(n.get("props"), dict) else {}
            pid = props.get("pageId")
            if pid in ids:
                continue
            if n.get("type") == "pageMention":
                row = self.s.q1("SELECT title FROM pages WHERE id=?", (pid,)) if pid else None
                props["title"] = (row["title"] or "") if row else ""
            else:
                props.pop("title", None)

    def _safe_props(self, props, db_id):
        """Guest property values: URL values pass the browser's rule (web/src/safe.ts); relation values keep only
        pages of the tree (others are the owner's and stay stored, see _keep_hidden_relations)."""
        if not isinstance(props, dict) or not db_id:
            return props
        db = self.s.q1("SELECT * FROM pages WHERE id=? AND kind='database'", (db_id,))
        if db is None:
            return props
        defs = self.s.schema_of(db)["properties"]
        urls = {p["id"] for p in defs if p.get("type") == "url"} | \
               {p["name"].lower() for p in defs if p.get("type") == "url"}
        rels = {p["id"] for p in defs if p.get("type") == "relation"} | \
               {p["name"].lower() for p in defs if p.get("type") == "relation"}
        ids = self.ids()
        out = {}
        for k, v in props.items():
            if (k in urls or str(k).lower() in urls) and isinstance(v, str):
                v = safe_href(v) or None
            elif (k in rels or str(k).lower() in rels) and isinstance(v, list):
                v = [x for x in v if x in ids]
            out[k] = v
        return out

    def _canon_props(self, props, db_id):
        """Guest prop keys become canonical property ids once, at the start of the write path, with the store's own
        rule (Store._clean_props): an id, or a name case-insensitively. Unknown keys are dropped; two keys naming the
        same property are refused. Outside or non-database parents are left to the caller."""
        if not isinstance(props, dict):
            raise Refuse(400, "props must be an object")
        if not db_id:
            return props
        db = self.s.q1("SELECT * FROM pages WHERE id=? AND kind='database'", (db_id,))
        if db is None:
            return props
        defs = self.s.schema_of(db).get("properties", [])
        types = {p["id"]: p for p in defs}
        by_name = {p["name"].lower(): p for p in defs}
        out = {}
        for k, v in props.items():
            p = types.get(k) or by_name.get(str(k).lower())
            if not p:
                continue
            if p["id"] in out:
                raise Refuse(400, "two keys name the same property")
            out[p["id"]] = v
        return out

    def _keep_hidden_relations(self, props, row, schema, ids) -> dict:
        """A guest's props replace the stored relation values they send: the values pointing outside the tree (hidden
        from the guest) are carried over, the in-tree ones are the guest's to set, an empty list clears them. A
        relation the guest didn't send is left alone (the store merges it from the stored row). Keys are canonical
        ids (see _canon_props)."""
        stored = _loads(row["props"], {})
        stored = stored if isinstance(stored, dict) else {}
        out = dict(props)
        for p in schema.get("properties", []):
            if p.get("type") != "relation":
                continue
            k = p["id"]
            if k not in out:
                continue
            val = out.pop(k)
            cur = val if isinstance(val, list) else []
            old = stored.get(k) if isinstance(stored.get(k), list) else []
            out[k] = [x for x in cur if x in ids] + [x for x in old if x not in ids and x not in cur]
        return out

    def _keep_hidden_props(self, props, row, visible: set) -> dict:
        """A guest only sends back the properties it was shown. The hidden ones keep their stored values, and a
        guest's value for one is dropped: it can't have seen it, so it can't mean to change it."""
        stored = _loads(row["props"], {})
        stored = stored if isinstance(stored, dict) else {}
        out = {k: v for k, v in props.items() if k in visible}
        for k, v in stored.items():
            if k not in visible:
                out[k] = v
        return out

    def _keep_hidden_targets(self, schema, stored_schema, ids):
        """A guest's schema replaces the stored one: a relation property whose target database is outside the tree
        keeps that target (the guest can't see it, so it can't send it back). A new target outside the tree is
        refused (blank)."""
        if not isinstance(schema, dict) or not isinstance(schema.get("properties"), list):
            return schema
        stored = {p.get("id"): p for p in stored_schema.get("properties", [])}
        props = []
        for p in schema["properties"]:
            if isinstance(p, dict) and p.get("type") == "relation" and p.get("database_id") not in ids:
                old = stored.get(p.get("id"), {})
                hidden = old.get("database_id") if old.get("type") == "relation" and \
                    old.get("database_id") not in ids else ""
                p = {**p, "database_id": hidden}
            props.append(p)
        return {**schema, "properties": props}

    def _outside_refs(self, value, ids) -> bool:
        """True when a filter value names a page that exists but is outside the tree."""
        for x in (value if isinstance(value, list) else [value]):
            if isinstance(x, str) and x not in ids and self.s.q1("SELECT 1 AS x FROM pages WHERE id=?", (x,)):
                return True
        return False

    def _narrow_views(self, views, ids, visible: set | None = None) -> list:
        """A database's views as a guest sees them: filters on values that name outside pages are dropped; with
        ``visible`` (a database outside the tree), references to hidden properties are dropped too."""
        out = []
        for v in views if isinstance(views, list) else []:
            if not isinstance(v, dict):                    # not a view: dropped
                continue
            if "filters" in v:                             # not a list: no filters; entries not dicts: dropped
                filters = v["filters"] if isinstance(v["filters"], list) else []
                v = {**v, "filters": [f for f in filters
                                      if isinstance(f, dict) and not self._outside_refs(f.get("value"), ids)]}
            if visible is not None:
                v = _hide_in_view(v, visible)
            out.append(v)
        return out

    def _guest_views(self, views, stored_views, ids):
        """Views a guest sends back: its own filters (minus outside references) plus the stored filters that name
        outside pages. None when the value is not a list of views."""
        if not isinstance(views, list):
            return None
        stored = {v.get("id"): v for v in stored_views if isinstance(v, dict)}
        out = []
        for v in self._narrow_views(views, ids):
            old = stored.get(v.get("id"))
            if old is not None:
                hidden = [f for f in (old.get("filters") or []) if isinstance(f, dict)
                          and self._outside_refs(f.get("value"), ids)]
                v = {**v, "filters": [*(v.get("filters") or []), *hidden]}
            out.append(v)
        return out

    def _clean_write(self, body: dict, db_id) -> dict:
        if "content" in body:
            body["content"] = clean_blocks(body["content"])
            self._fill_outside_titles(body["content"])
        if "props" in body:
            body["props"] = self._safe_props(self._canon_props(body["props"], db_id), db_id)
        return body

    def _write(self, method: str, path: str, body: dict) -> tuple[int, object]:
        """A write through the owner's path; the page it answers with is narrowed like a read."""
        status, out = self.h._api_out(method, path, {}, body)
        if isinstance(out, dict):
            if status == 409 and isinstance(out.get("page"), dict):
                out = {**out, "page": self.view(out["page"])}
            elif status < 300 and isinstance(out.get("path"), list) and "kind" in out:
                out = self.view(out)
        return status, out

    def quota_used(self) -> int:
        """Bytes stored for files of pages in this tree (the share's quota), summed over the tree's files only."""
        ids = list(self.tree())
        total = 0
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            total += self.s.q1(f"SELECT COALESCE(SUM(size), 0) AS n FROM files WHERE page_id IN ({marks})",
                               tuple(chunk))["n"]
        return total

    # ------------------------------------------------------------------ reads
    def bootstrap(self, q, b):
        ids = self.tree()
        tree = [self._tidy(p, ids) for p in self.s.tree() if p["id"] in ids]
        return 200, {"info": self.guest_info(), "settings": {}, "tree": tree}

    def guest_info(self) -> dict:
        """What a guest may know about the host: no AI settings, no base path, no owner options."""
        c = self.app.c
        return {"version": __version__, "title": c.title, "lang": c.lang, "theme": c.theme,
                "max_upload_mb": c.share_max_upload_mb, "grammar": bool(c.grammar_url), "offline": False,
                "ai": {"enabled": False},
                "guest": {"kind": self.share["kind"], "root": self.root, "share_id": self.share["id"]}}

    def trash(self, q, b):
        if self.s._in_trash(self.root):
            return 200, {"results": []}
        ids = self.ids()
        out = []
        for t in self.s.trashed():
            if t["id"] in ids:
                t = self._tidy(t, ids)
                t["path"] = self._cut(t.get("path") or [])
                out.append(t)
        return 200, {"results": out}

    def get_page(self, q, b, pid):
        self.guard(pid)
        return 200, self.view(self.s.page(pid))

    def db_rows(self, q, b, pid):
        self.guard(pid)
        db = self.s._row(pid)
        schema = self.s.schema_of(db)
        hidden = set()                                   # relation filters would test hidden targets: ignored
        for p in schema["properties"]:
            if p.get("type") == "relation":
                hidden |= {p["id"], p["name"].lower()}
        q = {k: v for k, v in q.items() if k not in hidden and k.lower() not in hidden}
        status, out = self.app.api.handle("GET", f"/api/databases/{pid}/rows", q, {})
        if status == 200:
            ids = self.ids()
            vis = self.visible_props(pid)
            out = {"schema": self._schema(out["schema"], ids, vis),
                   "results": [self._narrow_row(r, schema, vis) for r in out["results"] if r.get("id") in ids]}
        return status, out

    # ------------------------------------------------------------------ writes (edit links only)
    def create_page(self, q, b):
        parent = b.get("parent_id")
        self.guard(parent, write=True)
        ids = self.ids()
        body = self._clean_write({k: b[k] for k in CREATE_KEYS if k in b}, parent)
        if "schema" in body:
            body["schema"] = self._keep_hidden_targets(body["schema"], {"properties": []}, ids)
        if "views" in body:
            views = self._guest_views(body["views"], [], ids)
            if views is None:
                body.pop("views")
            else:
                body["views"] = views
        return self._write("POST", "/api/pages", body)

    def update_page(self, q, b, pid):
        self.guard(pid, write=True)
        row = self.s._row(pid)
        parent = row["parent_id"]
        ids = self.ids()
        keys = [k for k in UPDATE_KEYS if k in b and not (k == "props" and parent and parent not in ids)]
        # a row whose database is outside the tree: its values stay hidden, so its props are not read at all
        body = self._clean_write({k: b[k] for k in keys}, parent)
        if "schema" in body:
            body["schema"] = self._keep_hidden_targets(body["schema"], self.s.schema_of(row), ids)
        if "views" in body:
            views = self._guest_views(body["views"], _loads(row["views"], []), ids)
            if views is None:
                body.pop("views")
            else:
                body["views"] = views
        if "props" in body:
            db = self.s.q1("SELECT * FROM pages WHERE id=? AND kind='database'", (parent,)) if parent else None
            if db is not None:
                body["props"] = self._keep_hidden_relations(body["props"], row, self.s.schema_of(db), ids)
                vis = self.visible_props(parent)
                if vis is not None:
                    body["props"] = self._keep_hidden_props(body["props"], row, vis)
        return self._write("POST", f"/api/pages/{pid}", body)

    def move_page(self, q, b, pid):
        self.guard(pid, write=True)
        if pid == self.root:
            raise Refuse(403, "the shared page can't be moved")
        parent = b.get("parent_id")
        self.guard(parent, write=True)
        return self._write("POST", f"/api/pages/{pid}/move", {"parent_id": parent, "index": b.get("index")})

    def duplicate_page(self, q, b, pid):
        self.guard(pid, write=True)
        if pid == self.root:
            raise Refuse(403, "the shared page can't be copied from its link")
        return self._write("POST", f"/api/pages/{pid}/duplicate", {})

    def restore_page(self, q, b, pid):
        self.guard(pid, write=True, trashed=True)
        parent = self.s.q1("SELECT parent_id FROM pages WHERE id=?", (pid,))["parent_id"]
        if parent and self.s._in_trash(parent):
            raise Refuse(409, "restore the parent page first")
        return self._write("POST", f"/api/pages/{pid}/restore", {})

    def trash_page(self, q, b, pid):
        self.guard(pid, write=True)
        if q.get("forever"):
            raise Refuse(403, "a guest can't delete a page for good")
        if pid == self.root:
            raise Refuse(403, "the shared page can't be trashed from its link")
        return self._write("DELETE", f"/api/pages/{pid}", {})

    def add_row(self, q, b, pid):
        self.guard(pid, write=True)
        body = self._clean_write({k: b[k] for k in ROW_KEYS if k in b}, pid)
        return self._write("POST", f"/api/databases/{pid}/rows", body)

    def use_template(self, q, b, pid):
        self.guard(pid, write=True)
        parent = b.get("parent_id")
        self.guard(parent, write=True)
        return self._write("POST", f"/api/templates/{pid}/use", {"parent_id": parent, "title": b.get("title")})


class ShareHandler(srv.Handler):
    """The share listener's handler. Its router is an allowlist; see the module docstring."""

    limits: RateLimiter | None = None   # set per listener by make_share_server
    quota: UploadQuota | None = None
    touches: TouchThrottle | None = None

    # ------------------------------------------------------------------ transport
    def client_ip(self) -> str:
        cfg = self.app.c
        peer = self.client_address[0]
        xff = (getattr(self, "headers", None) or {}).get("X-Forwarded-For")
        if cfg.share_trusted_proxy and peer == cfg.share_trusted_proxy and xff:
            return xff.split(",")[-1].strip() or peer
        return peer

    def log_message(self, fmt, *args):
        log.info("%s %s", self.client_ip(), redact(fmt % args))

    def send_response(self, code, message=None):
        self._forced = set()
        super().send_response(code, message)

    def send_header(self, keyword, value):
        k = keyword.lower()
        if k in ("set-cookie", "server"):                  # no cookies, no server name
            return
        if k == "cache-control" and "immutable" in str(value):
            # the owner's file answer (server.serve_file) is cached for a year as immutable: a guest's copy must
            # die with the link, so it is revalidated on every use instead
            value = "private, no-cache"
        if k in _FORCED:
            self._forced.add(k)
            value = FORCED[_FORCED[k]]
        super().send_header(keyword, value)

    def end_headers(self):
        for k, v in FORCED.items():
            if k.lower() not in self._forced:
                super().send_header(k, v)
        super().end_headers()

    def send_error(self, code, message=None, explain=None):
        """The base class's HTML error page names the server: a bare JSON answer instead."""
        self.close_connection = True
        try:
            phrase = HTTPStatus(code).phrase.lower()
        except ValueError:
            phrase = "error"
        body = dumps({"error": phrase}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        if getattr(self, "command", None) != "HEAD" and code >= 200 and code not in (204, 304):
            self.wfile.write(body)

    def dispatch(self, method):
        try:
            self._dispatch(method)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log.exception("share entry: error on %s %s", method, redact(self.path))
            try:
                self.json(500, {"error": "internal error"})
            except Exception:
                pass

    # ------------------------------------------------------------------ routing
    def _dispatch(self, method):
        cfg = self.app.c
        if cfg.share_trusted_proxy and self.client_address[0] != cfg.share_trusted_proxy:
            self.close_connection = True                   # not from the proxy: no answer at all
            return
        ip = self.client_ip()
        if not self.limits.allow(ip):
            return self.json(429, {"error": "too many requests"}, headers={"Retry-After": "1"})
        url = urllib.parse.urlsplit(self.path)
        m = TOKEN_RX.fullmatch(url.path)
        if m is None:
            return self.json(404, {"error": "not found"})
        share = self.app.store.share_by_token(m.group(1))
        if share is None:
            if self.limits.locked(ip):                      # guessing from this address: refused for a while
                return self.json(429, {"error": "too many attempts"}, headers={"Retry-After": "900"})
            if not self.app.store.share_token_known(m.group(1)):   # a revoked link is not a guess
                self.limits.bad_token(ip)
            return self.json(404, {"error": "not found"})
        # a valid link is never refused by the lockout: the lock only stops guessing (a whole class can share one address)
        if self.touches.due(share["id"]):              # the store hears about a share once a minute at most
            self.app.store.touch_share(share["id"])
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
        try:
            return self._route(method, m.group(1), share, m.group(2) or "/", query, ip)
        except Refuse as e:
            return self.json(e.status, {"error": e.message})

    def _route(self, method, token, share, rest, query, ip):
        if method == "GET":
            if rest == "/" or PAGE_ROUTE.fullmatch(rest):
                return self.page_html(token, share, rest)
            if rest.startswith("/assets/") or rest in ("/favicon.svg", "/icon.svg"):
                return self.static(rest)
            if FILE_ROUTE.fullmatch(rest):
                return self._file(share, rest)
        mc = srv.COLLAB_RX.fullmatch(rest)
        if mc:
            return self._collab(method, share, mc.group(1), mc.group(2), ip)
        if rest == "/api/files" and method == "POST":
            return self._upload(share)
        if rest == "/api/grammar" and self.app.c.grammar_url:
            if method != "POST":
                return self.json(405, {"error": "method not allowed"})
            return self.grammar_check()
        if rest.startswith("/api/"):
            body = self._guest_body() if method in ("POST", "DELETE") else {}
            status, out = ShareAPI(self, share).handle(method, rest, query, body)
            return self.json(status, out)
        return self.json(404, {"error": "not found"})

    def grammar_check(self):
        """A guest's spelling check: the owner's rules, a shorter text, a bounded total time, few at once."""
        body = self._guest_body()
        text, lang = body.get("text"), body.get("language") or self.app.c.grammar_lang
        if not isinstance(text, str) or not isinstance(lang, str):
            return self.json(400, {"error": "text_expected"})
        if len(text) > GUEST_GRAMMAR_MAX:
            return self.json(413, {"error": "too_large"})
        if lang not in grammar.LANGS and lang != self.app.c.grammar_lang:
            return self.json(400, {"error": "language"})
        if not GRAMMAR_SLOTS.acquire(blocking=False):
            return self.json(429, {"error": "busy"}, headers={"Retry-After": "5"})
        try:
            matches = grammar.check(self.app.c.grammar_url, text, lang)
        except Exception as e:                           # server down, over the time budget, bad answer
            log.warning("grammar check failed: %s", e)
            return self.json(502, {"error": "grammar_unavailable"})
        finally:
            GRAMMAR_SLOTS.release()
        return self.json(200, {"matches": matches})

    def _file(self, share, rest):
        fid = rest.split("/")[2]
        row = self.app.store.q1("SELECT page_id FROM files WHERE id=?", (fid,))
        if row is None or row["page_id"] is None:
            raise Refuse(404, "not found")
        ShareAPI(self, share).guard(row["page_id"])     # the file belongs to a page of the tree
        return self.serve_file(rest)

    def _collab(self, method, share, pid, sub, ip):
        api = ShareAPI(self, share)
        if sub == "" and method == "GET":
            api.guard(pid)
            if not self.limits.open_stream(ip, pid):
                return self.json(429, {"error": "too many streams"}, headers={"Retry-After": "5"})
            try:
                return self.collab(sub, pid, share)
            finally:
                self.limits.close_stream(ip, pid)
        api.guard(pid, write=sub in ("/init", "/update", "/compact"))   # awareness (ephemeral) stays open to read links
        return self.collab(sub, pid, share)

    def _upload(self, share):
        pid = self.headers.get("X-Page-Id") or ""
        if not pid:
            return self.json(400, {"error": "X-Page-Id expected"})
        api = ShareAPI(self, share)
        api.guard(pid, write=True)
        cfg = self.app.c
        declared = (self.headers.get("Content-Length") or "").strip()
        if not declared.isdigit():
            return self.json(411, {"error": "Content-Length required"})
        size = int(declared)
        if size > cfg.share_max_upload_mb * MB:
            self._drain()
            return self.json(413, {"error": "file too large for a share link"})
        if not self.quota.reserve(share["id"], size, api.quota_used, cfg.share_quota_mb * MB):
            self._drain()
            return self.json(413, {"error": "share quota is full"})
        try:
            return self.upload(limit=size)
        finally:
            self.quota.release(share["id"], size)

    def _drain(self):
        """Read a refused body (up to DRAIN_EXTRA more) so the client reads the 413, not a broken pipe."""
        total = 0
        try:
            for piece in self._pieces():
                total += len(piece)
                if total > srv.DRAIN_EXTRA:
                    break
        except ValueError:
            pass

    def _guest_body(self) -> dict:
        try:
            raw = self.read_raw(MAX_GUEST_JSON)
        except ValueError as e:
            if "too large" in str(e):
                raise Refuse(413, "request body too large")
            raise Refuse(400, "invalid body")
        try:
            data = json.loads(raw, parse_constant=srv._no_constant) if raw else {}
        except (ValueError, RecursionError):               # bad UTF-8, bad JSON, JSON nested too deep
            raise Refuse(400, "invalid body (JSON)")
        if not isinstance(data, dict):
            raise Refuse(400, "JSON object expected")
        return data

    # ------------------------------------------------------------------ the guest page
    COVER_IMG = re.compile(r"/files/([A-Za-z0-9]{1,64})/[^/]+\.(?:png|jpe?g|webp|gif)", re.I)

    def preview_tags(self, token, share, rest) -> tuple[str, str]:
        """(title, <meta> tags) for link unfurling (Discord, iMessage, WhatsApp, Slack, X...). Built from the page
        the link opens, through the guest view, so it only ever shows what that guest could read anyway."""
        c = self.app.c
        m = PAGE_ROUTE.fullmatch(rest)
        pid = rest.split("/")[2] if m else share["page_id"]
        title, desc, image = c.title, "", None
        try:
            api = ShareAPI(self, share)
            api.guard(pid)
            page = api.view(self.app.store.page(pid))
            title = (page.get("title") or "").strip() or "Untitled"
            icon = (page.get("icon") or "").strip()
            if icon and len(icon) <= 8 and not icon.startswith(("/", "http")):
                title = f"{icon} {title}"
            if page.get("kind") != "database":
                desc = " ".join(md.to_text(page.get("content") or []).split())[:200]
            cm = self.COVER_IMG.fullmatch(page.get("cover") or "")
            if cm:
                row = self.app.store.q1("SELECT page_id FROM files WHERE id=?", (cm.group(1),))
                if row is not None and row["page_id"] is not None:
                    api.guard(row["page_id"])
                    image = page["cover"]
        except (Refuse, Invalid, KeyError, LookupError):
            pass
        origin = c.share_origin.rstrip("/") or f"http://{self.headers.get('Host', 'localhost')}"
        base = f"{origin}/s/{token}"
        if not desc:
            desc = ("Open this page to read and edit it together." if share["kind"] == "edit"
                    else "Open this page to read it.")
        img = base + (image or "/assets/og.png")
        tags = {"og:type": "website", "og:site_name": c.title, "og:title": title, "og:description": desc,
                "og:url": base + (rest if m else "/"), "og:image": img,
                "twitter:card": "summary_large_image", "twitter:title": title, "twitter:description": desc,
                "twitter:image": img}
        if not image:
            tags.update({"og:image:width": "1200", "og:image:height": "630", "og:image:type": "image/png"})
        out = "\n".join(f'<meta {"name" if k.startswith("twitter") else "property"}="{k}" content="{html.escape(v, quote=True)}">'
                        for k, v in tags.items())
        return title, out + f'\n<meta name="description" content="{html.escape(desc, quote=True)}">'

    def page_html(self, token, share, rest="/"):
        """The web app, booted in guest mode. No host skin (EXTRA_HEAD / EXTRA_BODY) ever reaches a guest."""
        idx = srv.STATIC / "index.html"
        if not idx.is_file():
            return self.send(503, "<h1>Carnet: the web app is not built</h1>", ctype="text/html; charset=utf-8")
        c = self.app.c
        base = f"/s/{token}"
        boot = {"base": base, "guest": {"kind": share["kind"], "root": share["page_id"], "share_id": share["id"]},
                "ai": {"enabled": False}, "offline": False, "grammar": bool(c.grammar_url), "protected": False,
                "loggedIn": True, "version": __version__, "title": c.title, "lang": c.lang, "theme": c.theme,
                "maxUploadMb": c.share_max_upload_mb}
        raw = idx.read_text(encoding="utf-8")
        ptitle, meta = self.preview_tags(token, share, rest)
        raw = (raw.replace("<!--BASE-->", f'<base href="{html.escape(base)}/">')
                  .replace("{{TITLE}}", html.escape(ptitle))
                  .replace("{{BOOT}}", json.dumps(boot).replace("<", "\\u003c"))
                  .replace("<!--EXTRA_HEAD-->", meta)
                  .replace("<!--EXTRA_BODY-->", ""))
        nonce = secrets.token_urlsafe(18)
        raw = re.sub(r"<script\b", f'<script nonce="{nonce}"', raw)
        csp = (f"script-src 'self' 'nonce-{nonce}' 'wasm-unsafe-eval'; frame-ancestors 'self'; object-src 'none'; "
               "base-uri 'self'; form-action 'self'; connect-src 'self'")
        self.send(200, raw, ctype="text/html; charset=utf-8", cache="no-cache",
                  headers={"Content-Security-Policy": csp})
