//! The list of open `.carnet` files and the `/api/local/*` routes (native dialogs, transfers).

use super::{http, transfer, OpenFile, Shared};
use crate::{Body, Engine, EngineResponse as Reply};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

const EXT: &str = "carnet";

/// Reopen one recent file at start; a file that can't be opened stays in the list, as missing.
pub(crate) fn open_recent(sh: &Shared, p: PathBuf) {
    match Engine::open(&p) {
        Ok(e) => {
            let _ = sh.attach(p, e);
        }
        Err(_) => {
            let mut files = sh.files();
            if files.iter().any(|f| f.path == p) {
                return;
            }
            let name = p.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
            files.push(OpenFile {
                key: crate::util::new_id(12),
                path: p,
                name,
                root: String::new(),
                engine: None,
                known: vec![],
            });
        }
    }
}

/// Open a file by path (native dialog, command line, file association). Returns (key, root page id).
pub(crate) fn open_path(sh: &Shared, p: PathBuf) -> Result<(String, String), String> {
    let canon = p.canonicalize().map_err(|_| format!("no such file: {}", p.display()))?;
    let eng = Engine::open(&canon).map_err(|e| e.to_string())?;
    sh.attach(canon, eng)
}

fn json_null() -> Reply {
    Reply {
        status: 200,
        headers: vec![("Content-Type".into(), "application/json; charset=utf-8".into())],
        body: Body::Bytes(b"null".to_vec()),
    }
}

fn opened(key: &str, root: &str) -> Reply {
    http::json(200, &json!({ "key": key, "root": root }))
}

/// A body of this route: a JSON object (empty allowed).
fn body_obj(req: &mut tiny_http::Request) -> Result<serde_json::Map<String, Value>, Reply> {
    let raw = http::read_body(req.as_reader(), 1 << 20)?;
    if raw.is_empty() {
        return Ok(serde_json::Map::new());
    }
    match serde_json::from_slice::<Value>(&raw) {
        Ok(Value::Object(m)) => Ok(m),
        _ => Err(http::err(400, "JSON object expected")),
    }
}

/// A path from the request: only with `allow_paths` (test binary). The app takes paths from native dialogs.
fn body_path(sh: &Shared, b: &serde_json::Map<String, Value>) -> Option<PathBuf> {
    if !sh.allow_paths {
        return None;
    }
    b.get("path").and_then(Value::as_str).filter(|s| !s.is_empty()).map(PathBuf::from)
}

fn with_ext(p: PathBuf) -> PathBuf {
    if p.extension().is_some_and(|e| e == EXT) {
        p
    } else {
        let mut s = p.into_os_string();
        s.push(".");
        s.push(EXT);
        PathBuf::from(s)
    }
}

fn stem(p: &Path) -> String {
    p.file_stem().map(|s| s.to_string_lossy().into_owned()).unwrap_or_else(|| "Carnet".into())
}

pub(crate) fn handle(sh: &Shared, req: &mut tiny_http::Request, inc: &http::Inc) -> Reply {
    let route = inc.path.trim_start_matches("/api/local/");
    if route == "recents" {
        return match inc.method.as_str() {
            "GET" => http::json(200, &json!({ "results": super::ui::local_info(sh)["files"] })),
            _ => http::err(405, "method not allowed"),
        };
    }
    if inc.method != "POST" {
        return http::err(405, "method not allowed");
    }
    let b = match body_obj(req) {
        Ok(b) => b,
        Err(r) => return r,
    };
    let key = b.get("key").and_then(Value::as_str).unwrap_or("").to_string();
    match route {
        "open" => {
            let picked = body_path(sh, &b).or_else(|| sh.host.pick_open());
            let Some(p) = picked else { return json_null() };
            match open_path(sh, p) {
                Ok((k, root)) => opened(&k, &root),
                Err(m) => http::err(409, &m),
            }
        }
        "new" => {
            let picked = body_path(sh, &b).or_else(|| sh.host.pick_save("Untitled.carnet"));
            let Some(p) = picked.map(with_ext) else { return json_null() };
            if p.exists() {
                return http::err(409, "this file already exists");
            }
            let title = stem(&p);
            let created = Engine::create(&p, &title, "").map_err(|e| e.to_string());
            match created.and_then(|e| sh.attach(p, e)) {
                Ok((k, root)) => opened(&k, &root),
                Err(m) => http::err(409, &m),
            }
        }
        "close" | "forget" => {
            if sh.remove(&key) {
                http::json(200, &json!({ "ok": true }))
            } else {
                http::err(404, "unknown file")
            }
        }
        "reveal" => match sh.path_of(&key) {
            Some((p, true)) => {
                sh.host.reveal(&p);
                http::json(200, &json!({ "ok": true }))
            }
            Some((_, false)) => http::err(410, "the file is missing"),
            None => http::err(404, "unknown file"),
        },
        "export" => {
            let page_id = b.get("page_id").and_then(Value::as_str).unwrap_or("").to_string();
            if sh.server().is_none() {
                return http::err(400, "no server");
            }
            if page_id.is_empty() {
                return http::err(400, "page_id required");
            }
            let picked = body_path(sh, &b).or_else(|| sh.host.pick_save(&format!("{page_id}.carnet")));
            let Some(p) = picked.map(with_ext) else { return json_null() };
            if p.exists() {
                return http::err(409, "this file already exists");
            }
            let cookie = inc.cookie_for_server();
            let bundle = match transfer::fetch_subtree(sh, cookie.as_deref(), &page_id) {
                Ok(b) => b,
                Err(m) => return http::err(502, &m),
            };
            let created = Engine::create_from(&p, &bundle).map_err(|e| e.to_string());
            match created.and_then(|e| sh.attach(p, e)) {
                Ok((k, root)) => opened(&k, &root),
                Err(m) => http::err(409, &m),
            }
        }
        "send" => {
            let Some(eng) = sh.engine_of(&key) else {
                return match sh.path_of(&key) {
                    Some(_) => http::err(410, "the file is missing"),
                    None => http::err(404, "unknown file"),
                };
            };
            if sh.server().is_none() {
                return http::err(400, "no server");
            }
            let cookie = inc.cookie_for_server();
            match transfer::send(sh, cookie.as_deref(), &eng) {
                Ok(root) => http::json(200, &json!({ "root": root })),
                Err(m) => http::err(502, &m),
            }
        }
        _ => http::err(404, "not found"),
    }
}
