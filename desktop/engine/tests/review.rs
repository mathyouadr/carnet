//! Review fixes of the local front: a server that dies mid-session, the same root in two open files, writes and
//! reads after a file is deleted, the rendered start page, and the store's commit rollback.

use carnet_engine::front::{DesktopHost, Front, FrontConfig};
use carnet_engine::store::Store;
use carnet_engine::{util, Engine, EngineRequest};
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

const SRV_ROOT: &str = "srvroot000001";

// ---- a fake upstream that can die and come back on the same port -----------------------------------

/// A plain listener that answers one request per connection and closes it (like a server that is restarted):
/// stopping it closes the listener at once.
struct Upstream {
    port: u16,
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

fn upstream(port: u16) -> Upstream {
    let mut tries = 0;
    let listener = loop {
        match TcpListener::bind(("127.0.0.1", port)) {
            Ok(l) => break l,
            Err(e) => {
                tries += 1;
                assert!(tries < 50, "cannot bind {port}: {e}");
                std::thread::sleep(Duration::from_millis(100));
            }
        }
    };
    let stop = Arc::new(AtomicBool::new(false));
    let st = stop.clone();
    let thread = std::thread::spawn(move || {
        for conn in listener.incoming() {
            if st.load(Ordering::SeqCst) {
                break;
            }
            if let Ok(s) = conn {
                answer(s);
            }
        }
    });
    Upstream { port, stop, thread: Some(thread) }
}

fn answer(mut s: TcpStream) {
    s.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
    let mut head = vec![];
    let mut buf = [0u8; 1024];
    while !head.windows(4).any(|w| w == b"\r\n\r\n") {
        match s.read(&mut buf) {
            Ok(0) | Err(_) => return,
            Ok(n) => head.extend_from_slice(&buf[..n]),
        }
    }
    let line = String::from_utf8_lossy(&head).lines().next().unwrap_or("").to_string();
    let path = line.split_whitespace().nth(1).unwrap_or("").to_string();
    let (status, body) = match path.as_str() {
        "/notes/healthz" => ("200 OK", json!({ "ok": true })),
        "/notes/api/bootstrap" => (
            "200 OK",
            json!({
                "info": { "version": "srv", "title": "Srv" },
                "settings": {},
                "tree": [{
                    "id": SRV_ROOT, "parent_id": null, "kind": "page", "title": "Server", "icon": "",
                    "position": 0.0, "favorite": null, "is_template": 0, "inline": 0
                }]
            }),
        ),
        _ => ("404 Not Found", json!({ "error": "not found" })),
    };
    let body = body.to_string();
    let resp = format!(
        "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    let _ = s.write_all(resp.as_bytes());
}

impl Upstream {
    fn stop(mut self) {
        self.stop.store(true, Ordering::SeqCst);
        // wake the accept loop; it sees the flag and drops the listener
        let _ = TcpStream::connect(("127.0.0.1", self.port));
        if let Some(t) = self.thread.take() {
            t.join().unwrap();
        }
    }
}

// ---- the front and its HTTP client -----------------------------------------------------------------

struct Host;

impl DesktopHost for Host {
    fn pick_open(&self) -> Option<PathBuf> {
        None
    }
    fn pick_save(&self, _: &str) -> Option<PathBuf> {
        None
    }
    fn reveal(&self, _: &Path) {}
    fn recents_changed(&self, _: &[PathBuf]) {}
}

fn tmp(name: &str) -> PathBuf {
    let dir = PathBuf::from(env!("CARGO_TARGET_TMPDIR"));
    std::fs::create_dir_all(&dir).unwrap();
    dir.join(format!("{name}-{}.carnet", util::new_id(8)))
}

fn start_with(cfg: FrontConfig) -> Front {
    Front::start(cfg).unwrap()
}

fn start(server: Option<String>, recents: Vec<PathBuf>, allow_paths: bool) -> Front {
    start_with(FrontConfig {
        server,
        static_dir: None,
        recents,
        allow_paths,
        port: 0,
        host: Arc::new(Host),
    })
}

fn parts(f: &Front) -> (u16, String) {
    let url = f.url();
    let rest = url.trim_start_matches("http://127.0.0.1:");
    let (port, tok) = rest.split_once("/?k=").unwrap();
    (port.parse().unwrap(), tok.to_string())
}

struct Resp {
    status: u16,
    body: Vec<u8>,
}

impl Resp {
    fn json(&self) -> Value {
        serde_json::from_slice(&self.body).unwrap_or(Value::Null)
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

fn request(port: u16, method: &str, path: &str, tok: &str, body: &[u8]) -> Resp {
    let mut s = TcpStream::connect(("127.0.0.1", port)).unwrap();
    s.set_read_timeout(Some(Duration::from_secs(20))).unwrap();
    let mut req = format!("{method} {path} HTTP/1.1\r\nConnection: close\r\nHost: 127.0.0.1:{port}\r\nCookie: carnet_front={tok}\r\n");
    if !body.is_empty() {
        req.push_str(&format!("Content-Type: application/json\r\nContent-Length: {}\r\n", body.len()));
    }
    req.push_str("\r\n");
    s.write_all(req.as_bytes()).unwrap();
    s.write_all(body).unwrap();
    let mut raw = vec![];
    let _ = s.read_to_end(&mut raw);
    let i = raw.windows(4).position(|w| w == b"\r\n\r\n").unwrap_or(raw.len());
    let head = String::from_utf8_lossy(&raw[..i]).to_string();
    let status: u16 = head.lines().next().unwrap_or("").split_whitespace().nth(1).unwrap_or("0").parse().unwrap_or(0);
    let rest = if raw.len() > i + 4 { &raw[i + 4..] } else { &[][..] };
    let chunked = head.to_ascii_lowercase().contains("transfer-encoding: chunked");
    let body = if chunked { decode_chunked(rest) } else { rest.to_vec() };
    Resp { status, body }
}

fn get(port: u16, tok: &str, path: &str) -> Resp {
    request(port, "GET", path, tok, b"")
}

fn post(port: u16, tok: &str, path: &str, v: &Value) -> Resp {
    request(port, "POST", path, tok, v.to_string().as_bytes())
}

fn tree_ids(r: &Resp) -> Vec<String> {
    r.json()["tree"]
        .as_array()
        .cloned()
        .unwrap_or_default()
        .iter()
        .filter_map(|p| p["id"].as_str().map(str::to_string))
        .collect()
}

/// A local file with a root, a sub-page and a database. Returns (path, root id, sub id).
fn make_file(name: &str) -> (PathBuf, String, String) {
    let p = tmp(name);
    let e = Engine::create(&p, "Local root", "").unwrap();
    let root = e.root();
    let sub = e.handle(EngineRequest {
        method: "POST".into(),
        path: "/api/pages".into(),
        query: vec![],
        headers: vec![],
        body: Box::new(std::io::Cursor::new(json!({"title": "Local sub", "parent_id": root}).to_string().into_bytes())),
    });
    let sub_id = match sub.body {
        carnet_engine::Body::Bytes(b) => serde_json::from_slice::<Value>(&b).unwrap()["id"].as_str().unwrap().to_string(),
        _ => panic!("no body"),
    };
    drop(e);
    (p, root, sub_id)
}

// ---- tests -----------------------------------------------------------------------------------------

#[test]
fn server_dies_mid_session_then_comes_back() {
    let port = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
    let up = upstream(port);
    let (path, root, sub) = make_file("dies");
    let f = start(Some(format!("http://127.0.0.1:{port}/notes")), vec![path], false);
    let (fp, tok) = parts(&f);

    let live = get(fp, &tok, "/api/bootstrap");
    assert_eq!(live.status, 200);
    assert!(tree_ids(&live).contains(&SRV_ROOT.to_string()), "server pages while it runs");

    up.stop();

    // the server is gone: the bootstrap answers with the local files, the server marked as configured
    let dead = get(fp, &tok, "/api/bootstrap");
    assert_eq!(dead.status, 200, "bootstrap survives the server going away");
    let ids = tree_ids(&dead);
    assert!(ids.contains(&root) && !ids.contains(&SRV_ROOT.to_string()));
    assert_eq!(dead.json()["info"]["local"]["server"], json!(true));

    // later requests go local at once, without waiting on the dead server
    let t = Instant::now();
    assert_eq!(get(fp, &tok, &format!("/api/pages/{sub}")).status, 200);
    assert_eq!(get(fp, &tok, "/api/search?q=Local").status, 200);
    assert_eq!(get(fp, &tok, "/api/trash").status, 200);
    assert!(t.elapsed() < Duration::from_secs(3), "local-only requests are fast: {:?}", t.elapsed());

    // the server answers again: the front's watcher re-probes it and the server's pages return
    let _up2 = upstream(port);
    let deadline = Instant::now() + Duration::from_secs(40);
    loop {
        if tree_ids(&get(fp, &tok, "/api/bootstrap")).contains(&SRV_ROOT.to_string()) {
            break;
        }
        assert!(Instant::now() < deadline, "the server was not picked up again");
        std::thread::sleep(Duration::from_secs(1));
    }
    f.shutdown();
}

#[test]
fn same_root_is_refused_while_open_or_missing() {
    let (a, root, _) = make_file("dup-a");
    let b = tmp("dup-b");
    std::fs::copy(&a, &b).unwrap();
    let f = start(None, vec![a.clone()], true);
    let (port, tok) = parts(&f);
    let first = get(port, &tok, "/api/bootstrap");
    assert_eq!(first.status, 200);
    assert_eq!(tree_ids(&first).iter().filter(|i| **i == root).count(), 1);

    // a copy of an open file is refused
    let r = post(port, &tok, "/api/local/open", &json!({ "path": b }));
    assert_eq!(r.status, 409);
    assert!(r.json()["error"].as_str().unwrap_or("").contains("already open"), "{}", r.json());

    // the original goes missing: the copy is still refused (missing entries keep their root)
    std::fs::remove_file(&a).unwrap();
    let after = get(port, &tok, "/api/bootstrap");
    assert!(!tree_ids(&after).contains(&root));
    let r = post(port, &tok, "/api/local/open", &json!({ "path": b }));
    assert_eq!(r.status, 409, "a copy can't take the place of a missing original");

    // the original comes back: it reopens once, the root is listed once
    std::fs::copy(&b, &a).unwrap();
    let back = get(port, &tok, "/api/bootstrap");
    assert_eq!(tree_ids(&back).iter().filter(|i| **i == root).count(), 1, "one root, not two");
    f.shutdown();
}

#[test]
fn reads_and_writes_after_delete_answer_gone() {
    let (p, root, sub) = make_file("gone");
    let f = start(None, vec![p.clone()], false);
    let (port, tok) = parts(&f);
    assert_eq!(get(port, &tok, "/api/bootstrap").status, 200);
    assert_eq!(get(port, &tok, &format!("/api/pages/{root}")).status, 200);
    std::fs::remove_file(&p).unwrap();
    assert_eq!(get(port, &tok, &format!("/api/pages/{sub}")).status, 410, "read after delete");
    let w = post(port, &tok, &format!("/api/pages/{root}"), &json!({ "title": "x" }));
    assert_eq!(w.status, 410, "write after delete");
    assert!(String::from_utf8_lossy(&w.body).contains("the file is missing"));
    f.shutdown();
}

#[test]
fn index_html_is_rendered_never_served_raw() {
    let dir = PathBuf::from(env!("CARGO_TARGET_TMPDIR")).join(format!("static-{}", util::new_id(6)));
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("index.html"), "<!doctype html><title>{{TITLE}}</title><script>window.CARNET = {{BOOT}};</script>").unwrap();
    let f = start_with(FrontConfig {
        server: None,
        static_dir: Some(dir),
        recents: vec![],
        allow_paths: false,
        port: 0,
        host: Arc::new(Host),
    });
    let (port, tok) = parts(&f);
    for path in ["/", "/index.html"] {
        let r = get(port, &tok, path);
        assert_eq!(r.status, 200, "{path}");
        let html = String::from_utf8_lossy(&r.body).to_string();
        assert!(!html.contains("{{TITLE}}") && !html.contains("{{BOOT}}"), "{path} serves the raw template");
        assert!(html.contains("<title>Carnet</title>"), "{path}");
    }
    f.shutdown();
}

#[test]
fn failed_commit_rolls_back_and_leaves_the_connection_usable() {
    let conn = rusqlite::Connection::open_in_memory().unwrap();
    conn.execute_batch(
        "PRAGMA foreign_keys=ON;
         CREATE TABLE p(id INTEGER PRIMARY KEY);
         CREATE TABLE c(pid INTEGER REFERENCES p(id) DEFERRABLE INITIALLY DEFERRED);",
    )
    .unwrap();
    let st = Store::new(&conn);
    // a deferred foreign key violation makes COMMIT fail
    let out = st.tx(|| {
        st.ex("INSERT INTO c(pid) VALUES (99)", [])?;
        Ok(())
    });
    assert!(out.is_err(), "the commit must fail");
    assert!(conn.is_autocommit(), "no transaction may stay open after a failed commit");
    conn.execute("INSERT INTO p(id) VALUES (1)", []).unwrap();
    let n: i64 = conn.query_row("SELECT count(*) FROM c", [], |r| r.get(0)).unwrap();
    assert_eq!(n, 0, "the failed transaction left nothing behind");
}

#[test]
fn failed_create_leaves_no_file() {
    let dir = PathBuf::from(env!("CARGO_TARGET_TMPDIR")).join(format!("nodir-{}", util::new_id(6)));
    let path = dir.join("x.carnet");
    assert!(Engine::create(&path, "t", "").is_err());
    assert!(!path.exists());
}

