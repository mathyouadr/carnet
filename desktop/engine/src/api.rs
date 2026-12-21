//! Routing and the JSON API: the routes of `carnet/api.py` that the engine serves, with the server's status codes
//! and error texts.

use crate::files::{self, Spool};
use crate::store::{Fail, Store, R};
use crate::util::{py_str, truthy, unquote};
use crate::{Body, Engine, EngineRequest, EngineResponse};
use serde_json::{json, Map, Value};
use std::collections::{BTreeSet, HashMap, HashSet};
use std::io::Read;

/// `server.MAX_JSON`: a JSON request body above this is refused with 413.
pub const MAX_JSON: usize = 32 * 1024 * 1024;

enum Route<'a> {
    Pages,
    PageOne(&'a str),
    PageMarkdown,
    PageAction(&'a str, &'a str),
    Versions(&'a str),
    Version(i64),
    VersionRestore(i64),
    Rows(&'a str),
    Trash,
    TrashEmpty,
    Template(&'a str),
    Search,
    Favorites,
    Files,
    Graph,
    File,
    Unknown,
}

fn valid_id(s: &str) -> bool {
    (4..=32).contains(&s.len())
        && s.bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit())
}

fn route(path: &str) -> Route<'_> {
    if path.starts_with("/files/") {
        return Route::File;
    }
    let p: Vec<&str> = path.split('/').collect();
    match p.as_slice() {
        ["", "api", "pages"] => Route::Pages,
        ["", "api", "pages", id] if valid_id(id) => Route::PageOne(id),
        ["", "api", "pages", id, "markdown"] if valid_id(id) => Route::PageMarkdown,
        ["", "api", "pages", id, a @ ("move" | "duplicate" | "restore")] if valid_id(id) => {
            Route::PageAction(id, a)
        }
        ["", "api", "pages", id, "versions"] if valid_id(id) => Route::Versions(id),
        ["", "api", "versions", v] => v.parse().map(Route::Version).unwrap_or(Route::Unknown),
        ["", "api", "versions", v, "restore"] => v
            .parse()
            .map(Route::VersionRestore)
            .unwrap_or(Route::Unknown),
        ["", "api", "databases", id, "rows"] if valid_id(id) => Route::Rows(id),
        ["", "api", "trash"] => Route::Trash,
        ["", "api", "trash", "empty"] => Route::TrashEmpty,
        ["", "api", "templates", id, "use"] if valid_id(id) => Route::Template(id),
        ["", "api", "search"] => Route::Search,
        ["", "api", "favorites", "order"] => Route::Favorites,
        ["", "api", "files"] => Route::Files,
        ["", "api", "graph"] => Route::Graph,
        _ => Route::Unknown,
    }
}

fn methods(rt: &Route<'_>) -> &'static [&'static str] {
    match rt {
        Route::Pages | Route::Rows(_) => &["GET", "POST"],
        Route::PageOne(_) => &["GET", "POST", "DELETE"],
        Route::PageMarkdown
        | Route::Versions(_)
        | Route::Version(_)
        | Route::Trash
        | Route::Search
        | Route::Graph => &["GET"],
        Route::PageAction(..)
        | Route::VersionRestore(_)
        | Route::TrashEmpty
        | Route::Template(_)
        | Route::Favorites
        | Route::Files => &["POST"],
        Route::File => &["GET", "HEAD"],
        Route::Unknown => &[],
    }
}

pub fn json_resp(status: u16, v: &Value) -> EngineResponse {
    EngineResponse {
        status,
        headers: vec![
            (
                "Content-Type".into(),
                "application/json; charset=utf-8".into(),
            ),
            ("Cache-Control".into(), "no-store".into()),
        ],
        body: Body::Bytes(serde_json::to_vec(v).unwrap_or_default()),
    }
}

/// The server's error mapping (`api.handle`).
pub fn fail_resp(f: Fail) -> EngineResponse {
    match f {
        Fail::NotFound(x) => json_resp(404, &json!({"error": format!("not found: {x}")})),
        Fail::Invalid(m) => json_resp(400, &json!({"error": m})),
        Fail::Conflict(page) => json_resp(
            409,
            &json!({"error": "this page was changed elsewhere", "page": page}),
        ),
        Fail::Status(code, m) => json_resp(code, &json!({"error": m})),
        Fail::Refused(m) => json_resp(409, &json!({"error": m})),
        Fail::Db(m) => {
            eprintln!("carnet-engine: database error: {m}");
            json_resp(500, &json!({"error": "internal error (OperationalError)"}))
        }
    }
}

fn header<'a>(headers: &'a [(String, String)], name: &str) -> Option<&'a str> {
    headers
        .iter()
        .find(|(k, _)| k.eq_ignore_ascii_case(name))
        .map(|(_, v)| v.as_str())
}

/// Reads at most `limit` bytes; more is refused.
fn read_limited(body: &mut dyn Read, limit: usize) -> Result<Vec<u8>, ()> {
    let mut out = Vec::new();
    body.take(limit as u64 + 1)
        .read_to_end(&mut out)
        .map_err(|_| ())?;
    if out.len() > limit {
        Err(())
    } else {
        Ok(out)
    }
}

/// `server.read_body`: the request as a JSON object (empty body = {}).
fn read_json(body: &mut dyn Read) -> Result<Map<String, Value>, EngineResponse> {
    let raw = read_limited(body, MAX_JSON)
        .map_err(|_| json_resp(413, &json!({"error": "request body too large"})))?;
    if raw.is_empty() {
        return Ok(Map::new());
    }
    match serde_json::from_slice::<Value>(&raw) {
        Ok(Value::Object(m)) => Ok(m),
        Ok(_) => Err(json_resp(
            400,
            &json!({"error": "invalid body (JSON object expected)"}),
        )),
        Err(e) => Err(json_resp(
            400,
            &json!({"error": format!("invalid body ({e})")}),
        )),
    }
}

/// Entry point: the routes served by the engine.
pub fn handle(eng: &Engine, req: EngineRequest) -> EngineResponse {
    let EngineRequest {
        method,
        path,
        query,
        headers,
        mut body,
    } = req;
    let rt = route(&path);
    if let Route::Unknown = rt {
        return json_resp(404, &json!({"error": "not found"}));
    }
    if !methods(&rt).contains(&method.as_str()) {
        return json_resp(405, &json!({"error": "method not allowed"}));
    }
    if let Route::File = rt {
        let fid = path.split('/').nth(2).unwrap_or_default();
        let range = header(&headers, "Range").unwrap_or_default();
        return files::serve(&eng.db, fid, range, method == "HEAD");
    }
    if let Route::Files = rt {
        return upload(eng, &mut *body, &headers);
    }
    let b = if matches!(method.as_str(), "POST" | "DELETE") {
        match read_json(&mut *body) {
            Ok(m) => m,
            Err(resp) => return resp,
        }
    } else {
        Map::new()
    };
    let q: HashMap<String, String> = query.into_iter().collect();
    let conn = eng.db.lock().unwrap_or_else(|e| e.into_inner());
    let st = Store::new(&conn);
    match dispatch(&st, rt, &method, &q, &b) {
        Ok((status, v)) => json_resp(status, &v),
        Err(f) => fail_resp(f),
    }
}

fn dispatch(
    st: &Store,
    rt: Route<'_>,
    method: &str,
    q: &HashMap<String, String>,
    b: &Map<String, Value>,
) -> R<(u16, Value)> {
    let _ = method;
    Ok((
        200,
        match rt {
            Route::Pages => {
                if method == "GET" {
                    list_pages(st, q)?
                } else {
                    st.create(b)?
                }
            }
            Route::PageOne(id) => match method {
                "GET" => {
                    if matches!(q.get("format").map(String::as_str), Some("markdown" | "md")) {
                        return Err(Fail::Status(400, "markdown needs a server".into()));
                    }
                    st.page(id, true)?
                }
                "POST" => st.update(id, b)?,
                _ => {
                    if truthy_str(q.get("forever")) {
                        st.delete_forever(id)?
                    } else {
                        st.trash(id)?
                    }
                }
            },
            Route::PageMarkdown => return Err(Fail::Status(400, "markdown needs a server".into())),
            Route::PageAction(id, "move") => {
                let parent = b.get("parent_id").filter(|v| truthy(Some(v))).map(py_str);
                st.move_page(id, parent.as_deref(), b.get("index"))?
            }
            Route::PageAction(id, "duplicate") => st.duplicate(id, None, None, None)?,
            Route::PageAction(id, _) => st.restore(id)?,
            Route::Versions(id) => json!({"results": st.versions(id)?}),
            Route::Version(v) => st.version(v)?,
            Route::VersionRestore(v) => st.restore_version(v)?,
            Route::Rows(id) => {
                if method == "GET" {
                    db_rows(st, id, q)?
                } else {
                    add_row(st, id, b)?
                }
            }
            Route::Trash => json!({"results": st.trashed()?}),
            Route::TrashEmpty => json!({"ok": true, "deleted": st.empty_trash()?}),
            Route::Template(id) => {
                let parent = b.get("parent_id").filter(|v| truthy(Some(v))).map(py_str);
                let title = b.get("title").filter(|v| !v.is_null()).map(py_str);
                st.duplicate(id, Some(parent.as_deref()), Some(false), title)?
            }
            Route::Search => {
                let limit = match q.get("limit") {
                    None => 30,
                    Some(v) => v.trim().parse::<i64>().map_err(|_| {
                        Fail::Status(
                            400,
                            format!(
                                "invalid request (invalid literal for int() with base 10: '{v}')"
                            ),
                        )
                    })?,
                };
                let limit = limit.clamp(1, 200) as usize;
                let query = q.get("q").map(String::as_str).unwrap_or("");
                json!({"results": st.search(query, limit)?})
            }
            Route::Favorites => {
                let ids = b
                    .get("ids")
                    .filter(|v| truthy(Some(v)))
                    .cloned()
                    .unwrap_or_else(|| json!([]));
                st.reorder_favorites(&ids)?;
                json!({"ok": true})
            }
            Route::Graph => graph(st)?,
            Route::Files | Route::File | Route::Unknown => {
                return Err(Fail::Status(404, "not found".into()))
            }
        },
    ))
}

fn truthy_str(v: Option<&String>) -> bool {
    v.is_some_and(|s| !s.is_empty())
}

fn list_pages(st: &Store, q: &HashMap<String, String>) -> R<Value> {
    let mut tree = st.tree()?;
    if let Some(parent) = q.get("parent_id") {
        tree.retain(|p| p["parent_id"].as_str().unwrap_or("") == parent);
    }
    if let Some(needle) = q.get("q").filter(|s| !s.is_empty()) {
        let needle = needle.to_lowercase();
        tree.retain(|p| {
            p["title"]
                .as_str()
                .unwrap_or("")
                .to_lowercase()
                .contains(&needle)
        });
    }
    if truthy_str(q.get("templates")) {
        tree.retain(|p| truthy(p.get("is_template")));
    }
    Ok(json!({"results": tree}))
}

fn db_rows(st: &Store, pid: &str, q: &HashMap<String, String>) -> R<Value> {
    let page = st.page(pid, true)?;
    if page["kind"] != "database" {
        return Err(Fail::Status(400, "not a database".into()));
    }
    let schema = page["schema"].clone();
    let mut rows: Vec<Value> = page["rows"].as_array().cloned().unwrap_or_default();
    let title_name = schema["title_name"]
        .as_str()
        .unwrap_or("Name")
        .to_lowercase();
    let props: Vec<Value> = schema["properties"].as_array().cloned().unwrap_or_default();
    for (key, val) in q {
        if key == "limit" || key == "cursor" {
            continue;
        }
        let lk = key.to_lowercase();
        let prop = props.iter().find(|p| {
            p["id"].as_str() == Some(key.as_str())
                || p["name"].as_str().unwrap_or("").to_lowercase() == lk
        });
        match prop {
            None => {
                if lk == "title" || lk == title_name {
                    let needle = val.to_lowercase();
                    rows.retain(|r| {
                        r["title"]
                            .as_str()
                            .unwrap_or("")
                            .to_lowercase()
                            .contains(&needle)
                    });
                }
            }
            Some(p) => {
                let pid_of = p["id"].as_str().unwrap_or_default();
                rows.retain(|r| crate::props::matches(p, r["props"].get(pid_of), val));
            }
        }
    }
    Ok(json!({"schema": schema, "results": rows}))
}

fn add_row(st: &Store, pid: &str, b: &Map<String, Value>) -> R<Value> {
    let page = st.load(pid)?;
    if page.kind != "database" {
        return Err(Fail::Status(400, "not a database".into()));
    }
    let mut d = b.clone();
    d.insert("parent_id".into(), json!(pid));
    d.insert("kind".into(), json!("page"));
    st.create(&d)
}

/// `store.graph` contribution: live pages (no templates, no rows) and the links between them.
fn graph(st: &Store) -> R<Value> {
    let tree: Vec<Value> = st
        .tree()?
        .into_iter()
        .filter(|p| !truthy(p.get("is_template")) && !truthy(p.get("is_row")))
        .collect();
    let ids: HashSet<String> = tree
        .iter()
        .filter_map(|p| p["id"].as_str().map(str::to_string))
        .collect();
    let nodes: Vec<Value> = tree
        .iter()
        .map(|p| {
            let parent = p["parent_id"].as_str().filter(|s| ids.contains(*s));
            json!({"id": p["id"], "title": p["title"], "icon": p["icon"], "kind": p["kind"],
                   "parent_id": parent, "readonly": false})
        })
        .collect();
    let pairs: Vec<(String, String)> = st.q("SELECT src, dst FROM links", [], |r| {
        Ok((r.get(0)?, r.get(1)?))
    })?;
    let links: BTreeSet<(String, String)> = pairs
        .into_iter()
        .filter(|(a, b)| ids.contains(a) && ids.contains(b))
        .collect();
    let links: Vec<Value> = links
        .into_iter()
        .map(|(s, t)| json!({"source": s, "target": t}))
        .collect();
    Ok(json!({"nodes": nodes, "links": links}))
}

/// `POST /api/files`: the raw body is spooled, then stored as one blob. Returns `{url, name, size}`.
fn upload(eng: &Engine, body: &mut dyn Read, headers: &[(String, String)]) -> EngineResponse {
    let raw_name = unquote(
        header(headers, "X-Filename")
            .filter(|s| !s.is_empty())
            .unwrap_or("file"),
    );
    let mime = header(headers, "Content-Type")
        .map(|c| c.split(';').next().unwrap_or("").trim())
        .filter(|s| !s.is_empty());
    let page_id = header(headers, "X-Page-Id").filter(|s| !s.is_empty());
    let spool_path = eng.spool_path();
    let _guard = Spool(spool_path.clone());
    let size = match files::spool(body, eng.max_upload, &spool_path) {
        Ok(n) => n,
        Err(f) => return fail_resp(f),
    };
    let conn = eng.db.lock().unwrap_or_else(|e| e.into_inner());
    let st = Store::new(&conn);
    match files::save_file(&st, &spool_path, size, &raw_name, mime, page_id) {
        Ok((url, _)) => json_resp(200, &json!({"url": url, "name": raw_name, "size": size})),
        Err(f) => fail_resp(f),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn routes_and_methods() {
        assert!(matches!(
            route("/api/pages/abcd1234"),
            Route::PageOne("abcd1234")
        ));
        assert!(matches!(route("/api/pages/abc"), Route::Unknown));
        assert!(matches!(
            route("/api/versions/12/restore"),
            Route::VersionRestore(12)
        ));
        assert!(matches!(route("/api/versions/x"), Route::Unknown));
        assert_eq!(methods(&route("/api/search")), &["GET"]);
        assert!(crate::util::py_int(&json!("7")).is_some());
    }
}
