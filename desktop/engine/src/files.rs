//! Files: uploads stream to a spool file and then into the `blobs` table; downloads read the blob in chunks
//! (each chunk takes the connection lock only for itself), with the server's Range and CSP rules.

use crate::store::{Fail, Store, R};
use crate::util::{self, new_id, now, parse_range, quote, ByteRange};
use crate::{Body, EngineResponse};
use rusqlite::{Connection, OptionalExtension};
use std::fs::{self, File};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

/// `server.SAFE_INLINE`: these types are shown in the page; anything else is a download.
pub const SAFE_INLINE: &[&str] = &[
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "image/avif",
    "image/bmp",
    "application/pdf",
    "video/mp4",
    "video/webm",
    "video/ogg",
    "audio/mpeg",
    "audio/ogg",
    "audio/wav",
    "audio/mp4",
    "audio/flac",
    "audio/x-wav",
    "text/plain",
];

/// The sandbox policy every uploaded file is served with (uploaded HTML/SVG never runs as this site).
pub const FILE_CSP: &str =
    "sandbox; default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'";

const CHUNK: usize = 256 * 1024;

/// Reads a blob range chunk by chunk; the connection lock is held only while a chunk is read.
pub struct BlobReader {
    db: Arc<Mutex<Connection>>,
    rowid: i64,
    pos: u64,
    end: u64,
    buf: Vec<u8>,
    at: usize,
}

impl Read for BlobReader {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        if self.at >= self.buf.len() {
            if self.pos >= self.end {
                return Ok(0);
            }
            let want = (self.end - self.pos).min(CHUNK as u64) as usize;
            self.buf.resize(want, 0);
            let conn = self.db.lock().unwrap_or_else(|e| e.into_inner());
            let mut blob = conn
                .blob_open("main", "blobs", "data", self.rowid, true)
                .map_err(io::Error::other)?;
            blob.seek(SeekFrom::Start(self.pos))?;
            blob.read_exact(&mut self.buf)?;
            drop(blob);
            drop(conn);
            self.pos += want as u64;
            self.at = 0;
        }
        let n = out.len().min(self.buf.len() - self.at);
        out[..n].copy_from_slice(&self.buf[self.at..self.at + n]);
        self.at += n;
        Ok(n)
    }
}

/// A spool file, removed when dropped.
pub struct Spool(pub PathBuf);

impl Drop for Spool {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

/// Copy the request body to `path` (at most `limit` bytes). Over the limit the upload is refused (413 text).
pub fn spool(src: &mut dyn Read, limit: u64, path: &Path) -> R<u64> {
    let mut out = File::create_new(path).map_err(|e| Fail::Db(format!("spool: {e}")))?;
    let mut total: u64 = 0;
    let mut buf = vec![0u8; CHUNK];
    loop {
        let n = src
            .read(&mut buf)
            .map_err(|e| Fail::Status(400, format!("upload refused ({e})")))?;
        if n == 0 {
            break;
        }
        total += n as u64;
        if total > limit {
            return Err(Fail::Status(413, "upload refused (too large)".into()));
        }
        out.write_all(&buf[..n])
            .map_err(|e| Fail::Db(format!("spool: {e}")))?;
    }
    out.flush().map_err(|e| Fail::Db(format!("spool: {e}")))?;
    Ok(total)
}

/// `transfer.save_file`: a new file row and its bytes (from the spool) in one transaction. Returns the URL.
pub fn save_file(
    store: &Store,
    spool_path: &Path,
    size: u64,
    raw_name: &str,
    mime_hdr: Option<&str>,
    page_id: Option<&str>,
) -> R<(String, String)> {
    // the stored name: control characters, "/" and "\" become "_", at most 180 chars
    let safe: String = raw_name
        .chars()
        .map(|c| {
            if (c as u32) < 0x20 || c == '/' || c == '\\' {
                '_'
            } else {
                c
            }
        })
        .take(180)
        .collect();
    let safe = if safe.is_empty() {
        "file".to_string()
    } else {
        safe
    };
    let mime = match mime_hdr {
        Some(m) if !m.is_empty() && m != "application/octet-stream" => m.to_string(),
        _ => util::guess_mime(&safe)
            .unwrap_or("application/octet-stream")
            .to_string(),
    };
    let fid = new_id(16);
    let ts = now();
    store.tx(|| {
        let mut f = File::open(spool_path).map_err(|e| Fail::Db(format!("spool: {e}")))?;
        store.ex(
            "INSERT INTO blobs(id, data) VALUES (?1, zeroblob(?2))",
            rusqlite::params![fid, size as i64],
        )?;
        let rowid = store.c.last_insert_rowid();
        {
            let mut blob = store.c.blob_open("main", "blobs", "data", rowid, false)?;
            io::copy(&mut f, &mut blob).map_err(|e| Fail::Db(format!("write: {e}")))?;
        }
        store.ex(
            "INSERT INTO files(id, name, mime, size, page_id, created_at) VALUES (?1,?2,?3,?4,?5,?6)",
            rusqlite::params![
                fid,
                safe.chars().take(200).collect::<String>(),
                mime.chars().take(100).collect::<String>(),
                size as i64,
                page_id,
                ts
            ],
        )?;
        Ok(())
    })?;
    let url = format!("/files/{fid}/{}", quote(&safe));
    Ok((url, fid))
}

fn text(status: u16, body: &str) -> EngineResponse {
    EngineResponse {
        status,
        headers: vec![
            (
                "Content-Type".into(),
                "application/json; charset=utf-8".into(),
            ),
            ("Cache-Control".into(), "no-store".into()),
        ],
        body: Body::Bytes(body.as_bytes().to_vec()),
    }
}

/// `GET|HEAD /files/{id}/{name}`: the bytes of a file, with Range support (`server.serve_file`).
pub fn serve(db: &Arc<Mutex<Connection>>, fid: &str, range: &str, head: bool) -> EngineResponse {
    let conn = db.lock().unwrap_or_else(|e| e.into_inner());
    let meta: Option<(String, String, i64, i64)> = match fid.chars().all(|c| c.is_ascii_alphanumeric()) && !fid.is_empty() {
        true => conn
            .query_row(
                "SELECT f.name, f.mime, b.rowid, length(b.data) FROM files f JOIN blobs b ON b.id = f.id WHERE f.id=?1",
                [fid],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
            )
            .optional()
            .ok()
            .flatten(),
        false => None,
    };
    let Some((name, mime, rowid, size)) = meta else {
        return text(404, r#"{"error":"not found"}"#);
    };
    drop(conn);
    let size = size as u64;
    let mime = if mime.is_empty() {
        "application/octet-stream".to_string()
    } else {
        mime
    };
    let inline = SAFE_INLINE.contains(&mime.as_str());
    let disp = format!(
        "{}; filename*=UTF-8''{}",
        if inline { "inline" } else { "attachment" },
        quote(&name)
    );
    let common = |h: &mut Vec<(String, String)>| {
        h.push(("Content-Disposition".into(), disp.clone()));
        h.push(("Accept-Ranges".into(), "bytes".into()));
        h.push(("Content-Security-Policy".into(), FILE_CSP.into()));
    };
    let rng = parse_range(range, size);
    if rng == ByteRange::Unsatisfiable {
        return EngineResponse {
            status: 416,
            headers: vec![
                ("Content-Range".into(), format!("bytes */{size}")),
                ("Content-Length".into(), "0".into()),
            ],
            body: Body::Bytes(vec![]),
        };
    }
    let (start, end) = match rng {
        ByteRange::Part(s, e) => (s, e),
        _ => (0, size.saturating_sub(1)),
    };
    let len = if size == 0 { 0 } else { end - start + 1 };
    let mut headers: Vec<(String, String)> = vec![];
    common(&mut headers);
    if rng != ByteRange::Whole {
        headers.push((
            "Content-Range".into(),
            format!("bytes {start}-{end}/{size}"),
        ));
    }
    headers.push((
        "Content-Type".into(),
        if inline {
            mime.clone()
        } else {
            "application/octet-stream".into()
        },
    ));
    headers.push(("Content-Length".into(), len.to_string()));
    headers.push((
        "Cache-Control".into(),
        "private, max-age=31536000, immutable".into(),
    ));
    headers.push(("X-Content-Type-Options".into(), "nosniff".into()));
    headers.push(("Referrer-Policy".into(), "same-origin".into()));
    headers.push(("X-Frame-Options".into(), "SAMEORIGIN".into()));
    let status = if rng == ByteRange::Whole { 200 } else { 206 };
    let body = if head || len == 0 {
        Body::Bytes(vec![])
    } else {
        Body::Reader(
            Box::new(BlobReader {
                db: db.clone(),
                rowid,
                pos: start,
                end: start + len,
                buf: vec![],
                at: 0,
            }),
            Some(len),
        )
    };
    EngineResponse {
        status,
        headers,
        body,
    }
}
