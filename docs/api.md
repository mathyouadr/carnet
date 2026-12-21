# API

JSON over HTTP, under `<base>/api/`. Authentication: the session cookie of the web app, or
`Authorization: Bearer <token>` with a token from `CARNET_TOKENS`. Without a password and without tokens
the API is open (trusted networks only).

Browser-reachable writes (cookie or no auth) must be JSON (`Content-Type: application/json`) and same-origin:
anything a foreign web page could forge is refused (415 / 403). `POST /api/logout` is checked the same way.

Request bodies may be sent with `Content-Length` or `Transfer-Encoding: chunked`. A body over its limit
(32 MB for JSON, `CARNET_MAX_UPLOAD_MB` for files, `CARNET_MAX_IMPORT_MB` for imports) gets **413**.
JSON bodies must be strict JSON: `NaN` and `Infinity` are refused (400).

## Pages

Everything is a page. `kind` is `page` (a document) or `database`. A page whose parent is a database is a **row**.

| Method | Path | Body / query | Returns |
|---|---|---|---|
| GET | `/api/bootstrap` | | `{info, settings, tree}` — every live page, without contents |
| GET | `/api/pages` | `?parent_id=` `?q=` `?templates=1` | `{results: [summary]}` |
| POST | `/api/pages` | `{title, parent_id, kind, icon, cover, content \| markdown, props, is_template, schema, views}` | the page; `400` when `parent_id` is in the trash; `content` must be a list of block objects |
| GET | `/api/pages/{id}` | `?format=markdown` | the page: `content` (BlockNote blocks), `props`, `path`, `backlinks`, `children`; databases add `schema`, `views`, `rows`; rows add `database` |
| GET | `/api/pages/{id}/markdown` | | `{id, markdown}` |
| GET | `/api/pages/{id}/export.md` | | file download |
| POST | `/api/pages/{id}` | any of `title, icon, cover, content, markdown (+ append: true), props (+ merge_props: false), options, favorite, is_template, schema, views, rev` | the page; `409` with the current page when `rev` is stale |
| POST | `/api/pages/{id}/move` | `{parent_id, index}` | the page; `400` when the new parent is in the trash |
| POST | `/api/pages/{id}/duplicate` | | the copy (sub-pages included) |
| DELETE | `/api/pages/{id}` | `?forever=1` | moves to the trash (or deletes) |
| POST | `/api/pages/{id}/restore` | | back from the trash; keeps its parent, unless the parent is gone or itself in the trash (then root) |
| GET | `/api/pages/{id}/versions` | | `{results: [{id, created_at, title}]}` |
| GET | `/api/versions/{vid}` | | a version with its content |
| POST | `/api/versions/{vid}/restore` | | the page |

`markdown` accepts GFM plus Obsidian syntax: `[[Page]]` / `[[Page|alias]]` links (resolved by title), `> [!note]`
callouts, `$inline$` and `$$block$$` math, `==highlight==`, `- [ ]` tasks, tables, fenced code.

## Databases

| Method | Path | Body / query | Returns |
|---|---|---|---|
| GET | `/api/databases/{id}/rows` | `?Property=value` (name or id, case-insensitive), `?title=` | `{schema, results}` |
| POST | `/api/databases/{id}/rows` | `{title, props, markdown \| content, icon}` | the row |
| GET | `/api/pages/{id}/export.csv` | | CSV download |

`props` keys may be property **names** or ids. Values:

| Type | Value |
|---|---|
| text, url, email, phone | string |
| number | number |
| checkbox | `true` / `false` (also `"oui"`, `"yes"`, `"1"`) |
| select, status | option id **or name** — unknown names create the option |
| multi_select | list of ids or names (or a comma-separated string) |
| date | `"2026-11-24"`, `"2026-11-24T14:00"` or `{"start": …, "end": …}` |
| relation | list of page ids |

A schema is `{title_name, properties: [{id, name, type, options?, database_id?, format?, time?}]}`; a view is
`{id, name, type: table|board|list|gallery|calendar, filters, filter_mode, sorts, hidden, widths, group_by, date_prop, card_cover, card_size, wrap}`.

## Other

| Method | Path | |
|---|---|---|
| GET | `/api/search?q=&limit=` | full-text search with snippets (`\u0002`/`\u0003` mark the hits); `limit` is clamped to 1..200 |
| GET | `/api/trash` · POST `/api/trash/empty` | emptying answers `{deleted}` (pages removed, sub-pages included) |
| POST | `/api/templates/{id}/use` | `{parent_id, title}` → a copy of the template |
| POST | `/api/favorites/order` | `{ids: [page id, ...]}`; anything else is `400` |
| GET / POST | `/api/settings` | free-form key/value settings |
| POST | `/api/files` | raw body, headers `X-Carnet-Upload: 1`, `X-Filename`, `Content-Type` → `{url}` |
| POST | `/api/import?parent_id=&databases=0` | raw `.zip` or `.md`, same headers → `{pages, databases, files, templates, root_id}` |
| GET | `/api/export.zip?root=` | everything (or one subtree) as Markdown |
| GET | `/files/{id}/{name}` | an uploaded file; `Range: bytes=a-b` (one range) answers **206**, unsatisfiable ranges **416** |
| GET | `/healthz` | `{ok, version}` |

## Shares and live co-editing

Shares are off unless `CARNET_SHARE_PORT` is set (every share route then answers **409** `{"error": "sharing is off"}`).

| Method | Path | Body / query | Returns |
|---|---|---|---|
| GET | `/api/shares` | `?page_id=` | `{results: [{id, page_id, kind, created_at, last_seen_at}]}`: live shares, never the token |
| POST | `/api/shares` | `{page_id, kind}` (`kind`: `read` or `edit`) | `{share, url}`: the token appears only in `url` (`CARNET_SHARE_ORIGIN` + `/s/<token>/`) |
| DELETE | `/api/shares/{id}` | | revokes the link and closes its live streams |

Tokens are random, stored only as a SHA-256 hash. A share covers its page and every sub-page.

**Live co-editing** (`/api/collab/{page_id}`, on the owner entry and under `/s/<token>/` on the share entry).
The server is a relay: it stores the Yjs update log and does not read the text.

| Method | Path | Notes |
|---|---|---|
| GET | `/api/collab/{id}` | `text/event-stream`: the update log and awareness of the page, with keepalive comments |
| POST | `/api/collab/{id}/init` | claims the initial document; returns `{granted}` |
| POST | `/api/collab/{id}/update` | a Yjs update (binary, max 2 MB); needs `X-Collab-Client` |
| POST | `/api/collab/{id}/awareness` | cursor and name state (max 16 KB); needs `X-Collab-Client` |
| POST | `/api/collab/{id}/compact` | the saver stores the fragment; needs `X-Collab-Client` |

A save made while a live session runs carries `X-Carnet-Collab: <epoch>`; a stale epoch answers **409** `{"error": "stale", "epoch"}`.
A live session keeps a version at most every 10 minutes. Only the text of a page is live: title and properties
still use the ordinary `POST /api/pages/{id}` with `rev`.

**Share entry** (`CARNET_SHARE_HOST:CARNET_SHARE_PORT`, behind a reverse proxy). Its router is an allowlist: anything
that is not a route below answers **404**. Every response carries `X-Robots-Tag: noindex`, `Referrer-Policy: no-referrer`,
`X-Frame-Options: DENY`, and no `Set-Cookie`.

| Method | Path | |
|---|---|---|
| GET | `/s/{token}/` · `/s/{token}/p/{id}` | the guest app (no host skin, no `EXTRA_HEAD` / `EXTRA_BODY`) |
| GET | `/s/{token}/api/bootstrap` · `/api/trash` | the tree in scope |
| GET / POST / DELETE | `/s/{token}/api/pages/{id}` | in scope; POST needs an `edit` link; DELETE moves to the trash |
| POST | `/s/{token}/api/pages` · `/api/pages/{id}/move` · `/duplicate` · `/restore` | `edit` links only, inside the tree |
| GET / POST | `/s/{token}/api/databases/{id}/rows` | rows of a database in scope |
| POST | `/s/{token}/api/templates/{id}/use` | `edit` links only |
| POST | `/s/{token}/api/files` | `edit` links only; quota `CARNET_SHARE_QUOTA_MB` per share, size `CARNET_SHARE_MAX_UPLOAD_MB` |
| GET | `/s/{token}/files/{id}/{name}` | a file of a page in scope |
| GET | `/s/{token}/api/collab/{id}` (+ POST sub-routes) | live editing of a page in scope; POST needs an `edit` link |
| POST | `/s/{token}/api/grammar` | only when `CARNET_GRAMMAR_URL` is set |

Guests never reach search, graph, favourites, settings, import/export, AI, versions, emptying the trash, deleting
forever, or pages outside the tree; a page mentioned from inside the tree shows its label only, and its link is
unreachable. Requests from an IP that sends too many bad tokens get **429**; too many live streams from one IP get **429**.

**Known limitations**

- The live document of a shared page carries the visible label of mentions of non-shared pages. The pages themselves stay unreachable.
- Text typed in the instant before an outside (API) write can end up in a "kept copy" instead of the page.
- A live session that started with text cannot save a fully cleared document.
- A guest's read cost grows with the number of rows in a database in scope.

## Markdown folders (read-only)

With `CARNET_MD_FOLDERS=Name=/path`, the pages of a Markdown folder show up in `/api/bootstrap`, `/api/pages`,
`/api/pages/{id}` (content converted on the fly, `readonly: true`, `source: {folder, path}`), `/api/search` and backlinks.
Their ids start with `md`. `?format=markdown` returns the file itself; `/api/pages/{id}/export.md` works for them too. Any POST / DELETE on them, or creating a page
inside them, answers **403**: edit the file instead.

## Markdown conversion

Owner routes, **not** gated by AI and never on the share entry (`/s/{token}/api/convert/…` is **404**). Used by the
desktop app for local `.carnet` files; same auth, Host and cross-site rules as the other POST routes, body up to 32 MB (**413**).

| Method | Path | Body → result |
|---|---|---|
| POST | `/api/convert/markdown` | `{blocks: Block[]}` → `{markdown}` (`markdown.to_markdown`) |
| POST | `/api/convert/blocks` | `{markdown}` → `{blocks}` (`markdown.to_blocks`, same parser as `markdown` on `/api/pages`) |

400 `invalid_request` when `blocks` is not a list of objects or `markdown` is not a string (or the body is not a JSON object).

## AI assistant

Only when `CARNET_AI_URL` is set (otherwise **404**). `/api/bootstrap` → `info.ai = {enabled, name}`; the endpoint URL
and key are never sent to the browser.

| Method | Path | Body → result |
|---|---|---|
| POST | `/api/ai` | `{page_id \| page_title, command, prompt?, selection: Block[], context: Block[], history?: [{role, content}]}` → `text/event-stream` |
| POST | `/api/ai/blocks` | `{markdown}` → `{blocks}` (same parser as `markdown` on `/api/pages`) |
| POST | `/api/ai/layout` | `{page_id \| page_title, blocks: [{id, type, level?, bold?, text}]}` → `text/event-stream` (deltas of a JSON text `{"titles": [{id, level, role}]}`) |
| POST | `/api/ai/chat` | `{page_id \| page_title, message, context?: Block[], history?, model?}` → `text/event-stream` |

`page_title` (1–500 characters, a string) names a page the server does not store (a local `.carnet` file). It is used
only when `page_id` is missing or empty; a missing or blank `page_title` with no `page_id` keeps the 404 `not_found`
of before, and a non-string or over-long `page_title` is **400** `invalid_request`. With `page_id`, `page_title` is
ignored. For `/api/ai/chat` the title appears in the prompt with the page `context`.

`command`: `improve`, `fix`, `shorter`, `longer`, `simplify`, `explain`, `translate_fr`, `translate_en`, `summarize`
(about the selection), `continue`, `summarize_page`, `action_items`, `custom` (needs `prompt`). For `custom` and
`continue`, a few related notes found by search are added to the prompt.

Events, in order: `data: {"selection_md": "..."}` (the selection as the AI saw it, for diffs), `data: {"delta": "..."}`
repeated, then `data: {"done": true}` **or** `data: {"error": CODE}` (optionally with `"status"`). Lines starting with `:`
are keepalives, sent every 15 s while the model is silent. The answer is only complete after `done`.

Error codes (English, stable; the UI translates them): `upstream_http` (+ `status`), `unreachable`, `interrupted`
(stream cut), `truncated` (the model stopped at its length limit: not a complete answer), `filtered`, `malformed`
(non-JSON data from the model), `upstream_error`, `deadline` (total time over `CARNET_AI_DEADLINE`). Upstream text is
never sent to the browser.

Errors before the stream starts are plain JSON `{"error": CODE}`: 400 `invalid_request` / `invalid_body`,
403 `read_only` (Markdown-folder page) or `in_trash`, 404 `not_found`, 413 `too_large` (body over 1 MB, or
`selection_too_long`: a rewrite command over 20 000 characters, refused before the model is called; insert-only
commands get the clipped selection), 415 (not JSON), 429 `too_many_requests` (more than `CARNET_AI_MAX_CONCURRENT`
requests running; `Retry-After: 5`).

Limits: the conversation sent is the newest 8 messages, 4 000 characters each. The model's context gets at most 12 000
characters around the selection (60 000 for whole-page commands), and up to 5 related notes for `custom` / `continue`.

**Auto layout** (page menu ⋯ → *Auto layout*): the model reads every text block (200 characters each, 1 500 blocks
max) and answers which ones are titles, with a level (1–4: parts, sub-parts, their parts, labelled items) and a role (`chapter`, `section`, `subsection`, `definition`,
`theorem`, `example`, `method`, `remark`, `exercise`). The browser turns them into headings coloured by role
(chapter red, section blue, subsection purple, definition green, theorem pink, example orange, method yellow, remark
brown, exercise gray; vivid shades on headings); only block types, levels and colours change, never the text, and the toast offers *Undo*. The model is
`CARNET_AI_LAYOUT_MODEL` (a label of `CARNET_AI_MODELS` or a model name; default: the first model).

Environment: `CARNET_AI_TIMEOUT` (seconds without data from the model, default 120), `CARNET_AI_DEADLINE` (total seconds
for one answer, default 180), `CARNET_AI_MAX_CONCURRENT` (simultaneous answers, default 4).


## Spelling and grammar

Only when `CARNET_GRAMMAR_URL` is set (otherwise **404**); `/api/bootstrap` → `info.grammar = true`.

- `POST /api/grammar` `{text, language?}` → `{matches: [{offset, length, message, short, replacements[], rule, type, category}]}`. Offsets are in `text` (UTF-16, as in JavaScript). `language` defaults to `CARNET_GRAMMAR_LANG` (`auto`). Text over 100 000 characters → **413**; LanguageTool unreachable → **502** `grammar_unavailable`.
