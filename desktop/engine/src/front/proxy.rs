//! The server side: streamed proxying of the browser's requests, and buffered calls the front makes itself
//! (bootstrap merge, Markdown conversion, transfers). Both send the browser's session cookie and the Host, Origin
//! and Referer of the server, so the server's own checks (cross-site, login) work unchanged.

use super::{http::Inc, ui, Shared};
use crate::{Body, EngineResponse as Reply};
use serde_json::Value;
use std::io::Read;

const HOP: &[&str] = &[
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
];

pub(crate) enum Upload<'a> {
    None,
    Bytes(Vec<u8>),
    Stream(&'a mut dyn Read),
}

/// `https://host` of a server base URL (`https://host/notes`).
pub(crate) fn origin_of(base: &str) -> String {
    match base.find("://") {
        Some(i) => match base[i + 3..].find('/') {
            Some(j) => base[..i + 3 + j].to_string(),
            None => base.to_string(),
        },
        None => base.to_string(),
    }
}

/// The base path of a server base URL (`/notes`, or empty).
pub(crate) fn path_of(base: &str) -> String {
    base.strip_prefix(&origin_of(base)).unwrap_or("").to_string()
}

fn front_origin(sh: &Shared) -> String {
    format!("http://127.0.0.1:{}", sh.port)
}

/// Headers of a browser request, as the server should see them.
fn forward_headers(sh: &Shared, base: &str, inc: &Inc, with_body: bool) -> Vec<(String, String)> {
    let mut out = vec![];
    for (k, v) in &inc.headers {
        let lk = k.to_ascii_lowercase();
        if HOP.contains(&lk.as_str())
            || matches!(lk.as_str(), "host" | "accept-encoding" | "cookie" | "origin" | "referer")
            || (lk == "content-length" && !with_body)
        {
            continue;
        }
        out.push((k.clone(), v.clone()));
    }
    if inc.header("Origin").is_some() {
        out.push(("Origin".into(), origin_of(base)));
    }
    if let Some(r) = inc.header("Referer") {
        let rewritten = r.replacen(&front_origin(sh), base, 1);
        out.push(("Referer".into(), rewritten));
    }
    if let Some(c) = inc.cookie_for_server() {
        out.push(("Cookie".into(), c));
    }
    out
}

fn rewrite_cookie(v: &str) -> String {
    let mut parts = v.split(';').map(str::trim).filter(|p| !p.is_empty());
    let mut out: Vec<String> = vec![parts.next().unwrap_or("").to_string()];
    for attr in parts {
        let la = attr.to_ascii_lowercase();
        if la.starts_with("domain=") || la == "secure" || la.starts_with("path=") {
            continue;
        }
        out.push(attr.to_string());
    }
    // the cookie must reach the front's own paths, whatever the server's base path is
    out.push("Path=/".into());
    out.join("; ")
}

fn rewrite_location(base: &str, loc: &str) -> String {
    let origin = origin_of(base);
    let stripped = loc.strip_prefix(&format!("{origin}{}", path_of(base)))
        .or_else(|| {
            let p = path_of(base);
            if p.is_empty() { None } else { loc.strip_prefix(&p) }
        });
    match stripped {
        Some("") => "/".into(),
        Some(rest) => rest.to_string(),
        None => loc.to_string(),
    }
}

fn send(
    sh: &Shared,
    agent: &ureq::Agent,
    method: &str,
    url: &str,
    headers: &[(String, String)],
    body: Upload<'_>,
) -> Result<ureq::http::Response<ureq::Body>, String> {
    let mut b = ureq::http::Request::builder().method(method).uri(url);
    for (k, v) in headers {
        b = b.header(k.as_str(), v.as_str());
    }
    let res = match body {
        Upload::None => agent.run(b.body(()).map_err(|e| e.to_string())?),
        Upload::Bytes(v) => agent.run(b.body(v).map_err(|e| e.to_string())?),
        Upload::Stream(r) => {
            let sb = ureq::SendBody::from_reader(r);
            agent.run(b.body(sb).map_err(|e| e.to_string())?)
        }
    };
    // a transport error: the server doesn't answer, so it is down until the watcher sees it again
    res.map_err(|e| {
        sh.mark_down();
        e.to_string()
    })
}

/// Proxy one browser request to the server. `buffered` is a body the caller already read (and maybe changed).
pub(crate) fn proxy(sh: &Shared, req: &mut tiny_http::Request, inc: &Inc, buffered: Option<Vec<u8>>) -> Reply {
    proxy_checked(sh, req, inc, buffered).unwrap_or_else(|_| super::http::err(502, "the server can't be reached"))
}

/// Proxy one browser request to the server; `Err` when the server doesn't answer (it is marked down by then).
pub(crate) fn proxy_checked(
    sh: &Shared,
    req: &mut tiny_http::Request,
    inc: &Inc,
    buffered: Option<Vec<u8>>,
) -> Result<Reply, ()> {
    let Some(base) = sh.server() else {
        return Ok(super::http::err(404, "not found"));
    };
    let mut url = format!("{base}{}", inc.path);
    if !inc.raw_query.is_empty() {
        url.push('?');
        url.push_str(&inc.raw_query);
    }
    let has_body = matches!(inc.method.as_str(), "POST" | "PUT" | "PATCH" | "DELETE")
        && (inc.header("Content-Length").is_some() || inc.header("Transfer-Encoding").is_some());
    let headers = forward_headers(sh, &base, inc, has_body || buffered.is_some());
    let res = if let Some(v) = buffered {
        send(sh, &sh.agent, &inc.method, &url, &headers, Upload::Bytes(v))
    } else if has_body {
        send(sh, &sh.agent, &inc.method, &url, &headers, Upload::Stream(req.as_reader()))
    } else {
        send(sh, &sh.agent, &inc.method, &url, &headers, Upload::None)
    };
    let resp = match res {
        Ok(r) => r,
        Err(_) => return Err(()),
    };
    let status = resp.status().as_u16();
    let mut out_headers: Vec<(String, String)> = vec![];
    for (k, v) in resp.headers() {
        let lk = k.as_str().to_ascii_lowercase();
        let Ok(v) = v.to_str() else { continue };
        if HOP.contains(&lk.as_str())
            || matches!(lk.as_str(), "content-length" | "content-encoding" | "strict-transport-security" | "set-cookie")
        {
            continue;
        }
        if lk == "location" {
            out_headers.push((k.as_str().to_string(), rewrite_location(&base, v)));
            continue;
        }
        out_headers.push((k.as_str().to_string(), v.to_string()));
    }
    for c in resp.headers().get_all("set-cookie") {
        if let Ok(v) = c.to_str() {
            out_headers.push(("Set-Cookie".into(), rewrite_cookie(v)));
        }
    }
    let is_html = resp
        .headers()
        .get("content-type")
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.starts_with("text/html"));
    let len = resp.body().content_length();
    let mut body = resp.into_body();
    if is_html && status == 200 {
        match body.with_config().limit(64 << 20).read_to_vec() {
            Ok(bytes) => {
                let page = ui::server_page(sh, &bytes);
                return Ok(Reply { status, headers: out_headers, body: Body::Bytes(page) });
            }
            Err(_) => return Ok(super::http::err(502, "the server's page can't be read")),
        }
    }
    Ok(Reply {
        status,
        headers: out_headers,
        body: Body::Reader(Box::new(body.into_reader()), len),
    })
}

/// A buffered call to the server, with the browser's cookie. Returns the status and the parsed JSON (`Null`
/// when the answer is not JSON).
pub(crate) fn server_json(
    sh: &Shared,
    method: &str,
    path: &str,
    cookie: Option<&str>,
    body: Option<&Value>,
) -> Result<(u16, Value), String> {
    let (status, bytes, _) = server_raw(sh, method, path, cookie, &[], body.map(|v| v.to_string().into_bytes()), true)?;
    let v = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
    Ok((status, v))
}

/// A buffered call to the server: status, body and content type. `json` sets the JSON content type.
#[allow(clippy::too_many_arguments)]
pub(crate) fn server_raw(
    sh: &Shared,
    method: &str,
    path: &str,
    cookie: Option<&str>,
    extra: &[(String, String)],
    body: Option<Vec<u8>>,
    json: bool,
) -> Result<(u16, Vec<u8>, Option<String>), String> {
    let base = sh.server().ok_or_else(|| "no server".to_string())?;
    let mut headers: Vec<(String, String)> = extra.to_vec();
    if json && body.is_some() {
        headers.push(("Content-Type".into(), "application/json".into()));
    }
    if let Some(c) = cookie {
        headers.push(("Cookie".into(), c.to_string()));
    }
    let url = format!("{base}{path}");
    // small calls get the short timeouts; an upload of a file keeps the long ones (its headers come after the body)
    let agent = if body.as_ref().is_none_or(|b| b.len() <= 1 << 20) { &sh.quick } else { &sh.agent };
    let resp = send(
        sh,
        agent,
        method,
        &url,
        &headers,
        body.map(Upload::Bytes).unwrap_or(Upload::None),
    )?;
    let status = resp.status().as_u16();
    let ctype = resp.headers().get("content-type").and_then(|v| v.to_str().ok()).map(str::to_string);
    let mut b = resp.into_body();
    let bytes = b
        .with_config()
        .limit(1 << 30)
        .read_to_vec()
        .map_err(|e| e.to_string())?;
    Ok((status, bytes, ctype))
}
