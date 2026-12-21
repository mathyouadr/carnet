//! Routing: auth, then each request goes to the file that owns its page, to the server, or is answered here.

use super::{http, http::Inc, local, proxy, ui, Owner, Shared};
use crate::{util, Body, Engine, EngineRequest, EngineResponse as Reply};
use serde_json::{json, Value};
use std::io::{self, Cursor};
use std::sync::Arc;

/// The largest JSON body the front reads into memory (the engine and the server have their own caps).
const JSON_LIMIT: usize = 16 << 20;

pub(crate) fn serve(sh: &Arc<Shared>, mut req: tiny_http::Request) {
    let method = req.method().as_str().to_string();
    let url = req.url().to_string();
    let (path, q) = url.split_once('?').unwrap_or((url.as_str(), ""));
    let headers: Vec<(String, String)> = req
        .headers()
        .iter()
        .map(|h| (h.field.as_str().to_string(), h.value.as_str().to_string()))
        .collect();
    let inc = Inc {
        method,
        path: path.to_string(),
        raw_query: q.to_string(),
        query: util::parse_query(q),
        headers,
    };
    let head = inc.method == "HEAD";
    let write = !matches!(inc.method.as_str(), "GET" | "HEAD");
    // a file deleted since the last request goes missing before anything is answered from it
    if inc.path.starts_with("/api/") || inc.path.starts_with("/files/") {
        sh.sweep();
    }
    let mut reply = dispatch(sh, &mut req, &inc);
    // a failed write may be the file's disappearance: when a file is gone, the answer says so
    if reply.status == 500 && write && sh.sweep() {
        reply = gone();
    }
    http::write_reply(req, reply, head);
}

fn same(a: &str, b: &str) -> bool {
    a.len() == b.len() && a.bytes().zip(b.bytes()).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

fn dispatch(sh: &Arc<Shared>, req: &mut tiny_http::Request, inc: &Inc) -> Reply {
    let origin = format!("http://127.0.0.1:{}", sh.port);
    if inc.header("Host") != Some(&format!("127.0.0.1:{}", sh.port)) {
        return http::err(403, "unknown host");
    }
    if inc.header("Origin").is_some_and(|o| o != origin) {
        return http::err(403, "cross-origin request refused");
    }
    if inc.method == "GET" && inc.path == "/" && inc.query_get("k").is_some_and(|k| same(k, &sh.token)) {
        return Reply {
            status: 302,
            headers: vec![
                ("Location".into(), "/".into()),
                (
                    "Set-Cookie".into(),
                    format!("{}{}; Path=/; HttpOnly; SameSite=Strict", http::FRONT_COOKIE, sh.token),
                ),
                ("Cache-Control".into(), "no-store".into()),
            ],
            body: Body::Bytes(vec![]),
        };
    }
    if inc.method == "GET" && inc.path == "/manifest.webmanifest" {
        return ui::manifest();
    }
    if !inc.cookie("carnet_front").is_some_and(|c| same(&c, &sh.token)) {
        return http::err(403, "forbidden: open the app from its window");
    }
    if !matches!(inc.method.as_str(), "GET" | "HEAD" | "POST" | "DELETE") {
        return http::err(405, "method not allowed");
    }
    if inc.path.starts_with("/api/local/") {
        return local::handle(sh, req, inc);
    }
    if inc.path.starts_with("/api/") {
        return api(sh, req, inc);
    }
    if inc.path.starts_with("/files/") {
        let fid = inc.path.split('/').nth(2).unwrap_or_default();
        if let Some(eng) = file_owner(sh, fid) {
            return local_call(&eng, inc, None);
        }
        return proxy_or_404(sh, req, inc, None);
    }
    ui(sh, req, inc)
}

/// The engine of the open file that owns a file id.
fn file_owner(sh: &Shared, fid: &str) -> Option<Arc<Engine>> {
    sh.engines()
        .into_iter()
        .filter_map(|(_, e)| e)
        .find(|e| e.owns_file(fid))
}

/// The engine of the open file that owns a version (history entry) id.
fn version_owner(sh: &Shared, vid: i64) -> Option<Arc<Engine>> {
    sh.engines()
        .into_iter()
        .filter_map(|(_, e)| e)
        .find(|e| e.owns_version(vid))
}

fn gone() -> Reply {
    http::err(410, "the file is missing: find it again or remove it from On this PC")
}

fn is_id(s: &str) -> bool {
    (4..=32).contains(&s.len()) && s.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit())
}

fn proxy_or_404(sh: &Shared, req: &mut tiny_http::Request, inc: &Inc, buffered: Option<Vec<u8>>) -> Reply {
    if sh.server().is_none() {
        // no server: a request nobody owns is answered by an open file's engine, which words its 404 like the server
        let body = match buffered {
            Some(b) => b,
            None if matches!(inc.method.as_str(), "POST" | "DELETE") => match read_json_body(req) {
                Ok(b) => b,
                Err(r) => return r,
            },
            None => vec![],
        };
        return match sh.engines().into_iter().find_map(|(_, e)| e) {
            Some(eng) => local_call(&eng, inc, Some(body)),
            None => http::err(404, "not found"),
        };
    }
    proxy::proxy(sh, req, inc, buffered)
}

/// A request answered by one engine. `body` is the request body already read (POST/DELETE).
fn local_call(eng: &Engine, inc: &Inc, body: Option<Vec<u8>>) -> Reply {
    let body = body.unwrap_or_default();
    eng.handle(EngineRequest {
        method: inc.method.clone(),
        path: inc.path.clone(),
        query: inc.query.clone(),
        headers: inc.headers.clone(),
        body: Box::new(Cursor::new(body)),
    })
}

/// A streamed request body (an upload) into one engine: the body is copied into a pipe while the engine reads it.
fn local_stream(eng: &Engine, req: &mut tiny_http::Request, inc: &Inc) -> Reply {
    let (rd, mut wr) = match io::pipe() {
        Ok(p) => p,
        Err(_) => return http::err(500, "pipe"),
    };
    std::thread::scope(|s| {
        s.spawn(move || {
            let _ = io::copy(req.as_reader(), &mut wr);
        });
        eng.handle(EngineRequest {
            method: inc.method.clone(),
            path: inc.path.clone(),
            query: inc.query.clone(),
            headers: inc.headers.clone(),
            body: Box::new(rd),
        })
    })
}

/// The engine's answer parsed (status, JSON).
fn engine_json(eng: &Engine, method: &str, path: &str, query: &[(String, String)]) -> (u16, Value) {
    let r = eng.handle(EngineRequest {
        method: method.into(),
        path: path.into(),
        query: query.to_vec(),
        headers: vec![],
        body: Box::new(io::empty()),
    });
    let status = r.status;
    let v = match r.body {
        Body::Bytes(b) => serde_json::from_slice(&b).unwrap_or(Value::Null),
        Body::Reader(..) => Value::Null,
    };
    (status, v)
}

/// Markdown in a request to a local page: the server converts it to blocks (no server → 400).
fn with_markdown(sh: &Shared, cookie: Option<&str>, eng: &Engine, body: Vec<u8>, page: Option<&str>) -> Result<Vec<u8>, Reply> {
    let Ok(mut v) = serde_json::from_slice::<Value>(&body) else {
        return Ok(body);
    };
    let Some(obj) = v.as_object_mut() else {
        return Ok(body);
    };
    if !obj.contains_key("markdown") {
        return Ok(body);
    }
    let md = obj.remove("markdown").unwrap_or(Value::Null);
    let append = obj.remove("append").and_then(|a| a.as_bool()).unwrap_or(false);
    let Value::String(md) = md else {
        return serde_json::to_vec(&v).map_err(|_| http::err(400, "invalid body"));
    };
    if sh.server().is_none() {
        return Err(http::err(400, "markdown needs a server"));
    }
    let (status, conv) = proxy::server_json(sh, "POST", "/api/convert/blocks", cookie, Some(&json!({ "markdown": md })))
        .map_err(|_| http::err(502, "the server can't be reached"))?;
    if status != 200 {
        return Err(http::err(status, conv["error"].as_str().unwrap_or("conversion failed")));
    }
    let mut blocks = conv["blocks"].as_array().cloned().unwrap_or_default();
    if append {
        if let Some(pid) = page {
            let (_, cur) = engine_json(eng, "GET", &format!("/api/pages/{pid}"), &[]);
            let mut all: Vec<Value> = cur["content"].as_array().cloned().unwrap_or_default();
            all.append(&mut blocks);
            blocks = all;
        }
    }
    obj.insert("content".into(), Value::Array(blocks));
    serde_json::to_vec(&v).map_err(|_| http::err(400, "invalid body"))
}

fn read_json_body(req: &mut tiny_http::Request) -> Result<Vec<u8>, Reply> {
    http::read_body(req.as_reader(), JSON_LIMIT)
}

fn api(sh: &Arc<Shared>, req: &mut tiny_http::Request, inc: &Inc) -> Reply {
    let seg: Vec<&str> = inc.path.split('/').collect();
    let top = seg.get(2).copied().unwrap_or("");
    let post = inc.method == "POST" || inc.method == "DELETE";
    let cookie = inc.cookie_for_server();
    let cookie = cookie.as_deref();

    // live editing needs the server's copy of the page: a local page answers 404 and the editor saves classically
    if top == "collab" {
        if let Some(id) = seg.get(3).filter(|i| is_id(i)) {
            if !matches!(sh.owner(id), Owner::Foreign) {
                return http::err(404, "not found");
            }
        }
        return proxy_or_404(sh, req, inc, None);
    }

    // routes of one page, one database or one template
    if matches!(top, "pages" | "databases" | "templates") {
        if let Some(id) = seg.get(3).copied().filter(|i| is_id(i)) {
            match sh.owner(id) {
                Owner::Local(eng) => return local_page(sh, req, inc, &eng, &seg, cookie),
                Owner::Missing => return gone(),
                Owner::Foreign => {}
            }
        }
    }
    if top == "versions" {
        if let Some(vid) = seg.get(3).and_then(|v| v.parse::<i64>().ok()) {
            if let Some(eng) = version_owner(sh, vid) {
                let body = if post { Some(match read_json_body(req) { Ok(b) => b, Err(r) => return r }) } else { None };
                return local_call(&eng, inc, body);
            }
        }
    }
    match (inc.method.as_str(), top, seg.len()) {
        ("POST", "files", 3) => {
            let page = inc.header("X-Page-Id").filter(|s| !s.is_empty()).map(str::to_string);
            if let Some(pid) = page.as_deref() {
                match sh.owner(pid) {
                    Owner::Local(eng) => return local_stream(&eng, req, inc),
                    Owner::Missing => return gone(),
                    Owner::Foreign => {}
                }
            } else if sh.server().is_none() {
                return http::err(400, "no page to attach the file to");
            }
            return proxy_or_404(sh, req, inc, None);
        }
        ("POST", "pages", 3) => {
            let body = match read_json_body(req) {
                Ok(b) => b,
                Err(r) => return r,
            };
            let parent = serde_json::from_slice::<Value>(&body)
                .ok()
                .and_then(|v| v["parent_id"].as_str().map(str::to_string))
                .filter(|s| !s.is_empty());
            return match parent {
                Some(pid) => match sh.owner(&pid) {
                    Owner::Local(eng) => match with_markdown(sh, cookie, &eng, body, None) {
                        Ok(b) => local_call(&eng, inc, Some(b)),
                        Err(r) => r,
                    },
                    Owner::Missing => gone(),
                    Owner::Foreign => proxy_or_404(sh, req, inc, Some(body)),
                },
                None if sh.server().is_some() => proxy::proxy(sh, req, inc, Some(body)),
                None => http::err(400, "pages need a server or a parent page in a local file"),
            };
        }
        ("GET", "pages", 3) => {
            if let Some(pid) = inc.query_get("parent_id").filter(|s| !s.is_empty()) {
                match sh.owner(pid) {
                    Owner::Local(eng) => return local_call(&eng, inc, None),
                    Owner::Missing => return gone(),
                    Owner::Foreign => return proxy_or_404(sh, req, inc, None),
                }
            }
            return merged_results(sh, inc, cookie, "results", None);
        }
        ("GET", "search", 3) => {
            if inc.query_get("limit").is_some_and(|l| l.parse::<usize>().is_err()) {
                return proxy_or_404(sh, req, inc, None);
            }
            let limit = inc.query_get("limit").and_then(|v| v.parse::<usize>().ok()).unwrap_or(30).clamp(1, 200);
            return merged_results(sh, inc, cookie, "results", Some(limit));
        }
        ("GET", "trash", 3) => return merged_results(sh, inc, cookie, "results", None),
        ("POST", "trash", 4) if seg[3] == "empty" => return trash_empty(sh, cookie),
        ("GET", "graph", 3) => return merged_graph(sh, inc, cookie),
        ("GET", "bootstrap", 3) => return bootstrap(sh, cookie),
        ("GET", "settings", 3) => {
            if sh.server().is_none() {
                return http::json(200, &json!({}));
            }
            return proxy::proxy(sh, req, inc, None);
        }
        ("POST", "settings", 3) if sh.server().is_none() => return http::json(200, &json!({})),
        ("POST", "favorites", 4) => return favorites(sh, req, inc),
        ("GET", "shares", 3) => {
            if let Some(pid) = inc.query_get("page_id") {
                if matches!(sh.owner(pid), Owner::Local(_)) {
                    return http::json(200, &json!({ "results": [] }));
                }
            }
            return proxy_or_404(sh, req, inc, None);
        }
        ("POST", "shares", 3) => {
            let body = match read_json_body(req) {
                Ok(b) => b,
                Err(r) => return r,
            };
            let page = serde_json::from_slice::<Value>(&body)
                .ok()
                .and_then(|v| v["page_id"].as_str().map(str::to_string))
                .unwrap_or_default();
            if matches!(sh.owner(&page), Owner::Local(_) | Owner::Missing) {
                return http::err(400, "Sharing a local file needs it in My Carnet first");
            }
            return proxy_or_404(sh, req, inc, Some(body));
        }
        _ => {}
    }
    if top == "ai" && inc.method == "POST" {
        return ai(sh, req, inc);
    }
    proxy_or_404(sh, req, inc, None)
}

/// A route of a local page: markdown conversion for writes that carry it, the Markdown export, the engine.
fn local_page(
    sh: &Arc<Shared>,
    req: &mut tiny_http::Request,
    inc: &Inc,
    eng: &Engine,
    seg: &[&str],
    cookie: Option<&str>,
) -> Reply {
    let id = seg[3];
    let is_get = inc.method == "GET";
    if is_get && seg[2] == "pages" && seg.len() == 5 && (seg[4] == "export.md" || seg[4] == "markdown") {
        return local_markdown(sh, eng, id, seg[4] == "export.md");
    }
    if is_get && seg[2] == "pages" && seg.len() == 4 && inc.query_get("format").is_some_and(|f| f == "markdown" || f == "md") {
        return local_markdown(sh, eng, id, false);
    }
    if is_get && seg[2] == "pages" && seg.len() == 5 && seg[4] == "export.csv" {
        return http::err(501, "CSV export of a local database is not available yet");
    }
    if inc.method == "POST" {
        let body = match read_json_body(req) {
            Ok(b) => b,
            Err(r) => return r,
        };
        let writes_content = (seg[2] == "pages" && seg.len() == 4) || (seg[2] == "databases" && seg.len() == 5 && seg[4] == "rows");
        let body = if writes_content {
            match with_markdown(sh, cookie, eng, body, Some(id)) {
                Ok(b) => b,
                Err(r) => return r,
            }
        } else {
            body
        };
        return local_call(eng, inc, Some(body));
    }
    if inc.method == "DELETE" {
        let body = match read_json_body(req) {
            Ok(b) => b,
            Err(r) => return r,
        };
        return local_call(eng, inc, Some(body));
    }
    local_call(eng, inc, None)
}

/// A local page as Markdown: its blocks converted by the server, with its title on top.
fn local_markdown(sh: &Shared, eng: &Engine, id: &str, download: bool) -> Reply {
    if sh.server().is_none() {
        return http::err(400, "markdown needs a server");
    }
    let (status, page) = engine_json(eng, "GET", &format!("/api/pages/{id}"), &[]);
    if status != 200 {
        return http::err(404, "not found");
    }
    let blocks = if page["content"].is_array() { page["content"].clone() } else { json!([]) };
    let converted = proxy::server_json(sh, "POST", "/api/convert/markdown", None, Some(&json!({ "blocks": blocks })));
    let md = match converted {
        Ok((200, v)) => v["markdown"].as_str().unwrap_or("").to_string(),
        Ok((status, v)) => return http::err(status, v["error"].as_str().unwrap_or("conversion failed")),
        Err(_) => return http::err(502, "the server can't be reached"),
    };
    let title = page["title"].as_str().filter(|t| !t.is_empty()).unwrap_or("Untitled").to_string();
    let icon = page["icon"].as_str().unwrap_or("");
    let head = if icon.is_empty() { format!("# {title}\n") } else { format!("# {icon} {title}\n") };
    let text = format!("{head}\n{md}");
    if download {
        return Reply {
            status: 200,
            headers: vec![
                ("Content-Type".into(), "text/markdown; charset=utf-8".into()),
                ("Cache-Control".into(), "no-store".into()),
                (
                    "Content-Disposition".into(),
                    format!("attachment; filename*=UTF-8''{}", util::quote(&format!("{title}.md"))),
                ),
            ],
            body: Body::Bytes(text.into_bytes()),
        };
    }
    http::json(200, &json!({ "id": id, "markdown": text }))
}

/// AI routes: a local page is named by its title (the server has no copy of it).
fn ai(sh: &Arc<Shared>, req: &mut tiny_http::Request, inc: &Inc) -> Reply {
    let body = match read_json_body(req) {
        Ok(b) => b,
        Err(r) => return r,
    };
    let mut v: Value = match serde_json::from_slice(&body) {
        Ok(v) => v,
        Err(_) => return proxy_or_404(sh, req, inc, Some(body)),
    };
    let pid = v["page_id"].as_str().unwrap_or("").to_string();
    if let Owner::Local(eng) = sh.owner(&pid) {
        let (_, page) = engine_json(&eng, "GET", &format!("/api/pages/{pid}"), &[]);
        if let Some(obj) = v.as_object_mut() {
            obj.remove("page_id");
            obj.entry("page_title").or_insert(json!(page["title"].as_str().unwrap_or("Untitled")));
        }
        let out = serde_json::to_vec(&v).unwrap_or_default();
        return proxy_or_404(sh, req, inc, Some(out));
    }
    proxy_or_404(sh, req, inc, Some(body))
}

/// The results of a list from the server and from every open file, concatenated (`limit` cuts the total).
/// A server that doesn't answer leaves its results out: the files still list.
fn merged_results(sh: &Arc<Shared>, inc: &Inc, cookie: Option<&str>, key: &str, limit: Option<usize>) -> Reply {
    let mut out: Vec<Value> = vec![];
    let path = inc.path.clone();
    let q = if inc.raw_query.is_empty() { String::new() } else { format!("?{}", inc.raw_query) };
    if sh.server().is_some() {
        match proxy::server_json(sh, "GET", &format!("{path}{q}"), cookie, None) {
            Ok((200, v)) => out.extend(v[key].as_array().cloned().unwrap_or_default()),
            Ok((status, v)) => return http::json(status, &v),
            Err(_) => {}
        }
    }
    sh.refresh();
    for (_, eng) in sh.engines() {
        if let Some(e) = eng {
            let (_, v) = engine_json(&e, "GET", &path, &inc.query);
            out.extend(v[key].as_array().cloned().unwrap_or_default());
        }
    }
    if let Some(n) = limit {
        out.truncate(n);
    }
    http::json(200, &json!({ key: out }))
}

fn merged_graph(sh: &Arc<Shared>, inc: &Inc, cookie: Option<&str>) -> Reply {
    let mut nodes: Vec<Value> = vec![];
    let mut links: Vec<Value> = vec![];
    if sh.server().is_some() {
        match proxy::server_json(sh, "GET", "/api/graph", cookie, None) {
            Ok((200, v)) => {
                nodes.extend(v["nodes"].as_array().cloned().unwrap_or_default());
                links.extend(v["links"].as_array().cloned().unwrap_or_default());
            }
            Ok((status, v)) => return http::json(status, &v),
            Err(_) => {}
        }
    }
    sh.refresh();
    for (_, eng) in sh.engines() {
        if let Some(e) = eng {
            let (_, v) = engine_json(&e, "GET", &inc.path, &inc.query);
            nodes.extend(v["nodes"].as_array().cloned().unwrap_or_default());
            links.extend(v["links"].as_array().cloned().unwrap_or_default());
        }
    }
    http::json(200, &json!({ "nodes": nodes, "links": links }))
}

fn trash_empty(sh: &Arc<Shared>, cookie: Option<&str>) -> Reply {
    let mut deleted = 0u64;
    if sh.server().is_some() {
        match proxy::server_json(sh, "POST", "/api/trash/empty", cookie, None) {
            Ok((200, v)) => deleted += v["deleted"].as_u64().unwrap_or(0),
            Ok((status, v)) => return http::json(status, &v),
            Err(_) => {}
        }
    }
    sh.refresh();
    for (_, eng) in sh.engines() {
        if let Some(e) = eng {
            let (_, v) = engine_json(&e, "POST", "/api/trash/empty", &[]);
            deleted += v["deleted"].as_u64().unwrap_or(0);
        }
    }
    http::json(200, &json!({ "ok": true, "deleted": deleted }))
}

/// Favourites order: each page's entry goes to the file that owns it; the rest to the server.
fn favorites(sh: &Arc<Shared>, req: &mut tiny_http::Request, inc: &Inc) -> Reply {
    let body = match read_json_body(req) {
        Ok(b) => b,
        Err(r) => return r,
    };
    let parsed: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
    if !parsed["ids"].is_array() {
        // a malformed request: the engine (or the server) answers its own validation error
        return proxy_or_404(sh, req, inc, Some(body));
    }
    let ids: Vec<String> = parsed["ids"]
        .as_array()
        .cloned()
        .unwrap_or_default()
        .iter()
        .filter_map(|v| v.as_str().map(str::to_string))
        .collect();
    let mut foreign: Vec<Value> = vec![];
    let mut per_file: Vec<(Arc<Engine>, Vec<Value>)> = vec![];
    for id in ids {
        match sh.owner(&id) {
            Owner::Local(eng) => match per_file.iter_mut().find(|(e, _)| Arc::ptr_eq(e, &eng)) {
                Some((_, v)) => v.push(json!(id)),
                None => per_file.push((eng, vec![json!(id)])),
            },
            Owner::Missing => {}
            Owner::Foreign => foreign.push(json!(id)),
        }
    }
    for (eng, ids) in per_file {
        let body = serde_json::to_vec(&json!({ "ids": ids })).unwrap_or_default();
        let r = local_call(&eng, inc, Some(body));
        if r.status >= 300 {
            return r;
        }
    }
    if !foreign.is_empty() && sh.server().is_some() {
        let body = serde_json::to_vec(&json!({ "ids": foreign })).unwrap_or_default();
        return proxy::proxy(sh, req, inc, Some(body));
    }
    http::json(200, &json!({ "ok": true }))
}

/// The bootstrap: the server's (if any) with every open file's tree appended, and `info.local`. A server that
/// doesn't answer leaves the bootstrap to the local files alone (its `info.local.server` stays set).
fn bootstrap(sh: &Arc<Shared>, cookie: Option<&str>) -> Reply {
    sh.refresh();
    let mut local_tree: Vec<Value> = vec![];
    for (key, eng) in sh.engines() {
        if let Some(e) = eng {
            for mut p in e.tree() {
                p["source"] = json!(key);
                local_tree.push(p);
            }
        }
    }
    let local = ui::local_info(sh);
    if sh.server().is_some() {
        if let Ok((status, mut v)) = proxy::server_json(sh, "GET", "/api/bootstrap", cookie, None) {
            if status != 200 {
                return http::json(status, &v);
            }
            let mut tree = v["tree"].as_array().cloned().unwrap_or_default();
            tree.extend(local_tree);
            v["tree"] = Value::Array(tree);
            if !v["info"].is_object() {
                v["info"] = json!({});
            }
            v["info"]["local"] = local;
            return http::json(200, &v);
        }
    }
    let mut info = ui::local_only_info(sh);
    info["local"] = local;
    http::json(200, &json!({ "info": info, "settings": {}, "tree": local_tree }))
}

fn ui(sh: &Arc<Shared>, req: &mut tiny_http::Request, inc: &Inc) -> Reply {
    if inc.method != "GET" && inc.method != "HEAD" {
        return http::err(405, "method not allowed");
    }
    if sh.server().is_some() {
        if let Ok(r) = proxy::proxy_checked(sh, req, inc, None) {
            return r;
        }
        // the server didn't answer: the bundled app serves the page instead
    }
    if matches!(inc.path.as_str(), "/sw.js" | "/sw-lib.js") {
        return http::err(404, "not found");
    }
    if let Some(r) = ui::local_static(sh, &inc.path) {
        return r;
    }
    sh.refresh();
    ui::local_index(sh).unwrap_or_else(ui::no_bundle)
}
