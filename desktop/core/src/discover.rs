//! Look for Carnet servers on the local network (only when the user asks).
//!
//! The /24 of each private IPv4 address of this machine, on a few usual ports,
//! over plain `http`: a TCP connect first, then two GETs on the hosts that
//! answered. A server counts when `/healthz` and `/manifest.webmanifest` both
//! look like Carnet.

use std::{
    collections::BTreeSet,
    net::{IpAddr, Ipv4Addr, SocketAddr, TcpStream, UdpSocket},
    sync::{
        atomic::{AtomicUsize, Ordering},
        Mutex,
    },
    time::Duration,
};

use url::Url;

/// Carnet's default port, the next one down the usual self-hosted range, and plain web ports.
pub const PORTS: [u16; 4] = [8044, 8042, 8080, 80];
/// Where a server may live: at the root, or behind a reverse proxy under `/notes`.
const PATHS: [&str; 2] = ["", "/notes"];
const CONNECT: Duration = Duration::from_millis(400);
const ANSWER: Duration = Duration::from_secs(2);
const THREADS: usize = 64;

/// The private IPv4 addresses this machine uses to reach each private range.
/// A UDP `connect` only picks a route: nothing is sent.
pub fn local_addresses() -> Vec<Ipv4Addr> {
    let mut found = BTreeSet::new();
    for target in ["192.168.255.254:9", "10.255.255.254:9", "172.31.255.254:9", "192.0.2.1:9"] {
        let Ok(socket) = UdpSocket::bind("0.0.0.0:0") else { continue };
        if socket.connect(target).is_err() {
            continue;
        }
        if let Ok(IpAddr::V4(ip)) = socket.local_addr().map(|a| a.ip()) {
            if ip.is_private() {
                found.insert(ip);
            }
        }
    }
    found.into_iter().collect()
}

/// This machine, then every host of the /24 around each local address.
pub fn hosts(local: &[Ipv4Addr]) -> Vec<Ipv4Addr> {
    let mut seen = BTreeSet::new();
    let mut out = vec![Ipv4Addr::LOCALHOST];
    for ip in local.iter().filter(|ip| ip.is_private()) {
        let [a, b, c, _] = ip.octets();
        if seen.insert([a, b, c]) {
            out.extend((1..=254).map(|d| Ipv4Addr::new(a, b, c, d)));
        }
    }
    out
}

/// The base path announced by a Carnet manifest (`""` or `/notes`), `None` if the manifest isn't Carnet's.
pub fn manifest_base(body: &str) -> Option<String> {
    let v: serde_json::Value = serde_json::from_str(body).ok()?;
    let base = v.get("start_url")?.as_str()?.strip_suffix('/')?;
    let icon = v.get("icons")?.get(0)?.get("src")?.as_str()?;
    let plain = base.is_empty() || (base.starts_with('/') && !base.starts_with("//"));
    (plain && v.get("scope") == v.get("start_url") && icon == format!("{base}/icon.svg")).then(|| base.to_string())
}

fn get(agent: &ureq::Agent, url: &str) -> Option<String> {
    let mut res = agent.get(url).call().ok()?;
    if res.status() != 200 {
        return None;
    }
    res.body_mut().with_config().limit(64 * 1024).read_to_string().ok()
}

fn probe(agent: &ureq::Agent, addr: SocketAddr) -> Option<String> {
    TcpStream::connect_timeout(&addr, CONNECT).ok()?;
    PATHS.iter().find_map(|path| {
        let at = format!("http://{addr}{path}");
        crate::parse_health(&get(agent, &format!("{at}/healthz"))?).filter(|v| !v.is_empty())?;
        let base = manifest_base(&get(agent, &format!("{at}/manifest.webmanifest"))?)?;
        Some(crate::display(&Url::parse(&format!("http://{addr}{base}")).ok()?))
    })
}

/// Probe every host on every port; returns the base addresses of the Carnet servers, sorted by host.
pub fn scan(hosts: &[Ipv4Addr], ports: &[u16]) -> Vec<String> {
    let targets: Vec<SocketAddr> = hosts
        .iter()
        .flat_map(|h| ports.iter().map(|p| SocketAddr::from((*h, *p))))
        .collect();
    let agent: ureq::Agent = ureq::Agent::config_builder()
        .timeout_global(Some(ANSWER))
        .max_redirects(0)
        .http_status_as_error(false)
        .proxy(None)
        .build()
        .into();
    let next = AtomicUsize::new(0);
    let found = Mutex::new(Vec::new());
    std::thread::scope(|scope| {
        for _ in 0..THREADS.min(targets.len()) {
            scope.spawn(|| {
                while let Some(&addr) = targets.get(next.fetch_add(1, Ordering::Relaxed)) {
                    if let Some(server) = probe(&agent, addr) {
                        found.lock().unwrap().push((addr, server));
                    }
                }
            });
        }
    });
    let mut found = found.into_inner().unwrap();
    found.sort();
    // This machine also answers on its LAN address: list it once, under that one.
    let own = local_addresses();
    let lan: Vec<u16> = found
        .iter()
        .filter(|(a, _)| matches!(a.ip(), IpAddr::V4(ip) if own.contains(&ip)))
        .map(|(a, _)| a.port())
        .collect();
    found.retain(|(a, _)| !(a.ip().is_loopback() && lan.contains(&a.port())));
    found.into_iter().map(|(_, s)| s).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        io::{Read, Write},
        net::TcpListener,
    };

    fn serve(manifest: &'static str) -> u16 {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(mut stream) = stream else { continue };
                let mut buf = [0u8; 2048];
                let n = stream.read(&mut buf).unwrap_or(0);
                if n == 0 {
                    continue;
                }
                let req = String::from_utf8_lossy(&buf[..n]).into_owned();
                let body = match req.split(' ').nth(1).unwrap_or("") {
                    "/notes/healthz" => r#"{"ok":true,"version":"1.2.0"}"#,
                    "/notes/manifest.webmanifest" => manifest,
                    _ => "",
                };
                let status = if body.is_empty() { "404 Not Found" } else { "200 OK" };
                let _ = write!(stream, "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len());
            }
        });
        port
    }

    const CARNET: &str = r#"{"start_url":"/notes/","scope":"/notes/","icons":[{"src":"/notes/icon.svg"}]}"#;

    #[test]
    fn scan_finds_carnet_and_only_carnet() {
        let carnet = serve(CARNET);
        let other = serve(r#"{"start_url":"/","scope":"/","icons":[{"src":"/logo.png"}]}"#);
        let closed = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
        assert_eq!(
            scan(&[Ipv4Addr::LOCALHOST], &[carnet, other, closed]),
            vec![format!("http://127.0.0.1:{carnet}/notes")]
        );
    }

    #[test]
    fn hosts_cover_each_private_subnet_once() {
        let ips = [Ipv4Addr::new(192, 168, 1, 10), Ipv4Addr::new(192, 168, 1, 7), Ipv4Addr::new(8, 8, 8, 8)];
        let h = hosts(&ips);
        assert_eq!(h.len(), 255);
        assert!(h.contains(&Ipv4Addr::new(192, 168, 1, 254)));
    }

    #[test]
    fn manifest_must_be_carnets() {
        assert_eq!(manifest_base(CARNET), Some("/notes".into()));
        assert_eq!(manifest_base(r#"{"start_url":"/","scope":"/","icons":[{"src":"/icon.svg"}]}"#), Some(String::new()));
        assert_eq!(manifest_base(r#"{"start_url":"//evil.test/","scope":"//evil.test/","icons":[{"src":"//evil.test/icon.svg"}]}"#), None);
        assert_eq!(manifest_base("<html>"), None);
    }
}
