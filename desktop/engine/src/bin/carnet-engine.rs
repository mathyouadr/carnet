//! `carnet-engine serve [--server URL] [--static DIR] [--open PATH…] [--new PATH] [--allow-paths] [--port N]`
//!
//! Runs the local front on 127.0.0.1 and prints its URL (with the session token). Native dialogs are not
//! available here: `--allow-paths` lets `/api/local/open|new|export` take a `path` in the request body, for tests.

use carnet_engine::front::{DesktopHost, Front, FrontConfig};
use carnet_engine::Engine;
use std::path::{Path, PathBuf};
use std::process::exit;
use std::sync::Arc;

fn usage() -> ! {
    eprintln!("usage: carnet-engine serve [--server URL] [--static DIR] [--open PATH]... [--new PATH] [--allow-paths] [--port N]");
    exit(2);
}

fn die(msg: impl std::fmt::Display) -> ! {
    eprintln!("carnet-engine: {msg}");
    exit(1);
}

/// No dialogs in the test binary: a cancelled pick.
struct NoDialogs;

impl DesktopHost for NoDialogs {
    fn pick_open(&self) -> Option<PathBuf> {
        None
    }
    fn pick_save(&self, _suggested_name: &str) -> Option<PathBuf> {
        None
    }
    fn reveal(&self, _path: &Path) {}
    fn recents_changed(&self, _paths: &[PathBuf]) {}
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.first().map(String::as_str) != Some("serve") {
        usage();
    }
    let mut server: Option<String> = None;
    let mut static_dir: Option<PathBuf> = None;
    let mut opens: Vec<PathBuf> = vec![];
    let mut new: Option<PathBuf> = None;
    let mut allow_paths = false;
    let mut port: u16 = 0;
    let mut i = 1;
    while i < args.len() {
        let flag = args[i].as_str();
        match flag {
            "--allow-paths" => allow_paths = true,
            "--server" | "--static" | "--open" | "--new" | "--port" => {
                i += 1;
                let Some(v) = args.get(i) else { usage() };
                match flag {
                    "--server" => server = Some(v.clone()),
                    "--static" => static_dir = Some(PathBuf::from(v)),
                    "--open" => opens.push(PathBuf::from(v)),
                    "--new" => new = Some(PathBuf::from(v)),
                    _ => port = v.parse().unwrap_or_else(|_| usage()),
                }
            }
            _ => usage(),
        }
        i += 1;
    }
    let mut recents = opens;
    if let Some(p) = new {
        if let Err(e) = Engine::create(&p, "Carnet", "") {
            die(e);
        }
        recents.push(p);
    }
    let front = Front::start(FrontConfig {
        server,
        static_dir,
        recents,
        allow_paths,
        port,
        host: Arc::new(NoDialogs),
    })
    .unwrap_or_else(|e| die(e));
    println!("{}", front.url());
    loop {
        std::thread::park();
    }
}
