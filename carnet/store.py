"""SQLite storage: pages (documents, databases, database rows), versions, files, settings.

Everything is a *page*:

* ``kind='page'``      a document; ``content`` holds BlockNote blocks (JSON list)
* ``kind='database'``  a collection; ``schema`` lists its properties, ``views`` its views
* a page whose parent is a database is a *row*: ``props`` holds its property values

Pages nest without limit (``parent_id``). Trashing a page hides its whole subtree;
it is purged for good after ``TRASH_DAYS``.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import math
import re
import secrets
import sqlite3
import string
import threading
from pathlib import Path

from . import markdown as md

TRASH_DAYS = 30
VERSION_WINDOW = 10 * 60          # one history entry per 10 minutes of editing
MAX_VERSIONS = 200
ALPHABET = string.ascii_lowercase + string.digits

PROP_TYPES = ("text", "number", "select", "multi_select", "status", "date", "checkbox", "url", "email",
              "phone", "relation", "created_time", "edited_time")
VIEW_TYPES = ("table", "board", "list", "gallery", "calendar")
COLORS = ("default", "gray", "brown", "orange", "yellow", "green", "blue", "purple", "pink", "red")

SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    id TEXT PRIMARY KEY,
    parent_id TEXT,
    kind TEXT NOT NULL DEFAULT 'page',
    title TEXT NOT NULL DEFAULT '',
    icon TEXT NOT NULL DEFAULT '',
    cover TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '[]',
    props TEXT NOT NULL DEFAULT '{}',
    schema TEXT NOT NULL DEFAULT '{}',
    views TEXT NOT NULL DEFAULT '[]',
    options TEXT NOT NULL DEFAULT '{}',
    position REAL NOT NULL DEFAULT 0,
    favorite REAL,
    is_template INTEGER NOT NULL DEFAULT 0,
    inline INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL DEFAULT '',
    rev INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    trashed_at TEXT
);
CREATE INDEX IF NOT EXISTS pages_parent ON pages(parent_id, position);
CREATE TABLE IF NOT EXISTS links (src TEXT NOT NULL, dst TEXT NOT NULL, PRIMARY KEY (src, dst));
CREATE INDEX IF NOT EXISTS links_dst ON links(dst);
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    page_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    title TEXT NOT NULL,
    icon TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    props TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS versions_page ON versions(page_id, id);
CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    mime TEXT NOT NULL,
    size INTEGER NOT NULL,
    page_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shares (
    id TEXT PRIMARY KEY,
    page_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    last_seen_at TEXT
);
CREATE INDEX IF NOT EXISTS shares_page ON shares(page_id);
CREATE TABLE IF NOT EXISTS collab (
    page_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    data BLOB NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (page_id, seq)
);
CREATE TABLE IF NOT EXISTS collab_meta (
    page_id TEXT PRIMARY KEY,
    epoch INTEGER NOT NULL DEFAULT 1,
    last_snapshot_at TEXT
);
"""


class NotFound(Exception):
    pass


class Invalid(Exception):
    pass


class Conflict(Exception):
    def __init__(self, page):
        super().__init__("page changed elsewhere")
        self.page = page


class Taken(Exception):
    """The client-chosen id of a new page is already used (a concurrent create won the race)."""


MAX_DEPTH = 200        # levels of nesting: alive_ids() treats deeper pages as trashed, so creation refuses them
MAX_BLOCK_DEPTH = 100  # nesting of a page's blocks: deeper content is refused before it is serialised


def _within_depth(value, limit: int) -> bool:
    """False when a JSON value nests deeper than ``limit`` (iterative: no recursion limit to hit)."""
    stack = [(value, 1)]
    while stack:
        v, d = stack.pop()
        if d > limit:
            return False
        if isinstance(v, dict):
            stack.extend((x, d + 1) for x in v.values())
        elif isinstance(v, list):
            stack.extend((x, d + 1) for x in v)
    return True


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z"


def new_id(n=12) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(n))


def _loads(s, default):
    try:
        v = json.loads(s) if s else default
    except (ValueError, TypeError):
        return default
    return v if isinstance(v, type(default)) else default


def _parse_ts(s):
    return dt.datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)


def _hash_token(token: str) -> str:
    """Share tokens are stored as sha256 hex only."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


SUMMARY = ("id", "parent_id", "kind", "title", "icon", "position", "favorite", "is_template", "inline",
           "updated_at", "created_at")


class Store:
    def __init__(self, path: str | Path, files_dir: str | Path | None = None):
        self.db_file = str(path)
        self.files_dir = Path(files_dir) if files_dir is not None else None   # uploaded bytes, removed with their page
        if self.db_file != ":memory:":
            Path(self.db_file).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.db_file, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA foreign_keys=OFF")
            self.db.executescript(SCHEMA)
            try:
                self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(id UNINDEXED, title, body, "
                                "tokenize='unicode61 remove_diacritics 2')")
                self.fts = True
            except sqlite3.OperationalError:          # SQLite built without FTS5: fall back to LIKE
                self.fts = False

    def close(self):
        with self.lock:
            self.db.close()

    # ------------------------------------------------------------------ low level
    def q(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def q1(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args).fetchone()

    def x(self, sql, args=()):
        with self.lock:
            return self.db.execute(sql, args)

    def tx(self):
        return _Tx(self)

    def secret(self, key: str) -> str:
        row = self.q1("SELECT value FROM settings WHERE key=?", ("secret:" + key,))
        if row:
            return row["value"]
        v = secrets.token_urlsafe(32)
        self.x("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", ("secret:" + key, v))
        return self.q1("SELECT value FROM settings WHERE key=?", ("secret:" + key,))["value"]

    def settings(self) -> dict:
        return {r["key"]: _loads(r["value"], None) if r["value"][:1] in "[{\"tfn0123456789-" else r["value"]
                for r in self.q("SELECT key, value FROM settings WHERE key NOT LIKE 'secret:%'")}

    def set_settings(self, values: dict):
        for k, v in values.items():
            if not isinstance(k, str) or k.startswith("secret:") or len(k) > 64:
                raise Invalid("invalid setting")
            self.x("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (k, json.dumps(v)))
        return self.settings()

    # ------------------------------------------------------------------ reading
    def _row(self, pid):
        row = self.q1("SELECT * FROM pages WHERE id=?", (pid,))
        if not row:
            raise NotFound(pid)
        return row

    def resolve_title(self, title):
        """Page id for a ``[[Title]]`` written through the API (live pages, case-insensitive, most recent first)."""
        t = str(title or "").strip()
        if not t or t.startswith("@link:"):
            return None
        r = self.q1("SELECT id FROM pages WHERE trashed_at IS NULL AND is_template=0 AND lower(title)=lower(?) "
                    "ORDER BY updated_at DESC LIMIT 1", (t,))
        return r["id"] if r else None

    def all_rows(self):
        return self.q("SELECT " + ", ".join(SUMMARY) + ", trashed_at FROM pages ORDER BY position, created_at")

    def alive_ids(self, rows=None) -> set:
        """Ids of pages not in the trash (a page is trashed when it or one of its ancestors is)."""
        rows = rows if rows is not None else self.all_rows()
        by_id = {r["id"]: r for r in rows}
        memo: dict[str, bool] = {}

        def alive(pid, depth=0):
            if pid in memo:
                return memo[pid]
            r = by_id.get(pid)
            if r is None or r["trashed_at"] or depth > 200:
                ok = False
            elif r["parent_id"] is None:
                ok = True
            else:
                ok = alive(r["parent_id"], depth + 1)
            memo[pid] = ok
            return ok

        return {pid for pid in by_id if alive(pid)}

    def tree(self) -> list[dict]:
        """Every live page, without contents: the sidebar, links and search palette are built from it."""
        rows = self.all_rows()
        alive = self.alive_ids(rows)
        kinds = {r["id"]: r["kind"] for r in rows}
        out = []
        for r in rows:
            if r["id"] in alive:
                d = {k: r[k] for k in SUMMARY}
                d["is_row"] = bool(r["parent_id"] and kinds.get(r["parent_id"]) == "database")
                out.append(d)
        return out

    def summary(self, row) -> dict:
        return {k: row[k] for k in SUMMARY}

    def path(self, pid) -> list[dict]:
        out, seen = [], set()
        cur = self.q1("SELECT id, parent_id, title, icon, kind FROM pages WHERE id=?", (pid,))
        while cur and cur["id"] not in seen and len(out) < 50:
            seen.add(cur["id"])
            out.append({"id": cur["id"], "title": cur["title"], "icon": cur["icon"], "kind": cur["kind"]})
            cur = self.q1("SELECT id, parent_id, title, icon, kind FROM pages WHERE id=?", (cur["parent_id"],)) \
                if cur["parent_id"] else None
        return out[::-1]

    def page(self, pid, with_rows=True) -> dict:
        r = self._row(pid)
        d = self.summary(r)
        d.update(cover=r["cover"], content=_loads(r["content"], []), props=_loads(r["props"], {}),
                 options=_loads(r["options"], {}), rev=r["rev"], trashed_at=r["trashed_at"])
        d["path"] = self.path(pid)
        d["in_trash"] = pid not in self.alive_ids() if not r["trashed_at"] else True
        alive = None
        if r["kind"] == "database":
            d["schema"] = self.schema_of(r)
            d["views"] = _loads(r["views"], [])
            if with_rows:
                d["rows"] = self.rows(pid)
        parent = self.q1("SELECT * FROM pages WHERE id=?", (r["parent_id"],)) if r["parent_id"] else None
        if parent is not None and parent["kind"] == "database":
            d["database"] = {"id": parent["id"], "title": parent["title"], "icon": parent["icon"],
                             "schema": self.schema_of(parent)}
        alive = self.alive_ids()
        d["backlinks"] = [{**self.summary(b), "snippet": md.ref_snippet(_loads(b["content"], []), pid)} for b in self.q(
            "SELECT p.* FROM links l JOIN pages p ON p.id = l.src WHERE l.dst=? AND l.src<>? ORDER BY p.title",
            (pid, pid)) if b["id"] in alive]
        d["children"] = [dict(self.summary(c)) for c in self.q(
            "SELECT * FROM pages WHERE parent_id=? AND trashed_at IS NULL ORDER BY position, created_at", (pid,))]
        return d

    def schema_of(self, row) -> dict:
        s = _loads(row["schema"], {})
        s.setdefault("title_name", "Name")
        s.setdefault("properties", [])
        return s

    def rows(self, db_id) -> list[dict]:
        out = []
        for r in self.q("SELECT * FROM pages WHERE parent_id=? AND trashed_at IS NULL ORDER BY position, created_at",
                        (db_id,)):
            d = self.summary(r)
            d["props"] = _loads(r["props"], {})
            d["cover"] = r["cover"]
            d["has_content"] = r["text"] != ""
            d["preview"] = r["text"][:240]
            out.append(d)
        return out

    # ------------------------------------------------------------------ writing
    def _next_position(self, parent_id):
        row = self.q1("SELECT MAX(position) AS m FROM pages WHERE parent_id IS ?", (parent_id,))
        return (row["m"] if row and row["m"] is not None else -1) + 1

    def _in_trash(self, pid) -> bool:
        """True when the page or one of its ancestors is in the trash."""
        cur, seen = pid, set()
        while cur and cur not in seen and len(seen) < 200:
            seen.add(cur)
            r = self.q1("SELECT parent_id, trashed_at FROM pages WHERE id=?", (cur,))
            if r is None:
                return False
            if r["trashed_at"]:
                return True
            cur = r["parent_id"]
        return False

    def _check_parent(self, parent_id, pid=None):
        if parent_id is None:
            return None
        if not isinstance(parent_id, str):
            raise Invalid("parent_id must be a page id")
        p = self._row(parent_id)
        if self._in_trash(parent_id):             # a page there would be invisible: refuse it
            raise Invalid("the parent page is in the trash")
        depth, cur = 0, p                         # levels above the parent: a child would be one deeper
        while cur["parent_id"] and depth <= MAX_DEPTH:
            depth += 1
            cur = self.q1("SELECT id, parent_id FROM pages WHERE id=?", (cur["parent_id"],))
            if cur is None:
                break
        if depth >= MAX_DEPTH:
            raise Invalid(f"pages can't be nested more than {MAX_DEPTH} levels deep")
        if pid:                                   # refuse cycles: the new parent can't be inside the page
            cur, seen = p, set()
            while cur is not None:
                if cur["id"] == pid:
                    raise Invalid("a page can't be moved inside itself")
                if cur["id"] in seen:
                    break
                seen.add(cur["id"])
                cur = self.q1("SELECT id, parent_id FROM pages WHERE id=?", (cur["parent_id"],)) \
                    if cur["parent_id"] else None
        return p

    def create(self, data: dict) -> dict:
        kind = data.get("kind") or "page"
        if kind not in ("page", "database"):
            raise Invalid("kind must be page or database")
        parent_id = data.get("parent_id") or None
        parent = self._check_parent(parent_id)
        ts = now()
        pid = data.get("id") if isinstance(data.get("id"), str) and re.fullmatch(r"[a-z0-9]{8,32}", data["id"]) \
            and not self.q1("SELECT 1 FROM pages WHERE id=?", (data["id"],)) else new_id()
        content = data.get("content")
        if content is None and data.get("markdown") is not None:
            content = md.to_blocks(str(data["markdown"]), resolve=self.resolve_title)
        content = self._clean_content(content or [])
        schema = data.get("schema") or {}
        views = data.get("views") or []
        if kind == "database":
            schema = self._clean_schema(schema or {"title_name": data.get("title_name") or "Name", "properties": []})
            views = self._clean_views(views or [{"id": new_id(8), "name": data.get("view_name") or "Table",
                                                 "type": "table"}], schema)
        props = {}
        if parent is not None and parent["kind"] == "database":
            props = self._props_for(parent_id, data.get("props") or {})
        position = data.get("position")
        if not isinstance(position, (int, float)):
            position = self._next_position(parent_id)
        options = data.get("options") if isinstance(data.get("options"), dict) else {}
        try:
            with self.tx():
                self.x("INSERT INTO pages(id, parent_id, kind, title, icon, cover, content, props, schema, views, "
                       "options, position, is_template, inline, text, created_at, updated_at) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (pid, parent_id, kind, str(data.get("title") or "")[:2000], str(data.get("icon") or "")[:200],
                        str(data.get("cover") or "")[:2000], json.dumps(content), json.dumps(props),
                        json.dumps(schema), json.dumps(views), json.dumps(options), position,
                        1 if data.get("is_template") else 0, 1 if data.get("inline") else 0, md.to_text(content),
                        ts, ts))
                self._index(pid)
        except sqlite3.IntegrityError:                      # the check above ran outside this write: a race
            raise Taken("this page id is already used")
        return self.page(pid)

    def update(self, pid, data: dict) -> dict:
        # the revision check and the write share one transaction, under the store lock: a save made in between
        # can't be overwritten silently
        with self.tx():
            return self._update(pid, data)

    def _update(self, pid, data: dict) -> dict:
        r = self._row(pid)
        if "rev" in data and data["rev"] is not None and "content" in data and int(data["rev"]) != r["rev"]:
            raise Conflict(self.page(pid))
        sets, args = [], []

        def put(col, val):
            sets.append(f"{col}=?")
            args.append(val)

        for col, limit in (("title", 2000), ("icon", 200), ("cover", 2000)):
            if col in data:
                put(col, str(data[col] or "")[:limit])
        content_changed = False
        if "content" in data or "markdown" in data:
            content = data["content"] if "content" in data else \
                md.to_blocks(str(data.get("markdown") or ""), resolve=self.resolve_title)
            if data.get("append") and "markdown" in data:
                content = _loads(r["content"], []) + content
            content = self._clean_content(content)
            put("content", json.dumps(content))
            put("text", md.to_text(content))
            content_changed = True
        if "props" in data:
            parent = self.q1("SELECT * FROM pages WHERE id=?", (r["parent_id"],)) if r["parent_id"] else None
            if parent is None or parent["kind"] != "database":
                raise Invalid("only database rows have properties")
            merged = {**_loads(r["props"], {}), **(data["props"] or {})} if data.get("merge_props", True) \
                else (data["props"] or {})
            put("props", json.dumps(self._props_for(r["parent_id"], merged)))
        if "schema" in data and r["kind"] == "database":
            put("schema", json.dumps(self._clean_schema(data["schema"])))
        if "views" in data and r["kind"] == "database":
            schema = self._clean_schema(data["schema"]) if "schema" in data else self.schema_of(r)
            put("views", json.dumps(self._clean_views(data["views"], schema)))
        if "options" in data and isinstance(data["options"], dict):
            put("options", json.dumps({**_loads(r["options"], {}), **data["options"]}))
        if "favorite" in data:
            if data["favorite"]:
                m = self.q1("SELECT MAX(favorite) AS m FROM pages")["m"]
                put("favorite", (m or 0) + 1 if not r["favorite"] else r["favorite"])
            else:
                put("favorite", None)
        if "is_template" in data:
            put("is_template", 1 if data["is_template"] else 0)
        if not sets:
            return self.page(pid)
        ts = now()
        put("updated_at", ts)
        sets.append("rev=rev+1")
        with self.tx():
            if content_changed or "title" in data or "props" in data:
                self._snapshot(r)
            self.x(f"UPDATE pages SET {', '.join(sets)} WHERE id=?", (*args, pid))
            self._index(pid)
        return self.page(pid)

    def move(self, pid, parent_id, index=None) -> dict:
        r = self._row(pid)
        parent_id = parent_id or None
        parent = self._check_parent(parent_id, pid)
        if parent is not None and parent["kind"] == "database" and r["kind"] == "database":
            raise Invalid("a database can't be a row of another database")
        siblings = [s["id"] for s in self.q("SELECT id FROM pages WHERE parent_id IS ? AND id<>? "
                                            "ORDER BY position, created_at", (parent_id, pid))]
        index = len(siblings) if index is None else max(0, min(int(index), len(siblings)))
        siblings.insert(index, pid)
        with self.tx():
            for i, sid in enumerate(siblings):
                self.x("UPDATE pages SET position=? WHERE id=?", (i, sid))
            if parent_id != r["parent_id"]:
                self.x("UPDATE pages SET parent_id=?, inline=0, updated_at=? WHERE id=?", (parent_id, now(), pid))
                if parent is not None and parent["kind"] == "database" and r["parent_id"]:
                    self._carry_props(r, parent)
        return self.page(pid)

    def _carry_props(self, r, new_db):
        """A row moved to another database keeps the values whose property exists there (same name and
        type; select options are matched by name and created when missing). The others are dropped."""
        old_db = self.q1("SELECT * FROM pages WHERE id=? AND kind='database'", (r["parent_id"],))
        if old_db is None or old_db["id"] == new_db["id"]:
            return
        old_s, new_s = self.schema_of(old_db), self.schema_of(new_db)
        mine = _loads(r["props"], {})
        before = json.dumps(new_s, sort_keys=True)
        out = {}
        for op in old_s["properties"]:
            if op["id"] not in mine:
                continue
            np_ = next((q for q in new_s["properties"] if q["name"].lower() == op["name"].lower() and q["type"] == op["type"]), None)
            if not np_:
                continue
            v = mine[op["id"]]
            if op["type"] in ("select", "status", "multi_select"):
                names = {o["id"]: o["name"] for o in op.get("options", [])}
                v = ([names[x] for x in v if x in names] if isinstance(v, list) else names.get(v))
            out[np_["id"]] = self._clean_value(np_, v)
        if json.dumps(new_s, sort_keys=True) != before:
            self.x("UPDATE pages SET schema=?, updated_at=? WHERE id=?", (json.dumps(new_s), now(), new_db["id"]))
        self.x("UPDATE pages SET props=? WHERE id=?",
               (json.dumps({k: v for k, v in out.items() if v is not None}), r["id"]))

    def reorder_favorites(self, ids):
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise Invalid("ids must be a list of page ids")
        with self.tx():
            for i, pid in enumerate(ids):
                self.x("UPDATE pages SET favorite=? WHERE id=? AND favorite IS NOT NULL", (i + 1, pid))

    def trash(self, pid) -> dict:
        self._row(pid)
        self.x("UPDATE pages SET trashed_at=? WHERE id=? AND trashed_at IS NULL", (now(), pid))
        return {"ok": True}

    def restore(self, pid) -> dict:
        r = self._row(pid)
        self.x("UPDATE pages SET trashed_at=NULL WHERE id=?", (pid,))
        if r["parent_id"]:
            # keep the parent, unless it is gone or is itself in the trash: then the page goes back to the root
            parent = self.q1("SELECT trashed_at FROM pages WHERE id=?", (r["parent_id"],))
            if parent is None or parent["trashed_at"]:
                self.x("UPDATE pages SET parent_id=NULL, inline=0 WHERE id=?", (pid,))
        return self.page(pid)

    def trashed(self) -> list[dict]:
        out = []
        for r in self.q("SELECT * FROM pages WHERE trashed_at IS NOT NULL ORDER BY trashed_at DESC"):
            d = self.summary(r)
            d["trashed_at"] = r["trashed_at"]
            d["path"] = self.path(r["parent_id"]) if r["parent_id"] else []
            out.append(d)
        return out

    def descendants(self, pid, live: bool = False) -> list[str]:
        """Every page under ``pid``. ``live``: skip trashed pages and what is under them."""
        out, todo = [], [pid]
        while todo:
            cur = todo.pop()
            for c in self.q("SELECT id, trashed_at FROM pages WHERE parent_id=?", (cur,)):
                if live and c["trashed_at"]:
                    continue
                if c["id"] not in out and c["id"] != pid:
                    out.append(c["id"])
                    todo.append(c["id"])
        return out

    # ------------------------------------------------------------------ share links
    def _chain(self, pid) -> list[str]:
        """``pid`` then its ancestors, nearest first (trashed pages included, max 64 levels)."""
        out = []
        cur = pid
        while cur and cur not in out and len(out) < 64:
            r = self.q1("SELECT parent_id FROM pages WHERE id=?", (cur,))
            if r is None:
                break
            out.append(cur)
            cur = r["parent_id"]
        return out

    def in_tree(self, root: str, pid: str) -> bool:
        return root in self._chain(pid)

    def tree_ids(self, root: str) -> set[str]:
        return {root, *self.descendants(root)}

    def linked_ids(self, root: str) -> set[str]:
        """Read-only extension of a share: what the shared pages *show* from outside the tree, i.e. the database of
        every ``database`` block (and, for a view block, only the rows that view lets through) with the pages under
        those rows. A view with a filter we cannot evaluate here shares nothing (fail closed). One level only."""
        tree = self.tree_ids(root)
        out: set[str] = set()
        for pid in tree:
            r = self.q1("SELECT content FROM pages WHERE id=? AND trashed_at IS NULL", (pid,))
            if r is None:
                continue
            stack = _loads(r["content"], [])
            while stack:
                b = stack.pop()
                if not isinstance(b, dict):
                    continue
                stack.extend(b.get("children") or [])
                if b.get("type") != "database":
                    continue
                props = b.get("props") or {}
                db_id, view_id = props.get("pageId"), props.get("viewId")
                if not isinstance(db_id, str) or db_id in tree:
                    continue
                db = self.q1("SELECT * FROM pages WHERE id=? AND kind='database' AND trashed_at IS NULL", (db_id,))
                if db is None or self._in_trash(db_id):
                    continue
                rows = self.rows(db_id)
                if view_id:
                    view = next((v for v in _loads(db["views"], []) if isinstance(v, dict) and v.get("id") == view_id), None)
                    if view is None:
                        continue
                    schema = self.schema_of(db)
                    rows = [x for x in rows if _view_passes(view, schema, x)]
                out.add(db_id)
                for x in rows:
                    out.add(x["id"])
                    out.update(self.descendants(x["id"], live=True))
        return out - tree

    def in_scope(self, root: str, pid: str) -> bool:
        """Readable through the share: in its tree, or shown by a linked database of the tree."""
        return self.in_tree(root, pid) or pid in self.linked_ids(root)

    @staticmethod
    def _share_out(r) -> dict:
        return {k: r[k] for k in r.keys() if k != "token_hash"}

    @staticmethod
    def _share_summary(r) -> dict:
        return {k: r[k] for k in ("id", "page_id", "kind", "created_at", "last_seen_at")}

    def create_share(self, page_id: str, kind: str) -> tuple[dict, str]:
        if kind not in ("read", "edit"):
            raise Invalid("kind must be read or edit")
        page = self._row(page_id)                         # NotFound: unknown page (Markdown-folder pages aren't here)
        if page["is_template"]:
            raise Invalid("a template can't be shared")
        token = secrets.token_urlsafe(16)
        sid, ts = new_id(), now()
        self.x("INSERT INTO shares(id, page_id, kind, token_hash, created_at, last_seen_at) VALUES (?,?,?,?,?,NULL)",
               (sid, page_id, kind, _hash_token(token), ts))
        return self._share_out(self.q1("SELECT * FROM shares WHERE id=?", (sid,))), token

    def shares(self, page_id: str | None = None) -> list[dict]:
        sql = ("SELECT id, page_id, kind, created_at, last_seen_at FROM shares WHERE revoked_at IS NULL"
               + (" AND page_id=?" if page_id is not None else "") + " ORDER BY created_at DESC, rowid DESC")
        return [self._share_summary(r) for r in self.q(sql, (page_id,) if page_id is not None else ())]

    def revoke_share(self, share_id: str) -> dict | None:
        self.x("UPDATE shares SET revoked_at=COALESCE(revoked_at, ?) WHERE id=?", (now(), share_id))
        r = self.q1("SELECT * FROM shares WHERE id=?", (share_id,))
        return self._share_out(r) if r else None

    def share_by_token(self, token: str) -> dict | None:
        if not token:
            return None
        h = _hash_token(token)
        r = self.q1("SELECT * FROM shares WHERE token_hash=? AND revoked_at IS NULL", (h,))
        if r is None or not hmac.compare_digest(r["token_hash"], h):
            return None
        return self._share_out(r)

    def share_token_known(self, token: str) -> bool:
        """True for a token that was issued, even if revoked since (a stale link, not a guess)."""
        return bool(token) and self.q1("SELECT 1 FROM shares WHERE token_hash=?", (_hash_token(token),)) is not None

    def touch_share(self, share_id: str) -> None:
        """Record a visit; writes at most once a minute per share."""
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        self.x("UPDATE shares SET last_seen_at=? WHERE id=? AND (last_seen_at IS NULL OR last_seen_at < ?)",
               (now(), share_id, cutoff))

    def shared_roots_of(self, pid: str) -> list[dict]:
        """Active shares whose page is ``pid`` or one of its ancestors."""
        chain = self._chain(pid)
        if not chain:
            return []
        marks = ",".join("?" * len(chain))
        rows = self.q(f"SELECT id, page_id, kind, created_at, last_seen_at FROM shares "
                      f"WHERE revoked_at IS NULL AND page_id IN ({marks}) ORDER BY created_at DESC, rowid DESC",
                      chain)
        return [self._share_summary(r) for r in rows]

    # ------------------------------------------------------------------ collaborative edit log
    def collab_append(self, pid: str, data: bytes) -> int:
        with self.tx():
            seq = self.q1("SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM collab WHERE page_id=?", (pid,))["n"]
            self.x("INSERT INTO collab(page_id, seq, data, created_at) VALUES (?,?,?,?)", (pid, seq, bytes(data), now()))
        return seq

    def collab_since(self, pid: str, seq: int) -> list[tuple[int, bytes]]:
        return [(r["seq"], bytes(r["data"])) for r in
                self.q("SELECT seq, data FROM collab WHERE page_id=? AND seq>? ORDER BY seq", (pid, seq))]

    def collab_has(self, pid: str) -> bool:
        """True when the page's log holds at least one entry (no need to load it)."""
        return self.q1("SELECT 1 FROM collab WHERE page_id=? LIMIT 1", (pid,)) is not None

    def collab_compact(self, pid: str, upto: int, state: bytes) -> None:
        """Replace every entry up to ``upto`` by one entry holding ``state`` (at seq ``upto``)."""
        with self.tx():
            self.x("DELETE FROM collab WHERE page_id=? AND seq<=?", (pid, upto))
            self.x("INSERT INTO collab(page_id, seq, data, created_at) VALUES (?,?,?,?)",
                   (pid, upto, bytes(state), now()))

    def _ensure_collab_meta(self, pid: str):
        self.x("INSERT OR IGNORE INTO collab_meta(page_id, epoch) VALUES (?, 1)", (pid,))

    def collab_epoch(self, pid: str) -> int:
        with self.tx():
            self._ensure_collab_meta(pid)
            return self.q1("SELECT epoch FROM collab_meta WHERE page_id=?", (pid,))["epoch"]

    def collab_reset(self, pid: str) -> int:
        """Drop the log and bump the epoch: clients on the old epoch must reload the page."""
        with self.tx():
            self._ensure_collab_meta(pid)
            self.x("DELETE FROM collab WHERE page_id=?", (pid,))
            self.x("UPDATE collab_meta SET epoch=epoch+1 WHERE page_id=?", (pid,))
            return self.q1("SELECT epoch FROM collab_meta WHERE page_id=?", (pid,))["epoch"]

    def collab_last_snapshot(self, pid: str) -> str | None:
        """When the live-session history floor last stored a version of ``pid`` (None: never)."""
        with self.tx():
            self._ensure_collab_meta(pid)
            return self.q1("SELECT last_snapshot_at FROM collab_meta WHERE page_id=?", (pid,))["last_snapshot_at"]

    def collab_mark_snapshot(self, pid: str) -> None:
        with self.tx():
            self._ensure_collab_meta(pid)
            self.x("UPDATE collab_meta SET last_snapshot_at=? WHERE page_id=?", (now(), pid))

    def delete_forever(self, pid):
        self._row(pid)
        return {"ok": True, "deleted": self._purge([pid])}

    def _purge(self, roots) -> int:
        """Delete pages and everything under them, in one transaction. A root already removed by an ancestor
        (trashed parent and child) is skipped, so a purge can't stop half way. Uploaded files that were attached
        to these pages go too, unless a remaining page or version still refers to them. Returns the number of pages."""
        ids, dropped = [], []
        with self.tx():
            for root in roots:
                if self.q1("SELECT 1 FROM pages WHERE id=?", (root,)) is None:
                    continue
                for i in [root] + self.descendants(root):
                    if i not in ids:
                        ids.append(i)
            for i in ids:
                self.x("DELETE FROM pages WHERE id=?", (i,))
                self.x("DELETE FROM versions WHERE page_id=?", (i,))
                self.x("DELETE FROM links WHERE src=? OR dst=?", (i, i))
                self.x("DELETE FROM shares WHERE page_id=?", (i,))
                self.x("DELETE FROM collab WHERE page_id=?", (i,))
                self.x("DELETE FROM collab_meta WHERE page_id=?", (i,))
                if self.fts:
                    self.x("DELETE FROM search WHERE id=?", (i,))
            for i in ids:
                for f in self.q("SELECT id FROM files WHERE page_id=?", (i,)):
                    if f["id"] not in dropped and not self._referenced(f["id"]):
                        dropped.append(f["id"])
            for fid in dropped:
                self.x("DELETE FROM files WHERE id=?", (fid,))
        # the bytes go after the commit: a rollback must never leave rows pointing at missing files
        if self.files_dir is not None:
            for fid in dropped:
                (self.files_dir / fid).unlink(missing_ok=True)
        return len(ids)

    def _referenced(self, fid) -> bool:
        """Conservative: any stored text mentioning the file id counts as a reference."""
        return bool(self.q1("SELECT 1 FROM pages WHERE instr(title || icon || cover || content || props || schema "
                            "|| views || options, ?) > 0 LIMIT 1", (fid,))
                    or self.q1("SELECT 1 FROM versions WHERE instr(title || icon || content || props, ?) > 0 "
                               "LIMIT 1", (fid,)))

    def empty_trash(self) -> int:
        return self._purge([r["id"] for r in self.q("SELECT id FROM pages WHERE trashed_at IS NOT NULL")])

    def purge_trash(self, days=TRASH_DAYS):
        limit = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
        return self._purge([r["id"] for r in self.q(
            "SELECT id FROM pages WHERE trashed_at IS NOT NULL AND trashed_at < ?", (limit,))])

    def duplicate(self, pid, parent_id="__same__", as_template=None, title=None) -> dict:
        """Deep copy of a page and everything under it. Links inside the copied subtree follow the copy."""
        r = self._row(pid)
        if self._in_trash(pid):                            # a copy would come back alive: refuse it
            raise Invalid("the page is in the trash")
        ids = [pid] + self.descendants(pid, live=True)     # trashed pages are not revived by a copy
        mapping = {i: new_id() for i in ids}
        target_parent = r["parent_id"] if parent_id == "__same__" else (parent_id or None)
        if target_parent is not None:
            self._check_parent(target_parent)
        ts = now()
        raw = json.dumps
        with self.tx():
            for i in ids:
                src = self._row(i)
                content = _remap(_loads(src["content"], []), mapping)
                props = _remap(_loads(src["props"], {}), mapping)
                if i == pid:
                    parent, pos = target_parent, (src["position"] + 0.5 if target_parent == r["parent_id"]
                                                  else self._next_position(target_parent))
                    t = title if title is not None else src["title"]
                    tmpl = (1 if as_template else 0) if as_template is not None else src["is_template"]
                else:
                    parent, pos, t, tmpl = mapping.get(src["parent_id"], src["parent_id"]), src["position"], \
                        src["title"], src["is_template"]
                self.x("INSERT INTO pages(id, parent_id, kind, title, icon, cover, content, props, schema, views, "
                       "options, position, is_template, inline, text, created_at, updated_at) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (mapping[i], parent, src["kind"], t, src["icon"], src["cover"], raw(content), raw(props),
                        src["schema"], src["views"], src["options"], pos, tmpl, src["inline"], src["text"], ts, ts))
            for i in ids:
                self._index(mapping[i])
        if target_parent == r["parent_id"]:
            sib = [s["id"] for s in self.q("SELECT id FROM pages WHERE parent_id IS ? ORDER BY position, created_at",
                                           (target_parent,))]
            with self.tx():
                for n, sid in enumerate(sib):
                    self.x("UPDATE pages SET position=? WHERE id=?", (n, sid))
        return self.page(mapping[pid])

    def from_template(self, template_id, parent_id, title=None) -> dict:
        return self.duplicate(template_id, parent_id=parent_id, as_template=False, title=title)

    # ------------------------------------------------------------------ versions
    def _snapshot(self, r, force=False):
        """Keep the state *before* an edit: one entry per editing window of VERSION_WINDOW seconds. ``force`` skips the
        window (a wipe must always leave the text in history)."""
        last = self.q1("SELECT id, created_at FROM versions WHERE page_id=? ORDER BY id DESC LIMIT 1", (r["id"],))
        if not force and last and (dt.datetime.now(dt.timezone.utc) - _parse_ts(last["created_at"])).total_seconds() < VERSION_WINDOW:
            return
        self.x("INSERT INTO versions(page_id, created_at, title, icon, content, props) VALUES (?,?,?,?,?,?)",
               (r["id"], r["updated_at"], r["title"], r["icon"], r["content"], r["props"]))
        extra = self.q("SELECT id FROM versions WHERE page_id=? ORDER BY id DESC LIMIT -1 OFFSET ?",
                       (r["id"], MAX_VERSIONS))
        for e in extra:
            self.x("DELETE FROM versions WHERE id=?", (e["id"],))

    def versions(self, pid) -> list[dict]:
        self._row(pid)
        return [{"id": v["id"], "created_at": v["created_at"], "title": v["title"], "words": len(v["content"]) // 6}
                for v in self.q("SELECT id, created_at, title, content FROM versions WHERE page_id=? ORDER BY id DESC",
                                (pid,))]

    def version(self, vid) -> dict:
        v = self.q1("SELECT * FROM versions WHERE id=?", (vid,))
        if not v:
            raise NotFound(vid)
        return {"id": v["id"], "page_id": v["page_id"], "created_at": v["created_at"], "title": v["title"],
                "icon": v["icon"], "content": _loads(v["content"], []), "props": _loads(v["props"], {})}

    def restore_version(self, vid) -> dict:
        v = self.version(vid)
        r = self._row(v["page_id"])
        # force a snapshot of the current state so the restore itself can be undone
        self.x("INSERT INTO versions(page_id, created_at, title, icon, content, props) VALUES (?,?,?,?,?,?)",
               (r["id"], r["updated_at"], r["title"], r["icon"], r["content"], r["props"]))
        data = {"title": v["title"], "icon": v["icon"], "content": v["content"]}
        page = self.update(r["id"], data)
        if v["props"] and page.get("database"):
            page = self.update(r["id"], {"props": v["props"], "merge_props": False})
        return page

    # ------------------------------------------------------------------ search / links
    def _index(self, pid):
        r = self.q1("SELECT id, title, content, text FROM pages WHERE id=?", (pid,))
        if not r:
            return
        content = _loads(r["content"], [])
        self.x("DELETE FROM links WHERE src=?", (pid,))
        mentions = md.page_refs(content, mentions_only=True)
        for dst in md.page_refs(content):
            if dst == pid:
                continue
            # a sub-page block pointing at one's own child is structure, not a backlink (like Notion)
            if dst not in mentions:
                child = self.q1("SELECT 1 FROM pages WHERE id=? AND parent_id=?", (dst, pid))
                if child:
                    continue
            self.x("INSERT OR IGNORE INTO links(src, dst) VALUES (?, ?)", (pid, dst))
        if self.fts:
            self.x("DELETE FROM search WHERE id=?", (pid,))
            self.x("INSERT INTO search(id, title, body) VALUES (?, ?, ?)", (pid, r["title"], r["text"]))

    def reindex(self):
        for r in self.q("SELECT id, content FROM pages"):
            self.x("UPDATE pages SET text=? WHERE id=?", (md.to_text(_loads(r["content"], [])), r["id"]))
            self._index(r["id"])

    def search(self, query: str, limit=30) -> list[dict]:
        query = (query or "").strip()
        alive = self.alive_ids()
        rows = []
        if not query:
            rows = self.q("SELECT * FROM pages WHERE trashed_at IS NULL ORDER BY updated_at DESC LIMIT ?", (limit * 2,))
            return [self._hit(r, "") for r in rows if r["id"] in alive][:limit]
        if self.fts:
            terms = [t for t in "".join(c if c.isalnum() else " " for c in query).split() if t]
            if terms:
                fts_q = " ".join('"' + t.replace('"', "") + '"*' for t in terms)
                try:
                    rows = self.q("SELECT p.*, snippet(search, 2, '\u0002', '\u0003', '…', 12) AS snip, "
                                  "bm25(search, 0, 8.0, 1.0) AS score FROM search JOIN pages p ON p.id = search.id "
                                  "WHERE search MATCH ? ORDER BY score LIMIT ?", (fts_q, limit * 3))
                except sqlite3.OperationalError:
                    rows = []
        if not rows:
            like = "%" + query.replace("%", "").replace("_", "") + "%"
            rows = self.q("SELECT *, '' AS snip FROM pages WHERE title LIKE ? OR text LIKE ? ORDER BY updated_at DESC "
                          "LIMIT ?", (like, like, limit * 3))
        return [self._hit(r, r["snip"]) for r in rows if r["id"] in alive][:limit]

    def _hit(self, r, snip):
        d = self.summary(r)
        d["snippet"] = snip or ""
        d["path"] = [p["title"] for p in self.path(r["parent_id"])] if r["parent_id"] else []
        return d

    # ------------------------------------------------------------------ files
    def add_file(self, name, mime, size, page_id=None) -> str:
        fid = new_id(16)
        self.x("INSERT INTO files(id, name, mime, size, page_id, created_at) VALUES (?,?,?,?,?,?)",
               (fid, name[:200], mime[:100], size, page_id, now()))
        return fid

    def file(self, fid):
        r = self.q1("SELECT * FROM files WHERE id=?", (fid,))
        if not r:
            raise NotFound(fid)
        return dict(r)

    # ------------------------------------------------------------------ validation
    def _clean_content(self, content):
        if not isinstance(content, list):
            raise Invalid("content must be a list of blocks")
        if not all(isinstance(b, dict) for b in content):
            raise Invalid("each block must be an object")
        if not _within_depth(content, MAX_BLOCK_DEPTH):
            raise Invalid(f"blocks nested more than {MAX_BLOCK_DEPTH} levels deep")
        if len(json.dumps(content)) > 20_000_000:
            raise Invalid("page too large")
        return content

    def _clean_schema(self, schema):
        if not isinstance(schema, dict):
            raise Invalid("schema must be an object")
        props, seen = [], set()
        for p in schema.get("properties") or []:
            if not isinstance(p, dict):
                continue
            t = p.get("type") if p.get("type") in PROP_TYPES else "text"
            pid = str(p.get("id") or new_id(6))[:32]
            if pid in seen:
                continue
            seen.add(pid)
            q = {"id": pid, "name": str(p.get("name") or "Property")[:200], "type": t}
            if t in ("select", "multi_select", "status"):
                q["options"] = [{"id": str(o.get("id") or new_id(6))[:32], "name": str(o.get("name") or "")[:200],
                                 "color": o.get("color") if o.get("color") in COLORS else "default",
                                 **({"group": o["group"]} if o.get("group") in ("todo", "doing", "done") else {})}
                                for o in (p.get("options") or []) if isinstance(o, dict) and o.get("name")]
            if t == "relation":
                q["database_id"] = str(p.get("database_id") or "")[:32]
            if t == "number":
                q["format"] = p.get("format") if p.get("format") in ("number", "percent", "euro", "dollar") else "number"
            if t == "date":
                q["time"] = bool(p.get("time"))
            props.append(q)
        return {"title_name": str(schema.get("title_name") or "Name")[:200], "properties": props}

    def _clean_views(self, views, schema):
        if not isinstance(views, list) or not views:
            raise Invalid("a database needs at least one view")
        out = []
        for v in views[:50]:
            if not isinstance(v, dict):
                continue
            w = {k: v[k] for k in ("filters", "sorts", "hidden", "widths", "group_by", "date_prop", "card_cover",
                                   "card_size", "wrap", "order", "filter_mode", "collapsed", "show_empty", "embed_only")
                 if k in v}
            w.update(id=str(v.get("id") or new_id(8))[:32], name=str(v.get("name") or "View")[:200],
                     type=v.get("type") if v.get("type") in VIEW_TYPES else "table")
            out.append(w)
        return out

    def _props_for(self, db_id, props):
        """Clean row values against the database schema; option names never seen before are added to it.
        The schema is read, extended and saved in one transaction: concurrent rows must not overwrite each
        other's new options."""
        with self.tx():
            db_row = self._row(db_id)
            schema = self.schema_of(db_row)
            before = json.dumps(schema, sort_keys=True)
            out = self._clean_props(props, schema)
            if json.dumps(schema, sort_keys=True) != before:
                self.x("UPDATE pages SET schema=?, updated_at=? WHERE id=?", (json.dumps(schema), now(), db_id))
        return out

    def _clean_props(self, props, schema):
        if not isinstance(props, dict):
            raise Invalid("props must be an object")
        types = {p["id"]: p for p in schema.get("properties", [])}
        # accept property names as keys too (handy for scripts): {"Matière": "SISR"}
        by_name = {p["name"].lower(): p for p in schema.get("properties", [])}
        out = {}
        for k, v in props.items():
            p = types.get(k) or by_name.get(str(k).lower())
            if not p:
                continue
            out[p["id"]] = self._clean_value(p, v)
        return {k: v for k, v in out.items() if v is not None}

    def _clean_value(self, p, v):
        t = p["type"]
        if v is None or v == "" or v == []:
            return None
        if t == "number":
            try:
                f = float(v) if not isinstance(v, bool) else None
            except (TypeError, ValueError):
                return None
            # NaN / Infinity are not JSON: a non-finite number is treated like any other invalid number
            return f if f is not None and math.isfinite(f) else None
        if t == "checkbox":
            return bool(v) if not isinstance(v, str) else v.lower() in ("1", "true", "yes", "oui", "x", "✓")
        if t in ("select", "status"):
            return self._option(p, v)
        if t == "multi_select":
            vals = v if isinstance(v, list) else [x.strip() for x in str(v).split(",")]
            ids = [self._option(p, x) for x in vals]
            return [i for i in dict.fromkeys(ids) if i] or None
        if t == "relation":
            vals = v if isinstance(v, list) else [v]
            return [str(x)[:32] for x in vals if x][:200] or None
        if t == "date":
            if isinstance(v, str):
                return {"start": v[:25]}
            if isinstance(v, dict) and v.get("start"):
                d = {"start": str(v["start"])[:25]}
                if v.get("end"):
                    d["end"] = str(v["end"])[:25]
                return d
            return None
        if t in ("created_time", "edited_time"):
            return None
        return str(v)[:10000]

    def _option(self, p, v):
        """Option id for a value given as id or as name (unknown names become new options)."""
        opts = p.setdefault("options", [])
        v = str(v).strip()
        if not v:
            return None
        for o in opts:
            if o["id"] == v:
                return v
        for o in opts:
            if o["name"].lower() == v.lower():
                return o["id"]
        o = {"id": new_id(6), "name": v[:200], "color": COLORS[1 + len(opts) % (len(COLORS) - 1)]}
        opts.append(o)
        return o["id"]


def _remap(obj, mapping):
    """Replace page ids inside blocks / props when a subtree is copied."""
    if isinstance(obj, dict):
        return {k: (mapping.get(v, v) if k in ("pageId", "page_id") and isinstance(v, str) else _remap(v, mapping))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_remap(x, mapping) for x in obj]
    return obj


class _Tx:
    def __init__(self, store):
        self.s = store

    def __enter__(self):
        self.s.lock.acquire()
        self.depth = getattr(self.s, "_tx_depth", 0)
        if self.depth == 0:
            self.s.db.execute("BEGIN")
        self.s._tx_depth = self.depth + 1
        return self

    def __exit__(self, et, ev, tb):
        self.s._tx_depth = self.depth
        try:
            if self.depth == 0:
                self.s.db.execute("ROLLBACK" if et else "COMMIT")
        finally:
            self.s.lock.release()
        return False


def _view_passes(view: dict, schema: dict, row: dict):
    """Server-side twin of the web ``matchFilter`` for the simple rules (select ``is`` / ``is_not``, multi-select
    ``contains``, checkbox). Returns a callable-friendly bool; raises nothing. Unknown rules make the row *not* pass."""
    filters = [f for f in (view.get("filters") or []) if isinstance(f, dict)]
    if not filters:
        return True
    props = {p["id"]: p for p in schema.get("properties", [])}
    def one(f) -> bool:
        p = props.get(f.get("prop"))
        want, op = f.get("value"), f.get("op")
        if p is None or p.get("type") not in ("select", "status", "multi_select", "checkbox"):
            return False
        v = (row.get("props") or {}).get(p["id"])
        t = p["type"]
        if t == "checkbox":
            return bool(v) if op == "checked" else (not v) if op == "unchecked" else False
        if want in (None, ""):
            return True
        if t == "multi_select":
            has = want in (v if isinstance(v, list) else [])
            return has if op == "contains" else (not has) if op == "not_contains" else False
        return (v == want) if op == "is" else (v != want) if op == "is_not" else False
    res = [one(f) for f in filters]
    return any(res) if view.get("filter_mode") == "or" else all(res)
