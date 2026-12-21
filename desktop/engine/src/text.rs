//! Plain text of a page, page references and backlink snippets (`markdown.to_text`, `page_refs`, `ref_snippet`).

use serde_json::{json, Map, Value};
use std::collections::BTreeSet;

fn obj(v: Option<&Value>) -> Map<String, Value> {
    match v {
        Some(Value::Object(m)) => m.clone(),
        _ => Map::new(),
    }
}

/// `_plain`: the text of an inline content list.
pub fn plain(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        Value::Array(items) => {
            let mut out = String::new();
            for it in items {
                let Value::Object(o) = it else { continue };
                match o.get("type").and_then(Value::as_str) {
                    Some("text") => out.push_str(&crate::util::py_str(
                        o.get("text").unwrap_or(&Value::String(String::new())),
                    )),
                    Some("link") => out.push_str(&plain(o.get("content").unwrap_or(&Value::Null))),
                    Some("pageMention") => out.push_str(&crate::util::py_str(
                        obj(o.get("props"))
                            .get("title")
                            .unwrap_or(&Value::String(String::new())),
                    )),
                    Some("inlineMath") => out.push_str(&crate::util::py_str(
                        obj(o.get("props"))
                            .get("latex")
                            .unwrap_or(&Value::String(String::new())),
                    )),
                    _ => {}
                }
            }
            out
        }
        _ => String::new(),
    }
}

/// The texts written on an Excalidraw scene (stored as a JSON string), so that search finds them.
fn scene_texts(data: &Value) -> Vec<String> {
    let Value::String(s) = data else {
        return vec![];
    };
    let Ok(Value::Object(scene)) = serde_json::from_str::<Value>(s) else {
        return vec![];
    };
    let Some(Value::Array(els)) = scene.get("elements") else {
        return vec![];
    };
    els.iter()
        .filter_map(|e| {
            let Value::Object(e) = e else { return None };
            let text = e.get("text")?;
            if !crate::util::truthy(Some(text)) || crate::util::truthy(e.get("isDeleted")) {
                return None;
            }
            Some(crate::util::py_str(text))
        })
        .collect()
}

/// `markdown.to_text(blocks)`: the plain text used by search and previews.
pub fn to_text(blocks: &Value) -> String {
    let mut out: Vec<String> = Vec::new();
    walk_text(blocks, &mut out);
    out.join("\n").trim().to_string()
}

fn walk_text(bs: &Value, out: &mut Vec<String>) {
    let Value::Array(bs) = bs else { return };
    for b in bs {
        let Value::Object(b) = b else { continue };
        let typ = b.get("type").and_then(Value::as_str).unwrap_or("");
        let p = obj(b.get("props"));
        match b.get("content") {
            Some(c @ Value::Array(_)) => {
                let s = plain(c);
                if !s.trim().is_empty() {
                    out.push(s);
                }
            }
            Some(Value::Object(c)) => {
                if let Some(Value::Array(rows)) = c.get("rows") {
                    for r in rows {
                        let cells = match r {
                            Value::Object(r) => match r.get("cells") {
                                Some(Value::Array(cells)) => cells.as_slice(),
                                _ => &[],
                            },
                            _ => &[],
                        };
                        let joined: Vec<String> = cells
                            .iter()
                            .map(|cell| match cell {
                                Value::Object(c) => plain(c.get("content").unwrap_or(&Value::Null)),
                                other => plain(other),
                            })
                            .collect();
                        out.push(joined.join(" | "));
                    }
                }
            }
            _ => {}
        }
        if typ == "math" && crate::util::truthy(p.get("latex")) {
            out.push(crate::util::py_str(&p["latex"]));
        }
        if typ == "diagram" && crate::util::truthy(p.get("code")) {
            out.push(crate::util::py_str(&p["code"]));
        }
        if typ == "whiteboard" && crate::util::truthy(p.get("data")) {
            out.extend(scene_texts(&p["data"]));
        }
        if matches!(typ, "image" | "file" | "video" | "audio") {
            let caption = p.get("caption").filter(|v| crate::util::truthy(Some(v)));
            let name = p.get("name").filter(|v| crate::util::truthy(Some(v)));
            if let Some(v) = caption.or(name) {
                out.push(crate::util::py_str(v));
            }
        }
        if let Some(children @ Value::Array(_)) = b.get("children") {
            walk_text(children, out);
        }
    }
}

/// `markdown.page_refs`: ids of pages a page points to (mentions; with `mentions_only` only mentions).
pub fn page_refs(blocks: &Value, mentions_only: bool) -> BTreeSet<String> {
    fn walk(v: &Value, kinds: &[&str], refs: &mut BTreeSet<String>) {
        match v {
            Value::Object(o) => {
                if o.get("type")
                    .and_then(Value::as_str)
                    .is_some_and(|t| kinds.contains(&t))
                {
                    if let Some(Value::String(pid)) = obj(o.get("props")).get("pageId") {
                        if !pid.is_empty() {
                            refs.insert(pid.clone());
                        }
                    }
                }
                for x in o.values() {
                    if matches!(x, Value::Object(_) | Value::Array(_)) {
                        walk(x, kinds, refs);
                    }
                }
            }
            Value::Array(a) => {
                for x in a {
                    walk(x, kinds, refs);
                }
            }
            _ => {}
        }
    }
    let kinds: &[&str] = if mentions_only {
        &["pageMention"]
    } else {
        &["pageMention", "pageLink", "database"]
    };
    let mut refs = BTreeSet::new();
    walk(blocks, kinds, &mut refs);
    refs
}

/// `markdown.ref_snippet`: the text of the first block that points to `dst`, shortened to `limit` chars.
pub fn ref_snippet(blocks: &Value, dst: &str, limit: usize) -> String {
    fn points_here(b: &Map<String, Value>, dst: &str) -> bool {
        if matches!(
            b.get("type").and_then(Value::as_str),
            Some("pageMention" | "pageLink")
        ) && obj(b.get("props")).get("pageId").and_then(Value::as_str) == Some(dst)
        {
            return true;
        }
        match b.get("content") {
            Some(Value::Array(items)) => items
                .iter()
                .any(|i| matches!(i, Value::Object(o) if points_here(o, dst))),
            _ => false,
        }
    }
    fn walk(bs: &Value, dst: &str) -> Option<String> {
        let Value::Array(list) = bs else { return None };
        for b in list {
            let Value::Object(b) = b else { continue };
            if points_here(b, dst) {
                let mut copy = b.clone();
                copy.insert("children".into(), json!([]));
                let flat = to_text(&Value::Array(vec![Value::Object(copy)]));
                return Some(flat.split_whitespace().collect::<Vec<_>>().join(" "));
            }
            if let Some(found) = walk(b.get("children").unwrap_or(&Value::Null), dst) {
                return Some(found);
            }
        }
        None
    }
    let text = walk(blocks, dst).unwrap_or_default();
    if text.chars().count() <= limit {
        text
    } else {
        let cut: String = text.chars().take(limit.saturating_sub(1)).collect();
        format!("{}\u{2026}", cut.trim_end())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn text_and_refs() {
        let blocks: Value = serde_json::from_str(
            r#"[{"type":"paragraph","content":[{"type":"text","text":"Hello "},{"type":"pageMention","props":{"pageId":"abcdefgh1234","title":"Other"}}],"props":{},"children":[{"type":"paragraph","content":[{"type":"text","text":"child"}]}]},
               {"type":"table","content":{"rows":[{"cells":[[{"type":"text","text":"a"}],[{"type":"text","text":"b"}]]}]}}]"#,
        )
        .unwrap();
        assert_eq!(to_text(&blocks), "Hello Other\nchild\na | b");
        assert!(page_refs(&blocks, true).contains("abcdefgh1234"));
        assert_eq!(ref_snippet(&blocks, "abcdefgh1234", 140), "Hello Other");
    }
}
