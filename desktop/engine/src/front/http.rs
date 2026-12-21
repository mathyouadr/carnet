//! Request/response I/O. Responses are written by hand on `Request::into_writer` and flushed after each piece:
//! `tiny_http`'s own `respond` buffers a streamed body until it ends, which would hold SSE events back.

use crate::{Body, EngineResponse as Reply};
use serde_json::Value;
use std::io::{self, Read, Write};

/// A request as the front reads it. The body stays in the `tiny_http::Request`.
pub(crate) struct Inc {
    pub method: String,
    /// Path without the query string.
    pub path: String,
    /// The query string as sent (no leading `?`), for forwarding.
    pub raw_query: String,
    pub query: Vec<(String, String)>,
    pub headers: Vec<(String, String)>,
}

impl Inc {
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case(name))
            .map(|(_, v)| v.as_str())
    }

    pub fn query_get(&self, name: &str) -> Option<&str> {
        self.query.iter().find(|(k, _)| k == name).map(|(_, v)| v.as_str())
    }

    /// The Cookie header without the front's own cookie (the server's session cookie is forwarded).
    pub fn cookie_for_server(&self) -> Option<String> {
        let raw = self.header("Cookie")?;
        let kept: Vec<&str> = raw
            .split(';')
            .map(str::trim)
            .filter(|c| !c.is_empty() && !c.starts_with(FRONT_COOKIE))
            .collect();
        if kept.is_empty() {
            None
        } else {
            Some(kept.join("; "))
        }
    }

    /// The value of one cookie of the request.
    pub fn cookie(&self, name: &str) -> Option<String> {
        let raw = self.header("Cookie")?;
        raw.split(';').map(str::trim).find_map(|c| {
            let (k, v) = c.split_once('=')?;
            (k == name).then(|| v.to_string())
        })
    }
}

pub(crate) const FRONT_COOKIE: &str = "carnet_front=";

pub(crate) fn json(status: u16, v: &Value) -> Reply {
    let body = serde_json::to_vec(v).unwrap_or_default();
    Reply {
        status,
        headers: vec![
            ("Content-Type".into(), "application/json; charset=utf-8".into()),
            ("Cache-Control".into(), "no-store".into()),
        ],
        body: Body::Bytes(body),
    }
}

pub(crate) fn err(status: u16, message: &str) -> Reply {
    json(status, &serde_json::json!({ "error": message }))
}

/// Read a whole request body, refusing more than `limit` bytes (413).
pub(crate) fn read_body(r: &mut dyn Read, limit: usize) -> Result<Vec<u8>, Reply> {
    let mut buf = Vec::new();
    let n = r
        .take(limit as u64 + 1)
        .read_to_end(&mut buf)
        .map_err(|_| err(400, "invalid body"))?;
    if n > limit {
        return Err(err(413, "request body too large"));
    }
    Ok(buf)
}

/// Write a reply to the client, then close the connection. Streamed bodies go out chunk by chunk.
pub(crate) fn write_reply(req: tiny_http::Request, reply: Reply, head_only: bool) {
    let mut w = req.into_writer();
    let _ = write_inner(&mut *w, reply, head_only);
    let _ = w.flush();
}

fn reason(status: u16) -> &'static str {
    match status {
        200 => "OK",
        204 => "No Content",
        206 => "Partial Content",
        301 => "Moved Permanently",
        302 => "Found",
        400 => "Bad Request",
        401 => "Unauthorized",
        403 => "Forbidden",
        404 => "Not Found",
        405 => "Method Not Allowed",
        409 => "Conflict",
        410 => "Gone",
        413 => "Payload Too Large",
        416 => "Range Not Satisfiable",
        421 => "Misdirected Request",
        500 => "Internal Server Error",
        502 => "Bad Gateway",
        503 => "Service Unavailable",
        _ => "Status",
    }
}

fn write_inner(w: &mut dyn Write, reply: Reply, head_only: bool) -> io::Result<()> {
    let (len, body) = match reply.body {
        Body::Bytes(b) => (Some(b.len() as u64), Some(Ok(b))),
        Body::Reader(r, n) => (n, Some(Err(r))),
    };
    let bodyless = matches!(reply.status, 204 | 304);
    let mut head = format!("HTTP/1.1 {} {}\r\n", reply.status, reason(reply.status));
    for (k, v) in &reply.headers {
        let lk = k.to_ascii_lowercase();
        if matches!(
            lk.as_str(),
            "content-length" | "transfer-encoding" | "connection" | "keep-alive"
        ) || k.contains(['\r', '\n', ':'])
            || v.contains(['\r', '\n'])
        {
            continue;
        }
        head.push_str(&format!("{k}: {v}\r\n"));
    }
    let chunked = len.is_none() && !bodyless;
    match len {
        Some(n) if !bodyless => head.push_str(&format!("Content-Length: {n}\r\n")),
        None if !bodyless => head.push_str("Transfer-Encoding: chunked\r\n"),
        _ => {}
    }
    head.push_str("Connection: close\r\n\r\n");
    w.write_all(head.as_bytes())?;
    w.flush()?;
    if head_only || bodyless {
        return Ok(());
    }
    match body {
        Some(Ok(b)) => {
            w.write_all(&b)?;
        }
        Some(Err(mut r)) => {
            let mut buf = vec![0u8; 64 * 1024];
            loop {
                let n = match r.read(&mut buf) {
                    Ok(0) => break,
                    Ok(n) => n,
                    Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                    Err(e) => return Err(e),
                };
                if chunked {
                    w.write_all(format!("{n:x}\r\n").as_bytes())?;
                    w.write_all(&buf[..n])?;
                    w.write_all(b"\r\n")?;
                } else {
                    w.write_all(&buf[..n])?;
                }
                w.flush()?;
            }
            if chunked {
                w.write_all(b"0\r\n\r\n")?;
            }
        }
        None => {}
    }
    Ok(())
}
