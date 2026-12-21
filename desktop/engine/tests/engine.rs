//! Engine behaviour through its public API, the test binary over TCP (kill during writes), big files and speed.

use carnet_engine::{util, Body, Bundle, Engine, EngineError, EngineRequest, EngineResponse};
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

/// A temporary `.carnet` path (under the cargo target tmp dir), removed on drop with its journal.
struct Tmp(PathBuf);

impl Tmp {
    fn new(name: &str) -> Tmp {
        let dir = PathBuf::from(env!("CARGO_TARGET_TMPDIR"));
        std::fs::create_dir_all(&dir).unwrap();
        Tmp(dir.join(format!("{name}-{}.carnet", util::new_id(8))))
    }
    fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for Tmp {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
        let _ = std::fs::remove_file(format!("{}-journal", self.0.display()));
        let _ = std::fs::remove_file(format!("{}-wal", self.0.display()));
    }
}

fn req_with(
    e: &Engine,
    method: &str,
    url: &str,
    headers: Vec<(String, String)>,
    body: Box<dyn Read + Send>,
) -> EngineResponse {
    let (path, qs) = url.split_once('?').unwrap_or((url, ""));
    e.handle(EngineRequest {
        method: method.into(),
        path: path.into(),
        query: util::parse_query(qs),
        headers,
        body,
    })
}

fn call(e: &Engine, method: &str, url: &str, body: Option<Value>) -> (u16, Value) {
    let raw = body
        .map(|b| serde_json::to_vec(&b).unwrap())
        .unwrap_or_default();
    let resp = req_with(e, method, url, vec![], Box::new(std::io::Cursor::new(raw)));
    let status = resp.status;
    (status, read_json(resp))
}

fn read_json(resp: EngineResponse) -> Value {
    let bytes = read_all(resp);
    if bytes.is_empty() {
        Value::Null
    } else {
        serde_json::from_slice(&bytes).unwrap_or(Value::Null)
    }
}

fn read_all(resp: EngineResponse) -> Vec<u8> {
    match resp.body {
        Body::Bytes(b) => b,
        Body::Reader(mut r, _) => {
            let mut out = vec![];
            r.read_to_end(&mut out).unwrap();
            out
        }
    }
}

fn header(resp: &EngineResponse, name: &str) -> Option<String> {
    resp.headers
        .iter()
        .find(|(k, _)| k.eq_ignore_ascii_case(name))
        .map(|(_, v)| v.clone())
}

fn para(text: &str) -> Value {
    json!({"type": "paragraph", "content": [{"type": "text", "text": text, "styles": {}}], "props": {}, "children": []})
}

#[test]
fn error_texts_and_codes_follow_the_server() {
    let t = Tmp::new("errors");
    let e = Engine::create(t.path(), "Home", "").unwrap();
    let root = e.root();
    assert_eq!(
        call(&e, "GET", "/api/pages/zzzzzzzzzzzz", None),
        (404, json!({"error": "not found: zzzzzzzzzzzz"}))
    );
    assert_eq!(
        call(&e, "GET", "/api/nope", None),
        (404, json!({"error": "not found"}))
    );
    assert_eq!(call(&e, "PUT", "/api/search", None).0, 405);
    assert_eq!(
        call(
            &e,
            "POST",
            "/api/pages",
            Some(json!({"title": "x", "kind": "folder"}))
        ),
        (400, json!({"error": "kind must be page or database"}))
    );
    assert_eq!(
        call(&e, "POST", "/api/pages", Some(json!({"markdown": "# x"}))),
        (400, json!({"error": "markdown needs a server"}))
    );
    assert_eq!(
        call(
            &e,
            "POST",
            &format!("/api/pages/{root}"),
            Some(json!({"markdown": "# x"}))
        )
        .0,
        400
    );
    assert_eq!(
        call(
            &e,
            "GET",
            &format!("/api/pages/{root}?format=markdown"),
            None
        )
        .0,
        400
    );
    assert_eq!(
        call(
            &e,
            "POST",
            &format!("/api/pages/{root}"),
            Some(json!({"props": {"a": 1}}))
        ),
        (400, json!({"error": "only database rows have properties"}))
    );
    let (st, _) = call(
        &e,
        "POST",
        &format!("/api/pages/{root}"),
        Some(json!({"content": [para("a")], "rev": 1})),
    );
    assert_eq!(st, 200);
    let (st, body) = call(
        &e,
        "POST",
        &format!("/api/pages/{root}"),
        Some(json!({"content": [para("b")], "rev": 1})),
    );
    assert_eq!(st, 409);
    assert_eq!(body["error"], json!("this page was changed elsewhere"));
    assert_eq!(body["page"]["rev"], json!(2));
    let bad = req_with(
        &e,
        "POST",
        "/api/pages",
        vec![],
        Box::new(std::io::Cursor::new(b"{nope".to_vec())),
    );
    assert_eq!(bad.status, 400);
    let big = req_with(
        &e,
        "POST",
        "/api/pages",
        vec![],
        Box::new(std::io::Cursor::new(vec![b' '; 33 * 1024 * 1024])),
    );
    assert_eq!(big.status, 413);
}

#[test]
fn trash_and_forever_remove_their_files_only_when_unused() {
    let t = Tmp::new("files");
    let e = Engine::create(t.path(), "Home", "").unwrap();
    let (_, page) = call(
        &e,
        "POST",
        "/api/pages",
        Some(json!({"title": "P", "parent_id": e.root()})),
    );
    let pid = page["id"].as_str().unwrap().to_string();
    let up = req_with(
        &e,
        "POST",
        "/api/files",
        vec![
            ("X-Filename".into(), "a.txt".into()),
            ("X-Page-Id".into(), pid.clone()),
        ],
        Box::new(std::io::Cursor::new(b"hello".to_vec())),
    );
    assert_eq!(up.status, 200);
    let up = read_json(up);
    let url = up["url"].as_str().unwrap().to_string();
    let fid = url.split('/').nth(2).unwrap().to_string();
    assert!(e.owns_file(&fid));
    let (_, uploaded) = call(
        &e,
        "POST",
        &format!("/api/pages/{pid}"),
        Some(json!({"content": [para(&url)]})),
    );
    assert_eq!(uploaded["id"], json!(pid));
    // still used by the page's text: the forever-delete keeps the bytes of a file another page mentions
    let (_, other) = call(
        &e,
        "POST",
        "/api/pages",
        Some(json!({"title": "Other", "parent_id": e.root(), "content": [para(&url)]})),
    );
    let other = other["id"].as_str().unwrap().to_string();
    // the file was attached to `pid`, but `other` still mentions it: deleting `pid` for good keeps the bytes
    let (st, body) = call(&e, "DELETE", &format!("/api/pages/{pid}?forever=1"), None);
    assert_eq!((st, body["deleted"].clone()), (200, json!(1)));
    assert!(e.owns_file(&fid));
    // a file attached to a page that nothing else mentions goes with that page
    let up2 = req_with(
        &e,
        "POST",
        "/api/files",
        vec![
            ("X-Filename".into(), "b.txt".into()),
            ("X-Page-Id".into(), other.clone()),
        ],
        Box::new(std::io::Cursor::new(b"bye".to_vec())),
    );
    let fid2 = read_json(up2)["url"]
        .as_str()
        .unwrap()
        .split('/')
        .nth(2)
        .unwrap()
        .to_string();
    let (st, body) = call(&e, "DELETE", &format!("/api/pages/{other}?forever=1"), None);
    assert_eq!((st, body["deleted"].clone()), (200, json!(1)));
    assert!(!e.owns_file(&fid2));
}

#[test]
fn file_downloads_follow_the_server_rules() {
    let t = Tmp::new("download");
    let e = Engine::create(t.path(), "Home", "").unwrap();
    let up = req_with(
        &e,
        "POST",
        "/api/files",
        vec![
            ("Content-Type".into(), "image/png".into()),
            ("X-Filename".into(), "my%20pic.png".into()),
        ],
        Box::new(std::io::Cursor::new((0u8..=255).collect::<Vec<u8>>())),
    );
    let url = read_json(up)["url"].as_str().unwrap().to_string();
    let get = |range: Option<&str>| {
        let mut h = vec![];
        if let Some(r) = range {
            h.push(("Range".to_string(), r.to_string()));
        }
        req_with(&e, "GET", &url, h, Box::new(std::io::empty()))
    };
    let r = get(None);
    assert_eq!(r.status, 200);
    assert_eq!(
        header(&r, "Content-Disposition").unwrap(),
        "inline; filename*=UTF-8''my%20pic.png"
    );
    assert_eq!(header(&r, "Content-Security-Policy").unwrap(),
               "sandbox; default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'");
    let r = get(Some("bytes=10-19"));
    assert_eq!(r.status, 206);
    assert_eq!(header(&r, "Content-Range").unwrap(), "bytes 10-19/256");
    assert_eq!(read_all(r), (10u8..20).collect::<Vec<u8>>());
    let r = get(Some("bytes=300-"));
    assert_eq!(
        (r.status, header(&r, "Content-Range").unwrap()),
        (416, "bytes */256".into())
    );
    let r = req_with(
        &e,
        "GET",
        "/files/nosuchfile/x",
        vec![],
        Box::new(std::io::empty()),
    );
    assert_eq!(r.status, 404);
    // a non-image is an attachment, served as bytes
    let up = req_with(
        &e,
        "POST",
        "/api/files",
        vec![
            ("X-Filename".into(), "page.html".into()),
            ("Content-Type".into(), "text/html".into()),
        ],
        Box::new(std::io::Cursor::new(b"<b>x</b>".to_vec())),
    );
    let url2 = read_json(up)["url"].as_str().unwrap().to_string();
    let r = req_with(&e, "GET", &url2, vec![], Box::new(std::io::empty()));
    assert!(header(&r, "Content-Disposition")
        .unwrap()
        .starts_with("attachment;"));
    assert_eq!(
        header(&r, "Content-Type").unwrap(),
        "application/octet-stream"
    );
}

/// A generated reader: `left` bytes, byte at offset `o` is `o % 251`, without allocating them.
struct Gen {
    left: u64,
    off: u64,
    sum: u64,
}

impl Gen {
    fn new(n: u64) -> Gen {
        Gen {
            left: n,
            off: 0,
            sum: 0,
        }
    }
}

impl Read for Gen {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        let n = (buf.len() as u64).min(self.left) as usize;
        for (i, b) in buf[..n].iter_mut().enumerate() {
            *b = ((self.off + i as u64) % 251) as u8;
        }
        self.sum = self
            .sum
            .wrapping_add(buf[..n].iter().map(|&b| b as u64).sum::<u64>());
        self.left -= n as u64;
        self.off += n as u64;
        Ok(n)
    }
}

#[test]
fn a_hundred_megabyte_upload_streams_to_the_blob_intact() {
    let t = Tmp::new("big");
    let e = Engine::create(t.path(), "Home", "").unwrap();
    const N: u64 = 100 * 1024 * 1024;
    // the generator is the request body: nothing of the 100 MB is held by the test
    let resp = req_with(
        &e,
        "POST",
        "/api/files",
        vec![
            ("X-Filename".into(), "big.bin".into()),
            ("Content-Type".into(), "application/octet-stream".into()),
        ],
        Box::new(Gen::new(N)),
    );
    assert_eq!(resp.status, 200);
    let up = read_json(resp);
    assert_eq!(up["size"], json!(N));
    let url = up["url"].as_str().unwrap().to_string();
    let r = req_with(&e, "GET", &url, vec![], Box::new(std::io::empty()));
    let mut got = r.body;
    let mut sum = 0u64;
    let mut total = 0u64;
    let mut buf = vec![0u8; 1 << 20];
    if let Body::Reader(ref mut rd, _) = got {
        loop {
            let n = rd.read(&mut buf).unwrap();
            if n == 0 {
                break;
            }
            total += n as u64;
            sum = sum.wrapping_add(buf[..n].iter().map(|&b| b as u64).sum::<u64>());
        }
    }
    let mut expect = Gen::new(N);
    std::io::copy(&mut expect, &mut std::io::sink()).unwrap();
    assert_eq!(total, N);
    assert_eq!(sum, expect.sum);
    // the spool file is gone after the upload
    let leftovers = std::fs::read_dir(t.path().parent().unwrap())
        .unwrap()
        .filter_map(Result::ok)
        .filter(|f| f.file_name().to_string_lossy().contains(".upload-"))
        .count();
    assert_eq!(leftovers, 0);
}

#[test]
fn tree_of_two_thousand_pages_is_quick() {
    let t = Tmp::new("tree");
    let e = Engine::create(t.path(), "Home", "").unwrap();
    let root = e.root();
    for i in 0..2000 {
        let (st, _) = call(
            &e,
            "POST",
            "/api/pages",
            Some(json!({"title": format!("Page {i}"), "parent_id": root,
                                                                   "content": [para("some text of the page, a few words")]})),
        );
        assert_eq!(st, 200);
    }
    let start = Instant::now();
    let tree = e.tree();
    let took = start.elapsed();
    assert_eq!(tree.len(), 2001);
    eprintln!("tree of 2001 pages: {took:?}");
    if !cfg!(debug_assertions) {
        assert!(took < Duration::from_millis(300), "tree took {took:?}");
    }
}

#[test]
fn an_export_imports_back_with_the_same_ids() {
    let a = Tmp::new("export-a");
    let b = Tmp::new("export-b");
    let ea = Engine::create(a.path(), "Home", "").unwrap();
    let (_, db) = call(
        &ea,
        "POST",
        "/api/pages",
        Some(
            json!({"title": "Tasks", "parent_id": ea.root(), "kind": "database",
        "schema": {"title_name": "Name", "properties": [{"name": "Area", "type": "select"}]}}),
        ),
    );
    let dbid = db["id"].as_str().unwrap().to_string();
    call(
        &ea,
        "POST",
        &format!("/api/databases/{dbid}/rows"),
        Some(json!({"title": "One", "props": {"Area": "Web"}})),
    );
    let bundle: Bundle = ea.export_subtree(&dbid).unwrap();
    assert_eq!(bundle.pages.len(), 2);
    let eb = Engine::create(b.path(), "Other", "").unwrap();
    let root = eb.import_bundle(&bundle, Some(&eb.root())).unwrap();
    assert_eq!(root, dbid);
    let (_, rows) = call(&eb, "GET", &format!("/api/databases/{dbid}/rows"), None);
    assert_eq!(rows["results"][0]["title"], json!("One"));
    assert!(matches!(
        eb.import_bundle(&bundle, None),
        Err(EngineError::Refused(_))
    ));
}

#[test]
fn a_foreign_file_is_not_opened() {
    let t = Tmp::new("foreign");
    {
        let c = rusqlite::Connection::open(t.path()).unwrap();
        c.execute_batch("CREATE TABLE x (a); INSERT INTO x VALUES (1);")
            .unwrap();
    }
    assert!(matches!(
        Engine::open(t.path()),
        Err(EngineError::NotCarnet(_))
    ));
    assert!(matches!(
        Engine::open(Path::new("/nonexistent/x.carnet")),
        Err(EngineError::Io(_))
    ));
}

fn free_port() -> u16 {
    TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

fn raw_post(port: u16, path: &str, body: &[u8]) -> std::io::Result<u16> {
    let mut s = TcpStream::connect(("127.0.0.1", port))?;
    s.set_read_timeout(Some(Duration::from_secs(10)))?;
    let head = format!(
        "POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
        body.len()
    );
    s.write_all(head.as_bytes())?;
    s.write_all(body)?;
    let mut out = String::new();
    s.read_to_string(&mut out)?;
    Ok(out
        .split(' ')
        .nth(1)
        .and_then(|c| c.parse().ok())
        .unwrap_or(0))
}

#[test]
fn killed_during_writes_the_file_is_intact() {
    let t = Tmp::new("kill");
    let root = Engine::create(t.path(), "Home", "").unwrap().root();
    for round in 0..3 {
        let port = free_port();
        let mut child = Command::new(env!("CARGO_BIN_EXE_carnet-engine"))
            .args(["serve", "--open"])
            .arg(t.path())
            .args(["--port", &port.to_string()])
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        let deadline = Instant::now() + Duration::from_secs(20);
        while TcpStream::connect(("127.0.0.1", port)).is_err() {
            assert!(Instant::now() < deadline, "engine did not start");
            std::thread::sleep(Duration::from_millis(50));
        }
        let root = root.clone();
        let writer = std::thread::spawn(move || {
            let big = "x".repeat(100_000);
            let mut n = 0u32;
            loop {
                let body = json!({"title": format!("round {round} write {n}"),
                                  "content": [para(&big)], "rev": null});
                let raw = serde_json::to_vec(&body).unwrap();
                let path = format!("/api/pages/{root}");
                match raw_post(port, &path, &raw) {
                    Ok(_) => n += 1,
                    Err(_) => break,
                }
            }
            n
        });
        std::thread::sleep(Duration::from_millis(700 + 200 * round));
        child.kill().unwrap(); // SIGKILL, in the middle of a write loop
        child.wait().unwrap();
        let writes = writer.join().unwrap();
        assert!(writes > 0, "no write completed before the kill");
        let c = rusqlite::Connection::open(t.path()).unwrap();
        let check: String = c
            .query_row("PRAGMA integrity_check", [], |r| r.get(0))
            .unwrap();
        assert_eq!(check, "ok");
        drop(c);
        Engine::open(t.path()).expect("reopens after the crash");
    }
}

#[test]
fn upload_is_byte_exact() {
    let t = Tmp::new("exact");
    let e = Engine::create(t.path(), "Home", "").unwrap();
    for n in [1u64, 300_000, 3 * 1024 * 1024 + 17] {
        let up = req_with(
            &e,
            "POST",
            "/api/files",
            vec![("X-Filename".into(), "e.bin".into())],
            Box::new(Gen::new(n)),
        );
        let url = read_json(up)["url"].as_str().unwrap().to_string();
        let got = read_all(req_with(
            &e,
            "GET",
            &url,
            vec![],
            Box::new(std::io::empty()),
        ));
        let mut want = vec![0u8; n as usize];
        Gen::new(n).read_exact(&mut want).unwrap();
        let first = got.iter().zip(&want).position(|(a, b)| a != b);
        assert_eq!((got.len(), first), (want.len(), None), "size {n}");
    }
}
