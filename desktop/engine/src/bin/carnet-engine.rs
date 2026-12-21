//! Test binary: serves the engine's routes over HTTP on 127.0.0.1 (no auth: the real front, with the session
//! token, comes in the next step). Used by `tests/test_engine_parity.py` and the Rust integration tests.
//!
//! carnet-engine serve (--new PATH | --open PATH) [--allow-paths] [--port N]

use carnet_engine::{util, Body, Engine, EngineRequest, EngineResponse};
use std::io;
use std::path::PathBuf;
use std::process::exit;

fn usage() -> ! {
    eprintln!("usage: carnet-engine serve (--new PATH | --open PATH) [--allow-paths] [--port N]");
    exit(2);
}

fn die(msg: impl std::fmt::Display) -> ! {
    eprintln!("carnet-engine: {msg}");
    exit(1);
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) != Some("serve") {
        usage();
    }
    let mut new: Option<PathBuf> = None;
    let mut open: Option<PathBuf> = None;
    let mut port: u16 = 0;
    let mut i = 1;
    while i < args.len() {
        match args[i].as_str() {
            "--new" | "--open" | "--port" => {
                let Some(v) = args.get(i + 1) else { usage() };
                match args[i].as_str() {
                    "--new" => new = Some(PathBuf::from(v)),
                    "--open" => open = Some(PathBuf::from(v)),
                    _ => port = v.parse().unwrap_or_else(|_| usage()),
                }
                i += 1;
            }
            "--allow-paths" => {}
            _ => usage(),
        }
        i += 1;
    }
    let engine = match (new, open) {
        (Some(p), None) => Engine::create(&p, "Carnet", "").unwrap_or_else(|e| die(e)),
        (None, Some(p)) => Engine::open(&p).unwrap_or_else(|e| die(e)),
        _ => usage(),
    };
    let server = tiny_http::Server::http(("127.0.0.1", port)).unwrap_or_else(|e| die(e));
    let bound = server
        .server_addr()
        .to_ip()
        .map(|a| a.port())
        .unwrap_or(port);
    println!("http://127.0.0.1:{bound}/");
    for req in server.incoming_requests() {
        serve_one(&engine, req);
    }
}

/// One request: the body is copied into a pipe by a helper thread while the engine reads it, so an upload is
/// never held in memory whole.
fn serve_one(engine: &Engine, mut req: tiny_http::Request) {
    let method = req.method().as_str().to_string();
    let url = req.url().to_string();
    let (path, raw_query) = url.split_once('?').unwrap_or((url.as_str(), ""));
    let query = util::parse_query(raw_query);
    let headers: Vec<(String, String)> = req
        .headers()
        .iter()
        .map(|h| (h.field.to_string(), h.value.as_str().to_string()))
        .collect();
    let (rd, mut wr) = io::pipe().unwrap_or_else(|e| die(e));
    let resp = std::thread::scope(|s| {
        let r = &mut req;
        let feeder = s.spawn(move || {
            let _ = io::copy(r.as_reader(), &mut wr);
        });
        let resp = engine.handle(EngineRequest {
            method,
            path: path.to_string(),
            query,
            headers,
            body: Box::new(rd),
        });
        let _ = feeder.join();
        resp
    });
    respond(req, resp);
}

fn respond(req: tiny_http::Request, resp: EngineResponse) {
    let mut headers: Vec<tiny_http::Header> = vec![];
    let mut declared: Option<usize> = None;
    for (k, v) in &resp.headers {
        if k.eq_ignore_ascii_case("content-length") {
            declared = v.parse().ok();
            continue;
        }
        if let Ok(h) = tiny_http::Header::from_bytes(k.as_bytes(), v.as_bytes()) {
            headers.push(h);
        }
    }
    let status = tiny_http::StatusCode(resp.status);
    let result = match resp.body {
        Body::Bytes(b) => {
            let len = declared.unwrap_or(b.len());
            req.respond(tiny_http::Response::new(
                status,
                headers,
                io::Cursor::new(b),
                Some(len),
                None,
            ))
        }
        Body::Reader(r, len) => req.respond(tiny_http::Response::new(
            status,
            headers,
            r,
            len.map(|n| n as usize),
            None,
        )),
    };
    if let Err(e) = result {
        eprintln!("carnet-engine: response not sent: {e}");
    }
}
