# Local `.carnet` files — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** the desktop app opens and edits `.carnet` files (one root page + sub-pages + databases + files in one SQLite file) next to the online server, with no server required.

**Architecture:** a Rust crate `desktop/engine` holds (1) the engine, which re-implements the page/database API of `carnet/store.py` + `carnet/api.py` on one `.carnet` file, and (2) the front, a token-protected HTTP server on 127.0.0.1 that routes each request to a file's engine or proxies it to the server. The Tauri app starts the front and loads it. The web app gets an "On this PC" section.

**Tech Stack:** Rust 2021 (rusqlite `bundled`, serde_json, a small blocking HTTP server able to stream — e.g. `tiny_http` — and `ureq` 3 native-tls for the proxy), Tauri 2, React/TS (web), Python (server).

**Spec:** `docs/superpowers/specs/2026-12-21-local-files-design.md`

## Global Constraints

- Generic code only (public repo, AGPL): no host names, IPs, personal data.
- The Python server is the reference: same JSON shapes, status codes and error texts as `carnet/api.py` / `carnet/store.py`.
- `.carnet` = SQLite with the server's `SCHEMA` tables + `blobs(id TEXT PRIMARY KEY, data BLOB NOT NULL)` + `meta(key TEXT PRIMARY KEY, value TEXT)` (`format=carnet-file`, `format_version=1`, `root=<id>`), `journal_mode=DELETE`.
- Page ids `[a-z0-9]{12}` like the server's `new_id`.
- Front: `127.0.0.1` only, random port, cookie from `/?k=<token>` (32 random bytes, hex), `Host` must equal `127.0.0.1:<port>`, `HttpOnly; SameSite=Strict` cookie.
- In the Tauri build, `/api/local/open|new|export` **never accept a filesystem path from the request**: paths come from native dialogs or the OS (file association, argv). The test binary may accept paths only with `--allow-paths`.
- The web app's new UI appears only when `BOOT.info.local` exists; the server build and its tests are unchanged otherwise.
- Rust must pass `cargo clippy -- -D warnings` (native) and, for `src-tauri`, the Windows cross-check (`PATH=$HOME/.local/zigcc:$HOME/.cargo/bin:$PATH cargo clippy -p carnet-desktop --target x86_64-pc-windows-msvc -- -D warnings`).
- Never `pkill -f` / `pgrep -f`; stop test servers by PID. Build web with `cd web && npm run build` **only in this worktree** (`~/projects/carnet-local`), never in `~/projects/carnet`.
- Commit with `git add <paths>`, never `git add -A` (the `web/node_modules` symlink must not be committed).

## Review Focus

1. A `.carnet` that is deleted, moved or locked while open → the section shows it as missing, no crash, no write elsewhere (test in Task 2).
2. Two app instances / a crash mid-write → the file is never corrupt (transactions; test: kill during a write loop, reopen, `PRAGMA integrity_check` = ok, Task 1).
3. A server page and a local page with links to each other → mentions render, clicking navigates, nothing is written to the wrong source (Task 2 routing test).
4. Big files (100 MB attachment, 2 000 pages) → upload streams to the blob without loading it twice in memory, tree stays < 300 ms (Task 1).
5. No server configured → no request ever leaves for the network, no AI/grammar/share buttons (Task 3 + Task 6).

---

### Task 1: Engine (`desktop/engine`, library)

**Files:**
- Create: `desktop/engine/Cargo.toml`, `desktop/engine/src/{lib.rs,store.rs,api.rs,files.rs,search.rs}` (split as you see fit, one responsibility per file)
- Modify: `desktop/Cargo.toml` (workspace member)
- Test: `desktop/engine/tests/*.rs`, `tests/test_engine_parity.py` (skipped when the engine binary is not built)

**Interfaces — Produces:**
```rust
pub struct Engine;                      // one open .carnet file, Send + Sync
impl Engine {
  pub fn open(path: &Path) -> Result<Engine, EngineError>;          // validates meta.format
  pub fn create(path: &Path, title: &str, icon: &str) -> Result<Engine, EngineError>; // root page
  pub fn root(&self) -> String;
  pub fn title(&self) -> String;
  pub fn owns(&self, page_id: &str) -> bool;                        // incl. trashed, templates
  pub fn owns_file(&self, file_id: &str) -> bool;
  pub fn tree(&self) -> Vec<serde_json::Value>;                     // same summaries as api.py tree()
  pub fn handle(&self, req: &EngineRequest) -> EngineResponse;      // the routes below
  pub fn export_subtree(&self, root: &str) -> Bundle;               // for Task 4
  pub fn import_bundle(&self, b: &Bundle, parent: Option<&str>) -> Result<String, EngineError>;
}
pub struct EngineRequest { pub method: String, pub path: String, pub query: Vec<(String,String)>, pub headers: Vec<(String,String)>, pub body: Box<dyn Read + Send> }
pub struct EngineResponse { pub status: u16, pub headers: Vec<(String,String)>, pub body: Body }  // Body: Bytes(Vec<u8>) | Reader(Box<dyn Read+Send>, Option<u64>)
pub struct Bundle { pub pages: Vec<serde_json::Value> /* full rows */, pub files: Vec<(FileMeta, Vec<u8>)> }
```
Routes (paths without the base prefix): `GET/POST /api/pages`, `GET/POST/DELETE /api/pages/{id}`, `POST /api/pages/{id}/move|duplicate|restore`, `GET /api/pages/{id}/versions`, `GET /api/versions/{vid}`, `POST /api/versions/{vid}/restore`, `GET/POST /api/databases/{id}/rows`, `GET /api/trash`, `POST /api/trash/empty`, `POST /api/templates/{id}/use`, `GET /api/search`, `POST /api/files`, `GET|HEAD /files/{id}/{name}` (Range), `POST /api/favorites/order` (local favourites only). Markdown in requests (`markdown` field) → 400 `{"error":"markdown needs a server"}` (Task 2 converts it through the server before reaching the engine).

- [ ] **Step 1:** Read `carnet/store.py`, `carnet/api.py`, `carnet/server.py` (routing, file serving, `SAFE_INLINE`) and the `api.*` calls in `web/src`. Write the parity scenario first: `tests/test_engine_parity.py` starts the Python server (`CARNET_DATA_DIR=<tmp> CARNET_PORT=<p> python3 -m carnet --env /dev/null serve`) and `carnet-engine serve --new <tmp>/t.carnet --allow-paths --port <q>` (Task 2 binary; until then a tiny test bin in this crate), runs the same ~40 requests (create page, sub-pages, database with schema + views, rows with select/multi_select/relation/date/checkbox, filter rows by name and id, update with stale `rev` → 409, move row between databases (`_carry_props`), duplicate subtree, trash/restore/forever, versions list/restore, template use, search with snippet markers `\u0002`/`\u0003`, upload + Range download, backlinks), normalizes ids/timestamps, and asserts equal JSON.
- [ ] **Step 2:** Run it: FAIL (engine missing).
- [ ] **Step 3:** Implement the engine until the parity test and Rust unit tests pass. Search: SQLite FTS is not used by the server — mirror whatever `store.search` does.
- [ ] **Step 4:** Review-focus tests: kill-during-write loop then `PRAGMA integrity_check` = `ok`; 100 MB upload streamed (peak RSS < 2× chunk); tree of 2 000 pages < 300 ms (release).
- [ ] **Step 5:** `cargo clippy -p carnet-engine -- -D warnings`, `cargo test -p carnet-engine`, `python3 -m unittest tests.test_engine_parity`. Commit `feat(desktop): local .carnet engine`.

### Task 2: Front (`desktop/engine/src/front/`, + `carnet-engine` binary)

**Interfaces — Consumes:** Task 1 `Engine`. **Produces:**
```rust
pub trait DesktopHost: Send + Sync {
  fn pick_open(&self) -> Option<PathBuf>;
  fn pick_save(&self, suggested_name: &str) -> Option<PathBuf>;
  fn reveal(&self, path: &Path);
  fn recents_changed(&self, paths: &[PathBuf]);
}
pub struct FrontConfig { pub server: Option<String> /* base URL incl. path, e.g. https://x/notes */, pub static_dir: Option<PathBuf> /* web bundle for local-only */, pub recents: Vec<PathBuf>, pub allow_paths: bool, pub host: Arc<dyn DesktopHost> }
pub struct Front;
impl Front {
  pub fn start(cfg: FrontConfig) -> io::Result<Front>;
  pub fn url(&self) -> String;                 // http://127.0.0.1:<port>/?k=<token>
  pub fn open_path(&self, p: &Path) -> Result<String /*page id*/, String>;  // used by argv/file association
  pub fn set_server(&self, server: Option<String>);
  pub fn shutdown(self);
}
```
Bin `carnet-engine serve [--server URL] [--static DIR] [--open PATH…] [--new PATH] [--allow-paths] [--port N]` prints the URL.

Behaviour (spec "Front"): auth + Host check; routing by owned id (page ids in path, `parent_id` in `POST /api/pages` body, `/files/{id}`, `?root=`); `markdown` fields on local pages converted by the server (`POST /api/convert/blocks`, Task 5) before the engine, 400 without server; collab routes on local ids → 404; `/api/grammar`, `/api/ai*` proxied (AI requests on local pages get `page_title` + no `page_id`, Task 5); everything else proxied with streaming (SSE), `Host` rewritten to the server's, hop-by-hop headers dropped; without server → 404 JSON. Bootstrap merges `tree` and adds `info.local = {files:[{key,name,path,root,missing}], server:bool}`; local summaries get `"source": key`. Without server, `info` is built locally (version, no ai/grammar/share). UI: with server, proxy the server's HTML and inject `info.local` into `BOOT` (the `{{BOOT}}` JSON in the HTML); without server, serve `static_dir/index.html` with a BOOT built by the front (same keys as `server.py` builds; read it). `/api/local/recents|open|new|close|forget|reveal`.

- [ ] **Step 1:** Rust integration tests (`desktop/engine/tests/front.rs`) with a fake upstream server: no cookie → 403; wrong Host → 403; local id → engine, other id → upstream; SSE proxied chunk by chunk (first chunk arrives before upstream closes); bootstrap merge; missing file shown `missing:true` and its routes 410; `open` with a path refused unless `allow_paths`; no server → no outbound connection (fake upstream sees zero requests).
- [ ] **Step 2:** Run: FAIL. **Step 3:** Implement. **Step 4:** Run: PASS + clippy.
- [ ] **Step 5:** Browser smoke test (session `carnet-local`): build web in this worktree, `carnet-engine serve --static carnet/static --new /tmp/x.carnet --allow-paths`, open the URL, create sub-page, database + 2 rows, upload image, reload: all there. Then with `--server http://127.0.0.1:8099/notes` (throwaway Python bench, never the prod) both sections visible. Commit `feat(desktop): local front`.

### Task 3: Web app — "On this PC"

**Files:** `web/src/app/Sidebar.tsx`, `web/src/app/PageMenu.tsx`, `web/src/api.ts` (types), new `web/src/app/localFiles.ts` (+ `web/tests/local-files.test.ts`), `web/src/i18n.ts`, places that show AI / grammar / share / import-export buttons.

**Interfaces — Consumes:** `BOOT.info.local` and `summary.source` (Task 2); routes `/api/local/*`. **Produces:** `isLocal(id): boolean`, `localServer(): boolean` in `localFiles.ts`.

- [ ] Pure helpers + tests (`node --test`): which section a root belongs to, whether a feature is available on a page (`ai|grammar|share|markdown`) given `info.local.server` and the page's source.
- [ ] Sidebar section "Sur ce PC / On this PC" after "Pages": editable tree (drag, add sub-page) for local roots, missing files greyed with "Retrouver… / Retirer"; buttons "Ouvrir… / Open…" and "Nouveau fichier… / New file…" (`POST /api/local/open|new`, then reload bootstrap). Icons everywhere, no empty affordances.
- [ ] `PageMenu`: "Enregistrer en .carnet…" on server pages (`POST /api/local/export {page_id}`), on local roots "Envoyer dans Mon Carnet" (only if server), "Afficher dans le dossier", "Fermer le fichier".
- [ ] Hide AI / grammar / share / Markdown import-export on local pages when `!info.local.server`.
- [ ] Verify in the browser against Task 2's binary at 1440 px and 402 px; `npm test`, `npm run build`. Commit `feat(web): On this PC section`.

### Task 4: Transfers server ↔ file

**Files:** `desktop/engine/src/front/transfer.rs` (+ tests). **Consumes:** `Engine::export_subtree/import_bundle`, server API.
- [ ] `POST /api/local/export {page_id}`: `pick_save(title + ".carnet")` → fetch the server subtree (pages with full content/props/schema/views/options, sub-pages, databases, rows, templates of those databases, files referenced as `/files/<id>/…`), create the file, keep ids; open it. `POST /api/local/send {key}`: push the file's subtree to the server as **new** pages (`POST /api/pages` with schema/views, then content), upload files, remap page ids in `parent_id`, mentions (`pageMention`), `pageLink`, database blocks (`pageId`, `viewId` unchanged), relation props, `/files/<id>/` URLs.
- [ ] Tests against the Python bench: export then re-import gives identical normalized trees; send twice creates two copies; a relation inside the subtree points to the new ids. Commit `feat(desktop): transfers between server and .carnet`.

### Task 5: Server — generic support routes (Python)

**Files:** `carnet/server.py`, `carnet/ai.py`, `docs/api.md`, `tests/test_convert.py`, `tests/test_ai.py`.
- [ ] `POST /api/convert/markdown {blocks}` → `{markdown}` (`markdown.to_markdown`), `POST /api/convert/blocks {markdown}` → `{blocks}` (`markdown.to_blocks`); available without AI; 413 above the JSON cap. Not exposed to share guests.
- [ ] `/api/ai`, `/api/ai/chat`, `/api/ai/layout`: `page_id` optional when `page_title` is given (local pages); behaviour otherwise unchanged.
- [ ] `python3 -m unittest discover -s tests -t .` green; docs updated. Commit `feat(server): conversion routes, AI without a server page`.

### Task 6: Tauri app integration + packaging

**Files:** `desktop/src-tauri/{Cargo.toml,src/main.rs,tauri.conf.json}`, `desktop/ui/*` (shell), `.github/workflows/desktop.yml`, `desktop/README.md`, `README.md`, `README.fr.md`.
- [ ] Start `Front` at launch with `server` from settings (or none), `static_dir` = bundled resource (web bundle copied by CI into `src-tauri/resources/web`), recents from `settings.json` (`files`), `DesktopHost` implemented with `tauri-plugin-dialog` (blocking pickers) and the opener (reveal). The window loads `front.url()`; navigation rules (`classify`) treat the front origin as internal.
- [ ] Shell: new button "Utiliser sans serveur / Use without a server"; settings keep working (Ctrl+,).
- [ ] `bundle.fileAssociations` `[{ext:["carnet"], name:"Carnet document", mimeType:"application/x-carnet", role:"Editor"}]`; argv of first launch and single-instance callback → `front.open_path` then navigate to `/p/<id>`.
- [ ] CI: build web, copy to resources, then the Tauri build; bump desktop version to 0.3.0 in the three manifests + locks.
- [ ] Native clippy for `carnet-engine`, Windows cross-check for `carnet-desktop`. READMEs: section "Local files" (table server / local / both). Commit `feat(desktop): open .carnet files`.

### Task 7: Final review + end-to-end

- [ ] One reviewer on the whole branch (security of the front, data loss, routing seams), one fix pass.
- [ ] E2E in the browser with the binary + Python bench: both sources, transfers both ways, AI/grammar visible only with server, 402 px.
