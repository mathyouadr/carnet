//! Pure logic of the Carnet desktop app: no webview, no network, no files.
//!
//! * [`normalize`] turns whatever the user typed into the base address of a
//!   Carnet server (`http://host:port[/sub/path]`, no trailing slash).
//! * [`classify`] decides what happens when the Carnet page tries to go
//!   somewhere: stay in the window, open the system browser, open the app
//!   settings, or nothing.

pub mod discover;

use url::Url;

/// Address the Carnet page navigates to when the user presses Ctrl+, (the
/// injected script sets `location.href` to it). `.invalid` can never resolve.
pub const SETTINGS_URL: &str = "https://settings.carnet.invalid/";

/// Why an address typed by the user was refused.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum InputError {
    Empty,
    Invalid,
    /// Only `http` and `https` servers make sense.
    Scheme,
}

impl InputError {
    pub fn code(self) -> &'static str {
        match self {
            InputError::Empty => "empty",
            InputError::Invalid => "invalid",
            InputError::Scheme => "scheme",
        }
    }
}

/// Turn user input into the base URL of a Carnet server.
///
/// Accepts `192.168.1.10:8044`, `notes.example.org`, a full URL, or a page
/// link copied from the browser (`…/notes/p/abc123`): the page part, query,
/// fragment and a trailing `/healthz` are dropped. A missing scheme means
/// `http` for an IP address, `localhost` or a host with a port, `https`
/// otherwise.
pub fn normalize(input: &str) -> Result<Url, InputError> {
    let raw = input.trim();
    if raw.is_empty() {
        return Err(InputError::Empty);
    }
    let with_scheme = if raw.contains("://") {
        raw.to_string()
    } else {
        let host = raw.split(['/', '?', '#']).next().unwrap_or("");
        let plain = is_local_or_ip(host) || host.contains(':');
        format!("{}://{}", if plain { "http" } else { "https" }, raw)
    };
    let mut url = Url::parse(&with_scheme).map_err(|_| InputError::Invalid)?;
    if url.scheme() != "http" && url.scheme() != "https" {
        return Err(InputError::Scheme);
    }
    if url.host_str().is_none_or(str::is_empty) {
        return Err(InputError::Invalid);
    }
    url.set_query(None);
    url.set_fragment(None);
    let _ = url.set_username("");
    let _ = url.set_password(None);

    let mut path = url.path().trim_end_matches('/').to_string();
    // Only the final `/p/<id>` of a copied page link is cut: a `/p/` earlier in the path belongs to the base.
    if let Some(i) = path.rfind("/p/") {
        if !path[i + 3..].contains('/') {
            path.truncate(i);
        }
    } else if path.ends_with("/p") {
        path.truncate(path.len() - 2);
    }
    for tail in ["/healthz", "/index.html"] {
        if let Some(rest) = path.strip_suffix(tail) {
            path = rest.to_string();
        }
    }
    url.set_path(&path);
    Ok(url)
}

fn is_local_or_ip(host_port: &str) -> bool {
    if host_port.starts_with('[') {
        return true; // IPv6 literal
    }
    let host = host_port.split(':').next().unwrap_or("");
    host == "localhost"
        || host.ends_with(".local")
        || host.ends_with(".lan")
        || host.parse::<std::net::Ipv4Addr>().is_ok()
}

/// Base URL as text, without the trailing slash `Url` adds to an empty path.
pub fn display(base: &Url) -> String {
    base.as_str().trim_end_matches('/').to_string()
}

/// `<base>/healthz`, which answers `{"ok":true,"version":"…"}` on Carnet.
pub fn health_url(base: &Url) -> Url {
    let mut u = base.clone();
    let p = format!("{}/healthz", base.path().trim_end_matches('/'));
    u.set_path(&p);
    u
}

/// True when a `/healthz` body is a JSON object with `"ok": true` (read as JSON, not searched as text, so a string
/// that merely contains the words does not pass). Returns its `version` (empty when absent).
pub fn parse_health(body: &str) -> Option<String> {
    let v: serde_json::Value = serde_json::from_str(body.trim()).ok()?;
    if v.get("ok") != Some(&serde_json::Value::Bool(true)) {
        return None;
    }
    Some(v.get("version").and_then(|x| x.as_str()).unwrap_or("").to_string())
}

/// What to do with a navigation started by the page.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Nav {
    /// Load it in the window (Carnet itself, the start screen, about:blank…).
    Stay,
    /// Hand it to the system (browser, mail client).
    External,
    /// Show the app settings instead.
    Settings,
    /// Ignore it.
    Block,
}

/// Classify a navigation of the main window.
///
/// `server` is the configured Carnet base, `shell` the origin of the
/// bundled start screen (`http://tauri.localhost` on Windows).
pub fn classify(target: &Url, server: Option<&Url>, shell: &Url) -> Nav {
    if target.as_str() == SETTINGS_URL {
        return Nav::Settings;
    }
    match target.scheme() {
        "about" => return Nav::Stay,
        // data: and blob: pages can carry script of any origin and the app loads none: refused
        "data" | "blob" => return Nav::Block,
        "tauri" | "asset" => return Nav::Stay,
        "mailto" | "tel" => return Nav::External,
        "http" | "https" => {}
        _ => return Nav::Block,
    }
    if same_origin(target, shell)
        || target.host_str() == Some("tauri.localhost")
        || server.is_some_and(|s| same_origin(target, s)) {
        Nav::Stay
    } else {
        Nav::External
    }
}

pub fn same_origin(a: &Url, b: &Url) -> bool {
    a.scheme() == b.scheme()
        && a.host_str() == b.host_str()
        && a.port_or_known_default() == b.port_or_known_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn n(s: &str) -> String {
        display(&normalize(s).unwrap())
    }

    #[test]
    fn the_start_screen_always_stays_in_the_window() {
        let shell = Url::parse("about:blank").unwrap();
        let t = Url::parse("http://tauri.localhost/index.html").unwrap();
        assert_eq!(classify(&t, None, &shell), Nav::Stay);
        let t = Url::parse("https://tauri.localhost/").unwrap();
        assert_eq!(classify(&t, None, &shell), Nav::Stay);
    }

    #[test]
    fn normalize_adds_a_sensible_scheme() {
        assert_eq!(n("192.168.1.10:8044"), "http://192.168.1.10:8044");
        assert_eq!(n("192.168.1.10"), "http://192.168.1.10");
        assert_eq!(n("localhost:8044/notes"), "http://localhost:8044/notes");
        assert_eq!(n("nas.local"), "http://nas.local");
        assert_eq!(n("notes.example.org"), "https://notes.example.org");
        assert_eq!(n("notes.example.org:8080"), "http://notes.example.org:8080");
        assert_eq!(n("[::1]:8044"), "http://[::1]:8044");
    }

    #[test]
    fn normalize_keeps_an_explicit_scheme_and_sub_path() {
        assert_eq!(n("https://x.org/notes/"), "https://x.org/notes");
        assert_eq!(
            n("  http://10.0.0.2:8042/notes  "),
            "http://10.0.0.2:8042/notes"
        );
    }

    #[test]
    fn normalize_strips_page_links_and_noise() {
        assert_eq!(
            n("http://10.0.0.2:8042/notes/p/abc123"),
            "http://10.0.0.2:8042/notes"
        );
        assert_eq!(
            n("http://10.0.0.2:8044/p/abc?x=1#b2"),
            "http://10.0.0.2:8044"
        );
        assert_eq!(n("https://x.org/notes/healthz"), "https://x.org/notes");
        assert_eq!(n("https://me:secret@x.org/"), "https://x.org");
    }

    #[test]
    fn normalize_cuts_only_the_final_page_link() {
        assert_eq!(
            n("http://10.0.0.2:8042/p/notes/p/abc123"),
            "http://10.0.0.2:8042/p/notes"
        );
        assert_eq!(n("http://10.0.0.2:8042/p/a/b"), "http://10.0.0.2:8042/p/a/b");
        assert_eq!(n("http://10.0.0.2:8042/notes/p"), "http://10.0.0.2:8042/notes");
    }

    #[test]
    fn normalize_refuses_garbage() {
        assert_eq!(normalize("   "), Err(InputError::Empty));
        assert_eq!(normalize("ftp://x.org"), Err(InputError::Scheme));
        assert_eq!(normalize("file:///etc/passwd"), Err(InputError::Scheme));
        assert_eq!(normalize("http://"), Err(InputError::Invalid));
        assert_eq!(normalize("http://exa mple.org"), Err(InputError::Invalid));
    }

    #[test]
    fn health_url_follows_the_sub_path() {
        assert_eq!(
            health_url(&normalize("x.org/notes").unwrap()).as_str(),
            "https://x.org/notes/healthz"
        );
        assert_eq!(
            health_url(&normalize("10.0.0.2:8044").unwrap()).as_str(),
            "http://10.0.0.2:8044/healthz"
        );
    }

    #[test]
    fn parse_health_recognises_carnet() {
        assert_eq!(
            parse_health(r#"{"ok":true,"version":"1.0.0"}"#),
            Some("1.0.0".into())
        );
        assert_eq!(parse_health(r#"{ "ok": true }"#), Some(String::new()));
        assert_eq!(parse_health("<html>ok</html>"), None);
        assert_eq!(parse_health(r#"{"ok":false}"#), None);
        // the words inside a string do not count
        assert_eq!(parse_health(r#"{"msg":"\"ok\":true"}"#), None);
        assert_eq!(parse_health(r#""ok":true"#), None);
        assert_eq!(parse_health(r#"{"ok":true,"version":5}"#), Some(String::new()));
    }

    #[test]
    fn classify_navigation() {
        let server = normalize("http://10.0.0.2:8042/notes").unwrap();
        let shell = Url::parse("http://tauri.localhost/").unwrap();
        let c = |s: &str| classify(&Url::parse(s).unwrap(), Some(&server), &shell);
        assert_eq!(c("http://10.0.0.2:8042/notes/p/x"), Nav::Stay);
        assert_eq!(c("http://10.0.0.2:8042/files/a.pdf"), Nav::Stay);
        assert_eq!(c("http://tauri.localhost/index.html#settings"), Nav::Stay);
        assert_eq!(c("about:blank"), Nav::Stay);
        assert_eq!(c("https://github.com/x"), Nav::External);
        assert_eq!(c("http://10.0.0.2:9999/"), Nav::External);
        assert_eq!(c("https://10.0.0.2:8042/notes"), Nav::External);
        assert_eq!(c("mailto:a@b.c"), Nav::External);
        assert_eq!(c(SETTINGS_URL), Nav::Settings);
        assert_eq!(c("javascript:alert(1)"), Nav::Block);
        assert_eq!(c("file:///C:/Windows"), Nav::Block);
        assert_eq!(c("data:text/html,<script>alert(1)</script>"), Nav::Block);
        assert_eq!(c("blob:http://10.0.0.2:8042/0c1f"), Nav::Block);
        assert_eq!(c("ms-settings:privacy"), Nav::Block);
    }

    #[test]
    fn classify_without_a_server_sends_everything_out() {
        let shell = Url::parse("http://tauri.localhost/").unwrap();
        let t = Url::parse("http://10.0.0.2:8042/").unwrap();
        assert_eq!(classify(&t, None, &shell), Nav::External);
    }
}
