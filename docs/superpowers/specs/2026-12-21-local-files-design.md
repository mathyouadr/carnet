# Local `.carnet` files in the desktop app — design

Status: approved by the owner on 2026-12-21 ("vas-y code" after the recap).

## Intent

The desktop app today is a window around a Carnet server. The owner wants it to
also open **local documents**, like a word processor: a `.carnet` file on disk,
double-click → opens in Carnet, edits are saved into the file. The online server
stays available in the same interface.

## Goals

- One interface, two sources in the sidebar:
  - "My Carnet" (the configured server), as today;
  - "On this PC" (`.carnet` files opened recently).
  Either may be absent: server only (as today), local only (the app works with
  **no server at all**), or both.
- A `.carnet` file holds **one root page with sub-pages and databases**, plus
  the images/attachments they use, in a single file (send it by mail, put it on
  a USB key).
- The full editor works on local pages: blocks, sub-pages, databases and their
  views, versions, trash, search, templates, files.
- Move pages between the two: "Save as .carnet" on a server page (subtree →
  new file) and "Send to My Carnet" on a local file (subtree → server).
- Features that need a server (AI, grammar checker, sharing / live editing,
  Markdown import/export) work on local pages **through the configured
  server**; without a server they are hidden. Data stays in the file; the server
  only computes (AI, grammar, Markdown conversion). Sharing is the exception
  (see below).

## Non-goals

- A Python runtime in the app (option A was rejected: the local engine is Rust).
- Live editing between two people on a local file without a server.
- Syncing a `.carnet` automatically with the server (transfers are explicit).
- Mobile.

## Approaches considered

- **A. Bundle the Python server in the app** (PyInstaller sidecar). Same code,
  zero drift, +30–40 MB. Rejected by the owner.
- **B. Local engine in Rust inside the app** — chosen. Lighter app; the cost is
  a second implementation of the storage API to keep in sync with the server.
  Kept small by (1) storing the exact same SQLite schema, (2) implementing only
  the routes the web app calls on pages/databases, (3) delegating AI, grammar
  and Markdown to the server.
- **C. `.carnet` = zip of the Markdown export.** Rejected: lossy (views, history,
  colors) and slow saves.

## Architecture

```
WebView ──http──> local front (Rust, 127.0.0.1:random, token cookie)
                     ├── /api/... for a local page ──> engine (.carnet SQLite)
                     ├── /api/... for anything else ──> proxy ──> remote server
                     ├── /api/local/... (open, new, close, recents, transfers)
                     └── static web bundle (bundled copy) or remote UI (proxied)
```

### `.carnet` format

- A SQLite database with **the same `pages`, `links`, `versions`, `files`,
  `settings` tables as `carnet/store.py`** (copy `SCHEMA`; shares/collab tables
  may exist but are unused), plus:
  - `blobs(id TEXT PRIMARY KEY, data BLOB NOT NULL)` — the bytes of `files.id`;
  - `meta(key TEXT PRIMARY KEY, value TEXT)` with `format = "carnet-file"`,
    `format_version = 1`, `root = <page id>`.
- Exactly one root page (`parent_id IS NULL`, not a template). Templates of its
  databases may also be roots (`is_template = 1`), as in the server.
- Writes go through SQLite transactions (WAL off: `journal_mode=DELETE`, so the
  file stays a single file that can be copied while closed).
- Page ids follow the server's alphabet (`[a-z0-9]`, 12 chars). A page id is
  unique across all open sources (on collision when opening a file, refuse and
  explain; collisions are practically impossible with random ids).

### Engine (`desktop/engine`, Rust library + `carnet-engine` test binary)

Re-implements, against one `.carnet` file, the behaviour of the Python routes
the web app calls (see `web/src/**` `api.get/post/del`):

- `GET /api/pages/{id}`, `POST /api/pages` (create, incl. `kind`, `parent_id`,
  `content`, `props`, `schema`, `views`, `is_template`, `inline`),
  `POST /api/pages/{id}` (update: title, icon, cover, content with `rev`
  conflict check, props + `merge_props`, schema, views, options, favorite…),
  `POST /api/pages/{id}/move|duplicate|restore`, `DELETE /api/pages/{id}`
  (`?forever=1`), `GET /api/pages/{id}/versions`, `GET /api/versions/{vid}`,
  `POST /api/versions/{vid}/restore`;
- `GET|POST /api/databases/{id}/rows` (filters by property name or id);
- `GET /api/trash`, `POST /api/trash/empty`, `POST /api/templates/{id}/use`,
  `GET /api/search`, tree summaries for bootstrap, backlinks, `GET /api/graph`
  contribution;
- `POST /api/files` (stores in `blobs`), `GET /files/{id}/{name}` (with
  `Range`, same safe/inline rules as the server).

The Python code is the reference: same JSON shapes, same validation errors,
same side effects (versions every N seconds, `links`, `text` index, `_carry_props`
on move between databases, `updated_at`, `rev`). Parity is checked by a test that
runs the same scenario against the Python server and the engine and compares
the responses (ids and timestamps normalized).

### Front (`desktop/engine`, same crate)

- Listens on `127.0.0.1:0`; every request needs the session cookie set by the
  first navigation to `/?k=<random token>`; `Host` must be `127.0.0.1:<port>`
  (anti-rebinding). No CORS.
- **Routing.** The front knows which ids belong to which open file (tree of each
  file + lookups on miss). Requests on a local id go to that file's engine.
  Creation (`POST /api/pages`) goes to the file owning `parent_id`; with no
  parent it goes to the server. Everything else is proxied to the server
  (streaming, so SSE works: collab, AI); without a server it answers 404.
- **Bootstrap** = the server's bootstrap (if any) with local roots appended.
  Local summaries carry `source: "<file key>"`. `info.local` =
  `{files: [{key, name, path, root, missing}], server: bool}`. Without a server
  the front builds `info` itself (no AI, grammar, share).
- Collab routes for a local page answer 404, so the editor saves in classic
  mode (existing fallback).
- **Server-backed features on local pages:**
  - grammar: `/api/grammar` is proxied as is (it only takes text);
  - AI: the server gets the context it needs from the request; a new optional
    request field lets the server work without a page of its own (generic server
    change, see plan);
  - Markdown export/import of a local page: done by the server through a new
    generic conversion route (`POST /api/convert/markdown` blocks→md,
    `POST /api/convert/blocks` md→blocks); the front assembles files;
  - sharing a local page: **phase 2**, not in this delivery (see Limits).
- `/api/local/*`: `GET recents`, `POST open {path}`, `POST new {path, title}`,
  `POST close {key}`, `POST forget {key}`, `POST export {page_id, path}`
  (server subtree → new file), `POST send {key}` (file subtree → server, ids and
  in-content references remapped, files uploaded). Paths come from native
  dialogs (Tauri) or, in the test binary, from the request.
- Static: in local-only mode the front serves the web bundle shipped with the
  app (`carnet/static`). With a server, it proxies the server's UI (always the
  server's version) and injects `info.local` into its BOOT.

### Web app (generic, only active when `BOOT.info.local` exists)

- Sidebar section "On this PC" (like "Notes d'Hermes" but editable), listing
  open files (icon, title, missing-file state), with "Open…" and "New file…".
- `PageMenu`: "Save as .carnet…" on server pages, "Send to My Carnet" on local
  roots, "Close file" / "Show in folder" on local roots.
- On local pages, AI / grammar / share / import-export buttons follow
  `info.local.server`: hidden without a server.
- Everything else is unchanged; local pages are normal pages for the UI.

### Desktop app (Tauri)

- Starts the front in-process at launch; the window loads it. The shell still
  asks for a server address, with a new choice "Use without a server".
- File association `.carnet` (NSIS + deb); opening from the command line and from
  a second launch (single-instance plugin forwards argv) opens the file.
- Native open/save dialogs serve `/api/local/*` (the page still has no IPC).
- Recents in `settings.json` (`files: [path…]`).

## Limits (accepted)

- Sharing a local page / live editing on it: phase 2 (needs a server copy and
  a sync back into the file).
- A feature added to the Python store must also be added to the engine, or local
  files lag behind. The parity test is the guard.
- With a server, the server's UI is served from the same origin as the local
  front: a compromised server could read the `.carnet` files that are open
  (not other files: paths never come from the page). Same trust as today,
  where the server's page already sees everything it shows.
- Backlinks of a local page only list local pages: a server page linking to it
  doesn't appear there.
- A read-only `.carnet` (file or folder) can't be opened; copy it first.
- The engine is tested on Linux (library + test binary); the Tauri window itself
  can only be built and run by the CI / on Windows.

## Left to the builder

Crate choices (rusqlite with `bundled`, a small HTTP server that can stream),
internal structure, exact error texts (copy the server's), icons for the new
menu entries.
