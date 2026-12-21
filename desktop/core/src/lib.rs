//! Pure logic of the Carnet desktop app: no webview, no network, no files.
//!
//! * [`normalize`] turns whatever the user typed into the base address of a
//!   Carnet server (`http://host:port[/sub/path]`, no trailing slash).
//! * [`classify`] decides what happens when the Carnet page tries to go
//!   somewhere: stay in the window, open the system browser, open the app
//!   settings, or nothing.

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
    if let Some(i) = path
        .find("/p/")
        .or_else(|| path.ends_with("/p").then(|| path.len() - 2))
    {
        path.truncate(i);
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

/// True when a `/healthz` body comes from Carnet. Returns its version.
pub fn parse_health(body: &str) -> Option<String> {
    let compact: String = body.chars().filter(|c| !c.is_whitespace()).collect();
    if !compact.contains("\"ok\":true") {
        return None;
    }
    let version = compact
        .split("\"version\":\"")
        .nth(1)
        .and_then(|rest| rest.split('"').next())
        .unwrap_or("")
        .to_string();
    Some(version)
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
/// The window only ever shows two origins: the bundled start screen
/// (`shell`, `http://tauri.localhost` on Windows) and the local front
/// (`front`, `http://127.0.0.1:<port>/`), which serves the Carnet page
/// whether or not a server is configured. The Carnet server itself is never
/// loaded in the window, so any other web address goes to the browser.
pub fn classify(target: &Url, front: &Url, shell: &Url) -> Nav {
    if target.as_str() == SETTINGS_URL {
        return Nav::Settings;
    }
    match target.scheme() {
        "about" | "data" | "blob" => return Nav::Stay,
        "tauri" | "asset" => return Nav::Stay,
        "mailto" | "tel" => return Nav::External,
        "http" | "https" => {}
        _ => return Nav::Block,
    }
    if same_origin(target, shell)
        || target.host_str() == Some("tauri.localhost")
        || same_origin(target, front) {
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
        let shell = Url::parse("tauri://localhost/").unwrap();
        let front = Url::parse("http://127.0.0.1:52001/").unwrap();
        let t = Url::parse("http://tauri.localhost/index.html").unwrap();
        assert_eq!(classify(&t, &front, &shell), Nav::Stay);
        let t = Url::parse("https://tauri.localhost/").unwrap();
        assert_eq!(classify(&t, &front, &shell), Nav::Stay);
        let t = Url::parse("tauri://localhost/index.html").unwrap();
        assert_eq!(classify(&t, &front, &shell), Nav::Stay);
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
    }

    #[test]
    fn classify_navigation() {
        let front = Url::parse("http://127.0.0.1:52001/").unwrap();
        let shell = Url::parse("http://tauri.localhost/").unwrap();
        let c = |s: &str| classify(&Url::parse(s).unwrap(), &front, &shell);
        assert_eq!(c("http://127.0.0.1:52001/p/abc123def456"), Nav::Stay);
        assert_eq!(c("http://127.0.0.1:52001/files/a.pdf"), Nav::Stay);
        assert_eq!(c("http://tauri.localhost/index.html#settings"), Nav::Stay);
        assert_eq!(c("about:blank"), Nav::Stay);
        assert_eq!(c("https://github.com/x"), Nav::External);
        assert_eq!(c("mailto:a@b.c"), Nav::External);
        assert_eq!(c(SETTINGS_URL), Nav::Settings);
        assert_eq!(c("javascript:alert(1)"), Nav::Block);
        assert_eq!(c("file:///C:/Windows"), Nav::Block);
        assert_eq!(c("ms-settings:privacy"), Nav::Block);
    }

    #[test]
    fn the_server_is_not_loaded_in_the_window() {
        // A server link (page of a Carnet server) opens in the browser, never in the window.
        let front = Url::parse("http://127.0.0.1:52001/").unwrap();
        let shell = Url::parse("http://tauri.localhost/").unwrap();
        let c = |s: &str| classify(&Url::parse(s).unwrap(), &front, &shell);
        assert_eq!(c("http://10.0.0.2:8042/notes/p/x"), Nav::External);
        assert_eq!(c("https://notes.example.org/"), Nav::External);
        // Same host, other port: not the front.
        assert_eq!(c("http://127.0.0.1:52002/"), Nav::External);
        // Another scheme on the front's host is not the front either.
        assert_eq!(c("https://127.0.0.1:52001/"), Nav::External);
    }
}
