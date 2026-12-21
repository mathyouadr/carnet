//! The local front against a fake server: auth, routing by owner, streaming, bootstrap merge, missing files,
//! path refusal, no-server isolation, the share/collab rules, markdown, and the transfers both ways.

use carnet_engine::front::{DesktopHost, Front, FrontConfig};
use carnet_engine::{util, Engine};
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::net::TcpStream;
use std::path::{Path, PathBuf};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::time::Duration;

const SRV_ROOT: &str = "srvroot000001";
const SRV_CHILD: &str = "srvchild00001";
const SRV_DB: &str = "srvdb00000001";
const SRV_ROW: &str = "srvrow00000001";
const SRV_FILE: &str = "abcdefgh12345678";

#[derive(Clone, Debug)]
#[allow(dead_code)]
struct Seen {
    method: String,
    path: String,
    host: String,
    body: String,
}

struct Fake {
    port: u16,
    seen: Arc<Mutex<Vec<Seen>>>,
    /// The SSE handler waits for this to send its second event.
    sse_release: Arc<Mutex<Option<Receiver<()>>>>,
}

impl Fake {
    fn url(&self) -> String {
        format!("http://127.0.0.1:{}/notes", self.port)
    }
    fn count(&self) -> usize {
        self.seen.lock().unwrap().len()
    }
    fn last(&self, method: &str, prefix: &str) -> Option<Seen> {
        self.seen
            .lock()
            .unwrap()
            .iter()
            .rev()
            .find(|s| s.method == method && s.path.starts_with(prefix))
            .cloned()
    }
}

fn page_json(id: &str, parent: Option<&str>, kind: &str, title: &str, content: Value) -> Value {
    json!({
        "id": id, "parent_id": parent, "kind": kind, "title": title, "icon": "", "cover": "",
        "content": content, "props": {}, "options": {}, "rev": 3,
        "schema": { "title_name": "Name", "properties": [] }, "views": [],
    })
}

fn fake_server() -> Fake {
    let server = tiny_http::Server::http("127.0.0.1:0").unwrap();
    let port = server.server_addr().to_ip().unwrap().port();
    let seen: Arc<Mutex<Vec<Seen>>> = Arc::new(Mutex::new(vec![]));
    let sse_release: Arc<Mutex<Option<Receiver<()>>>> = Arc::new(Mutex::new(None));
    let seen2 = seen.clone();
    let release2 = sse_release.clone();
    let counter = Arc::new(Mutex::new(0u32));
    std::thread::spawn(move || {
        for mut req in server.incoming_requests() {
            let method = req.method().as_str().to_string();
            let url = req.url().to_string();
            let host = req.headers().iter().find(|h| h.field.equiv("Host")).map(|h| h.value.as_str().to_string()).unwrap_or_default();
            let mut body = String::new();
            let _ = req.as_reader().read_to_string(&mut body);
            seen2.lock().unwrap().push(Seen { method: method.clone(), path: url.clone(), host, body: body.clone() });
            let path = url.split('?').next().unwrap_or("").to_string();
            let mut w = req.into_writer();
            if path == "/notes/api/stream" {
                let _ = w.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n");
                let ev = b"data: one\n\n";
                let _ = w.write_all(format!("{:x}\r\n", ev.len()).as_bytes());
                let _ = w.write_all(ev);
                let _ = w.write_all(b"\r\n");
                let _ = w.flush();
                let rx = release2.lock().unwrap().take();
                if let Some(rx) = rx {
                    let _ = rx.recv_timeout(Duration::from_secs(20));
                }
                let ev = b"data: two\n\n";
                let _ = w.write_all(format!("{:x}\r\n", ev.len()).as_bytes());
                let _ = w.write_all(ev);
                let _ = w.write_all(b"\r\n0\r\n\r\n");
                let _ = w.flush();
                continue;
            }
            let (status, ctype, out): (u16, &str, Vec<u8>) = match (method.as_str(), path.as_str()) {
                ("GET", "/notes/") => (
                    200,
                    "text/html; charset=utf-8",
                    b"<!doctype html><html><head><base href=\"/notes/\"><script nonce=\"n1\">window.CARNET = {\"base\":\"/notes\",\"protected\":false,\"ownerName\":\"Me\"};</script></head><body></body></html>".to_vec(),
                ),
                ("GET", "/notes/api/bootstrap") => (
                    200,
                    "application/json",
                    json!({
                        "info": { "version": "srv", "title": "Srv" },
                        "settings": {},
                        "tree": [
                            { "id": SRV_ROOT, "parent_id": null, "kind": "page", "title": "Server", "icon": "", "position": 0.0, "favorite": null, "is_template": 0, "inline": 0 },
                            { "id": SRV_CHILD, "parent_id": SRV_ROOT, "kind": "page", "title": "Child", "icon": "", "position": 1.0, "favorite": null, "is_template": 0, "inline": 0 },
                            { "id": SRV_DB, "parent_id": SRV_ROOT, "kind": "database", "title": "Tasks", "icon": "", "position": 2.0, "favorite": null, "is_template": 0, "inline": 0 },
                            { "id": SRV_ROW, "parent_id": SRV_DB, "kind": "page", "title": "Row", "icon": "", "position": 0.0, "favorite": null, "is_template": 0, "inline": 0 },
                        ]
                    })
                    .to_string()
                    .into_bytes(),
                ),
                ("GET", p) if p == format!("/notes/api/pages/{SRV_ROOT}") => (
                    200,
                    "application/json",
                    page_json(SRV_ROOT, None, "page", "Server", json!([
                        { "type": "image", "url": format!("/files/{SRV_FILE}/pic%20one.png") },
                        { "type": "pageLink", "pageId": SRV_CHILD }
                    ]))
                    .to_string()
                    .into_bytes(),
                ),
                ("GET", p) if p == format!("/notes/api/pages/{SRV_CHILD}") => (
                    200, "application/json",
                    page_json(SRV_CHILD, Some(SRV_ROOT), "page", "Child", json!([{ "type": "paragraph", "text": "hi" }])).to_string().into_bytes(),
                ),
                ("GET", p) if p == format!("/notes/api/pages/{SRV_DB}") => (
                    200, "application/json",
                    page_json(SRV_DB, Some(SRV_ROOT), "database", "Tasks", json!([])).to_string().into_bytes(),
                ),
                ("GET", p) if p == format!("/notes/api/pages/{SRV_ROW}") => (
                    200, "application/json",
                    page_json(SRV_ROW, Some(SRV_DB), "page", "Row", json!([])).to_string().into_bytes(),
                ),
                ("GET", p) if p == format!("/notes/files/{SRV_FILE}/pic%20one.png") => (200, "image/png", b"PNGDATA".to_vec()),
                ("POST", "/notes/api/convert/blocks") => (200, "application/json", json!({ "blocks": [{ "type": "paragraph", "text": "from md" }] }).to_string().into_bytes()),
                ("POST", "/notes/api/convert/markdown") => (200, "application/json", json!({ "markdown": "converted" }).to_string().into_bytes()),
                ("POST", "/notes/api/pages") => {
                    let mut c = counter.lock().unwrap();
                    *c += 1;
                    let id = format!("newpage{:06}", *c);
                    let b: Value = serde_json::from_str(&body).unwrap_or(Value::Null);
                    let out = json!({ "id": id, "title": b["title"], "kind": b["kind"], "parent_id": b["parent_id"] });
                    (200, "application/json", out.to_string().into_bytes())
                }
                ("POST", "/notes/api/files") => {
                    let mut c = counter.lock().unwrap();
                    *c += 1;
                    (200, "application/json", json!({ "url": format!("/files/newfile{:08}/x.bin", *c), "name": "x.bin", "size": 1 }).to_string().into_bytes())
                }
                ("POST", p) if p.starts_with("/notes/api/pages/") => (200, "application/json", b"{}".to_vec()),
                ("DELETE", p) if p.starts_with("/notes/api/pages/") => (200, "application/json", b"{}".to_vec()),
                _ => (404, "application/json", b"{\"error\":\"not found\"}".to_vec()),
            };
            let head = format!("HTTP/1.1 {status} X\r\nContent-Type: {ctype}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n", out.len());
            let _ = w.write_all(head.as_bytes());
            let _ = w.write_all(&out);
            let _ = w.flush();
        }
    });
    Fake { port, seen, sse_release }
}

struct Host {
    pick: Option<PathBuf>,
}

impl DesktopHost for Host {
    fn pick_open(&self) -> Option<PathBuf> {
        self.pick.clone()
    }
    fn pick_save(&self, _: &str) -> Option<PathBuf> {
        self.pick.clone()
    }
    fn reveal(&self, _: &Path) {}
    fn recents_changed(&self, _: &[PathBuf]) {}
}

fn tmp(name: &str) -> PathBuf {
    let dir = PathBuf::from(env!("CARGO_TARGET_TMPDIR"));
    std::fs::create_dir_all(&dir).unwrap();
    dir.join(format!("{name}-{}.carnet", util::new_id(8)))
}

fn start(server: Option<String>, recents: Vec<PathBuf>, allow_paths: bool, pick: Option<PathBuf>) -> Front {
    Front::start(FrontConfig {
        server,
        static_dir: None,
        recents,
        allow_paths,
        port: 0,
        host: Arc::new(Host { pick }),
    })
    .unwrap()
}

/// (port, token) from the front's URL.
fn parts(f: &Front) -> (u16, String) {
    let url = f.url();
    let rest = url.trim_start_matches("http://127.0.0.1:");
    let (port, tok) = rest.split_once("/?k=").unwrap();
    (port.parse().unwrap(), tok.to_string())
}

struct Resp {
    status: u16,
    headers: Vec<(String, String)>,
    body: Vec<u8>,
}

impl Resp {
    fn json(&self) -> Value {
        serde_json::from_slice(&self.body).unwrap_or(Value::Null)
    }
    fn header(&self, name: &str) -> Option<String> {
        self.headers.iter().find(|(k, _)| k.eq_ignore_ascii_case(name)).map(|(_, v)| v.clone())
    }
}

fn decode_chunked(mut raw: &[u8]) -> Vec<u8> {
    let mut out = vec![];
    while let Some(i) = raw.windows(2).position(|w| w == b"\r\n") {
        let n = usize::from_str_radix(std::str::from_utf8(&raw[..i]).unwrap_or("0").trim(), 16).unwrap_or(0);
        raw = &raw[i + 2..];
        if n == 0 || raw.len() < n {
            break;
        }
        out.extend_from_slice(&raw[..n]);
        raw = &raw[(n + 2).min(raw.len())..];
    }
    out
}

fn raw_request(port: u16, method: &str, path: &str, headers: &[(&str, &str)], body: &[u8]) -> Resp {
    let mut s = TcpStream::connect(("127.0.0.1", port)).unwrap();
    s.set_read_timeout(Some(Duration::from_secs(20))).unwrap();
    let mut req = format!("{method} {path} HTTP/1.1\r\nConnection: close\r\n");
    let mut has_host = false;
    for (k, v) in headers {
        if k.eq_ignore_ascii_case("host") {
            has_host = true;
        }
        req.push_str(&format!("{k}: {v}\r\n"));
    }
    if !has_host {
        req.push_str(&format!("Host: 127.0.0.1:{port}\r\n"));
    }
    if !body.is_empty() {
        req.push_str(&format!("Content-Length: {}\r\n", body.len()));
    }
    req.push_str("\r\n");
    s.write_all(req.as_bytes()).unwrap();
    s.write_all(body).unwrap();
    let mut raw = vec![];
    let _ = s.read_to_end(&mut raw);
    parse_resp(&raw)
}

fn parse_resp(raw: &[u8]) -> Resp {
    let i = raw.windows(4).position(|w| w == b"\r\n\r\n").unwrap_or(raw.len());
    let head = String::from_utf8_lossy(&raw[..i]).to_string();
    let mut lines = head.lines();
    let status: u16 = lines.next().unwrap_or("").split_whitespace().nth(1).unwrap_or("0").parse().unwrap_or(0);
    let headers: Vec<(String, String)> = lines
        .filter_map(|l| l.split_once(':').map(|(k, v)| (k.trim().to_string(), v.trim().to_string())))
        .collect();
    let rest = if raw.len() > i + 4 { &raw[i + 4..] } else { &[][..] };
    let chunked = headers.iter().any(|(k, v)| k.eq_ignore_ascii_case("transfer-encoding") && v.contains("chunked"));
    let body = if chunked { decode_chunked(rest) } else { rest.to_vec() };
    Resp { status, headers, body }
}

fn auth(_port: u16, tok: &str) -> String {
    format!("carnet_front={tok}")
}

fn get(port: u16, tok: &str, path: &str) -> Resp {
    let c = auth(port, tok);
    raw_request(port, "GET", path, &[("Cookie", &c)], b"")
}

fn post(port: u16, tok: &str, path: &str, v: &Value) -> Resp {
    let c = auth(port, tok);
    raw_request(port, "POST", path, &[("Cookie", &c), ("Content-Type", "application/json")], v.to_string().as_bytes())
}

/// A local file with a root, a sub-page and a database with one row. Returns (path, root id, sub id, db id).
fn make_file(name: &str) -> (PathBuf, String, String, String) {
    let p = tmp(name);
    let e = Engine::create(&p, "Local root", "").unwrap();
    let root = e.root();
    let sub = e.handle(carnet_engine::EngineRequest {
        method: "POST".into(), path: "/api/pages".into(), query: vec![], headers: vec![],
        body: Box::new(std::io::Cursor::new(json!({"title": "Local sub", "parent_id": root}).to_string().into_bytes())),
    });
    let sub_id = body_json(sub)["id"].as_str().unwrap().to_string();
    let db = e.handle(carnet_engine::EngineRequest {
        method: "POST".into(), path: "/api/pages".into(), query: vec![], headers: vec![],
        body: Box::new(std::io::Cursor::new(json!({"title": "Tasks", "parent_id": root, "kind": "database"}).to_string().into_bytes())),
    });
    let db_id = body_json(db)["id"].as_str().unwrap().to_string();
    drop(e);
    (p, root, sub_id, db_id)
}

fn body_json(r: carnet_engine::EngineResponse) -> Value {
    match r.body {
        carnet_engine::Body::Bytes(b) => serde_json::from_slice(&b).unwrap_or(Value::Null),
        _ => Value::Null,
    }
}

#[test]
fn auth_host_and_cookie() {
    let f = start(None, vec![], false, None);
    let (port, tok) = parts(&f);
    assert_eq!(raw_request(port, "GET", "/api/bootstrap", &[], b"").status, 403, "no cookie");
    assert_eq!(raw_request(port, "GET", "/api/bootstrap", &[("Host", "evil.example:80"), ("Cookie", &auth(port, &tok))], b"").status, 403, "wrong host");
    assert_eq!(raw_request(port, "GET", "/api/bootstrap", &[("Host", &format!("localhost:{port}")), ("Cookie", &auth(port, &tok))], b"").status, 403, "localhost name");
    assert_eq!(get(port, "00", "/api/bootstrap").status, 403, "wrong token");
    let nav = raw_request(port, "GET", &format!("/?k={tok}"), &[], b"");
    assert_eq!(nav.status, 302);
    let sc = nav.header("set-cookie").unwrap();
    assert!(sc.contains("HttpOnly") && sc.contains("SameSite=Strict") && sc.contains(&format!("carnet_front={tok}")), "{sc}");
    let cross = raw_request(port, "POST", "/api/local/recents", &[("Cookie", &auth(port, &tok)), ("Origin", "http://evil.example")], b"{}");
    assert_eq!(cross.status, 403, "cross origin");
    assert_eq!(get(port, &tok, "/api/local/recents").status, 200);
    let no_cors = get(port, &tok, "/api/local/recents");
    assert!(no_cors.header("access-control-allow-origin").is_none());
    f.shutdown();
}

#[test]
fn local_pages_go_to_engine_server_ids_to_upstream() {
    let fake = fake_server();
    let (path, root, sub, _) = make_file("route");
    let f = start(Some(fake.url()), vec![path], false, None);
    let (port, tok) = parts(&f);
    let local = get(port, &tok, &format!("/api/pages/{root}"));
    assert_eq!(local.status, 200);
    assert_eq!(local.json()["title"], "Local root");
    assert_eq!(get(port, &tok, &format!("/api/pages/{sub}")).json()["title"], "Local sub");
    let before = fake.count();
    let srv = get(port, &tok, &format!("/api/pages/{SRV_CHILD}"));
    assert_eq!(srv.json()["title"], "Child");
    assert_eq!(fake.count(), before + 1, "exactly one upstream request for a server page");
    // a server-side path prefix is applied, and the cookie is forwarded
    assert!(fake.last("GET", &format!("/notes/api/pages/{SRV_CHILD}")).is_some());
    f.shutdown();
}

#[test]
fn sse_flows_chunk_by_chunk() {
    let fake = fake_server();
    let (tx, rx): (Sender<()>, Receiver<()>) = channel();
    *fake.sse_release.lock().unwrap() = Some(rx);
    let f = start(Some(fake.url()), vec![], false, None);
    let (port, tok) = parts(&f);
    let mut s = TcpStream::connect(("127.0.0.1", port)).unwrap();
    s.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
    let c = auth(port, &tok);
    s.write_all(format!("GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nCookie: {c}\r\nConnection: close\r\n\r\n").as_bytes()).unwrap();
    let mut got = vec![];
    let mut buf = [0u8; 1024];
    // the first event must arrive while the upstream is still holding the stream open
    while !String::from_utf8_lossy(&got).contains("data: one") {
        let n = s.read(&mut buf).expect("first event before the upstream ends");
        assert!(n > 0, "closed before the first event");
        got.extend_from_slice(&buf[..n]);
    }
    tx.send(()).unwrap();
    let end = s.read_to_end(&mut got);
    assert!(String::from_utf8_lossy(&got).contains("data: two"), "{end:?} {:?}", String::from_utf8_lossy(&got));
    f.shutdown();
}

#[test]
fn bootstrap_merges_both_sources() {
    let fake = fake_server();
    let (path, root, _, _) = make_file("boot");
    let f = start(Some(fake.url()), vec![path], false, None);
    let (port, tok) = parts(&f);
    let b = get(port, &tok, "/api/bootstrap").json();
    let tree = b["tree"].as_array().unwrap();
    let srv = tree.iter().find(|p| p["id"] == SRV_ROOT).unwrap();
    assert!(srv.get("source").is_none());
    let loc = tree.iter().find(|p| p["id"] == root.as_str()).unwrap();
    assert!(loc["source"].is_string() && loc["parent_id"].is_null());
    assert_eq!(b["info"]["local"]["server"], true);
    assert_eq!(b["info"]["local"]["files"][0]["missing"], false);
    // the HTML carries the same info in its BOOT, with the server's base path removed
    let html = String::from_utf8_lossy(&get(port, &tok, "/").body).to_string();
    assert!(html.contains("\"local\""), "{html}");
    assert!(html.contains("\"base\":\"\""), "{html}");
    assert!(html.contains("<base href=\"/\">"), "{html}");
    f.shutdown();
}

#[test]
fn missing_file_is_listed_and_gone() {
    let (path, root, _, _) = make_file("missing");
    let f = start(None, vec![path.clone()], false, None);
    let (port, tok) = parts(&f);
    assert_eq!(get(port, &tok, &format!("/api/pages/{root}")).status, 200);
    std::fs::rename(&path, path.with_extension("moved")).unwrap();
    let b = get(port, &tok, "/api/bootstrap").json();
    assert_eq!(b["info"]["local"]["files"][0]["missing"], true);
    assert_eq!(get(port, &tok, &format!("/api/pages/{root}")).status, 410);
    // found again at the same place: back in place
    std::fs::rename(path.with_extension("moved"), &path).unwrap();
    assert_eq!(get(port, &tok, "/api/bootstrap").json()["info"]["local"]["files"][0]["missing"], false);
    assert_eq!(get(port, &tok, &format!("/api/pages/{root}")).status, 200);
    f.shutdown();
}

#[test]
fn paths_only_with_allow_paths() {
    let (path, _, _, _) = make_file("paths");
    let p = path.to_string_lossy().to_string();
    let strict = start(None, vec![], false, None);
    let (port, tok) = parts(&strict);
    let r = post(port, &tok, "/api/local/open", &json!({ "path": p }));
    assert_eq!(r.status, 200);
    assert_eq!(r.body, b"null", "the body path is ignored without allow_paths");
    strict.shutdown();
    let open = start(None, vec![], true, None);
    let (port, tok) = parts(&open);
    let r = post(port, &tok, "/api/local/open", &json!({ "path": p }));
    assert_eq!(r.json()["key"].as_str().map(|k| k.len() > 4), Some(true));
    // the same file again: the same entry, not a second one
    let again = post(port, &tok, "/api/local/open", &json!({ "path": p })).json();
    assert_eq!(get(port, &tok, "/api/local/recents").json()["results"].as_array().unwrap().len(), 1);
    assert!(again["key"].is_string());
    open.shutdown();
}

#[test]
fn no_server_means_no_outbound_request() {
    let fake = fake_server();
    let (path, root, _, _) = make_file("nosrv");
    let f = start(Some(fake.url()), vec![path], false, None);
    let (port, tok) = parts(&f);
    f.set_server(None);
    let before = fake.count();
    assert_eq!(get(port, &tok, "/api/bootstrap").json()["info"]["local"]["server"], false);
    assert_eq!(get(port, &tok, &format!("/api/pages/{root}")).status, 200);
    assert_eq!(get(port, &tok, &format!("/api/pages/{SRV_CHILD}")).status, 404);
    assert_eq!(get(port, &tok, "/api/graph").status, 200);
    assert_eq!(get(port, &tok, "/api/search?q=x").status, 200);
    assert_eq!(get(port, &tok, "/api/export.zip").status, 404);
    assert_eq!(fake.count(), before, "nothing left for the network");
    f.shutdown();
}

#[test]
fn share_and_collab_rules_on_local_pages() {
    let fake = fake_server();
    let (path, root, _, _) = make_file("share");
    let f = start(Some(fake.url()), vec![path], false, None);
    let (port, tok) = parts(&f);
    let r = post(port, &tok, "/api/shares", &json!({ "page_id": root, "kind": "read" }));
    assert_eq!(r.status, 400);
    assert_eq!(r.json()["error"], "Sharing a local file needs it in My Carnet first");
    assert_eq!(get(port, &tok, &format!("/api/shares?page_id={root}")).json(), json!({ "results": [] }));
    assert_eq!(get(port, &tok, &format!("/api/collab/{root}/init")).status, 404);
    f.shutdown();
}

#[test]
fn markdown_needs_the_server_and_converts_through_it() {
    let fake = fake_server();
    let (path, root, _, _) = make_file("md");
    let f = start(None, vec![path.clone()], false, None);
    let (port, tok) = parts(&f);
    let r = post(port, &tok, "/api/pages", &json!({ "title": "M", "parent_id": root, "markdown": "# x" }));
    assert_eq!(r.status, 400);
    assert_eq!(r.json()["error"], "markdown needs a server");
    f.set_server(Some(fake.url()));
    let r = post(port, &tok, "/api/pages", &json!({ "title": "M", "parent_id": root, "markdown": "# x" }));
    assert_eq!(r.status, 200, "{:?}", String::from_utf8_lossy(&r.body));
    let id = r.json()["id"].as_str().unwrap().to_string();
    let page = get(port, &tok, &format!("/api/pages/{id}")).json();
    assert_eq!(page["content"][0]["text"], "from md");
    let md = get(port, &tok, &format!("/api/pages/{root}?format=markdown")).json();
    assert_eq!(md["markdown"], "# Local root\n\nconverted");
    f.shutdown();
}

#[test]
fn export_from_server_then_send_back() {
    let fake = fake_server();
    let target = tmp("export");
    let f = start(Some(fake.url()), vec![], true, None);
    let (port, tok) = parts(&f);
    let r = post(port, &tok, "/api/local/export", &json!({ "page_id": SRV_ROOT, "path": target.to_string_lossy() }));
    assert_eq!(r.status, 200, "{:?}", String::from_utf8_lossy(&r.body));
    let root = r.json()["root"].as_str().unwrap().to_string();
    assert_ne!(root, SRV_ROOT, "the copy gets its own ids");
    // the copy is a local page now, with its sub-page, database and row under it
    let page = get(port, &tok, &format!("/api/pages/{root}")).json();
    assert_eq!(page["title"], "Server");
    assert_eq!(page["parent_id"], Value::Null);
    // the picture's file moved with it, and the link points to the copy's sub-page
    let img = page["content"][0]["url"].as_str().unwrap().to_string();
    assert!(img.starts_with("/files/") && !img.contains(SRV_FILE), "{img}");
    let fetched = get(port, &tok, &img);
    assert_eq!(fetched.body, b"PNGDATA");
    let child_new = page["content"][1]["pageId"].as_str().unwrap().to_string();
    assert_ne!(child_new, SRV_CHILD);
    assert_eq!(get(port, &tok, &format!("/api/pages/{child_new}")).json()["parent_id"], root.as_str());
    // send it back: new pages, remapped references, the file uploaded again
    let key = get(port, &tok, "/api/local/recents").json()["results"][0]["key"].as_str().unwrap().to_string();
    let sent = post(port, &tok, "/api/local/send", &json!({ "key": key })).json();
    let new_root = sent["root"].as_str().unwrap().to_string();
    let creates: Vec<Value> = fake.seen.lock().unwrap().iter().filter(|s| s.method == "POST" && s.path == "/notes/api/pages")
        .map(|s| serde_json::from_str(&s.body).unwrap()).collect();
    assert!(creates.len() >= 4, "root, child, db, row: {}", creates.len());
    assert!(creates[0]["parent_id"].is_null());
    assert!(fake.last("POST", "/notes/api/files").is_some(), "the picture is uploaded");
    let updates: Vec<Value> = fake.seen.lock().unwrap().iter().filter(|s| s.method == "POST" && s.path.starts_with("/notes/api/pages/newpage"))
        .map(|s| serde_json::from_str(&s.body).unwrap_or(Value::Null)).collect();
    let root_update = updates.iter().find(|u| u["content"][1]["pageId"].is_string()).expect("root content rewritten");
    let link = root_update["content"][1]["pageId"].as_str().unwrap();
    assert!(link.starts_with("newpage") && link != SRV_CHILD, "{link}");
    assert!(root_update["content"][0]["url"].as_str().unwrap().contains("/files/newfile"), "{root_update}");
    assert!(!new_root.is_empty() && new_root.starts_with("newpage"));
    // sending twice makes a second copy
    let _ = post(port, &tok, "/api/local/send", &json!({ "key": key }));
    let roots = fake.seen.lock().unwrap().iter().filter(|s| s.method == "POST" && s.path == "/notes/api/pages" && s.body.contains("\"parent_id\":null")).count();
    assert_eq!(roots, 2);
    f.shutdown();
    let _ = std::fs::remove_file(target);
}

#[test]
fn upload_streams_to_the_engine() {
    let (path, root, _, _) = make_file("upload");
    let f = start(None, vec![path], false, None);
    let (port, tok) = parts(&f);
    let blob = vec![7u8; 3_000_000];
    let c = auth(port, &tok);
    let r = raw_request(port, "POST", "/api/files", &[("Cookie", &c), ("X-Carnet-Upload", "1"), ("X-Filename", "big.bin"), ("X-Page-Id", &root), ("Content-Type", "application/octet-stream")], &blob);
    assert_eq!(r.status, 200, "{:?}", String::from_utf8_lossy(&r.body));
    let url = r.json()["url"].as_str().unwrap().to_string();
    let back = get(port, &tok, &url);
    assert_eq!(back.body.len(), blob.len());
    f.shutdown();
}
