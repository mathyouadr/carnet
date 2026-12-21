//! Helpers that mirror the Python server's conventions: ids, timestamps, `str()` / truthiness,
//! `json.dumps` text (used for stored values, so that lengths match), URL quoting and Range parsing.

use serde_json::{Map, Number, Value};
use std::time::{SystemTime, UNIX_EPOCH};

const ALPHABET: &[u8] = b"abcdefghijklmnopqrstuvwxyz0123456789";

/// A random id of `n` chars from `[a-z0-9]` (like `store.new_id`).
pub fn new_id(n: usize) -> String {
    let mut out = String::with_capacity(n);
    let mut buf = [0u8; 64];
    while out.len() < n {
        getrandom::fill(&mut buf).expect("system random source");
        for &b in buf.iter() {
            if out.len() == n {
                break;
            }
            // 252 = 36 * 7: rejection keeps the draw unbiased
            if b < 252 {
                out.push(ALPHABET[(b % 36) as usize] as char);
            }
        }
    }
    out
}

/// `2026-12-21T10:00:00.123Z`, the server's `now()`.
pub fn now() -> String {
    let d = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    format_ts(d.as_secs() as i64, d.subsec_millis())
}

/// Seconds since the epoch as a float (for the versions window).
pub fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}

pub fn format_ts(secs: i64, ms: u32) -> String {
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let (y, m, d) = civil_from_days(days);
    format!(
        "{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}.{ms:03}Z",
        rem / 3600,
        rem % 3600 / 60,
        rem % 60
    )
}

/// Epoch seconds of a stored timestamp (its first 19 chars, like `_parse_ts`).
pub fn parse_ts_secs(s: &str) -> Option<i64> {
    let b = s.get(..19)?;
    let y: i64 = b.get(0..4)?.parse().ok()?;
    let m: u32 = b.get(5..7)?.parse().ok()?;
    let d: u32 = b.get(8..10)?.parse().ok()?;
    let hh: i64 = b.get(11..13)?.parse().ok()?;
    let mm: i64 = b.get(14..16)?.parse().ok()?;
    let ss: i64 = b.get(17..19)?.parse().ok()?;
    Some(days_from_civil(y, m, d) * 86_400 + hh * 3600 + mm * 60 + ss)
}

fn days_from_civil(y: i64, m: u32, d: u32) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let m = m as i64;
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d as i64 - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = (if mp < 10 { mp + 3 } else { mp - 9 }) as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

/// Python truthiness of an optional JSON value.
pub fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().is_some_and(|f| f != 0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

/// Python `str(v)` for a JSON value.
pub fn py_str(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Number(n) => n.to_string(),
        Value::String(s) => s.clone(),
        other => py_dumps(other),
    }
}

/// Python `str(v or "")[:max]` (max counts code points, like Python slicing).
pub fn str_or(v: Option<&Value>, max: usize) -> String {
    match v {
        Some(x) if truthy(Some(x)) => py_str(x).chars().take(max).collect(),
        _ => String::new(),
    }
}

/// Python `json.dumps(v)` (default: ensure_ascii, ", " and ": " separators). Stored text uses this form so that
/// `versions.words` (= len(content) // 6) matches the server.
pub fn py_dumps(v: &Value) -> String {
    let mut s = String::new();
    write_py(v, &mut s);
    s
}

fn write_py(v: &Value, out: &mut String) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => out.push_str(&n.to_string()),
        Value::String(s) => write_py_str(s, out),
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                write_py(x, out);
            }
            out.push(']');
        }
        Value::Object(o) => {
            out.push('{');
            for (i, (k, x)) in o.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                write_py_str(k, out);
                out.push_str(": ");
                write_py(x, out);
            }
            out.push('}');
        }
    }
}

fn write_py_str(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ' '..='~' => out.push(c),
            _ => {
                let mut buf = [0u16; 2];
                for u in c.encode_utf16(&mut buf) {
                    out.push_str(&format!("\\u{:04x}", u));
                }
            }
        }
    }
    out.push('"');
}

/// A JSON number from an f64 (`Value::Null` for NaN, which JSON cannot hold).
pub fn fnum(x: f64) -> Value {
    Number::from_f64(x)
        .map(Value::Number)
        .unwrap_or(Value::Null)
}

/// Python `int(v)` for JSON values (bool is an int too).
pub fn py_int(v: &Value) -> Option<i64> {
    match v {
        Value::Bool(b) => Some(*b as i64),
        Value::Number(n) => n.as_i64().or_else(|| n.as_f64().map(|f| f.trunc() as i64)),
        Value::String(s) => s.trim().parse().ok(),
        _ => None,
    }
}

/// A `Value::Object` or an empty map when `v` is not one (like `_loads(text, {})`).
pub fn obj_of(v: Value) -> Map<String, Value> {
    match v {
        Value::Object(m) => m,
        _ => Map::new(),
    }
}

/// `urllib.parse.parse_qs` (blank values dropped, `+` is a space), as (key, value) pairs.
pub fn parse_query(raw: &str) -> Vec<(String, String)> {
    raw.split('&')
        .filter_map(|part| {
            let (k, v) = part.split_once('=')?;
            if v.is_empty() {
                return None;
            }
            Some((unquote(&k.replace('+', " ")), unquote(&v.replace('+', " "))))
        })
        .filter(|(_, v)| !v.is_empty())
        .collect()
}

/// `urllib.parse.unquote`.
pub fn unquote(s: &str) -> String {
    fn hex(b: u8) -> Option<u8> {
        match b {
            b'0'..=b'9' => Some(b - b'0'),
            b'a'..=b'f' => Some(b - b'a' + 10),
            b'A'..=b'F' => Some(b - b'A' + 10),
            _ => None,
        }
    }
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' && i + 2 < b.len() {
            if let (Some(h), Some(l)) = (hex(b[i + 1]), hex(b[i + 2])) {
                out.push(h * 16 + l);
                i += 3;
                continue;
            }
        }
        out.push(b[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// `urllib.parse.quote(s)` with the default `safe="/"`.
pub fn quote(s: &str) -> String {
    let mut out = String::new();
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || b"_.-~/".contains(&b) {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{:02X}", b));
        }
    }
    out
}

/// The part of a `Content-Disposition`/`Content-Range` decision: one byte range, or the 416 / whole-file cases.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ByteRange {
    Whole,
    Unsatisfiable,
    Part(u64, u64),
}

/// `server.parse_range`: one inclusive byte range of a Range header.
pub fn parse_range(header: &str, size: u64) -> ByteRange {
    fn digits(s: &str) -> bool {
        !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())
    }
    fn num(s: &str) -> u64 {
        s.bytes().fold(0u64, |n, b| {
            n.saturating_mul(10).saturating_add((b - b'0') as u64)
        })
    }
    if !header.starts_with("bytes=") || header.contains(',') {
        return ByteRange::Whole;
    }
    let (a, dash, b) = {
        let rest = header[6..].trim();
        match rest.split_once('-') {
            Some((a, b)) => (a, true, b),
            None => (rest, false, ""),
        }
    };
    if !dash
        || (!a.is_empty() && !digits(a))
        || (!b.is_empty() && !digits(b))
        || (a.is_empty() && b.is_empty())
    {
        return ByteRange::Whole;
    }
    if size == 0 {
        return ByteRange::Unsatisfiable;
    }
    if a.is_empty() {
        let n = num(b);
        return if n > 0 {
            ByteRange::Part(size.saturating_sub(n), size - 1)
        } else {
            ByteRange::Unsatisfiable
        };
    }
    let start = num(a);
    if start >= size {
        return ByteRange::Unsatisfiable;
    }
    let end = if b.is_empty() {
        size - 1
    } else {
        num(b).min(size - 1)
    };
    if end >= start {
        ByteRange::Part(start, end)
    } else {
        ByteRange::Whole
    }
}

/// `mimetypes.guess_type` for the usual uploads (the server uses the system table; this is the subset we need).
pub fn guess_mime(name: &str) -> Option<&'static str> {
    let ext = name.rsplit_once('.')?.1.to_ascii_lowercase();
    Some(match ext.as_str() {
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "gif" => "image/gif",
        "webp" => "image/webp",
        "avif" => "image/avif",
        "bmp" => "image/bmp",
        "svg" => "image/svg+xml",
        "pdf" => "application/pdf",
        "mp4" => "video/mp4",
        "webm" => "video/webm",
        "mp3" => "audio/mpeg",
        "wav" => "audio/x-wav",
        "flac" => "audio/flac",
        "txt" => "text/plain",
        "html" | "htm" => "text/html",
        "json" => "application/json",
        "csv" => "text/csv",
        "zip" => "application/zip",
        _ => return None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ids_are_12_chars_from_the_alphabet() {
        let id = new_id(12);
        assert_eq!(id.len(), 12);
        assert!(id.bytes().all(|b| ALPHABET.contains(&b)));
    }

    #[test]
    fn timestamps_round_trip() {
        let s = format_ts(1_798_000_000, 42);
        assert_eq!(s.len(), 24);
        assert_eq!(parse_ts_secs(&s), Some(1_798_000_000));
        assert_eq!(format_ts(0, 0), "1970-01-01T00:00:00.000Z");
    }

    #[test]
    fn py_json_matches_python_defaults() {
        let v: Value = serde_json::from_str(r#"{"a":[1,"é\n",true,null,2.5],"b":{}}"#).unwrap();
        assert_eq!(
            py_dumps(&v),
            r#"{"a": [1, "\u00e9\n", true, null, 2.5], "b": {}}"#
        );
    }

    #[test]
    fn query_and_quoting() {
        assert_eq!(
            parse_query("a=1&b=&c=x+y%21&d"),
            vec![("a".into(), "1".into()), ("c".into(), "x y!".into())]
        );
        assert_eq!(quote("my file é.png"), "my%20file%20%C3%A9.png");
    }

    #[test]
    fn ranges_follow_the_server() {
        assert_eq!(parse_range("bytes=0-9", 100), ByteRange::Part(0, 9));
        assert_eq!(parse_range("bytes=90-", 100), ByteRange::Part(90, 99));
        assert_eq!(parse_range("bytes=-10", 100), ByteRange::Part(90, 99));
        assert_eq!(parse_range("bytes=100-", 100), ByteRange::Unsatisfiable);
        assert_eq!(parse_range("bytes=0-1,4-5", 100), ByteRange::Whole);
        assert_eq!(parse_range("bytes=5-2", 100), ByteRange::Whole);
        assert_eq!(parse_range("bytes=0-0", 0), ByteRange::Unsatisfiable);
    }

    #[test]
    fn python_truthiness() {
        assert!(!truthy(Some(&Value::String(String::new()))));
        assert!(!truthy(Some(&Value::from(0))));
        assert!(truthy(Some(&Value::from(3))));
        assert_eq!(str_or(Some(&Value::Null), 5), "");
        assert_eq!(str_or(Some(&Value::from("abcdef")), 3), "abc");
    }
}
