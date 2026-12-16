# Share links and real-time co-editing — design

Date: 16/12/2026 · Status: draft, awaiting approval · Branch: `share-collab`

## Intent

Share a page (and everything under it) with people who have no account, the way Notion's
"anyone with the link" works: a **read** link or an **edit** link. People with an edit link
co-edit the page text **with the owner, live**, as in Google Docs (coloured cursors with first
names). Typical use: classmates opening a course page from their own browser, anywhere on the
Internet.

Carnet is a single-user app with no accounts. Its owner usually keeps it on a trusted network
without a password. Sharing must not change that: a guest reaches **only** what was shared,
and nothing else in Carnet or on the owner's network.

## Goals

- **Share links**, from a "Share" button in the page top bar (Notion-style popover):
  - two link kinds per shared page: **read** and **edit**; each can be created, copied and
    **revoked** (revocation takes effect immediately, live sessions included); a revoked link is
    gone for good, a new one has a new token;
  - a link covers the page **and all its descendants**, including pages created under it later
    (sub-pages, databases, database rows);
  - a "Shares" page in the owner's settings lists active links (page, kind, created, last visit,
    people connected now) with Revoke.
- **Guest view**: Carnet's normal interface, scoped:
  - sidebar shows only the shared tree, rooted at the shared page;
  - no global search, favourites, settings, import/export, graph view, AI (none of its entry
    points render), page history restore;
  - links/mentions to pages outside the shared tree render greyed and don't open;
  - the spelling checker (LanguageTool) stays available if configured;
  - before editing, the guest types a **first name** (kept in `localStorage`), used for their
    cursor label and the presence list. Not an identity, just a label.
- **Guest rights inside the shared tree**:
  - read link: read pages, view databases, download files;
  - edit link: everything the owner can do **inside the tree**: edit text, create / duplicate /
    delete sub-pages, add / edit / delete database rows, change views and properties, upload
    files; deleted pages go to the owner's trash; the guest sees a trash limited to the shared
    tree and can restore from it, but can't empty it or delete forever;
  - moves: only within the shared tree (never in or out).
- **Real-time co-editing of page text** (the BlockNote document) between all people on the page:
  owner on the normal Carnet, guests on the share entry. Remote cursors and selections with the
  person's name and colour; a small presence row ("Léa, Tom are here").
- **Everything else refreshes on reload**: database rows, properties, views, titles in the sidebar,
  icons, covers. No live sync for those.

## Non-goals

- Accounts, invitations, per-person permissions, "who changed what" audit.
- Live sync of databases, properties, titles, sidebar.
- Comments, suggestions mode, notifications.
- Offline editing for guests (guests are online-only; owner offline mode keeps working as today,
  see below).
- Public indexing / SEO (pages send `noindex`).

## Anti-goals (a failure even if it works)

- A guest, or anyone on the Internet, reaching **any** owner route or page outside a shared tree:
  page list, search, AI, trash emptying, settings, raw files of other pages, `/api/*` of the main
  entry, version history of other pages.
- Two people typing at once and one losing text.
- The owner's normal Carnet becoming slower or less reliable when nothing is shared.
- A new runtime dependency in the server (Carnet's Python side has **zero** dependencies today).

## Constraints

- Server: Python stdlib `ThreadingHTTPServer`, no WebSocket support, no dependencies.
- Editor: BlockNote 0.57 (has a `collaboration` option backed by Yjs + y-prosemirror).
- The owner's entry may sit behind a reverse proxy that already streams `text/event-stream`.
- Pages are stored as BlockNote JSON (`content`) with `rev`, versions, `to_markdown` for search,
  backlinks and AI. Those must keep working.
- Server API writes (Hermes, scripts, imports, AI "Replace") also change page content.

## Approaches considered

1. **Browser-side Yjs, server as a blind relay** — *chosen.* Browsers run Yjs; the server stores an
   append-only log of opaque Yjs updates per page and fans them out over SSE, clients send updates
   with POST. No dependency, one program to secure. Trade-off: the server can't merge an API write
   into a live Yjs document, so API writes reset the live document (clients reload with a notice).
2. **Server understands Yjs (pycrdt)** — the server could merge API writes into the live doc, but
   adds two compiled dependencies and needs WebSockets.
3. **Node sidecar (Hocuspocus)** — most mature Yjs server, but a second service to run, secure and
   expose, and a second place that must check share tokens.

The owner picked 1: simplest to secure (one process to lock down), keeps Carnet dependency-free;
its limit only affects API writes during a live session, which are rare.

## Design

### Two entries, one process

- **Main entry** (`CARNET_HOST:CARNET_PORT`): unchanged, plus owner-only routes to manage shares
  and the collaboration routes for the owner's own editor.
- **Share entry** (`CARNET_SHARE_HOST:CARNET_SHARE_PORT`, off by default): a second
  `ThreadingHTTPServer` in the same process, with its **own handler class** whose router is an
  **allowlist**: only `/s/<token>…` routes exist; anything else is a plain 404. It never serves the
  main API, even for "harmless" GETs. Intended to be the only thing published to the Internet
  (through a reverse proxy).
- `CARNET_SHARE_ORIGIN` (e.g. `https://share.example.org`) is used to build the links shown to the
  owner and for the share entry's Origin/Host checks.

### Tokens and scope

- Table `shares(id, page_id, kind 'read'|'edit', token_hash, created_at, revoked_at, last_seen_at)`.
- Token: 128 bits from `secrets.token_urlsafe(16)`; only `sha256(token)` is stored (a leaked
  database or backup gives no working link). The owner's browser keeps a copy of the full link in
  `localStorage` so the Share popover can copy it again; on another device, the popover offers
  "New link" (revokes the old one). *(Designer's call.)*
- Every share-entry request: look up the token (constant-time compare on hash), reject revoked,
  then check the **target page is the shared page or a descendant** (walk `parent_id`, with a depth
  limit, in one query or a cached closure invalidated on moves/deletes). Files: a file is
  reachable only if referenced by a page in the tree (or uploaded through this share).
- Kind check on every write. A read link never gets a write route.
- Revocation: mark revoked, close the token's SSE streams, reject later posts at once.

### Share-entry API (all under `/s/<token>/`)

The guest web app is the normal bundle, booted in "guest mode" (`BOOT.guest = {kind, root, name}`)
and talking to `/s/<token>/api/...` instead of `/api/...`. The share entry implements the subset
the guest UI needs, each one scope-checked: bootstrap (tree limited to the root), page get,
page update/create/duplicate/delete/move (edit), database rows/views (edit), files get/upload
(edit, size cap), trash list/restore within the tree (edit), grammar (if configured),
collaboration routes. Implementation reuses `Store` methods; the scope check lives in one place
(a guard called by every share route), never duplicated per route.

Limits on the share entry: per-IP request rate (token bucket in memory), failed-token attempts
per IP (lock out after N), `CARNET_SHARE_MAX_UPLOAD_MB` (default 20), total guest upload quota
per share, body size limits, SSE connections per IP and per page.

Headers: strict CSP (same nonce scheme as the main entry, no `connect-src` beyond self),
`X-Robots-Tag: noindex`, `Referrer-Policy: no-referrer` (the token is in the URL), `X-Frame-Options:
DENY`, no cookies at all. Error pages say nothing about the server.

### Real-time text (Yjs relay)

- Web: BlockNote `collaboration: { fragment, provider, user: {name, color} }` with a small custom
  provider (`web/src/collab/`) instead of y-websocket:
  - `GET  …/collab/<page>?since=<seq>` → SSE: stored updates after `seq`, then live updates and
    awareness messages (base64 in `data:`), heartbeat every 20 s;
  - `POST …/collab/<page>` `{update}` → server appends to the log, assigns `seq`, fans out;
  - `POST …/collab/<page>/awareness` → fan-out only, never stored;
  - `POST …/collab/<page>/compact` `{state, upTo}` → replaces log entries `≤ upTo` with one full
    state (sent by a client when the log grows past N entries).
- Storage: table `collab(page_id, seq, data BLOB, created_at)` plus `collab_meta(page_id, epoch)`.
  Opaque bytes; the server never parses them.
- **Bootstrapping a page** (no log yet): the first client asks `POST …/collab/<page>/init`; the
  server grants init to exactly one client (lock on `page_id`), which builds the Yjs doc from the
  page's JSON blocks and posts it as update #1. Others wait for it on the stream. Prevents doubled
  content.
- **JSON snapshot stays the source for everything else**: clients keep saving `content` (debounced,
  as today) so search, markdown, backlinks, versions, AI and offline reading keep working. During a
  live session only one client saves (the one the server marks as *saver*, re-elected when it
  leaves) to avoid save storms and version spam.
- **API writes during a live session** (Hermes, AI "Replace" is client-side so it's fine, imports,
  owner's other tab without collab): any write of `content` that doesn't come from the collab path
  bumps `epoch`, clears the log, and sends `reset` on the stream; clients show "This page was
  changed elsewhere, reloading" and rebuild from JSON. Text typed in the last instant before a reset
  can be lost; acceptable, it's rare.
- Owner side: the owner's editor uses the same collab routes on the main entry
  (`/api/collab/...`), so owner and guests share one log. When a page has never been shared and no
  one else is on it, collab still runs (single participant): one code path, no mode switch.
- Owner offline mode: offline is read-only today; unchanged.
- Undo: y-prosemirror's undo manager (each person undoes their own edits).

### Decisions settled after review *(designer's calls)*

- **Client address for limits.** The share entry trusts `X-Forwarded-For` only from
  `CARNET_SHARE_TRUSTED_PROXY` (one IP, the reverse proxy) and takes the rightmost entry; when it's
  set, connections from any other peer are refused outright. Without it (direct exposure), the
  peer address is the key. Limits and token lockout are keyed on that address.
- **Collab saves vs other writes.** The saver's JSON saves carry `X-Carnet-Collab: <epoch>`.
  A save with the current epoch is collab-derived: it doesn't reset the live document and skips the
  `rev` conflict check (the CRDT already merged everything). A content write without the header is an
  outside write: bump `epoch`, clear the log, send `reset`. A header that is not the current epoch
  (stale or from the future) is refused with `409 {"error":"stale","epoch":current}` and nothing is
  applied, so a saver that lost the epoch cannot overwrite newer content; the client keeps its copy and reloads.
  A guest's live stream is also re-checked right after it joins the hub (revoked, or page out of the
  tree): if the share is no longer valid, the stream is closed with reason `revoked` or `scope`.
- **Guest content is sanitised server-side.** Every content save that comes from the share entry
  or from a collab session goes through a Python sanitiser before storage: block types limited to
  the editor schema, props limited to each type's known props, URLs through the same rules as
  `web/src/safe.ts` (http/https/mailto and relative `/files/` only). Same for database props.
- **Files.** A file is reachable through a share only if its `files.page_id` (the page it was
  uploaded to) is in the shared tree. A reference pasted into a shared page does **not** make
  another page's file reachable; it shows as a broken file to guests.
- **Compaction and damage.** `compact` and `update` need an edit link (or the owner). An edit
  guest can, by design, wipe the text; the safety net is history: the server stores a version
  before the first collab session of a page each day, on every `reset`, and at least every 10 min
  while a session is live.
- **Scope changes while connected.** The server keeps a registry of open streams (page, share
  id). Revoke, move out of the tree, delete or trash of an ancestor re-checks every stream of the
  affected pages and closes the ones no longer in scope (the client shows "This page is no longer
  shared").
- **One log per page.** Whatever the number of links, a page has one log, one epoch and one
  saver. Read-link holders receive updates and awareness (they see text appear live and appear in
  presence as "reading") but can't post updates or be the saver.

### Owner UI

- Top bar "Share" button → popover: "Anyone with the link" toggles for Read / Edit, copy buttons,
  revoke, shows "Shared via <ancestor>" when an ancestor is shared (links are managed there).
- Pages in a shared tree get a small "shared" marker in the sidebar.
- Settings → Shares: the list described in Goals.
- Presence row and remote cursors in the editor for everyone.

## Testing (what "done" means)

- Unit (Python): token hashing and lookup, scope guard (descendant, outside, moved out, deleted,
  revoked), share-entry router allowlist (every main route returns 404 on the share entry),
  rate limits, upload caps, collab log append / since / compact / epoch reset / single init grant.
- Unit (web, `node --test`): provider message encoding, reconnection from `since`, guest-mode
  API base switch.
- Browser: two sessions on one page (owner :main, guest :share) typing at the same time in the same
  paragraph → identical documents after 2 s, cursors visible; guest read link can't type; revoke
  mid-session → guest stream closes and edits are refused; guest creates, deletes, restores a
  sub-page; out-of-tree mention is greyed; 402 px guest view.
- Security pass: crawl the share entry with the main API route list, path traversal on files,
  token brute force lockout, oversized bodies, SSE flood.

## Left to the builder

- Exact rate-limit numbers, compaction threshold, colours palette.
- Whether the guest bundle is the same `index.html` with a guest boot or a separate entry chunk.
- Whether the saver election is server-assigned or lowest-client-id.

Host-specific deployment (reverse proxy, firewall, DNS) is **not** part of this repo; see the
owner's deployment notes.
