//! The local front: a token-protected HTTP server on 127.0.0.1 that the desktop window loads.
//!
//! A request on a page of an open `.carnet` file goes to that file's engine; anything else goes to the configured
//! server (streamed, see `proxy`), or answers 404 when there is none. The desktop shell supplies the native dialogs
//! through [`DesktopHost`].

mod http;
mod local;
mod proxy;
mod route;
mod transfer;
mod ui;

use crate::{util, Engine};
use std::io;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread::JoinHandle;

/// Native services of the desktop shell (dialogs, the file manager). The test binary stubs them.
pub trait DesktopHost: Send + Sync {
    /// The file the user picks to open, or `None` when cancelled.
    fn pick_open(&self) -> Option<PathBuf>;
    /// The new file the user names, or `None` when cancelled.
    fn pick_save(&self, suggested_name: &str) -> Option<PathBuf>;
    fn reveal(&self, path: &Path);
    /// The open files changed: persist them as the recents list.
    fn recents_changed(&self, paths: &[PathBuf]);
}

pub struct FrontConfig {
    /// Base URL of the server, including its path (`https://host/notes`), or `None` for local-only.
    pub server: Option<String>,
    /// The web bundle for local-only mode (`index.html` and its assets).
    pub static_dir: Option<PathBuf>,
    /// Files to reopen at start (the recents list).
    pub recents: Vec<PathBuf>,
    /// Accept filesystem paths in the request bodies of `/api/local/*`. Test binary only.
    pub allow_paths: bool,
    /// The port to listen on (0: a random one).
    pub port: u16,
    pub host: Arc<dyn DesktopHost>,
}

/// One `.carnet` file in the list. `engine` is `None` while the file is missing (or not readable).
pub(crate) struct OpenFile {
    pub key: String,
    pub path: PathBuf,
    pub name: String,
    pub root: String,
    pub engine: Option<Arc<Engine>>,
    /// Page ids seen when the file was last open: their requests answer 410 while it is missing.
    pub known: Vec<String>,
}

/// Who owns a page id.
pub(crate) enum Owner {
    Local(Arc<Engine>),
    /// A file that is open in the list but missing on disk.
    Missing,
    /// Not one of ours: the server's (or nobody's).
    Foreign,
}

pub(crate) struct Shared {
    pub host: Arc<dyn DesktopHost>,
    pub port: u16,
    pub token: String,
    pub allow_paths: bool,
    pub static_dir: Option<PathBuf>,
    pub server: Mutex<Option<String>>,
    pub files: Mutex<Vec<OpenFile>>,
    pub agent: ureq::Agent,
}

pub struct Front {
    shared: Arc<Shared>,
    server: Arc<tiny_http::Server>,
    thread: Option<JoinHandle<()>>,
}

impl Shared {
    pub(crate) fn files(&self) -> MutexGuard<'_, Vec<OpenFile>> {
        self.files.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub(crate) fn server(&self) -> Option<String> {
        self.server.lock().unwrap_or_else(|e| e.into_inner()).clone()
    }

    /// Who owns this page id. Engines are asked outside the list lock.
    pub(crate) fn owner(&self, id: &str) -> Owner {
        let engines: Vec<Arc<Engine>> = {
            let files = self.files();
            files.iter().filter_map(|f| f.engine.clone()).collect()
        };
        for e in engines {
            if e.owns(id) {
                return Owner::Local(e);
            }
        }
        let files = self.files();
        if files.iter().any(|f| f.engine.is_none() && f.known.iter().any(|k| k == id)) {
            return Owner::Missing;
        }
        Owner::Foreign
    }

    /// The engine of an open file by its key.
    pub(crate) fn engine_of(&self, key: &str) -> Option<Arc<Engine>> {
        self.files().iter().find(|f| f.key == key).and_then(|f| f.engine.clone())
    }

    /// Every open file with its engine (None when missing).
    pub(crate) fn engines(&self) -> Vec<(String, Option<Arc<Engine>>)> {
        self.files().iter().map(|f| (f.key.clone(), f.engine.clone())).collect()
    }

    /// Re-check the files on disk: a removed file goes missing (its engine is dropped, nothing is written
    /// elsewhere); a file back in place is opened again.
    pub(crate) fn refresh(&self) {
        let mut files = self.files();
        for f in files.iter_mut() {
            if f.engine.is_some() && !f.path.is_file() {
                f.engine = None;
            } else if f.engine.is_none() && f.path.is_file() {
                if let Ok(e) = Engine::open(&f.path) {
                    f.engine = Some(Arc::new(e));
                }
            }
            if let Some(e) = &f.engine {
                f.known = e.tree().iter().filter_map(|p| p["id"].as_str().map(str::to_string)).collect();
            }
        }
    }

    /// Put an opened engine in the list. The same path is reused (its entry is refreshed); a second file
    /// with the root id of an open file is refused: page ids must stay unique across the sources.
    pub(crate) fn attach(&self, path: PathBuf, eng: Engine) -> Result<(String, String), String> {
        let root = eng.root();
        let known: Vec<String> = eng.tree().iter().filter_map(|p| p["id"].as_str().map(str::to_string)).collect();
        let result = {
            let mut files = self.files();
            if let Some(f) = files.iter_mut().find(|f| f.path == path) {
                f.root = root.clone();
                f.known = known;
                f.engine = Some(Arc::new(eng));
                Ok((f.key.clone(), root))
            } else if let Some(other) = files.iter().find(|f| f.root == root && f.engine.is_some()) {
                Err(format!(
                    "This file's pages are already open from {}: a copy of a .carnet file can't be opened next to the original.",
                    other.name
                ))
            } else {
                let key = util::new_id(12);
                let name = path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
                files.push(OpenFile {
                    key: key.clone(),
                    path: path.clone(),
                    name,
                    root: root.clone(),
                    engine: Some(Arc::new(eng)),
                    known,
                });
                Ok((key, root))
            }
        };
        self.notify();
        result
    }

    /// Drop an entry from the list (close or forget). The file itself is never touched.
    pub(crate) fn remove(&self, key: &str) -> bool {
        let removed = {
            let mut files = self.files();
            let before = files.len();
            files.retain(|f| f.key != key);
            files.len() != before
        };
        if removed {
            self.notify();
        }
        removed
    }

    /// Path of an entry, for reveal.
    pub(crate) fn path_of(&self, key: &str) -> Option<(PathBuf, bool)> {
        self.files().iter().find(|f| f.key == key).map(|f| (f.path.clone(), f.engine.is_some()))
    }

    pub(crate) fn notify(&self) {
        let paths: Vec<PathBuf> = self.files().iter().map(|f| f.path.clone()).collect();
        self.host.recents_changed(&paths);
    }
}

impl Front {
    /// Start the front on a random port of 127.0.0.1. Recents that can't be opened stay in the list as missing.
    pub fn start(cfg: FrontConfig) -> io::Result<Front> {
        let server = tiny_http::Server::http(("127.0.0.1", cfg.port))
            .map_err(|e| io::Error::other(e.to_string()))?;
        let port = server
            .server_addr()
            .to_ip()
            .map(|a| a.port())
            .ok_or_else(|| io::Error::other("no port"))?;
        // TLS to the server: ring, installed once for the process (ureq is built without a provider). The
        // post-quantum note of rustls' deprecation does not apply to a plain client to the user's own server.
        #[allow(deprecated)]
        let _ = rustls::crypto::ring::default_provider().install_default();
        let mut raw = [0u8; 32];
        getrandom::fill(&mut raw).map_err(|e| io::Error::other(e.to_string()))?;
        let token: String = raw.iter().map(|b| format!("{b:02x}")).collect();
        let agent: ureq::Agent = ureq::Agent::config_builder()
            .http_status_as_error(false)
            .max_redirects(0)
            .timeout_connect(Some(std::time::Duration::from_secs(15)))
            .timeout_recv_response(Some(std::time::Duration::from_secs(600)))
            .build()
            .into();
        let shared = Arc::new(Shared {
            host: cfg.host,
            port,
            token,
            allow_paths: cfg.allow_paths,
            static_dir: cfg.static_dir,
            server: Mutex::new(cfg.server.map(|s| s.trim_end_matches('/').to_string())),
            files: Mutex::new(Vec::new()),
            agent,
        });
        for p in cfg.recents {
            local::open_recent(&shared, p);
        }
        let server = Arc::new(server);
        let accept = {
            let server = server.clone();
            let shared = shared.clone();
            std::thread::spawn(move || {
                for req in server.incoming_requests() {
                    let shared = shared.clone();
                    std::thread::spawn(move || route::serve(&shared, req));
                }
            })
        };
        Ok(Front {
            shared,
            server,
            thread: Some(accept),
        })
    }

    /// The URL the window loads (the first navigation sets the session cookie).
    pub fn url(&self) -> String {
        format!("http://127.0.0.1:{}/?k={}", self.shared.port, self.shared.token)
    }

    /// Open a file from the command line or a file association. Returns the root page id.
    pub fn open_path(&self, p: &Path) -> Result<String, String> {
        local::open_path(&self.shared, p.to_path_buf()).map(|(_, root)| root)
    }

    /// Point the front at a server (or None for local-only). Takes effect on the next request.
    pub fn set_server(&self, server: Option<String>) {
        *self.shared.server.lock().unwrap_or_else(|e| e.into_inner()) =
            server.map(|s| s.trim_end_matches('/').to_string());
    }

    /// Stop accepting requests and wait for the accept loop.
    pub fn shutdown(mut self) {
        self.server.unblock();
        if let Some(t) = self.thread.take() {
            let _ = t.join();
        }
    }
}
