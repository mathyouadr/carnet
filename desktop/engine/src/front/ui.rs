//! The web app's HTML: with a server, the server's page with `info.local` added to its BOOT; without one, the bundle
//! shipped with the app, with a BOOT built here (the keys `carnet/server.py` builds).

use super::Shared;
use crate::{Body, EngineResponse as Reply};
use serde_json::{json, Value};

/// `info.local` of the bootstrap and of BOOT: the open files, and whether a server is configured.
pub(crate) fn local_info(sh: &Shared) -> Value {
    let files: Vec<Value> = sh
        .files()
        .iter()
        .map(|f| {
            json!({
                "key": f.key,
                "name": f.name,
                "path": f.path.to_string_lossy(),
                "root": f.root,
                "missing": f.engine.is_none(),
            })
        })
        .collect();
    json!({ "files": files, "server": sh.configured().is_some() })
}

/// The `info` of a bootstrap built without a server (what `server.py` would answer, minus the server features).
pub(crate) fn local_only_info(sh: &Shared) -> Value {
    json!({
        "version": env!("CARGO_PKG_VERSION"),
        "title": "Carnet",
        "base": "",
        "protected": false,
        "lang": "",
        "theme": "",
        "max_upload_mb": 512,
        "ai": { "enabled": false, "name": "AI", "models": [] },
        "grammar": false,
        "offline": false,
        "local": local_info(sh),
    })
}

/// BOOT as `server.py` builds it, for the bundle served without a server.
fn local_boot(sh: &Shared) -> Value {
    json!({
        "base": "",
        "protected": false,
        "loggedIn": true,
        "version": env!("CARGO_PKG_VERSION"),
        "title": "Carnet",
        "lang": "",
        "theme": "",
        "maxUploadMb": 512,
        "ai": { "enabled": false, "name": "AI", "models": [] },
        "grammar": false,
        "offline": false,
        "share": false,
        "ownerName": "",
        "info": { "local": local_info(sh) },
    })
}

/// The `window.CARNET = {...}` object of a page: its JSON value and the byte range it occupies.
fn find_boot(html: &str) -> Option<(usize, usize, Value)> {
    const MARK: &str = "window.CARNET = ";
    let start = html.find(MARK)? + MARK.len();
    let mut it = serde_json::Deserializer::from_str(&html[start..]).into_iter::<Value>();
    let v = it.next()?.ok()?;
    let end = start + it.byte_offset();
    if !v.is_object() {
        return None;
    }
    Some((start, end, v))
}

fn boot_json(v: &Value) -> String {
    v.to_string().replace('<', "\\u003c")
}

/// The server's page, with the front's BOOT: base at the front's root, `info.local` added.
pub(crate) fn server_page(sh: &Shared, html: &[u8]) -> Vec<u8> {
    let Ok(text) = std::str::from_utf8(html) else {
        return html.to_vec();
    };
    let Some((start, end, mut boot)) = find_boot(text) else {
        return html.to_vec();
    };
    boot["base"] = json!("");
    boot["offline"] = json!(false);
    boot["info"] = json!({ "local": local_info(sh) });
    let mut out = String::with_capacity(text.len() + 256);
    out.push_str(&text[..start]);
    out.push_str(&boot_json(&boot));
    out.push_str(&text[end..]);
    // the server's own base element points at the server's path: the front serves the app at its root
    let out = replace_base(&out);
    out.into_bytes()
}

fn replace_base(html: &str) -> String {
    const MARK: &str = "<base href=\"";
    match html.find(MARK) {
        Some(i) => {
            let from = i + MARK.len();
            match html[from..].find('"') {
                Some(j) => format!("{}/{}", &html[..from], &html[from + j..]),
                None => html.to_string(),
            }
        }
        None => html.to_string(),
    }
}

fn nonce() -> String {
    let mut raw = [0u8; 18];
    let _ = getrandom::fill(&mut raw);
    raw.iter().map(|b| format!("{b:02x}")).collect()
}

/// The bundle's index.html without a server. `None` when no bundle is installed.
pub(crate) fn local_index(sh: &Shared) -> Option<Reply> {
    let dir = sh.static_dir.as_ref()?;
    let raw = std::fs::read_to_string(dir.join("index.html")).ok()?;
    let boot = boot_json(&local_boot(sh));
    let n = nonce();
    let html = raw
        .replace("<!--BASE-->", "<base href=\"/\">")
        .replace("{{TITLE}}", "Carnet")
        .replace("{{BOOT}}", &boot)
        .replace("<!--EXTRA_HEAD-->", "")
        .replace("<!--EXTRA_BODY-->", "")
        .replace("<script", &format!("<script nonce=\"{n}\""));
    let csp = format!(
        "script-src 'self' 'nonce-{n}' 'wasm-unsafe-eval'; frame-ancestors 'self'; object-src 'none'; base-uri 'self'; form-action 'self'"
    );
    Some(Reply {
        status: 200,
        headers: vec![
            ("Content-Type".into(), "text/html; charset=utf-8".into()),
            ("Cache-Control".into(), "no-cache".into()),
            ("Content-Security-Policy".into(), csp),
        ],
        body: Body::Bytes(html.into_bytes()),
    })
}

/// Static files of the bundle (no server): `/assets/...`, icons, manifest. Paths are confined to the bundle.
pub(crate) fn local_static(sh: &Shared, path: &str) -> Option<Reply> {
    let dir = sh.static_dir.as_ref()?.canonicalize().ok()?;
    let rel = path.trim_start_matches('/');
    // index.html is a template: the page is rendered by `local_index`, never served raw
    if rel.is_empty() || rel == "index.html" || rel.contains("..") {
        return None;
    }
    let f = dir.join(rel).canonicalize().ok()?;
    if !f.starts_with(&dir) || !f.is_file() {
        return None;
    }
    let body = std::fs::read(&f).ok()?;
    let ctype = static_mime(rel);
    let cache = if rel.starts_with("assets/") { "public, max-age=31536000, immutable" } else { "no-cache" };
    Some(Reply {
        status: 200,
        headers: vec![
            ("Content-Type".into(), ctype.to_string()),
            ("Cache-Control".into(), cache.into()),
        ],
        body: Body::Bytes(body),
    })
}

/// Content types of the bundle's files: module scripts need a JavaScript type, as the server sends them.
fn static_mime(rel: &str) -> &'static str {
    match rel.rsplit('.').next().unwrap_or("") {
        "js" | "mjs" => "text/javascript; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "html" => "text/html; charset=utf-8",
        "svg" => "image/svg+xml; charset=utf-8",
        "json" => "application/json; charset=utf-8",
        "webmanifest" => "application/manifest+json",
        "wasm" => "application/wasm",
        other => crate::util::guess_mime(other).unwrap_or("application/octet-stream"),
    }
}

/// The web app manifest. It holds no data of the notes, so the browser can fetch it without the session cookie.
pub(crate) fn manifest() -> Reply {
    let m = json!({
        "name": "Carnet",
        "short_name": "Carnet",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#191919",
        "theme_color": "#191919",
        "icons": [{ "src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable" }],
    });
    Reply {
        status: 200,
        headers: vec![
            ("Content-Type".into(), "application/manifest+json".into()),
            ("Cache-Control".into(), "no-cache".into()),
        ],
        body: Body::Bytes(m.to_string().into_bytes()),
    }
}

pub(crate) fn no_bundle() -> Reply {
    Reply {
        status: 503,
        headers: vec![("Content-Type".into(), "text/html; charset=utf-8".into())],
        body: Body::Bytes(
            b"<h1>Carnet: the web app is not built</h1><p>Run <code>cd web && npm ci && npm run build</code>.</p>"
                .to_vec(),
        ),
    }
}
