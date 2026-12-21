//! Transfers between the server and a `.carnet` file (Task 4).
//!
//! export: the server subtree becomes a bundle with its ids kept, and the file is created from it.
//! send: the file's subtree becomes new pages on the server: pages are created parents first, files uploaded
//! under their new pages, then every page's content, props, schema and views are rewritten with the new ids
//! (page references, `/files/<id>/` URLs). A failure deletes the copy made so far.

use super::{proxy, Shared};
use crate::{util, Bundle, Engine, FileMeta};
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};

fn refused(status: u16, v: &Value) -> String {
    let msg = v["error"].as_str().unwrap_or("");
    format!("the server refused the request ({status}){}", if msg.is_empty() { String::new() } else { format!(": {msg}") })
}

/// `(status, json)` must be a success; the JSON is returned.
fn ok_json(r: Result<(u16, Value), String>) -> Result<Value, String> {
    let (status, v) = r?;
    if (200..300).contains(&status) {
        Ok(v)
    } else {
        Err(refused(status, &v))
    }
}

/// Every string of a JSON value, depth first.
fn strings<'a>(v: &'a Value, out: &mut Vec<&'a str>) {
    match v {
        Value::String(s) => out.push(s),
        Value::Array(a) => a.iter().for_each(|x| strings(x, out)),
        Value::Object(o) => o.values().for_each(|x| strings(x, out)),
        _ => {}
    }
}

/// The `/files/<id>/<name>` references of a value: (id, raw name as written).
fn file_refs(v: &Value) -> Vec<(String, String)> {
    let mut texts = vec![];
    strings(v, &mut texts);
    let mut out = vec![];
    for t in texts {
        let mut rest = t;
        while let Some(i) = rest.find("/files/") {
            let after = &rest[i + 7..];
            let id_end = after.find('/').unwrap_or(after.len());
            let id = &after[..id_end];
            if id.len() >= 8 && id.bytes().all(|b| b.is_ascii_alphanumeric()) && id_end < after.len() {
                let name_part = &after[id_end + 1..];
                let name_end = name_part
                    .find(|c: char| c == '?' || c == '#' || c == '"' || c == ')' || c.is_whitespace())
                    .unwrap_or(name_part.len());
                let name = &name_part[..name_end];
                if !name.is_empty() {
                    out.push((id.to_string(), name.to_string()));
                }
            }
            rest = &rest[i + 7..];
        }
    }
    out
}

/// The server's subtree under `root`, as a bundle (full rows, parents first, siblings by position).
pub(crate) fn fetch_subtree(sh: &Shared, cookie: Option<&str>, root: &str) -> Result<Bundle, String> {
    let boot = ok_json(proxy::server_json(sh, "GET", "/api/bootstrap", cookie, None))?;
    let tree: Vec<Value> = boot["tree"].as_array().cloned().unwrap_or_default();
    let usable: Vec<&Value> = tree
        .iter()
        .filter(|p| !p["readonly"].as_bool().unwrap_or(false) && p.get("source").is_none())
        .collect();
    if !usable.iter().any(|p| p["id"].as_str() == Some(root)) {
        return Err("page not found".into());
    }
    let mut ids: Vec<String> = vec![root.to_string()];
    let mut seen: HashSet<String> = HashSet::from([root.to_string()]);
    let mut i = 0;
    while i < ids.len() {
        let cur = ids[i].clone();
        i += 1;
        let mut kids: Vec<&&Value> = usable.iter().filter(|p| p["parent_id"].as_str() == Some(cur.as_str())).collect();
        kids.sort_by(|a, b| {
            a["position"].as_f64().unwrap_or(0.0).partial_cmp(&b["position"].as_f64().unwrap_or(0.0)).unwrap_or(std::cmp::Ordering::Equal)
        });
        for k in kids {
            if let Some(id) = k["id"].as_str() {
                if seen.insert(id.to_string()) {
                    ids.push(id.to_string());
                }
            }
        }
    }
    let now = util::now();
    let mut pages = vec![];
    let mut files: Vec<(FileMeta, Vec<u8>)> = vec![];
    let mut file_seen: HashSet<String> = HashSet::new();
    for id in &ids {
        let summary = usable.iter().find(|p| p["id"].as_str() == Some(id.as_str())).copied().unwrap_or(&Value::Null);
        let p = ok_json(proxy::server_json(sh, "GET", &format!("/api/pages/{id}"), cookie, None))?;
        let row = json!({
            "id": id,
            "parent_id": p["parent_id"],
            "kind": p["kind"].as_str().unwrap_or("page"),
            "title": p["title"].as_str().unwrap_or(""),
            "icon": p["icon"].as_str().unwrap_or(""),
            "cover": p["cover"].as_str().unwrap_or(""),
            "content": if p["content"].is_array() { p["content"].clone() } else { json!([]) },
            "props": if p["props"].is_object() { p["props"].clone() } else { json!({}) },
            "schema": if p["schema"].is_object() { p["schema"].clone() } else { json!({}) },
            "views": if p["views"].is_array() { p["views"].clone() } else { json!([]) },
            "options": if p["options"].is_object() { p["options"].clone() } else { json!({}) },
            "position": summary["position"].as_f64().unwrap_or(0.0),
            "favorite": summary["favorite"].as_f64(),
            "is_template": summary["is_template"].as_i64().unwrap_or(0),
            "inline": summary["inline"].as_i64().unwrap_or(0),
            "text": "",
            "rev": 1,
            "created_at": now,
            "updated_at": now,
            "trashed_at": Value::Null,
        });
        for (fid, raw_name) in file_refs(&row) {
            if !file_seen.insert(fid.clone()) {
                continue;
            }
            let path = format!("/files/{fid}/{raw_name}");
            let (status, bytes, ctype) = proxy::server_raw(sh, "GET", &path, cookie, &[], None, false)?;
            if status != 200 {
                return Err(format!("a file of the page can't be downloaded ({status})"));
            }
            let name = util::unquote(&raw_name);
            let mime = ctype
                .map(|c| c.split(';').next().unwrap_or("").trim().to_string())
                .filter(|c| !c.is_empty())
                .unwrap_or_else(|| util::guess_mime(&name).unwrap_or("application/octet-stream").to_string());
            let size = bytes.len() as u64;
            files.push((
                FileMeta {
                    id: fid,
                    name,
                    mime,
                    size,
                    page_id: Some(id.clone()),
                    created_at: now.clone(),
                },
                bytes,
            ));
        }
        pages.push(row);
    }
    let mut bundle = Bundle { pages, files };
    fresh_ids(&mut bundle);
    Ok(bundle)
}

/// New ids for every page and file of a bundle, with the references to them rewritten. A copy keeps no server id:
/// the same page open in the sidebar twice would be ambiguous. References to pages outside the bundle stay.
fn fresh_ids(b: &mut Bundle) {
    let pages: HashMap<String, String> = b
        .pages
        .iter()
        .filter_map(|p| p["id"].as_str().map(|i| (i.to_string(), util::new_id(12))))
        .collect();
    let files: HashMap<String, String> = b.files.iter().map(|(m, _)| (m.id.clone(), util::new_id(16))).collect();
    b.pages = b.pages.iter().map(|p| remap(p, &pages, &files)).collect();
    for (m, _) in b.files.iter_mut() {
        if let Some(n) = files.get(&m.id) {
            m.id = n.clone();
        }
        m.page_id = m.page_id.take().map(|p| pages.get(&p).cloned().unwrap_or(p));
    }
}

/// Replace the page ids and the file ids of a value (exact page ids; `/files/<old>/` inside strings).
fn remap(v: &Value, pages: &HashMap<String, String>, files: &HashMap<String, String>) -> Value {
    match v {
        Value::String(s) => match pages.get(s) {
            Some(n) => Value::String(n.clone()),
            None => {
                let mut t = s.clone();
                for (old, new) in files {
                    let from = format!("/files/{old}/");
                    if t.contains(&from) {
                        t = t.replace(&from, &format!("/files/{new}/"));
                    }
                }
                Value::String(t)
            }
        },
        Value::Array(a) => Value::Array(a.iter().map(|x| remap(x, pages, files)).collect()),
        Value::Object(o) => Value::Object(o.iter().map(|(k, x)| (k.clone(), remap(x, pages, files))).collect::<Map<_, _>>()),
        other => other.clone(),
    }
}

/// Upload a file to the server under a page. Returns the server's id for it.
fn upload(sh: &Shared, cookie: Option<&str>, name: &str, mime: &str, page: &str, bytes: Vec<u8>) -> Result<String, String> {
    let extra = vec![
        ("X-Carnet-Upload".to_string(), "1".to_string()),
        ("X-Filename".to_string(), util::quote(name)),
        ("Content-Type".to_string(), mime.to_string()),
        ("X-Page-Id".to_string(), page.to_string()),
    ];
    let (status, raw, _) = proxy::server_raw(sh, "POST", "/api/files", cookie, &extra, Some(bytes), false)?;
    let v: Value = serde_json::from_slice(&raw).unwrap_or(Value::Null);
    if !(200..300).contains(&status) {
        return Err(refused(status, &v));
    }
    let url = v["url"].as_str().ok_or_else(|| "the server gave no file address".to_string())?;
    let i = url.find("/files/").ok_or_else(|| "the server gave a bad file address".to_string())?;
    let rest = &url[i + 7..];
    Ok(rest.split('/').next().unwrap_or("").to_string())
}

/// Create the file's subtree on the server as new pages. Returns the new root id.
pub(crate) fn send(sh: &Shared, cookie: Option<&str>, eng: &Engine) -> Result<String, String> {
    let bundle = eng.export_subtree(&eng.root()).map_err(|e| e.to_string())?;
    let mut created_root: Option<String> = None;
    let res = send_inner(sh, cookie, &bundle, &mut created_root);
    if res.is_err() {
        if let Some(root) = created_root {
            let _ = proxy::server_json(sh, "DELETE", &format!("/api/pages/{root}?forever=1"), cookie, None);
        }
    }
    res
}

fn send_inner(sh: &Shared, cookie: Option<&str>, b: &Bundle, created_root: &mut Option<String>) -> Result<String, String> {
    let by_id: HashMap<String, &Value> = b.pages.iter().filter_map(|p| p["id"].as_str().map(|i| (i.to_string(), p))).collect();
    let root_old = b.pages.first().and_then(|p| p["id"].as_str()).ok_or("nothing to send")?.to_string();
    // parents first, siblings by position
    let mut order: Vec<String> = vec![root_old.clone()];
    let mut i = 0;
    while i < order.len() {
        let cur = order[i].clone();
        i += 1;
        let mut kids: Vec<&Value> = b
            .pages
            .iter()
            .filter(|p| p["parent_id"].as_str() == Some(cur.as_str()) && p["id"].as_str() != Some(cur.as_str()))
            .collect();
        kids.sort_by(|a, c| {
            a["position"].as_f64().unwrap_or(0.0).partial_cmp(&c["position"].as_f64().unwrap_or(0.0)).unwrap_or(std::cmp::Ordering::Equal)
        });
        for k in kids {
            let id = k["id"].as_str().unwrap_or_default().to_string();
            if !order.contains(&id) {
                order.push(id);
            }
        }
    }
    // pass 1: the pages, without content
    let mut pages: HashMap<String, String> = HashMap::new();
    for old in &order {
        let p = by_id[old];
        let parent_new = if *old == root_old {
            Value::Null
        } else {
            let par = p["parent_id"].as_str().unwrap_or_default();
            match pages.get(par) {
                Some(n) => json!(n),
                None => return Err("a page's parent is missing from the file".into()),
            }
        };
        let body = json!({
            "title": p["title"],
            "kind": p["kind"],
            "icon": p["icon"],
            "cover": p["cover"],
            "parent_id": parent_new,
            "position": p["position"],
            "is_template": p["is_template"].as_i64().unwrap_or(0) != 0,
            "inline": p["inline"].as_i64().unwrap_or(0) != 0,
            "schema": p["schema"],
            "views": p["views"],
        });
        let created = ok_json(proxy::server_json(sh, "POST", "/api/pages", cookie, Some(&body)))?;
        let new = created["id"].as_str().ok_or("the server gave no page id")?.to_string();
        if *old == root_old {
            *created_root = Some(new.clone());
        }
        pages.insert(old.clone(), new);
    }
    // pass 2: the files, under their new pages
    let mut files: HashMap<String, String> = HashMap::new();
    for (meta, data) in &b.files {
        let owner = meta.page_id.as_deref().and_then(|p| pages.get(p)).unwrap_or(&pages[&root_old]).clone();
        let new = upload(sh, cookie, &meta.name, &meta.mime, &owner, data.clone())?;
        files.insert(meta.id.clone(), new);
    }
    // pass 3: content, props, schema and views with the new ids; databases first so rows validate against them
    let mut ordered = order.clone();
    ordered.sort_by_key(|id| by_id[id]["kind"].as_str() != Some("database"));
    for old in &ordered {
        let p = by_id[old];
        let mut body = json!({
            "content": remap(&p["content"], &pages, &files),
            "options": remap(&p["options"], &pages, &files),
        });
        // the server takes props only on database rows, and schema/views only on databases
        if p["props"].as_object().is_some_and(|o| !o.is_empty()) {
            body["props"] = remap(&p["props"], &pages, &files);
        }
        if p["kind"].as_str() == Some("database") {
            body["schema"] = remap(&p["schema"], &pages, &files);
            body["views"] = remap(&p["views"], &pages, &files);
        }
        // the server toggles a favourite on with any truthy value (it takes the next position in the list)
        if !p["favorite"].is_null() {
            body["favorite"] = json!(true);
        }
        let new = &pages[old];
        ok_json(proxy::server_json(sh, "POST", &format!("/api/pages/{new}"), cookie, Some(&body)))?;
    }
    Ok(pages[&root_old].clone())
}
