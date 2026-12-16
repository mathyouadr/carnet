# Share links and real-time co-editing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** "Anyone with the link" read/edit sharing of a page tree through a separate, allowlisted share entry, plus live co-editing of page text (Yjs in the browser, the Python server as a blind relay).

**Architecture:** One Carnet process, two listeners: the main entry (unchanged + owner share management + collab routes) and an optional share entry whose handler only knows `/s/<token>/…` routes, each guarded by a single scope check. Browsers run Yjs through BlockNote's collaboration extension and a small SSE + POST provider; the server stores opaque update logs per page and fans them out. The JSON `content` stays the source for search, Markdown, history and AI, saved by one elected "saver" client.

**Tech Stack:** Python 3.12 stdlib (no new server dependency), SQLite, React + BlockNote 0.57, `yjs` + `y-protocols` (web only), `node --test`, `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-16-sharing-collab-design.md` (read it first; this plan argues from it).

## Global Constraints

- Branch `share-collab`, worktree `~/projects/carnet-share` (`web/node_modules` is a symlink: never `git add -A`, add paths explicitly).
- Server: **zero** new Python dependencies. Web may add `yjs` and `y-protocols` only.
- Share entry is off unless `CARNET_SHARE_PORT` is set. With it off, nothing changes for existing users.
- Config: `CARNET_SHARE_HOST` (default `127.0.0.1`), `CARNET_SHARE_PORT` (default unset), `CARNET_SHARE_ORIGIN` (e.g. `https://share.example.org`), `CARNET_SHARE_TRUSTED_PROXY` (one IP, optional), `CARNET_SHARE_MAX_UPLOAD_MB` (default 20), `CARNET_SHARE_QUOTA_MB` (default 500, total guest uploads per share).
- Tokens: `secrets.token_urlsafe(16)`, stored as `sha256` hex only; compare with `hmac.compare_digest`.
- Guests never get: search, graph, favourites, settings, import/export, AI, versions, trash emptying, delete forever, templates outside the tree, `EXTRA_HEAD`/`EXTRA_BODY` (host skin).
- Share-entry responses always carry `X-Robots-Tag: noindex`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, no `Set-Cookie`.
- Collab header: `X-Carnet-Collab: <epoch>` on saver saves. Max collab update body 2 MB; awareness 16 KB.
- History floor during live sessions: a version at most every 10 min (`COLLAB_SNAPSHOT_EVERY = 600` s).
- Python tests: `python3 -m unittest discover -s tests -t .`; web tests: `cd web && npm test`; build: `cd web && npm run build` (only in the worktree; prod is `~/projects/carnet`, untouched until merge).
- UI strings in English in code, French in `web/src/i18n.ts`.

## Review Focus

1. A guest pastes or types a mention/link to a page outside the tree: fetching it answers 404 on the share entry and the mention renders greyed, not clickable (tests in Task 5 and Task 8).
2. A guest's connection drops mid-typing and comes back: the provider resumes from its last `seq` without duplicating or losing text (test in Task 6).
3. The owner moves the shared page's child out of the tree (or trashes an ancestor) while a guest has it open: the guest's stream closes with `scope` and later posts get 404 (test in Task 4).
4. Someone pastes a huge block of text (≥ 2 MB update): the server answers 413, the client shows "too large to sync" and reloads, the server log stays sane (test in Task 4).
5. A database row page is co-edited (rows have editor content): collab works for row pages; the database page itself never opens a collab stream (test in Task 7).

---

### Task 1: Storage — shares, collab log, tree scope

**Files:**
- Modify: `carnet/store.py` (SCHEMA, new methods after `descendants`), `carnet/config.py` (share settings)
- Test: `tests/test_share_store.py`

**Interfaces:**
- Produces:
  - `Store.create_share(page_id: str, kind: str) -> tuple[dict, str]` → (share row without hash, token). `kind in ("read","edit")`, page must exist, not a Markdown-folder page, not a template.
  - `Store.shares(page_id: str | None = None) -> list[dict]` (active only, newest first): `{id, page_id, kind, created_at, last_seen_at}`.
  - `Store.revoke_share(share_id: str) -> dict | None` (sets `revoked_at`, returns the row).
  - `Store.share_by_token(token: str) -> dict | None` (None if unknown or revoked).
  - `Store.touch_share(share_id: str) -> None` (updates `last_seen_at` at most once a minute).
  - `Store.in_tree(root: str, pid: str) -> bool` (walk `parent_id`, max depth 64, trashed pages count as in the tree).
  - `Store.tree_ids(root: str) -> set[str]` (root + all descendants, live and trashed).
  - `Store.shared_roots_of(pid: str) -> list[dict]` (active shares whose page is `pid` or an ancestor).
  - `Store.collab_append(pid: str, data: bytes) -> int` (new `seq`), `collab_since(pid: str, seq: int) -> list[tuple[int, bytes]]`, `collab_compact(pid: str, upto: int, state: bytes) -> None`, `collab_epoch(pid: str) -> int`, `collab_reset(pid: str) -> int` (clears log, returns new epoch).
  - Tables: `shares(id TEXT PK, page_id, kind, token_hash UNIQUE, created_at, revoked_at, last_seen_at)`, `collab(page_id, seq INTEGER, data BLOB, created_at, PK(page_id, seq))`, `collab_meta(page_id PK, epoch INTEGER NOT NULL DEFAULT 1, last_snapshot_at TEXT)`.
  - `Config` fields: `share_host, share_port, share_origin, share_trusted_proxy, share_max_upload_mb, share_quota_mb` read from the env names in Global Constraints.

- [ ] **Step 1: Write failing tests** in `tests/test_share_store.py`:
  - `test_token_is_stored_hashed`: after `create_share`, no column of `shares` contains the token; `share_by_token(token)["page_id"] == pid`.
  - `test_revoked_token_is_unknown`: revoke → `share_by_token(token) is None`; `shares()` no longer lists it.
  - `test_in_tree`: root A, child B, grandchild C, sibling D → `in_tree(A,C)` True, `in_tree(A,D)` False, `in_tree(B,A)` False; after `move(C, D)` → `in_tree(A,C)` False.
  - `test_trashed_child_still_in_tree`: trash B → `in_tree(A,B)` True, `B in tree_ids(A)`.
  - `test_shared_roots_of`: share A, `shared_roots_of(C)` returns the A share.
  - `test_collab_log`: append 3 → seqs 1,2,3; `since(1)` → seqs 2,3; `compact(upto=2, state=b"S")` → `since(0)` = `[(2,b"S"),(3,…)]`; `reset` → epoch 2 and `since(0) == []`.
  - `test_share_rejects_markdown_folder_and_bad_kind`: `kind="admin"` → `Invalid`; unknown page → `NotFound`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_share_store -v` → FAIL (methods missing).
- [ ] **Step 3: Implement** the schema, methods and config fields. `share_by_token` hashes then looks up by `token_hash` (unique index), then `hmac.compare_digest` on the hex.
- [ ] **Step 4: Run** `python3 -m unittest discover -s tests -t .` → all PASS.
- [ ] **Step 5: Commit** `git add carnet/store.py carnet/config.py tests/test_share_store.py && git commit -m "store: share links (hashed tokens), tree scope, collab update log"`

### Task 2: Server-side content sanitiser

**Files:**
- Create: `carnet/sanitize.py`
- Test: `tests/test_sanitize.py`

**Interfaces:**
- Produces: `safe_url(u: str) -> str` ("" when refused; allows `http:`, `https:`, `mailto:`, and paths starting with `/files/`), `clean_blocks(blocks: list) -> list` (raises `Invalid` if not a list of dicts), `BLOCK_PROPS: dict[str, set[str]]`.
- `BLOCK_PROPS` = the editor schema: BlockNote defaults (`paragraph, heading, quote, bulletListItem, numberedListItem, checkListItem, toggleListItem, codeBlock, table, image, video, audio, file, divider, column, columnList`) plus Carnet blocks from `web/src/editor/schema.tsx` (`math, callout, pageLink, database, embed, toc, diagram, whiteboard`) and inline `pageMention, inlineMath`. Copy each type's prop names from the schema files.

- [ ] **Step 1: Failing tests**: unknown block type dropped (children kept, lifted); unknown prop removed; `link` inline with `href="javascript:alert(1)"` becomes plain text; `image.url = "data:text/html,…"` → `""`; `embed.url` keeps `https://…`; `file.url="/files/abc/x.pdf"` kept; nested children cleaned; a valid page JSON from `tests/test_markdown.py` fixtures round-trips unchanged.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_sanitize -v` → FAIL.
- [ ] **Step 3: Implement** recursively over `content` (list of inline nodes, or `tableContent` rows/cells) and `children`.
- [ ] **Step 4: Run** all Python tests → PASS.
- [ ] **Step 5: Commit** `git add carnet/sanitize.py tests/test_sanitize.py && git commit -m "sanitize: server-side allowlist for blocks, props and URLs"`

### Task 3: Collab hub (in-memory fan-out)

**Files:**
- Create: `carnet/collab.py`
- Test: `tests/test_collab.py`

**Interfaces:**
- Consumes: Task 1 `collab_*` store methods.
- Produces:
  - `class Sub`: `id: str`, `page_id`, `share_id: str | None`, `can_write: bool`, `name: str`, `q: queue.Queue[tuple[str, dict]]`, `closed: threading.Event`.
  - `class CollabHub(store)`:
    - `join(page_id, share_id, can_write, name) -> Sub` (puts `("hello", {client, epoch, saver})` first),
    - `leave(sub) -> None` (re-elects saver, broadcasts `("saver", {client})`),
    - `post_update(sub, data: bytes, epoch: int) -> int` (raises `Stale` if epoch ≠ current, `PermissionError` if not `can_write`; appends, broadcasts `("update", {seq, data_b64, from})` to others),
    - `post_awareness(sub, data: bytes) -> None` (broadcast only, `("awareness", …)`),
    - `claim_init(sub) -> bool` (True for exactly one writer while the log is empty and epoch unchanged),
    - `compact(sub, upto: int, state: bytes) -> None` (writer only),
    - `reset(page_id, reason: str) -> int` (store reset, broadcast `("reset", {epoch, reason})`),
    - `close_where(pred: Callable[[Sub], bool], reason: str) -> int` (sends `("closed", {reason})`, sets `closed`),
    - `saver(page_id) -> str | None` (earliest joined writer still connected),
    - `maybe_snapshot(page_id) -> bool` (True when ≥ `COLLAB_SNAPSHOT_EVERY` s since `last_snapshot_at`, or when `last_snapshot_at` is not today, which covers "a version before the first session of the day"; `join` of the first writer of a page calls it too; the caller then forces `Store._snapshot`).
  - Exceptions `Stale(Exception)`.
- Thread-safe: one `threading.Lock` for the registry; queues are per subscriber; a full queue (> 1000 items) closes that subscriber with `reason="slow"`.

- [ ] **Step 1: Failing tests**: two subs on one page → update from A reaches B, not A; read-only sub can't post (`PermissionError`); stale epoch → `Stale`; `claim_init` True once across 5 threads; saver = first writer, after `leave` the next writer gets a `saver` event; `reset` sends `reset` to all and clears the log; `close_where(lambda s: s.share_id == "x")` closes only those; awareness is never stored (`collab_since` unchanged).
- [ ] **Step 2: Run** `python3 -m unittest tests.test_collab -v` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** all Python tests → PASS.
- [ ] **Step 5: Commit** `git add carnet/collab.py tests/test_collab.py && git commit -m "collab: in-memory relay hub (fan-out, saver election, init lock, reset)"`

### Task 4: Main entry — owner share management, collab routes, outside-write resets

**Files:**
- Modify: `carnet/server.py` (`App.__init__` creates `self.hub = CollabHub(self.store)`; new routes in `_dispatch` before `self.app.api.handle`; helper `collab_stream(pid, sub)`), `carnet/api.py` (docstring routes)
- Test: `tests/test_collab_http.py`, `tests/test_shares_owner.py`

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces (main entry, owner only, same auth/cross-site rules as other `/api/` POSTs):
  - `GET /api/shares?page_id=` → `{results: [...]}`; `POST /api/shares {page_id, kind}` → `{share, url}` with `url = CARNET_SHARE_ORIGIN + "/s/" + token` (`url` null and 409 `{"error":"sharing is off"}` when no share port); `DELETE /api/shares/<id>` → revokes **and** `hub.close_where(share_id == id, "revoked")`.
  - Collab (shared by both entries, implemented once as `Handler.collab(path_rest, pid, share)` where `share` is None on the main entry):
    - `GET  …/collab/<pid>?since=N&name=X` → `text/event-stream`; events `hello|update|awareness|saver|reset|closed`, `data:` = JSON; first sends backlog after `since` as `update` events; heartbeat comment every 20 s; ends on `closed` or client disconnect (then `hub.leave`).
    - `POST …/collab/<pid>/update` (raw body, `Content-Type: application/octet-stream`, `X-Carnet-Collab: <epoch>`, `X-Collab-Client: <sub id>`) → `{seq}`; 409 `{"error":"stale","epoch":E}`; 413 over 2 MB.
    - `POST …/collab/<pid>/awareness` (raw, ≤ 16 KB) → 204.
    - `POST …/collab/<pid>/init` → `{granted: bool}`; `POST …/collab/<pid>/compact?upto=N` (raw state) → 204.
    - Collab refused (404) for databases and Markdown-folder pages.
  - Outside writes: in `_dispatch`, for `POST /api/pages/<id>` with `content` or `markdown`, and `POST /api/versions/<v>/restore`: if `X-Carnet-Collab` equals the current epoch → drop `rev` from the body (no conflict check); otherwise, after a 200, `hub.reset(pid, "changed")`. A collab save with matching epoch also calls `hub.maybe_snapshot` and forces `_snapshot` when it says so.
  - Scope changes: after `move`, `trash`, `DELETE`, `restore` on the main entry, call `hub.close_where(lambda s: s.share_id and not store.in_tree(share_root(s), s.page_id) or page trashed, "scope")`.

- [ ] **Step 1: Failing tests** (`ServerCase` from `tests/test_ai.py`, read SSE with `http.client` and a reader thread):
  - two streams on one page: POST update from client A → B receives an `update` event with the same base64 bytes and `seq`.
  - `since=1` replays only later updates.
  - update with stale epoch → 409; `POST /api/pages/<id> {content}` without header → both streams get `reset`, epoch +1; with matching header → no reset and no 409 even with an old `rev`.
  - update body of 2 MB + 1 → 413.
  - collab on a database page → 404.
  - `POST /api/shares` with share port off → 409; with a config share port set (no listener needed) → `url` starts with the origin and the token appears nowhere in `GET /api/shares`.
  - revoke closes a stream joined with that share (inject a `Sub` with `share_id` via `hub.join`).
  - (Review Focus 3) move a page out of a shared tree → a guest `Sub` on it gets `closed` with `reason == "scope"`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_collab_http tests.test_shares_owner -v` → FAIL.
- [ ] **Step 3: Implement.** SSE writer: `self.send_response(200)`, headers `Content-Type: text/event-stream`, `Cache-Control: no-store`, `X-Accel-Buffering: no`, no Content-Length, `self.close_connection = True`; loop `q.get(timeout=20)`, write and flush; on `BrokenPipeError` leave.
- [ ] **Step 4: Run** all Python tests → PASS.
- [ ] **Step 5: Commit** `git add carnet/server.py carnet/api.py tests/test_collab_http.py tests/test_shares_owner.py && git commit -m "server: owner share links, collab relay routes (SSE + POST), resets on outside writes"`

### Task 5: Share entry (allowlisted listener)

**Files:**
- Create: `carnet/share.py` (`ShareAPI`, `ShareHandler`, `RateLimiter`)
- Modify: `carnet/server.py` (`serve()` starts the second `ThreadingHTTPServer` in a daemon thread when `share_port` is set; `make_share_server(config, app, port=0)` for tests)
- Test: `tests/test_share_entry.py`

**Interfaces:**
- Consumes: Tasks 1–4 (`Handler.collab`, `Handler.serve_file` refactored to take a resolved file row, `Handler.upload` with a size limit parameter).
- Produces:
  - `ShareHandler(Handler)`: overrides `_dispatch`. Order: (1) if `share_trusted_proxy` set and peer ≠ it → close without answer; (2) `client_ip()` = rightmost XFF when peer is the trusted proxy, else peer; (3) `RateLimiter.allow(ip)` (token bucket 20 req/s, burst 60; SSE `GET` counts once; at most 10 open SSE streams per IP and 30 per page, else 429) else 429; (4) path must match `^/s/([A-Za-z0-9_-]{22})(/.*)?$`, else 404 (`/healthz` too); (5) lockout: ≥ 10 unknown tokens from one IP in 10 min → 429 for 15 min; (6) `share = store.share_by_token(t)` else 404 + count failure; (7) `touch_share`; (8) route the rest via the allowlist below; anything else 404.
  - Allowlist under `/s/<t>`: `GET /` and `GET /p/<id>` → `page_html(share)`; `GET /assets/*`, `/favicon.svg`, `/icon.svg` → static; `GET /files/<fid>/<name>` → only if `files.page_id in tree_ids(root)`; `/api/...` → `ShareAPI.handle(method, path, query, body, share)`; `POST /api/files` (edit, `share_max_upload_mb`, quota from the sum of `files.size` of the tree's pages, `X-Page-Id` required and in tree); `POST /api/grammar` (if configured); collab routes with `share`.
  - `ShareAPI.handle` routes (each calls `guard(share, pid, write: bool)`: `in_tree(root, pid)`, kind check, page not a Markdown-folder page):
    - `GET /api/bootstrap` → `{info: guest_info, settings: {}, tree: [p for p in store.tree() if p.id in tree_ids(root)]}`; `guest_info` = `info()` with `ai.enabled False`, `offline False`, plus `guest: {kind, root, share_id}`.
    - `GET /api/pages/<id>` → page with `backlinks` and `children` filtered to the tree, `path` cut to start at root, content passed through `sanitize.clean_blocks`.
    - `GET /api/databases/<id>/rows`.
    - edit only: `POST /api/pages` (parent in tree), `POST /api/pages/<id>` (body keys limited to `title, icon, cover, content, props, schema, views, options`; content through `clean_blocks`; collab header rules of Task 4), `POST /api/pages/<id>/move` (page ≠ root, target parent in tree), `POST /api/pages/<id>/duplicate` (≠ root), `DELETE /api/pages/<id>` (trash only, `forever` → 403, ≠ root), `POST /api/pages/<id>/restore`, `GET /api/trash` (filtered to tree), `POST /api/databases/<id>/rows`, `POST /api/templates/<id>/use` (template and parent in tree).
  - `page_html(share)`: `index.html` with `<base href="/s/<t>/">`, boot `{base: "/s/<t>", guest: {...}, ai: {enabled: false}, offline: false, grammar: bool}`; **no** `EXTRA_HEAD`/`EXTRA_BODY`; CSP as `Handler.page` plus `connect-src 'self'`.
  - All responses: headers from Global Constraints.

- [ ] **Step 1: Failing tests** (share server on a free port next to the main one, same `App`):
  - **allowlist crawl**: for every route in `API(...).routes` and every special path in `Handler._dispatch` (`/api/ai`, `/api/export.zip`, `/api/import`, `/api/search?q=a`, `/api/trash/empty`, `/api/settings`, `/files/<real id>/x`, `/healthz`, `/notes/`), request it bare and under `/s/<valid token>` with GET/POST/DELETE → never 200 except the allowlisted ones.
  - read token: `GET` page in tree 200, out of tree 404, `POST /api/pages/<in tree>` 403.
  - edit token: create child, trash it, restore it; `DELETE ?forever=1` → 403; move child to an outside parent → 404; trash root → 403.
  - (Review Focus 1) page in tree whose content mentions an outside page: `GET` of the outside id → 404.
  - files: file uploaded to an outside page → 404 even if referenced in a shared page; upload of 20 MB + 1 → 413; quota exceeded → 413.
  - revoked token → 404; 10 bad tokens → the 11th request from that IP is 429, another IP still works (send `X-Forwarded-For` with `share_trusted_proxy="127.0.0.1"`).
  - with `share_trusted_proxy="10.9.9.9"`, a request from 127.0.0.1 gets no answer.
  - guest HTML contains `"guest"` boot and not the host `extra_head` marker; response has `X-Robots-Tag: noindex` and no `Set-Cookie`.
  - pasted `javascript:` link saved through the share entry comes back as plain text.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_share_entry -v` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** all Python tests → PASS.
- [ ] **Step 5: Commit** `git add carnet/share.py carnet/server.py tests/test_share_entry.py && git commit -m "share entry: allowlisted listener, scope guard, guest API, limits"`

### Task 6: Web — collab provider

**Files:**
- Modify: `web/package.json` (+ `yjs`, `y-protocols`), `web/src/api.ts` (`post(p, b, headers?)`, `postRaw(path, bytes, headers) -> Response`)
- Create: `web/src/collab/protocol.ts` (pure), `web/src/collab/provider.ts`
- Test: `web/tests/collab-protocol.test.ts`

**Interfaces:**
- Produces:
  - `protocol.ts`: `encodeB64(u8: Uint8Array): string`, `decodeB64(s: string): Uint8Array`, `type CollabEvent = {type: "hello"|"update"|"awareness"|"saver"|"reset"|"closed", data: any}`, `parseEvent(type: string, raw: string): CollabEvent | null`, `class SeqTracker { last: number; accept(seq: number): boolean }` (rejects duplicates and replays ≤ last).
  - `provider.ts`: `class SseProvider { doc: Y.Doc; awareness: Awareness; epoch: number; clientId: string; isSaver: boolean; canWrite: boolean; constructor(pageId: string, opts: {name: string; color: string; canWrite: boolean}); connect(): Promise<"ready"|"unavailable">; destroy(): void; on(ev: "saver"|"reset"|"closed"|"status", fn): () => void }`.
    - `connect`: opens `EventSource(BASE + "/api/collab/<id>?since=<last>&name=…")`; on `hello`, if the log was empty asks `/init` and, when granted, the editor fills the doc (see Task 7); local `doc.on("update")` (origin ≠ provider) → `postRaw(…/update)`; awareness changes throttled to 1 / 100 ms; reconnect with exponential backoff (1 s → 15 s) using `since = tracker.last`; on `409 stale` → emit `reset`; on `413` → emit `closed("too_large")`.
    - compaction: when `tracker.last - lastCompact > 200` and `isSaver`, post `Y.encodeStateAsUpdate(doc)` to `/compact?upto=<last>`.
    - `"unavailable"` when the stream doesn't open within 4 s or answers 404 (offline, Markdown page, old server).

- [ ] **Step 1: Failing tests** (`node --test`): b64 round-trip on random bytes (0, 1, 1000, 70 000 bytes); `parseEvent` ignores unknown types and bad JSON; (Review Focus 2) `SeqTracker` accepts 1,2,3, rejects 2 again and a replay of 1..3 after reconnect, accepts 4; two `Y.Doc`s fed each other's updates in random order end with identical `toJSON()` (sanity for the relay idea).
- [ ] **Step 2: Run** `cd web && npm test` → FAIL.
- [ ] **Step 3: Implement** (`npm i yjs y-protocols`, versions matching BlockNote's peer ranges `yjs ^13.6.33`, `y-protocols ^1.0.6`).
- [ ] **Step 4: Run** `npm test` and `npx tsc --noEmit -p .` → PASS.
- [ ] **Step 5: Commit** `git add web/package.json web/package-lock.json web/src/api.ts web/src/collab web/tests/collab-protocol.test.ts && git commit -m "web: Yjs SSE provider for the collab relay"`

### Task 7: Web — collaborative editor, presence, saver saves

**Files:**
- Modify: `web/src/editor/Editor.tsx` (collab setup), `web/src/page/PageView.tsx` (saver-only content saves with the header, reset/closed handling), `web/src/styles.css` (cursor labels, presence row), `web/src/i18n.ts`
- Create: `web/src/collab/Presence.tsx`, `web/src/collab/identity.ts` (`myName()`, `setMyName()`, `colorFor(name: string): string`, localStorage `carnet:collab-name`)

**Interfaces:**
- Consumes: Task 6 `SseProvider`; BlockNote `CollaborationExtension` / `collaboration` option (check `@blocknote/core` exports: `yjs/extensions` `CollaborationOptions {fragment, user, provider: {awareness}, showCursorLabels}`), `blocksToYXmlFragment(editor, blocks, fragment)`.
- Produces: `EditorProps.collab?: SseProvider | null`; `PageView` creates the provider for pages that are not databases, not Markdown-folder, not in trash, and not offline; falls back to today's editor (`initialContent`) when `connect()` returns `"unavailable"`.
  - Init: when `/init` is granted, fill the fragment from `sanitize(page.content)` with `blocksToYXmlFragment` before rendering; other clients wait for the first update (spinner ≤ 5 s, then fall back).
  - Saves: `onChange` queues `content` only when `provider.isSaver`; the request carries `X-Carnet-Collab: <epoch>`; title saves unchanged.
  - `reset` → toast "This page was changed elsewhere, reloading" and remount (`setVersion(v+1)` after reloading the page). `closed` (`revoked`/`scope`) → guest screen "This page is no longer shared"; owner: remount without collab.
  - Presence row under the title: coloured initials + names from awareness states, "reading" suffix for read-only participants; cursors with `showCursorLabels: "activity"`.
  - Owner name: `BOOT.title` owner label "You"; colour from `colorFor`.

- [ ] **Step 1: Browser test script** (keep in the task notes, run with `browser_exec`, two named sessions): page created by API; session A and B open `/notes/p/<id>` on a bench server (`CARNET_DATA_DIR=<scratch> CARNET_PORT=8099`); both type in the same paragraph with `Input.insertText` 20 times interleaved; after 2 s both `.bn-editor` `innerText` are equal and contain all 40 inserts; A sees a `.collaboration-cursor__label` from B; after 3 s, `GET /api/pages/<id>` content contains the text and the number of versions grew by ≤ 2.
- [ ] **Step 2: Run it** → FAIL (no collab yet).
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the browser script → PASS; also: (Review Focus 5) a database row page opens collab (two sessions sync), the database page opens no `EventSource` (check `performance.getEntriesByType("resource")`); `POST /api/pages/<id> {markdown, append: true}` by curl while both are open → both show the reset toast and the appended text; offline emulation → editor loads without collab; `npm test`, `tsc`, Python tests PASS.
- [ ] **Step 5: Commit** `git add web/src/editor/Editor.tsx web/src/page/PageView.tsx web/src/collab web/src/styles.css web/src/i18n.ts && git commit -m "web: live co-editing (cursors, presence), saver-only JSON saves, reset handling"`

### Task 8: Web — guest mode

**Files:**
- Modify: `web/src/api.ts` (`BOOT.guest?: {kind: "read"|"edit"; root: string; share_id: string}`), `web/src/app/App.tsx`, `web/src/app/Sidebar.tsx`, `web/src/app/store.tsx`, `web/src/app/PageMenu.tsx`, `web/src/editor/schema.tsx` (mention/pageLink rendering), `web/src/editor/DocsToolbar.tsx`, `web/src/styles.css`, `web/src/i18n.ts`
- Create: `web/src/app/guest.ts` (pure: `guestCaps(boot) -> {edit, search, ai, settings, favorites, graph, importExport, versions, trashEmpty}`), `web/src/app/GuestName.tsx`
- Test: `web/tests/guest.test.ts`

**Interfaces:**
- Consumes: Task 5 boot and API; Task 7 identity.
- Produces: guest UI rules: every feature listed false in `guestCaps` has no entry point rendered (buttons, menu items, slash items, keyboard shortcuts such as Ctrl+K search); home route = root page; sidebar tree rooted at root with the shared page as the only top node; a mention/pageLink whose `pageId` isn't in the bootstrap tree renders with class `cn-out-of-scope` (greyed, `cursor: default`, no click); `GuestName` modal before the first edit (edit links) and before joining presence (read links can skip with "Anonymous"); read links: editor `editable=false`, database views read-only; service worker never registered in guest mode.

- [ ] **Step 1: Failing tests**: `guestCaps` for `{guest: {kind: "read"}}` → all false; `"edit"` → only `edit` true; no guest → all true; a helper `inScope(id, treeIds)` false for unknown ids.
- [ ] **Step 2: Run** `npm test` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Verify** `npm test` + `tsc`; browser on the bench share entry (`CARNET_SHARE_PORT=8098`): read link at 1440 px and 402 px → no search, no AI ✨, no ⋯ entries outside the allowlist, typing impossible; edit link → name prompt, create sub-page, trash and restore it; an out-of-tree mention is greyed and inert; `document.querySelectorAll("script[src*='tabs']").length === 0`.
- [ ] **Step 5: Commit** `git add web/src web/tests/guest.test.ts && git commit -m "web: guest mode (scoped tree, capabilities, name prompt, out-of-scope links)"`

### Task 9: Web — owner Share popover and Shares list

**Files:**
- Create: `web/src/app/SharePopover.tsx`, `web/src/app/SharesPage.tsx`
- Modify: `web/src/app/App.tsx` (Topbar "Share" button when `BOOT.share` is true), `web/src/app/Sidebar.tsx` (shared marker), `carnet/server.py` (`boot.share = bool(share_port)` on the main entry), `web/src/i18n.ts`, `web/src/styles.css`

**Interfaces:**
- Consumes: Task 4 `/api/shares` routes.
- Produces: popover with "Anyone with the link can read" / "can edit" switches (create on, revoke off), copy button (link kept in `localStorage carnet:share-links` keyed by share id; when missing, button "New link" = revoke + create), "Shared via <ancestor>" note with a link to that page when an ancestor holds the share; Shares page (settings menu) lists `GET /api/shares` with page title, kind, created and last visit (French date format JJ/MM), revoke buttons; sidebar nodes with an active share or under one show a small link icon.

- [ ] **Step 1: Browser test**: on the bench server, open a page, Share → enable edit → link copied (read `navigator.clipboard` with permission) and opens the guest view in another session; disable → that guest session shows "no longer shared" within 2 s; Shares page lists then empties.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the browser test + `npm test` + Python tests → PASS.
- [ ] **Step 5: Commit** `git add web/src carnet/server.py && git commit -m "web: Share popover, Shares page, shared markers"`

### Task 10: Docs and whole-feature verification

**Files:**
- Modify: `docs/api.md` (shares, collab, share entry), `README.md`, `README.fr.md`, `.env.example` (`CARNET_SHARE_*` with comments: expose only the share port, through a reverse proxy, set `CARNET_SHARE_TRUSTED_PROXY`)

- [ ] **Step 1:** Write the docs (generic, no host details).
- [ ] **Step 2:** Full run: Python tests, `npm test`, `tsc`, `npm run build` in the worktree, bench servers (main 8099, share 8098), Tasks 7–9 browser scripts again, plus a security pass: the Task 5 crawl against the running bench share port, `../` in file paths, 1000 bad tokens from one XFF IP (lockout), 50 SSE connections from one IP (limit), 10 MB JSON body (413).
- [ ] **Step 3: Commit** `git add docs README.md README.fr.md .env.example && git commit -m "docs: share links and live co-editing"`

Host deployment (LXC `partage`, Caddy, Proxmox firewall, DNS, box) follows `~/.config/carnet/specs/2026-12-16-partage-deploiement.md` after the branch is reviewed and merged; it needs Mathyou's actions and is not part of this plan.
