//! `carnet-engine`: one `.carnet` file (SQLite) with the page and database API of the Carnet server.
//!
//! The engine answers the routes listed in [`api`]. The local front (`front`, Task 2) routes requests to it.

pub mod api;
pub mod files;
pub mod front;
pub mod props;
pub mod schema;
pub mod store;
pub mod text;
pub mod util;

use rusqlite::{Connection, OpenFlags, OptionalExtension};
use serde_json::{json, Value};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use store::{Store, R};

/// Default cap of one upload (the server's default is 50 MB; local files are allowed more).
pub const DEFAULT_MAX_UPLOAD: u64 = 512 * 1024 * 1024;

/// A request as the front hands it over: method, path without base prefix, parsed query, headers, body.
pub struct EngineRequest {
    pub method: String,
    pub path: String,
    pub query: Vec<(String, String)>,
    pub headers: Vec<(String, String)>,
    pub body: Box<dyn Read + Send>,
}

pub struct EngineResponse {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub body: Body,
}

pub enum Body {
    Bytes(Vec<u8>),
    /// A streamed body; `Some(n)` is its exact length.
    Reader(Box<dyn Read + Send>, Option<u64>),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct FileMeta {
    pub id: String,
    pub name: String,
    pub mime: String,
    pub size: u64,
    pub page_id: Option<String>,
    pub created_at: String,
}

/// A subtree in transit (for `.carnet` transfers). `pages[0]` is the root; each page is a full row.
pub struct Bundle {
    pub pages: Vec<Value>,
    pub files: Vec<(FileMeta, Vec<u8>)>,
}

#[derive(Debug)]
pub enum EngineError {
    Io(String),
    /// Not a `.carnet` file (or another format version).
    NotCarnet(String),
    /// Refused to overwrite an existing file.
    Exists(String),
    Db(String),
    Refused(String),
}

impl std::fmt::Display for EngineError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            EngineError::Io(m)
            | EngineError::NotCarnet(m)
            | EngineError::Exists(m)
            | EngineError::Db(m)
            | EngineError::Refused(m) => write!(f, "{m}"),
        }
    }
}

impl std::error::Error for EngineError {}

impl From<rusqlite::Error> for EngineError {
    fn from(e: rusqlite::Error) -> Self {
        EngineError::Db(e.to_string())
    }
}

/// One open `.carnet` file. `Send + Sync`: requests are serialised on the connection.
pub struct Engine {
    pub(crate) db: Arc<Mutex<Connection>>,
    path: PathBuf,
    root: String,
    pub(crate) max_upload: u64,
}

impl Engine {
    /// Open an existing file; it must carry the `carnet-file` format marker.
    pub fn open(path: &Path) -> Result<Engine, EngineError> {
        if !path.is_file() {
            return Err(EngineError::Io(format!("no such file: {}", path.display())));
        }
        let conn = Connection::open_with_flags(
            path,
            OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )?;
        schema::configure(&conn)?;
        let format: Option<String> = conn
            .query_row("SELECT value FROM meta WHERE key='format'", [], |r| {
                r.get(0)
            })
            .optional()
            .unwrap_or(None);
        if format.as_deref() != Some(schema::FORMAT) {
            return Err(EngineError::NotCarnet(format!(
                "not a .carnet file: {}",
                path.display()
            )));
        }
        let version: Option<String> = conn
            .query_row(
                "SELECT value FROM meta WHERE key='format_version'",
                [],
                |r| r.get(0),
            )
            .optional()?;
        if version.as_deref() != Some(schema::FORMAT_VERSION) {
            return Err(EngineError::NotCarnet(
                "unsupported .carnet format version".into(),
            ));
        }
        schema::init(&conn)?;
        let root: Option<String> = conn
            .query_row("SELECT value FROM meta WHERE key='root'", [], |r| r.get(0))
            .optional()?;
        let root = root.ok_or_else(|| EngineError::NotCarnet("no root page".into()))?;
        Ok(Engine {
            db: Arc::new(Mutex::new(conn)),
            path: path.to_path_buf(),
            root,
            max_upload: DEFAULT_MAX_UPLOAD,
        })
    }

    /// A new file with its root page. An existing file is never overwritten; a failed create leaves no file.
    pub fn create(path: &Path, title: &str, icon: &str) -> Result<Engine, EngineError> {
        if path.exists() {
            return Err(EngineError::Exists(format!(
                "already exists: {}",
                path.display()
            )));
        }
        let made = (|| -> Result<Engine, EngineError> {
            let conn = Connection::open_with_flags(
                path,
                OpenFlags::SQLITE_OPEN_READ_WRITE
                    | OpenFlags::SQLITE_OPEN_CREATE
                    | OpenFlags::SQLITE_OPEN_NO_MUTEX,
            )?;
            schema::configure(&conn)?;
            schema::init(&conn)?;
            let root = {
                let st = Store::new(&conn);
                st.tx(|| {
                    let mut d = serde_json::Map::new();
                    d.insert("title".into(), json!(title));
                    d.insert("icon".into(), json!(icon));
                    let page = st.create(&d)?;
                    let id = page["id"].as_str().unwrap_or_default().to_string();
                    st.ex(
                        "INSERT INTO meta(key, value) VALUES ('format', ?1)",
                        [schema::FORMAT],
                    )?;
                    st.ex(
                        "INSERT INTO meta(key, value) VALUES ('format_version', ?1)",
                        [schema::FORMAT_VERSION],
                    )?;
                    st.ex(
                        "INSERT INTO meta(key, value) VALUES ('root', ?1)",
                        [id.as_str()],
                    )?;
                    Ok(id)
                })
                .map_err(|e| EngineError::Db(format!("{e:?}")))?
            };
            Ok(Engine {
                db: Arc::new(Mutex::new(conn)),
                path: path.to_path_buf(),
                root,
                max_upload: DEFAULT_MAX_UPLOAD,
            })
        })();
        if made.is_err() {
            let _ = std::fs::remove_file(path);
        }
        made
    }

    /// Change the upload cap (bytes).
    pub fn with_max_upload(mut self, bytes: u64) -> Self {
        self.max_upload = bytes;
        self
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Where an upload is spooled before it is stored: in the OS temp dir (removed by its guard, see `files::Spool`);
    /// the database file is never littered with spool files.
    pub(crate) fn spool_path(&self) -> PathBuf {
        std::env::temp_dir().join(format!("carnet-upload-{}.part", util::new_id(12)))
    }

    pub fn root(&self) -> String {
        self.root.clone()
    }

    pub fn title(&self) -> String {
        let conn = self.db.lock().unwrap_or_else(|e| e.into_inner());
        conn.query_row("SELECT title FROM pages WHERE id=?1", [&self.root], |r| {
            r.get(0)
        })
        .unwrap_or_default()
    }

    /// Any page of this file (trashed and templates included).
    pub fn owns(&self, page_id: &str) -> bool {
        let conn = self.db.lock().unwrap_or_else(|e| e.into_inner());
        conn.query_row("SELECT 1 FROM pages WHERE id=?1", [page_id], |r| {
            r.get::<_, i64>(0)
        })
        .is_ok()
    }

    /// A history entry (`/api/versions/{vid}`) of one of this file's pages.
    pub fn owns_version(&self, vid: i64) -> bool {
        let conn = self.db.lock().unwrap_or_else(|e| e.into_inner());
        conn.query_row("SELECT 1 FROM versions WHERE id=?1", [vid], |r| {
            r.get::<_, i64>(0)
        })
        .is_ok()
    }

    /// A new file holding one bundle (a subtree from a server); its first page becomes the root, detached from
    /// its old parent. An existing file is never overwritten; a failed import removes the new file.
    pub fn create_from(path: &Path, b: &Bundle) -> Result<Engine, EngineError> {
        let root = b
            .pages
            .first()
            .and_then(|p| p["id"].as_str())
            .ok_or_else(|| EngineError::Refused("nothing to save".into()))?
            .to_string();
        if path.exists() {
            return Err(EngineError::Exists(format!(
                "already exists: {}",
                path.display()
            )));
        }
        let made = (|| -> Result<Engine, EngineError> {
            let conn = Connection::open_with_flags(
                path,
                OpenFlags::SQLITE_OPEN_READ_WRITE
                    | OpenFlags::SQLITE_OPEN_CREATE
                    | OpenFlags::SQLITE_OPEN_NO_MUTEX,
            )?;
            schema::configure(&conn)?;
            schema::init(&conn)?;
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('format', ?1)",
                [schema::FORMAT],
            )?;
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('format_version', ?1)",
                [schema::FORMAT_VERSION],
            )?;
            conn.execute("INSERT INTO meta(key, value) VALUES ('root', ?1)", [root.as_str()])?;
            let eng = Engine {
                db: Arc::new(Mutex::new(conn)),
                path: path.to_path_buf(),
                root: root.clone(),
                max_upload: DEFAULT_MAX_UPLOAD,
            };
            eng.import_bundle(b, None)?;
            Ok(eng)
        })();
        // a failed import leaves no file behind
        if made.is_err() {
            let _ = std::fs::remove_file(path);
        }
        made
    }

    pub fn owns_file(&self, file_id: &str) -> bool {
        let conn = self.db.lock().unwrap_or_else(|e| e.into_inner());
        conn.query_row("SELECT 1 FROM files WHERE id=?1", [file_id], |r| {
            r.get::<_, i64>(0)
        })
        .is_ok()
    }

    /// The sidebar summaries of every live page (`store.tree`).
    pub fn tree(&self) -> Vec<Value> {
        let conn = self.db.lock().unwrap_or_else(|e| e.into_inner());
        Store::new(&conn).tree().unwrap_or_default()
    }

    /// Serve one request with the engine's routes.
    pub fn handle(&self, req: EngineRequest) -> EngineResponse {
        api::handle(self, req)
    }

    /// The live subtree of `root` as full rows, with the files its pages use (attached or `/files/<id>/` links).
    pub fn export_subtree(&self, root: &str) -> Result<Bundle, EngineError> {
        let conn = self.db.lock().unwrap_or_else(|e| e.into_inner());
        let st = Store::new(&conn);
        let export: R<Bundle> = (|| {
            let mut ids = vec![root.to_string()];
            ids.extend(st.descendants(root, true)?);
            let mut pages = vec![];
            let mut blob_text = String::new();
            let mut attached: Vec<String> = vec![];
            for id in &ids {
                let p = st.load(id)?;
                let row = json!({
                    "id": p.id, "parent_id": p.parent_id, "kind": p.kind, "title": p.title, "icon": p.icon,
                    "cover": p.cover, "content": store::loads_list(&p.content),
                    "props": store::loads_obj(&p.props), "schema": store::schema_of(&p),
                    "views": store::loads_list(&p.views), "options": store::loads_obj(&p.options),
                    "position": p.position, "favorite": p.favorite, "is_template": p.is_template,
                    "inline": p.inline, "text": p.text, "rev": p.rev, "created_at": p.created_at,
                    "updated_at": p.updated_at, "trashed_at": p.trashed_at,
                });
                blob_text.push_str(&util::py_dumps(&row));
                pages.push(row);
            }
            let mut file_ids: Vec<String> = vec![];
            let mut rest = blob_text.as_str();
            while let Some(i) = rest.find("/files/") {
                let after = &rest[i + 7..];
                if after.len() > 17
                    && after.as_bytes()[16] == b'/'
                    && after[..16].bytes().all(|b| b.is_ascii_alphanumeric())
                {
                    file_ids.push(after[..16].to_string());
                }
                rest = &rest[i + 7..];
            }
            for id in &ids {
                let fids: Vec<String> =
                    st.q("SELECT id FROM files WHERE page_id=?1", [id], |r| r.get(0))?;
                attached.extend(fids);
            }
            let mut files = vec![];
            for fid in attached.into_iter().chain(file_ids) {
                if files.iter().any(|(m, _): &(FileMeta, Vec<u8>)| m.id == fid) {
                    continue;
                }
                let meta: Option<(String, String, i64, Option<String>, String)> =
                    st.c.query_row(
                        "SELECT name, mime, size, page_id, created_at FROM files WHERE id=?1",
                        [&fid],
                        |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
                    )
                    .optional()?;
                let Some((name, mime, size, page_id, created_at)) = meta else {
                    continue;
                };
                let data: Option<Vec<u8>> =
                    st.c.query_row("SELECT data FROM blobs WHERE id=?1", [&fid], |r| r.get(0))
                        .optional()?;
                let Some(data) = data else { continue };
                files.push((
                    FileMeta {
                        id: fid,
                        name,
                        mime,
                        size: size as u64,
                        page_id,
                        created_at,
                    },
                    data,
                ));
            }
            Ok(Bundle { pages, files })
        })();
        export.map_err(|e| EngineError::Db(format!("{e:?}")))
    }

    /// Insert a bundle with its ids kept; `parent` replaces the root's parent. Returns the root id.
    /// Refuses (and writes nothing) when one of its page ids already exists.
    pub fn import_bundle(&self, b: &Bundle, parent: Option<&str>) -> Result<String, EngineError> {
        let conn = self.db.lock().unwrap_or_else(|e| e.into_inner());
        let st = Store::new(&conn);
        let res: R<String> = st.tx(|| {
            let root_id = b.pages.first().and_then(|p| p["id"].as_str()).unwrap_or_default().to_string();
            for p in &b.pages {
                let id = p["id"].as_str().unwrap_or_default();
                if st.find(id)?.is_some() {
                    return Err(store::Fail::Refused(format!("page already here: {id}")));
                }
            }
            for p in &b.pages {
                let parent_id = if p["id"].as_str() == Some(root_id.as_str()) {
                    parent.map(str::to_string)
                } else {
                    p["parent_id"].as_str().map(str::to_string)
                };
                st.ex(
                    "INSERT INTO pages(id, parent_id, kind, title, icon, cover, content, props, schema, views, options, \
                     position, favorite, is_template, inline, text, rev, created_at, updated_at, trashed_at) \
                     VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16,?17,?18,?19,?20)",
                    rusqlite::params![
                        p["id"].as_str(),
                        parent_id,
                        p["kind"].as_str().unwrap_or("page"),
                        p["title"].as_str().unwrap_or(""),
                        p["icon"].as_str().unwrap_or(""),
                        p["cover"].as_str().unwrap_or(""),
                        util::py_dumps(&p["content"]),
                        util::py_dumps(&p["props"]),
                        util::py_dumps(&p["schema"]),
                        util::py_dumps(&p["views"]),
                        util::py_dumps(&p["options"]),
                        p["position"].as_f64().unwrap_or(0.0),
                        p["favorite"].as_f64(),
                        p["is_template"].as_i64().unwrap_or(0),
                        p["inline"].as_i64().unwrap_or(0),
                        p["text"].as_str().unwrap_or(""),
                        p["rev"].as_i64().unwrap_or(1),
                        p["created_at"].as_str().unwrap_or(""),
                        p["updated_at"].as_str().unwrap_or(""),
                        p["trashed_at"].as_str(),
                    ],
                )?;
            }
            for (m, data) in &b.files {
                if st.c.query_row("SELECT 1 FROM files WHERE id=?1", [&m.id], |r| r.get::<_, i64>(0)).is_ok() {
                    continue;
                }
                st.ex("INSERT INTO blobs(id, data) VALUES (?1, ?2)", rusqlite::params![m.id, data])?;
                st.ex(
                    "INSERT INTO files(id, name, mime, size, page_id, created_at) VALUES (?1,?2,?3,?4,?5,?6)",
                    rusqlite::params![m.id, m.name, m.mime, m.size as i64, m.page_id, m.created_at],
                )?;
            }
            for p in &b.pages {
                st.index(p["id"].as_str().unwrap_or_default())?;
            }
            Ok(root_id)
        });
        res.map_err(|e| match e {
            store::Fail::Refused(m) => EngineError::Refused(m),
            other => EngineError::Db(format!("{other:?}")),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn create_then_reopen_keeps_root_and_format() {
        let dir = std::env::temp_dir().join("carnet-engine-unit");
        let _ = std::fs::create_dir_all(&dir);
        let path = dir.join(format!("{}.carnet", util::new_id(8)));
        let e = Engine::create(&path, "Home", "").unwrap();
        let root = e.root();
        assert_eq!(e.title(), "Home");
        drop(e);
        let e2 = Engine::open(&path).unwrap();
        assert_eq!(e2.root(), root);
        assert!(e2.owns(&root));
        assert!(matches!(
            Engine::create(&path, "x", ""),
            Err(EngineError::Exists(_))
        ));
        std::fs::remove_file(&path).ok();
    }
}
