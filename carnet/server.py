"""The HTTP server: JSON API, uploaded files, web app, login. Python standard library only."""
from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import html
import io
import ipaddress
import json
import logging
import mimetypes
import os
import queue
import re
import secrets
import shutil
import tempfile
import threading
import time
import urllib.parse
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__, ai, grammar, offline, transfer
from . import markdown as md
from .api import API, dumps
from .collab import CollabHub, Stale
from .config import Config
from .mdfolders import MdFolders, parse_spec
from .sanitize import blank_content, clean_blocks
from .store import Invalid, NotFound, Store

log = logging.getLogger("carnet")
STATIC = Path(__file__).parent / "static"
MAX_JSON = 32 * 1024 * 1024
MAX_AI_BODY = 1024 * 1024
MAX_AI_MARKDOWN = 200_000
DRAIN_EXTRA = 64 * 1024 * 1024       # a refused body is read this far past its limit so the client sees the 413
SESSION_DAYS = 90
SSE_PING = 20                       # seconds without an event before a live stream sends a heartbeat comment
MAX_COLLAB_UPDATE = 2 * 1024 * 1024
MAX_AWARENESS = 16 * 1024
MAX_INIT_BODY = 1024   # /init takes no body: a client's stray body is read and dropped up to this size
COLLAB_RX = re.compile(r"/api/collab/([a-z0-9]{4,32})((?:/(?:update|awareness|init|compact))?)")
PAGE_RX = re.compile(r"/api/pages/([a-z0-9]{4,32})")
MOVE_RX = re.compile(r"/api/pages/[a-z0-9]{4,32}/(?:move|restore)")
VERSION_RESTORE_RX = re.compile(r"/api/versions/(\d+)/restore")
SAFE_INLINE = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp", "application/pdf",
               "video/mp4", "video/webm", "video/ogg", "audio/mpeg", "audio/ogg", "audio/wav", "audio/mp4",
               "audio/flac", "audio/x-wav", "text/plain"}

# Static files never change for a given (path, mtime, size): their gzip form is made once. Compressing the main
# bundle (2 MB) took ~80 ms of CPU on every request. Bounded: past the cap the cache starts over.
GZ_CACHE_MAX = 64 * 1024 * 1024
_gz_cache: dict = {}
_gz_size = 0
_gz_lock = threading.Lock()


def gzip_cached(key, body: bytes) -> bytes:
    global _gz_size
    with _gz_lock:
        hit = _gz_cache.get(key)
    if hit is not None:
        return hit
    out = gzip.compress(body, 6)
    with _gz_lock:
        if _gz_size + len(out) > GZ_CACHE_MAX:
            _gz_cache.clear()
            _gz_size = 0
        if key not in _gz_cache:
            _gz_cache[key] = out
            _gz_size += len(out)
    return out


def parse_range(header: str, size: int):
    """One byte range of a Range header: (start, end) inclusive, False when it can't be satisfied (416), or None
    to send the whole file (no header, several ranges, or a syntax we don't understand)."""
    if not header.startswith("bytes=") or "," in header:
        return None
    a, dash, b = header[6:].strip().partition("-")
    if not dash or (a and not a.isdigit()) or (b and not b.isdigit()) or (not a and not b):
        return None
    if size == 0:
        return False
    if not a:                                            # the last N bytes
        n = int(b)
        return (max(0, size - n), size - 1) if n > 0 else False
    start = int(a)
    if start >= size:
        return False
    end = min(int(b), size - 1) if b else size - 1
    return (start, end) if end >= start else None


def _no_constant(name):
    """json.loads hook: NaN / Infinity are not JSON, so they are refused instead of becoming Python floats."""
    raise ValueError(f"{name} is not allowed in JSON")


class App:
    def __init__(self, config: Config, store: Store | None = None):
        self.c = config
        self.store = store or Store(config.db_path, files_dir=config.files_dir)
        self.hub = CollabHub(self.store)
        self._page_locks: dict[str, threading.Lock] = {}
        self._page_locks_guard = threading.Lock()
        self.folders = MdFolders(parse_spec(config.md_folders))
        self.api = API(self.store, self, self.folders)
        # the password is part of the signing key: changing it logs every session out
        self.secret = hashlib.sha256((self.store.secret("session_key") + "\0" + (config.password or "")).encode()).digest()
        self.failures: dict[str, list[float]] = {}
        self.lock = threading.Lock()
        self.assets = self._asset_version()

    def _asset_version(self):
        h = hashlib.sha1(__version__.encode())
        idx = STATIC / "index.html"
        if idx.is_file():
            h.update(idx.read_bytes())
        return h.hexdigest()[:10]

    def page_lock(self, pid: str) -> threading.Lock:
        """The lock that serialises the writes to one page: the epoch check, snapshot, save and reset run under it."""
        with self._page_locks_guard:
            return self._page_locks.setdefault(pid, threading.Lock())

    @property
    def protected(self) -> bool:
        return bool(self.c.password)

    def info(self):
        return {"version": __version__, "title": self.c.title, "base": self.c.base_path, "protected": self.protected,
                "lang": self.c.lang, "theme": self.c.theme, "max_upload_mb": self.c.max_upload_mb, "ai": self.ai_info(),
                "grammar": bool(self.c.grammar_url), "offline": self.c.offline}

    def ai_info(self):
        return {"enabled": self.c.ai_enabled, "name": self.c.ai_name, "models": [l for l, _ in self.c.ai_model_list]}

    # -- sessions: "expiry.signature"
    def make_session(self) -> str:
        exp = str(int(time.time()) + SESSION_DAYS * 86400)
        return exp + "." + hmac.new(self.secret, exp.encode(), hashlib.sha256).hexdigest()

    def check_session(self, value: str) -> bool:
        try:
            exp, sig = value.split(".", 1)
            good = hmac.new(self.secret, exp.encode(), hashlib.sha256).hexdigest()
            return hmac.compare_digest(sig, good) and int(exp) > time.time()
        except (ValueError, AttributeError):
            return False

    def check_token(self, tok: str) -> bool:
        return any(hmac.compare_digest(tok.encode(), t.encode()) for t in self.c.tokens)

    def rate_limited(self, ip: str) -> bool:
        with self.lock:
            now = time.time()
            hits = [t for t in self.failures.get(ip, []) if now - t < 300]
            self.failures[ip] = hits
            return len(hits) >= 8

    def fail(self, ip):
        with self.lock:
            if len(self.failures) > 5000:
                now = time.time()
                self.failures = {k: v for k, v in self.failures.items() if v and now - v[-1] < 300}
            self.failures.setdefault(ip, []).append(time.time())

    def host_allowed(self, host: str) -> bool:
        """Without a password, only answer to IP addresses, localhost and CARNET_ALLOWED_HOSTS: a malicious web
        page could point its own domain name at this address (DNS rebinding) and read the notes otherwise."""
        if self.protected:
            return True
        name = (host or "").strip().lower()
        if name.startswith("["):
            name = name[1:].split("]")[0]
        elif name.count(":") == 1:
            name = name.rsplit(":", 1)[0]
        if not name or name == "localhost" or name.endswith(".localhost") or name in self.c.allowed_hosts:
            return True
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            return False


class Handler(BaseHTTPRequestHandler):
    server_version = "Carnet"
    protocol_version = "HTTP/1.1"
    app: App = None

    def log_message(self, fmt, *args):
        log.info("%s %s", self.client_ip(), fmt % args)

    def client_ip(self):
        # behind a proxy, the right-most X-Forwarded-For entry is the one the proxy itself saw; the left part is
        # whatever the client sent and can be forged
        if self.app.c.trust_proxy and self.headers.get("X-Forwarded-For"):
            return self.headers["X-Forwarded-For"].split(",")[-1].strip()
        return self.client_address[0]

    def send(self, status, body=b"", ctype="application/json; charset=utf-8", headers=None, cache="no-store",
             gz_key=None):
        if isinstance(body, str):
            body = body.encode()
        gz = (len(body) > 1400 and "gzip" in (self.headers.get("Accept-Encoding") or "")
              and ctype.split(";")[0] in ("application/json", "text/html", "text/css", "application/javascript",
                                          "text/javascript", "image/svg+xml", "text/markdown", "text/csv"))
        if gz:
            body = gzip_cached(gz_key, body) if gz_key else gzip.compress(body, 6)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        if gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        hdrs = {"Content-Security-Policy": "frame-ancestors 'self'; object-src 'none'; base-uri 'self'",
                **(headers or {})}
        for k, v in hdrs.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, status, obj, headers=None):
        if status >= 400 and self._has_body() and not getattr(self, "_body_read", False):
            self.close_connection = True
            headers = {**(headers or {}), "Connection": "close"}
        if obj is None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            return
        self.send(status, dumps(obj), headers=headers)

    def cookie(self, name):
        c = cookies.SimpleCookie()
        try:
            c.load(self.headers.get("Cookie") or "")
        except cookies.CookieError:
            return None
        return c[name].value if name in c else None

    def _has_body(self) -> bool:
        return bool(self.headers.get("Transfer-Encoding")) or \
            (self.headers.get("Content-Length") or "0").strip() != "0"

    def _pieces(self):
        """The request body, piece by piece: Content-Length, or Transfer-Encoding: chunked (decoded here).
        Framing errors raise ValueError."""
        te = (self.headers.get("Transfer-Encoding") or "").strip().lower()
        if te:
            if te != "chunked":
                raise ValueError("unsupported Transfer-Encoding")
            while True:
                line = self.rfile.readline(1024)
                if not line.endswith(b"\n"):
                    raise ValueError("body cut")
                try:
                    size = int(line.split(b";", 1)[0].strip(), 16)
                except ValueError:
                    raise ValueError("bad chunk size")
                if size < 0:
                    raise ValueError("bad chunk size")
                if size == 0:
                    while True:                          # optional trailers, then the blank line
                        trailer = self.rfile.readline(65536)
                        if not trailer:
                            raise ValueError("body cut")
                        if trailer in (b"\r\n", b"\n"):
                            return
                left = size
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        raise ValueError("body cut")
                    left -= len(chunk)
                    yield chunk
                if self.rfile.readline(4) not in (b"\r\n", b"\n"):
                    raise ValueError("bad chunk framing")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("bad Content-Length")
        if n < 0:
            raise ValueError("bad Content-Length")
        left = n
        while left > 0:
            chunk = self.rfile.read(min(1 << 20, left))
            if not chunk:
                raise ValueError("body cut")
            left -= len(chunk)
            yield chunk

    def _copy_body(self, sink, limit):
        """Copy the request body into `sink`. Over `limit` bytes the rest is read and dropped (up to 64 MB more)
        so that the client can read the 413 instead of a broken pipe; beyond that the connection is closed."""
        hard = limit + DRAIN_EXTRA
        total, refused = 0, False
        try:
            for piece in self._pieces():
                total += len(piece)
                if total > hard:
                    raise ValueError("too large")
                if total > limit:
                    refused = True
                if not refused:
                    sink.write(piece)
        except ValueError:
            self.close_connection = True
            raise
        self._body_read = True
        if refused:
            raise ValueError("too large")

    def read_raw(self, limit):
        sink = io.BytesIO()
        self._copy_body(sink, limit)
        return sink.getvalue()

    def read_to_file(self, limit) -> Path:
        """Stream the request body to a private temporary file (big uploads never sit in memory). The caller
        deletes or moves it. A refused body is drained so that the client reads the error, not a broken pipe."""
        tmp_dir = self.app.c.data_dir / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=tmp_dir, prefix="upload-")
        path = Path(name)
        try:
            with os.fdopen(fd, "wb") as out:
                self._copy_body(out, limit)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return path

    def read_body(self):
        raw = self.read_raw(MAX_JSON)
        if not raw:
            return {}
        data = json.loads(raw, parse_constant=_no_constant)
        if not isinstance(data, dict):
            raise ValueError("JSON object expected")
        return data

    def auth(self):
        """-> 'open' | 'session' | 'token' | None."""
        h = self.headers.get("Authorization") or ""
        if h.lower().startswith("bearer ") and self.app.check_token(h[7:].strip()):
            return "token"
        if self.app.check_session(self.cookie("carnet_session") or ""):
            return "session"
        if not self.app.protected:
            return "open"
        return None

    # ------------------------------------------------------------------ routing
    def do_HEAD(self):
        self.dispatch("GET")

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PUT(self):
        self.dispatch("POST")

    def do_PATCH(self):
        self.dispatch("POST")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def dispatch(self, method):
        try:
            self._dispatch(method)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            log.exception("error on %s %s", method, self.path)
            try:
                self.json(500, {"error": f"internal error ({type(e).__name__})"})
            except Exception:
                pass

    def cross_site(self) -> bool:
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host"):
            return True
        return self.headers.get("Sec-Fetch-Site") == "cross-site"

    def _dispatch(self, method):
        url = urllib.parse.urlsplit(self.path)
        base = self.app.c.base_path
        path = url.path
        if base:
            if path == base:
                return self.send(301, b"", headers={"Location": base + "/"})
            if not path.startswith(base + "/"):
                return self.json(404, {"error": "not found"})
            path = path[len(base):]
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}

        if path == "/healthz":
            return self.json(200, {"ok": True, "version": __version__})
        if not self.app.host_allowed(self.headers.get("Host", "")):
            log.warning("refused Host %r: add it to CARNET_ALLOWED_HOSTS or set CARNET_PASSWORD", self.headers.get("Host"))
            return self.json(421, {"error": "unknown host name: add it to CARNET_ALLOWED_HOSTS (or set CARNET_PASSWORD)"})
        if path.startswith("/assets/") or path in ("/favicon.svg", "/icon.svg", "/manifest.webmanifest"):
            return self.static(path)
        if path in ("/sw.js", "/sw-lib.js") and method == "GET":
            return self.service_worker(path)
        if path == "/api/login" and method == "POST":
            return self.login()
        if path == "/api/logout" and method == "POST":
            if self.cross_site():
                return self.json(403, {"error": "cross-site request refused"})
            return self.json(200, {"ok": True}, headers={"Set-Cookie": self.session_cookie("", 0)})

        who = self.auth()
        if path.startswith("/files/"):
            if not who:
                return self.json(401, {"error": "unauthorized"})
            return self.serve_file(path)
        if path.startswith("/api/"):
            if not who:
                return self.json(401, {"error": "unauthorized"})
            if method in ("POST", "DELETE") and who in ("session", "open"):
                # browser-reachable (cookie or no password): refuse what another web site can make the browser send.
                # Forms can't send JSON or custom headers, and browsers mark cross-site requests.
                if self.cross_site():
                    return self.json(403, {"error": "cross-site request refused"})
                ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                upload = path in ("/api/files", "/api/import") and self.headers.get("X-Carnet-Upload") == "1"
                if not upload and ctype in ("application/x-www-form-urlencoded", "multipart/form-data", "text/plain"):
                    return self.json(415, {"error": "JSON required"})
            if path in ("/api/convert/markdown", "/api/convert/blocks"):      # no AI needed; never on the share entry
                if method != "POST":
                    return self.json(405, {"error": "method not allowed"})
                return self.convert(path)
            if path in ("/api/ai", "/api/ai/blocks", "/api/ai/chat", "/api/ai/layout"):
                if not self.app.c.ai_enabled:
                    return self.json(404, {"error": "not found"})
                if method != "POST":
                    return self.json(405, {"error": "method not allowed"})
                if path == "/api/ai/chat":
                    return self.ai_chat()
                if path == "/api/ai/layout":
                    return self.ai_layout()
                return self.ai_stream() if path == "/api/ai" else self.ai_blocks()
            if path == "/api/grammar":
                if not self.app.c.grammar_url:
                    return self.json(404, {"error": "not found"})
                if method != "POST":
                    return self.json(405, {"error": "method not allowed"})
                return self.grammar_check()
            if path == "/api/client-log" and method == "POST":
                return self.client_log()
            if path == "/api/files" and method == "POST":
                return self.upload()
            if path == "/api/import" and method == "POST":
                return self.import_upload(query)
            if path == "/api/export.zip" and method == "GET":
                data = transfer.export_zip(self.app.store, self.app.c.files_dir, query.get("root") or None)
                return self.send(200, data, ctype="application/zip",
                                 headers={"Content-Disposition": 'attachment; filename="carnet-export.zip"'})
            if path.startswith("/api/pages/") and path.endswith("/export.md") and method == "GET":
                pid = path.split("/")[3]
                try:
                    text = self.app.api.page_markdown(pid)
                    if self.app.folders.has(pid):                   # a Markdown-folder page: not in the store
                        title = self.app.folders.page(pid)["title"] or "Untitled"
                    else:
                        title = self.app.store.page(pid, with_rows=False)["title"] or "Untitled"
                except NotFound:
                    return self.json(404, {"error": "not found"})
                return self.send(200, text, ctype="text/markdown; charset=utf-8", headers={
                    "Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(title + ".md")})
            if path.startswith("/api/pages/") and path.endswith("/export.csv") and method == "GET":
                pid = path.split("/")[3]
                try:
                    text = transfer.database_csv(self.app.store, pid)
                    title = self.app.store.page(pid, with_rows=False)["title"] or "Database"
                except (NotFound, KeyError):
                    return self.json(404, {"error": "not found"})
                return self.send(200, "\ufeff" + text, ctype="text/csv; charset=utf-8", headers={
                    "Content-Disposition": "attachment; filename*=UTF-8''" + urllib.parse.quote(title + ".csv")})
            mc = COLLAB_RX.fullmatch(path)
            if mc:                                  # before the JSON body is read: the update is raw bytes
                return self.collab(mc.group(2), mc.group(1), None)
            body = {}
            if method in ("POST", "DELETE"):
                try:
                    body = self.read_body()
                except (ValueError, UnicodeDecodeError) as e:
                    if "too large" in str(e):
                        return self.json(413, {"error": "request body too large"})
                    return self.json(400, {"error": f"invalid body ({e})"})
            return self._api(method, path, query, body)

        if method != "GET":
            return self.json(405, {"error": "method not allowed"})
        return self.page(logged_in=bool(who))

    # ------------------------------------------------------------------ owner API: live-edit rules
    def _api(self, method, path, query, body):
        status, out = self._api_out(method, path, query, body)
        return self.json(status, out)

    def _api_out(self, method, path, query, body):
        """The main entry's API call, as (status, object). An outside write resets the live document of its page; a
        collab save (the X-Carnet-Collab header carrying the current epoch) keeps it. Writes to one page run under its
        page lock, so the epoch check, the snapshot, the save and the reset are one step. Moves, trashes and restores
        close the guest streams that are no longer in scope. The share entry calls this too, for guest writes."""
        store = self.app.store
        page = PAGE_RX.fullmatch(path)
        try:
            if method == "POST" and page and ("content" in body or "markdown" in body) \
                    and store.q1("SELECT 1 FROM pages WHERE id=?", (page.group(1),)) is not None:
                return self._save_page(page.group(1), path, query, body)
            version = VERSION_RESTORE_RX.fullmatch(path)
            if method == "POST" and version:
                row = store.q1("SELECT page_id FROM versions WHERE id=?", (int(version.group(1)),))
                if row is not None:
                    return self._restore_version(row["page_id"], path, query, body)
        except Invalid as e:
            return 400, {"error": str(e)}
        scope = (method == "DELETE" and page is not None) or \
                (method == "POST" and MOVE_RX.fullmatch(path) is not None) or \
                (method == "POST" and path == "/api/trash/empty")
        status, out = self.app.api.handle(method, path, query, body)
        if status < 300 and scope:
            self.close_out_of_scope()
        return status, out

    def _save_page(self, pid, path, query, body):
        """A content save. With the current epoch it is a collab save: no conflict check, a history floor if due.
        With no header it is an outside write: the live document is reset after it is applied.
        With a header that is not the current epoch (stale, or from the future) it is refused with 409 stale and
        nothing is applied: a saver that lost the epoch must not overwrite newer content."""
        store, hub = self.app.store, self.app.hub
        hdr = self.headers.get("X-Carnet-Collab")
        if hdr is not None and "content" in body:
            body["content"] = clean_blocks(body["content"])       # guest text can arrive through the saver
        with self.app.page_lock(pid):
            current = store.collab_epoch(pid)
            if hdr is not None and hdr.strip() == str(current):
                body.pop("rev", None)                 # the CRDT already merged it: no conflict check
                # a save that blanks a page with text (a client that saved before its document was rendered) keeps the
                # text in history whatever the history window says: the snapshot is forced
                wipe = "content" in body and blank_content(body["content"]) and not blank_content(store.page(pid)["content"])
                due = hub.maybe_snapshot(pid)
                if due or wipe:
                    with store.tx():
                        store._snapshot(store._row(pid), force=wipe)      # the state before this save
                reset = False
            elif hdr is not None:
                return 409, {"error": "stale", "epoch": current}
            else:
                reset = True
            status, out = self.app.api.handle("POST", path, query, body)
            if status < 300 and reset:
                hub.reset(pid, "changed")
        return status, out

    def _restore_version(self, pid, path, query, body):
        with self.app.page_lock(pid):
            status, out = self.app.api.handle("POST", path, query, body)
            if status < 300:
                self.app.hub.reset(pid, "changed")
        return status, out

    def close_out_of_scope(self):
        """Close the guest streams whose page left its share (moved out, trashed, deleted) or whose share is gone.
        The sets are read before the hub lock is taken: the predicate itself only looks them up."""
        store = self.app.store
        alive = store.alive_ids()
        trees = {s["id"]: store.tree_ids(s["page_id"]) | store.linked_ids(s["page_id"])
                 for s in store.q("SELECT id, page_id FROM shares WHERE revoked_at IS NULL")}

        def out_of_scope(sub):
            if sub.share_id is None:
                return False
            tree = trees.get(sub.share_id)
            return tree is None or sub.page_id not in tree or sub.page_id not in alive

        return self.app.hub.close_where(out_of_scope, "scope")

    # ------------------------------------------------------------------ live edit: SSE stream and POST relay
    def collab(self, path_rest, pid, share):
        """The collab routes. ``share`` is None on the main entry (the owner) or the share row of the guest's link.
        The page must be live and in scope; the POSTs then need the subscriber named in X-Collab-Client, which must
        belong to this page and this share, and be open."""
        query = {k: v[-1] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}
        if path_rest == "/init" and self.command == "POST":
            # /init takes no body; a client may send one anyway. It is read and dropped here, before any early return,
            # or its leftovers corrupt the next request on this keep-alive connection.
            try:
                self.read_raw(MAX_INIT_BODY)
            except ValueError as e:
                return self.body_error(e)
        if not self._collab_page_ok(pid, share):
            return self.json(404, {"error": "not found"})
        if path_rest == "":
            if self.command != "GET":
                return self.json(405, {"error": "method not allowed"})
            return self.collab_stream(pid, share, query)
        if self.command != "POST":
            return self.json(405, {"error": "method not allowed"})
        hub, store = self.app.hub, self.app.store
        sub = self._collab_sub(pid, share)
        if sub is None:
            return self.json(404, {"error": "not found"})
        if path_rest == "/init":
            return self.json(200, {"granted": hub.claim_init(sub)})
        if path_rest == "/awareness":
            try:
                data = self.read_raw(MAX_AWARENESS)
            except ValueError as e:
                return self.body_error(e)
            try:
                hub.post_awareness(sub, data)
            except PermissionError:
                return self.json(404, {"error": "not found"})
            return self.json(204, None)
        epoch = self._epoch_header()
        if epoch is None:
            return self.json(400, {"error": "X-Carnet-Collab: the epoch is expected"})
        if path_rest == "/update":
            try:
                data = self.read_raw(MAX_COLLAB_UPDATE)
            except ValueError as e:
                return self.body_error(e)
            try:
                seq = hub.post_update(sub, data, epoch)
            except Stale:
                return self.json(409, {"error": "stale", "epoch": store.collab_epoch(pid)})
            except PermissionError:
                return self.json(403, {"error": "read-only"})
            return self.json(200, {"seq": seq})
        if path_rest == "/compact":
            try:
                upto = int(query.get("upto", ""))
            except ValueError:
                return self.json(400, {"error": "upto: a number is expected"})
            try:
                state = self.read_raw(MAX_COLLAB_UPDATE)
            except ValueError as e:
                return self.body_error(e)
            try:
                hub.compact(sub, upto, state, epoch)
            except Stale:
                return self.json(409, {"error": "stale", "epoch": store.collab_epoch(pid)})
            except PermissionError:
                return self.json(403, {"error": "read-only"})
            except ValueError as e:
                return self.json(400, {"error": str(e)})
            return self.json(204, None)
        return self.json(404, {"error": "not found"})

    def _collab_page_ok(self, pid, share) -> bool:
        """Collab is refused for unknown, trashed, database and Markdown-folder pages, and for pages outside the share."""
        store = self.app.store
        row = store.q1("SELECT kind FROM pages WHERE id=?", (pid,))
        if row is None or row["kind"] == "database" or self.app.folders.has(pid) or store._in_trash(pid):
            return False
        return share is None or store.in_scope(share["page_id"], pid)

    def _share_state(self, pid, share):
        """None while the share is live and ``pid`` is in its tree; else the close reason: "revoked" or "scope"."""
        row = self.app.store.q1("SELECT revoked_at FROM shares WHERE id=?", (share["id"],))
        if row is None or row["revoked_at"] is not None:
            return "revoked"
        return None if self._collab_page_ok(pid, share) else "scope"

    def _collab_sub(self, pid, share):
        """The open subscriber named by X-Collab-Client, if it belongs to this page and this share. Ids are
        broadcast to every participant, so the id alone is never enough."""
        sub = self.app.hub.get(self.headers.get("X-Collab-Client") or "")
        share_id = share["id"] if share else None
        if sub is None or sub.closed.is_set() or sub.page_id != pid or sub.share_id != share_id:
            return None
        return sub

    def _epoch_header(self):
        try:
            return int(self.headers.get("X-Carnet-Collab") or "")
        except ValueError:
            return None

    def body_error(self, e):
        if "too large" in str(e):
            return self.json(413, {"error": "request body too large"})
        return self.json(400, {"error": f"invalid body ({e})"})

    def collab_stream(self, pid, share, query):
        """Server-sent events for one subscriber: hello, then the stored updates after ``since``, then live events.
        Ends on ``closed`` or when the client goes away (the subscriber leaves the hub)."""
        hub, store = self.app.hub, self.app.store
        try:
            since = int(query.get("since") or 0)
        except ValueError:
            return self.json(400, {"error": "since: a number is expected"})
        name = " ".join(str(query.get("name") or "").split())[:64]
        can_write = share is None or share["kind"] == "edit"
        sub = hub.join(pid, share["id"] if share else None, can_write, name)
        if share is not None:
            # the token was checked before the join: a revoke or a move in between found no subscriber to close
            state = self._share_state(pid, share)
            if state is not None:
                hub.close_where(lambda s: s is sub, state)
        try:
            if sub.needs_snapshot:
                with store.tx():
                    store._snapshot(store._row(pid))           # the history floor before a live session
            self.close_connection = True
            self.send_response(200)
            for k, v in (("Content-Type", "text/event-stream; charset=utf-8"), ("Cache-Control", "no-store"),
                         ("X-Accel-Buffering", "no"), ("X-Content-Type-Options", "nosniff")):
                self.send_header(k, v)
            self.end_headers()
            self._pump(sub, pid, since)
        except OSError:                                       # the client went away (broken pipe, reset, timeout)
            pass
        finally:
            hub.leave(sub)
        return None

    def _pump(self, sub, pid, since):
        def emit(kind, payload):
            self.wfile.write(f"event: {kind}\ndata: {dumps(payload)}\n\n".encode())
            self.wfile.flush()

        kind, payload = sub.q.get()                           # the hello is always queued first
        emit(kind, payload)
        last = since
        for seq, data in ([] if sub.closed.is_set() else self.app.store.collab_since(pid, since)):
            emit("update", {"seq": seq, "data": base64.b64encode(data).decode(), "from": None})
            last = max(last, seq)
        while True:
            try:
                kind, payload = sub.q.get(timeout=SSE_PING)
            except queue.Empty:
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                continue
            if kind == "update":                              # the replay and the queue may overlap
                if payload["seq"] <= last:
                    continue
                last = payload["seq"]
            elif kind == "reset":                             # the log restarts from seq 1
                last = 0
            emit(kind, payload)
            if kind == "closed":
                return

    # ------------------------------------------------------------------ AI assistant
    def _ai_body(self):
        """-> dict, or None once an error response was sent."""
        try:
            raw = self.read_raw(MAX_AI_BODY)
        except ValueError as e:
            self.json(413 if "large" in str(e) else 400, {"error": "too_large" if "large" in str(e) else "invalid_body"})
            return None
        try:
            data = json.loads(raw or b"{}", parse_constant=_no_constant)
            if not isinstance(data, dict):
                raise ValueError("JSON object expected")
            return data
        except (ValueError, UnicodeDecodeError) as e:
            self.json(400, {"error": "invalid_body"})
            return None

    def _related(self, query: str, exclude: str) -> list[dict]:
        """Up to ai.MAX_HITS notes sharing the most words with `query` (one search per significant word)."""
        words = [w for w in dict.fromkeys(re.findall(r"\w{4,}", query.lower()))][:8]
        score: dict[str, list] = {}
        for w in words:
            hits = self.app.store.search(w, 5) + (self.app.folders.search(w, 5) if self.app.folders else [])
            for h in hits:
                if h["id"] != exclude:
                    score.setdefault(h["id"], [0, h])[0] += 1
        best = sorted(score.values(), key=lambda x: -x[0])[:ai.MAX_HITS]
        out = []
        for _, h in best:
            if self.app.folders.has(h["id"]):
                text = self.app.folders.text(h["id"])
            else:
                r = self.app.store.q1("SELECT text FROM pages WHERE id=?", (h["id"],))
                text = r["text"] if r else ""
            out.append({"id": h["id"], "title": h.get("title") or "", "snippet": (text or "")[:ai.HIT_CHARS]})
        return out

    @staticmethod
    def _stand_in_title(body, pid):
        """A page the server doesn't store (a local .carnet file) names itself with ``page_title`` when no
        ``page_id`` is given. None when there is no such title (the server page rules apply); ValueError when
        the title is not a string of 1..500 characters."""
        if pid:
            return None
        t = body.get("page_title")
        if t is None or (isinstance(t, str) and not t.strip()):
            return None
        if not isinstance(t, str) or len(t) > 500:
            raise ValueError("page_title")
        return t

    def convert(self, path):
        """Markdown <-> blocks for the desktop app (local files): {blocks} -> {markdown}, {markdown} -> {blocks}."""
        try:
            body = self.read_body()
        except (ValueError, UnicodeDecodeError) as e:
            if "too large" in str(e):
                return self.json(413, {"error": "request body too large"})
            return self.json(400, {"error": f"invalid body ({e})"})
        store = self.app.store
        try:
            if path == "/api/convert/markdown":
                blocks = body.get("blocks")
                if not isinstance(blocks, list) or not all(isinstance(b, dict) for b in blocks):
                    raise ValueError("blocks: a list of blocks is expected")
                titles = {r["id"]: r["title"] or "Untitled" for r in store.q("SELECT id, title FROM pages")}
                return self.json(200, {"markdown": md.to_markdown(blocks, title_of=titles.get)})
            text = body.get("markdown")
            if not isinstance(text, str):
                raise ValueError("markdown: a string is expected")
            return self.json(200, {"blocks": md.to_blocks(text, resolve=store.resolve_title)})
        except (ValueError, TypeError, KeyError, AttributeError):
            return self.json(400, {"error": "invalid_request"})

    def ai_stream(self):
        body = self._ai_body()
        if body is None:
            return
        pid = str(body.get("page_id") or "")
        try:
            local_title = self._stand_in_title(body, pid)
        except ValueError:
            return self.json(400, {"error": "invalid_request"})
        if local_title is None:
            if self.app.folders.has(pid):
                return self.json(403, {"error": "read_only"})
            try:
                page = self.app.store.page(pid, with_rows=False)
            except NotFound:
                return self.json(404, {"error": "not_found"})
            if pid not in self.app.store.alive_ids():
                return self.json(403, {"error": "in_trash"})
        command = str(body.get("command") or "")
        prompt = str(body.get("prompt") or "")
        titles = {r["id"]: r["title"] or "Untitled" for r in self.app.store.q("SELECT id, title FROM pages")}
        try:
            sel = body.get("selection") or []
            ctx = body.get("context") or []
            if not isinstance(sel, list) or not isinstance(ctx, list):
                raise ValueError("selection and context must be lists of blocks")
            selection_md = md.to_markdown(sel, title_of=titles.get).strip()
            context_md = md.to_markdown(ctx, title_of=titles.get).strip()
            ai.check_selection(command, selection_md)
            hits = self._related(prompt or selection_md[:300], pid) if command in ("custom", "continue") else []
            history = body.get("history") or []
            title = local_title if local_title is not None else (page.get("title") or "")
            messages = ai.build_messages(command=command, prompt=prompt, title=title,
                                         selection_md=selection_md, context_md=context_md, hits=hits,
                                         history=history if isinstance(history, list) else [],
                                         extra_system=self.app.c.ai_system)
        except ai.Refused as e:
            return self.json(413, {"error": e.code})
        except (ValueError, TypeError, KeyError, AttributeError):
            return self.json(400, {"error": "invalid_request"})
        self._ai_sse(messages, None, {"selection_md": ai.clip_selection(selection_md)})

    def _ai_sse(self, messages, model, first):
        """Stream the model's answer to the browser as server-sent events (one request slot while it runs)."""
        if not ai.try_acquire(ai.max_concurrent()):
            return self.json(429, {"error": "too_many_requests"}, headers={"Retry-After": "5"})

        try:
            self.close_connection = True
            self.send_response(200)
            for k, v in (("Content-Type", "text/event-stream; charset=utf-8"), ("Cache-Control", "no-store"),
                         ("X-Accel-Buffering", "no"), ("X-Content-Type-Options", "nosniff"),
                         ("Connection", "close")):
                self.send_header(k, v)
            self.end_headers()

            def event(obj):
                self.wfile.write(b"data: " + dumps(obj).encode() + b"\n\n")
                self.wfile.flush()

            stream = ai.relay(ai.stream_chat(self.app.c, messages, "carnet-" + secrets.token_hex(8), model))
            try:
                if first:
                    event(first)
                for delta in stream:
                    if delta:
                        event({"delta": delta})
                    else:                               # keepalive: a write is how a gone client shows up
                        self.wfile.write(b": \n\n")
                        self.wfile.flush()
                event({"done": True})
            except ai.UpstreamError as e:
                event(e.payload())
            finally:
                stream.close()
        except (BrokenPipeError, ConnectionResetError):
            log.info("AI request cancelled by the client")
        finally:
            ai.release()

    def ai_chat(self):
        """Chat panel: questions and answers about the page, any configured model; never edits the page."""
        body = self._ai_body()
        if body is None:
            return
        pid = str(body.get("page_id") or "")
        try:
            local_title = self._stand_in_title(body, pid)
        except ValueError:
            return self.json(400, {"error": "invalid_request"})
        title = local_title or ""
        if pid:
            if self.app.folders.has(pid):
                title = self.app.folders.page(pid)["title"] or ""
            else:
                try:
                    title = self.app.store.page(pid, with_rows=False).get("title") or ""
                except NotFound:
                    return self.json(404, {"error": "not_found"})
        label = str(body.get("model") or "")
        models = dict(self.app.c.ai_model_list)
        model = models.get(label) or self.app.c.ai_model_list[0][1]
        titles = {r["id"]: r["title"] or "Untitled" for r in self.app.store.q("SELECT id, title FROM pages")}
        try:
            ctx = body.get("context") or []
            if not isinstance(ctx, list):
                raise ValueError("context must be a list of blocks")
            history = body.get("history") or []
            messages = ai.build_chat_messages(title=title, context_md=md.to_markdown(ctx, title_of=titles.get).strip(),
                                              message=str(body.get("message") or ""),
                                              history=history if isinstance(history, list) else [],
                                              extra_system=self.app.c.ai_system)
        except (ValueError, TypeError, KeyError, AttributeError):
            return self.json(400, {"error": "invalid_request"})
        self._ai_sse(messages, model, None)

    def ai_layout(self):
        """Auto layout: the model tells which blocks are titles (level + role) as a JSON text, streamed;
        the browser parses it and changes only block types and colours, never the text."""
        body = self._ai_body()
        if body is None:
            return
        pid = str(body.get("page_id") or "")
        try:
            local_title = self._stand_in_title(body, pid)
        except ValueError:
            return self.json(400, {"error": "invalid_request"})
        if local_title is None:
            if self.app.folders.has(pid):
                return self.json(403, {"error": "read_only"})
            try:
                page = self.app.store.page(pid, with_rows=False)
            except NotFound:
                return self.json(404, {"error": "not_found"})
            if pid not in self.app.store.alive_ids():
                return self.json(403, {"error": "in_trash"})
        try:
            blocks = body.get("blocks")
            if not isinstance(blocks, list):
                raise ValueError("blocks expected")
            title = local_title if local_title is not None else (page.get("title") or "")
            messages = ai.build_layout_messages(title=title, blocks=blocks)
        except (ValueError, TypeError, AttributeError):
            return self.json(400, {"error": "invalid_request"})
        self._ai_sse(messages, self.app.c.layout_model, None)

    def ai_blocks(self):
        body = self._ai_body()
        if body is None:
            return
        text = body.get("markdown")
        if not isinstance(text, str):
            return self.json(400, {"error": "markdown_expected"})
        if len(text) > MAX_AI_MARKDOWN:
            return self.json(413, {"error": "too_large"})
        return self.json(200, {"blocks": md.to_blocks(text, resolve=self.app.store.resolve_title)})

    def client_log(self):
        """An error seen in the browser (uncaught error, failed render, stale bundle): written to the server log.

        The browser keeps no trace once the tab is closed, so this is the only way to know why a button stopped working."""
        try:
            body = self.read_body()
        except (ValueError, UnicodeDecodeError):
            return self.json(400, {"error": "bad json"})
        def clip(v, n):
            return " ".join(str(v or "").split())[:n]
        log.warning("client error [%s] %s | %s | at %s", clip(body.get("kind"), 20), clip(body.get("message"), 300),
                    clip(body.get("stack"), 1200), clip(body.get("url"), 200))
        return self.json(200, {"ok": True})

    def grammar_check(self):
        """Spelling and grammar of a text (LanguageTool): {text, language?} -> {matches: [...]}."""
        body = self._ai_body()
        if body is None:
            return
        text, lang = body.get("text"), body.get("language") or self.app.c.grammar_lang
        if not isinstance(text, str) or not isinstance(lang, str):
            return self.json(400, {"error": "text_expected"})
        if len(text) > grammar.MAX_TEXT:
            return self.json(413, {"error": "too_large"})
        if lang not in grammar.LANGS and lang != self.app.c.grammar_lang:
            return self.json(400, {"error": "language"})
        try:
            matches = grammar.check(self.app.c.grammar_url, text, lang)
        except Exception as e:                              # server down, timeout, bad answer
            log.warning("grammar check failed: %s", e)
            return self.json(502, {"error": "grammar_unavailable"})
        return self.json(200, {"matches": matches})

    # ------------------------------------------------------------------ uploads & files
    def upload(self, limit=None):
        """``limit``: the most bytes accepted (default CARNET_MAX_UPLOAD_MB)."""
        name = urllib.parse.unquote(self.headers.get("X-Filename") or "file")
        if limit is None:
            limit = self.app.c.max_upload_mb * 1024 * 1024
        try:
            tmp = self.read_to_file(limit)
        except ValueError as e:
            return self.json(413 if "large" in str(e) else 400, {"error": f"upload refused ({e})"})
        mime = (self.headers.get("Content-Type") or "").split(";")[0].strip() or None
        if mime in ("application/octet-stream", ""):
            mime = None
        size = tmp.stat().st_size
        try:
            url = transfer.save_file(self.app.store, self.app.c.files_dir, name, tmp, mime,
                                     self.headers.get("X-Page-Id") or None)
        finally:
            tmp.unlink(missing_ok=True)
        return self.json(200, {"url": url, "name": name, "size": size})

    def import_upload(self, query):
        name = urllib.parse.unquote(self.headers.get("X-Filename") or "import.zip")
        try:
            data = self.read_to_file(self.app.c.max_import_mb * 1024 * 1024)
        except ValueError as e:
            return self.json(413 if "large" in str(e) else 400, {"error": f"import refused ({e})"})
        try:
            stats = transfer.import_upload(self.app.store, self.app.c.files_dir, name, data,
                                           query.get("parent_id") or None, query.get("databases", "1") != "0")
        except (ValueError, OSError) as e:
            return self.json(400, {"error": str(e)})
        except Exception as e:                        # a corrupt zip
            log.exception("import failed")
            return self.json(400, {"error": f"import failed ({type(e).__name__})"})
        finally:
            data.unlink(missing_ok=True)
        return self.json(200, stats)

    def serve_file(self, path):
        parts = path.split("/")
        fid = parts[2] if len(parts) > 2 else ""
        try:
            f = self.app.store.file(fid)
        except NotFound:
            return self.json(404, {"error": "not found"})
        p = self.app.c.files_dir / fid
        if not fid.isalnum() or not p.is_file():
            return self.json(404, {"error": "not found"})
        mime = f["mime"] or "application/octet-stream"
        inline = mime in SAFE_INLINE
        disp = ("inline" if inline else "attachment") + "; filename*=UTF-8''" + urllib.parse.quote(f["name"])
        size = p.stat().st_size
        headers = {"Content-Disposition": disp, "Accept-Ranges": "bytes",
                   # uploaded HTML/SVG never runs as this site: served as a download inside a sandbox
                   "Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self' data:; media-src 'self'; "
                                              "style-src 'unsafe-inline'"}
        rng = parse_range(self.headers.get("Range") or "", size)
        if rng is False:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start, end = rng or (0, size - 1)
        status = 206 if rng else 200
        if rng:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        self.send_response(status)
        self.send_header("Content-Type", mime if inline else "application/octet-stream")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "private, max-age=31536000, immutable")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command == "HEAD":
            return
        with p.open("rb") as fh:                         # streamed: a big video is never held in memory
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(1 << 20, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    # ------------------------------------------------------------------ pages
    def page(self, logged_in=True):
        c = self.app.c
        idx = STATIC / "index.html"
        if not idx.is_file():
            return self.send(503, "<h1>Carnet: the web app is not built</h1><p>Run <code>cd web && npm ci && "
                             "npm run build</code>.</p>", ctype="text/html; charset=utf-8")
        raw = idx.read_text(encoding="utf-8")
        boot = {"base": c.base_path, "protected": self.app.protected, "loggedIn": logged_in, "version": __version__,
                "title": c.title, "lang": c.lang, "theme": c.theme, "maxUploadMb": c.max_upload_mb,
                "ai": self.app.ai_info(), "grammar": bool(c.grammar_url), "offline": c.offline,
                "share": bool(c.share_port), "ownerName": c.owner_name}
        raw = (raw.replace("<!--BASE-->", f'<base href="{html.escape(c.base_path)}/">')
                  .replace("{{TITLE}}", html.escape(c.title))
                  .replace("{{BOOT}}", json.dumps(boot).replace("<", "\\u003c"))
                  .replace("<!--EXTRA_HEAD-->", c.extra_head)
                  .replace("<!--EXTRA_BODY-->", c.extra_body))
        # only this page's own <script> tags run: an injected script (XSS) has no nonce. Shiki needs WebAssembly.
        nonce = secrets.token_urlsafe(18)
        raw = re.sub(r"<script\b", f'<script nonce="{nonce}"', raw)
        csp = (f"script-src 'self' 'nonce-{nonce}' 'wasm-unsafe-eval'; frame-ancestors 'self'; object-src 'none'; "
               "base-uri 'self'; form-action 'self'")
        self.send(200, raw, ctype="text/html; charset=utf-8", cache="no-cache", headers={"Content-Security-Policy": csp})

    def service_worker(self, path):
        """Offline mode: the worker (rendered with this build's files) and its helpers. 404 when off, which also
        makes browsers drop a worker installed before the option was turned off."""
        c = self.app.c
        if not c.offline:
            return self.json(404, {"error": "offline mode is off (CARNET_OFFLINE)"})
        if path == "/sw-lib.js":
            body = offline.LIB.read_bytes()
        else:
            body = offline.render_sw(STATIC, __version__, c.base_path).encode()
        self.send(200, body, ctype="text/javascript; charset=utf-8", cache="no-cache",
                  headers={"Service-Worker-Allowed": f"{c.base_path}/"})

    def static(self, path):
        c = self.app.c
        if path == "/manifest.webmanifest":
            m = {"name": c.title, "short_name": c.title, "start_url": f"{c.base_path}/", "scope": f"{c.base_path}/",
                 "display": "standalone", "background_color": "#191919", "theme_color": "#191919",
                 "icons": [{"src": f"{c.base_path}/icon.svg", "sizes": "any", "type": "image/svg+xml",
                            "purpose": "any maskable"}]}
            return self.send(200, json.dumps(m), ctype="application/manifest+json", cache="no-cache")
        name = "icon.svg" if path == "/favicon.svg" else path.lstrip("/")
        f = (STATIC / name).resolve()
        if not str(f).startswith(str(STATIC.resolve()) + os.sep) or not f.is_file():
            return self.json(404, {"error": "not found"})
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        if f.suffix == ".js":
            ctype = "text/javascript"
        if ctype.startswith("text/") or ctype in ("application/javascript", "image/svg+xml"):
            ctype += "; charset=utf-8"
        cache = "public, max-age=31536000, immutable" if path.startswith("/assets/") else "no-cache"
        st = f.stat()
        self.send(200, f.read_bytes(), ctype=ctype, cache=cache, gz_key=(str(f), st.st_mtime_ns, st.st_size))

    def session_cookie(self, value, max_age):
        c = self.app.c
        parts = [f"carnet_session={value}", f"Path={c.base_path or '/'}", f"Max-Age={max_age}", "HttpOnly",
                 "SameSite=Strict"]
        if c.secure_cookie:
            parts.append("Secure")
        return "; ".join(parts)

    def login(self):
        ip = self.client_ip()
        if self.app.rate_limited(ip):
            return self.json(429, {"error": "too many attempts, wait 5 minutes"})
        if self.cross_site():
            return self.json(403, {"error": "cross-site request refused"})
        try:
            body = self.read_body()
        except ValueError:
            return self.json(400, {"error": "invalid body"})
        if not self.app.protected:
            return self.json(200, {"ok": True})
        if not hmac.compare_digest(str(body.get("password") or "").encode(), self.app.c.password.encode()):
            self.app.fail(ip)
            time.sleep(0.6)
            return self.json(401, {"error": "wrong password"})
        return self.json(200, {"ok": True},
                         headers={"Set-Cookie": self.session_cookie(self.app.make_session(), SESSION_DAYS * 86400)})


def _janitor(store: Store):
    while True:
        try:
            n = store.purge_trash()
            if n:
                log.info("trash: %d page(s) older than 30 days deleted", n)
        except Exception:
            log.exception("trash purge failed")
        time.sleep(6 * 3600)


def make_app(config: Config) -> App:
    os.umask(0o077)                     # the database, its WAL files and uploads: owner only
    data = Path(config.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    try:
        data.chmod(0o700)
    except OSError:                     # e.g. a volume owned by someone else: leave it
        pass
    shutil.rmtree(data / "tmp", ignore_errors=True)       # uploads cut by a restart
    app = App(config)
    for f in Path(config.data_dir).glob("carnet.db*"):
        f.chmod(0o600)
    return app


def serve(config: Config):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if config.password == "change-me":
        raise SystemExit("CARNET_PASSWORD is still 'change-me' (from .env.example): pick your own password in .env.")
    app = make_app(config)
    threading.Thread(target=_janitor, args=(app.store,), daemon=True).start()
    handler = type("BoundHandler", (Handler,), {"app": app})
    httpd = ThreadingHTTPServer((config.host, config.port), handler)
    httpd.daemon_threads = True
    mode = "password" if app.protected else "open (no login - keep it on a trusted network)"
    if not app.protected and config.host not in ("127.0.0.1", "localhost", "::1"):
        log.warning("No CARNET_PASSWORD is set and Carnet listens on %s: anyone who can reach this port can read "
                    "and change your notes. Set CARNET_PASSWORD unless the network is trusted.", config.host)
    log.info("Carnet %s on http://%s:%s%s/  data=%s  auth=%s",
             __version__, config.host, config.port, config.base_path, config.data_dir, mode)
    share = None
    if config.share_port is not None:                  # off unless CARNET_SHARE_PORT is set
        share = make_share_server(config, app, config.share_port)
        threading.Thread(target=share.serve_forever, daemon=True).start()
        log.info("Share links on http://%s:%s/s/<token>/  origin=%s", config.share_host, config.share_port,
                 config.share_origin or "(not set)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        if share is not None:
            share.shutdown()
            share.server_close()


def make_server(config: Config, port: int = 0):
    """A server on a free port, for tests: returns (httpd, app)."""
    app = make_app(config)
    handler = type("BoundHandler", (Handler,), {"app": app})
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    httpd.daemon_threads = True
    return httpd, app


def make_share_server(config: Config, app: App, port: int = 0):
    """The share listener: its own handler class (an allowlist, see share.py), bound to CARNET_SHARE_HOST.
    Tests run it next to make_server, on the same App. Returns the httpd (not started)."""
    from .share import RateLimiter, ShareHandler, TouchThrottle, UploadQuota
    handler = type("BoundShareHandler", (ShareHandler,), {
        "app": app, "limits": RateLimiter(), "quota": UploadQuota(), "touches": TouchThrottle()})
    httpd = ThreadingHTTPServer((config.share_host, port), handler)
    httpd.daemon_threads = True
    return httpd
