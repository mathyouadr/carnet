//! Validation and cleaning of database schemas, views, property values and the matching rules of the API
//! (`store._clean_*`, `transfer.display_value`, `api._matches`).

use crate::store::{Fail, R};
use crate::util::{fnum, new_id, py_str, str_or, truthy};
use serde_json::{json, Map, Value};

pub const PROP_TYPES: &[&str] = &[
    "text",
    "number",
    "select",
    "multi_select",
    "status",
    "date",
    "checkbox",
    "url",
    "email",
    "phone",
    "relation",
    "created_time",
    "edited_time",
];
pub const VIEW_TYPES: &[&str] = &["table", "board", "list", "gallery", "calendar"];
pub const COLORS: &[&str] = &[
    "default", "gray", "brown", "orange", "yellow", "green", "blue", "purple", "pink", "red",
];

fn sget<'a>(v: &'a Value, k: &str) -> Option<&'a Value> {
    v.as_object().and_then(|o| o.get(k))
}

fn list_items(v: Option<&Value>) -> Vec<Value> {
    match v {
        Some(Value::Array(a)) if truthy(v) => a.clone(),
        _ => vec![],
    }
}

/// `_clean_schema`: `{title_name, properties: [...]}` with valid types, unique ids and options.
pub fn clean_schema(schema: &Value) -> R<Value> {
    if !schema.is_object() {
        return Err(Fail::Invalid("schema must be an object".into()));
    }
    let mut props: Vec<Value> = vec![];
    let mut seen: Vec<String> = vec![];
    for p in list_items(sget(schema, "properties")) {
        let Value::Object(p) = &p else { continue };
        let t = match p.get("type").and_then(Value::as_str) {
            Some(t) if PROP_TYPES.contains(&t) => t,
            _ => "text",
        };
        let pid: String = if truthy(p.get("id")) {
            py_str(&p["id"]).chars().take(32).collect()
        } else {
            new_id(6)
        };
        if seen.contains(&pid) {
            continue;
        }
        seen.push(pid.clone());
        let name = if truthy(p.get("name")) {
            py_str(&p["name"])
        } else {
            "Property".into()
        };
        let mut q = Map::new();
        q.insert("id".into(), json!(pid));
        q.insert(
            "name".into(),
            json!(name.chars().take(200).collect::<String>()),
        );
        q.insert("type".into(), json!(t));
        if matches!(t, "select" | "multi_select" | "status") {
            let mut options = vec![];
            for o in list_items(p.get("options")) {
                let Value::Object(o) = &o else { continue };
                let oname = o.get("name").filter(|v| truthy(Some(v)));
                let Some(oname) = oname else { continue };
                let oid: String = if truthy(o.get("id")) {
                    py_str(&o["id"]).chars().take(32).collect()
                } else {
                    new_id(6)
                };
                let color = match o.get("color").and_then(Value::as_str) {
                    Some(c) if COLORS.contains(&c) => c,
                    _ => "default",
                };
                let mut opt = Map::new();
                opt.insert("id".into(), json!(oid));
                opt.insert(
                    "name".into(),
                    json!(py_str(oname).chars().take(200).collect::<String>()),
                );
                opt.insert("color".into(), json!(color));
                if let Some(g) = o.get("group").and_then(Value::as_str) {
                    if matches!(g, "todo" | "doing" | "done") {
                        opt.insert("group".into(), json!(g));
                    }
                }
                options.push(Value::Object(opt));
            }
            q.insert("options".into(), Value::Array(options));
        }
        if t == "relation" {
            q.insert(
                "database_id".into(),
                json!(str_or(p.get("database_id"), 32)),
            );
        }
        if t == "number" {
            let f = match p.get("format").and_then(Value::as_str) {
                Some(f) if matches!(f, "number" | "percent" | "euro" | "dollar") => f,
                _ => "number",
            };
            q.insert("format".into(), json!(f));
        }
        if t == "date" {
            q.insert("time".into(), json!(truthy(p.get("time"))));
        }
        props.push(Value::Object(q));
    }
    let title_name = if truthy(schema.get("title_name")) {
        py_str(&schema["title_name"])
    } else {
        "Name".into()
    };
    Ok(json!({
        "title_name": title_name.chars().take(200).collect::<String>(),
        "properties": props,
    }))
}

/// `_clean_views`: at least one view; unknown keys dropped except the known view settings.
pub fn clean_views(views: &Value) -> R<Value> {
    const KEYS: &[&str] = &[
        "filters",
        "sorts",
        "hidden",
        "widths",
        "group_by",
        "date_prop",
        "card_cover",
        "card_size",
        "wrap",
        "order",
        "filter_mode",
        "collapsed",
        "show_empty",
        "embed_only",
    ];
    let items = match views {
        Value::Array(a) if !a.is_empty() => a,
        _ => return Err(Fail::Invalid("a database needs at least one view".into())),
    };
    let mut out = vec![];
    for v in items.iter().take(50) {
        let Value::Object(v) = v else { continue };
        let mut w = Map::new();
        for k in KEYS {
            if let Some(x) = v.get(*k) {
                w.insert((*k).to_string(), x.clone());
            }
        }
        let id: String = if truthy(v.get("id")) {
            py_str(&v["id"]).chars().take(32).collect()
        } else {
            new_id(8)
        };
        let name = if truthy(v.get("name")) {
            py_str(&v["name"])
        } else {
            "View".into()
        };
        let t = match v.get("type").and_then(Value::as_str) {
            Some(t) if VIEW_TYPES.contains(&t) => t,
            _ => "table",
        };
        w.insert("id".into(), json!(id));
        w.insert(
            "name".into(),
            json!(name.chars().take(200).collect::<String>()),
        );
        w.insert("type".into(), json!(t));
        out.push(Value::Object(w));
    }
    Ok(Value::Array(out))
}

/// `_clean_props`: row values keyed by property id or name, cleaned against (and extending) the schema.
/// `schema` is the database schema object; new select options are appended to it.
pub fn clean_props(props: &Value, schema: &mut Value) -> R<Map<String, Value>> {
    let Value::Object(props) = props else {
        return Err(Fail::Invalid("props must be an object".into()));
    };
    let mut out = Map::new();
    for (k, v) in props {
        let idx = find_prop(schema, k);
        let Some(idx) = idx else { continue };
        let p = &mut schema["properties"][idx];
        let cleaned = clean_value(p, v)?;
        if let Some(c) = cleaned {
            out.insert(p["id"].as_str().unwrap_or_default().to_string(), c);
        }
    }
    Ok(out)
}

/// Index of the property whose id is `k`, else whose name equals `k` case-insensitively (last one wins, like
/// the server's dict construction).
pub fn find_prop(schema: &Value, k: &str) -> Option<usize> {
    let props = schema.get("properties")?.as_array()?;
    let by_id = props
        .iter()
        .rposition(|p| p.get("id").and_then(Value::as_str) == Some(k));
    by_id.or_else(|| {
        let lk = k.to_lowercase();
        props.iter().rposition(|p| {
            p.get("name")
                .and_then(Value::as_str)
                .is_some_and(|n| n.to_lowercase() == lk)
        })
    })
}

/// `_clean_value`: one property value for its type; None when empty or not representable.
pub fn clean_value(p: &mut Value, v: &Value) -> R<Option<Value>> {
    if v.is_null() || v == &json!("") || v == &json!([]) {
        return Ok(None);
    }
    let t = p
        .get("type")
        .and_then(Value::as_str)
        .unwrap_or("text")
        .to_string();
    Ok(match t.as_str() {
        "number" => {
            let f = match v {
                Value::Bool(_) => None,
                Value::Number(n) => n.as_f64(),
                Value::String(s) => s.trim().parse::<f64>().ok(),
                _ => None,
            };
            f.filter(|f| f.is_finite()).map(fnum)
        }
        "checkbox" => Some(match v {
            Value::String(s) => Value::Bool(matches!(
                s.to_lowercase().as_str(),
                "1" | "true" | "yes" | "oui" | "x" | "\u{2713}"
            )),
            other => Value::Bool(truthy(Some(other))),
        }),
        "select" | "status" => option_id(p, v)?.map(Value::String),
        "multi_select" => {
            let vals: Vec<Value> = match v {
                Value::Array(a) => a.clone(),
                other => py_str(other)
                    .split(',')
                    .map(|x| Value::String(x.trim().to_string()))
                    .collect(),
            };
            let mut ids: Vec<String> = vec![];
            for x in &vals {
                if let Some(i) = option_id(p, x)? {
                    if !ids.contains(&i) {
                        ids.push(i);
                    }
                }
            }
            if ids.is_empty() {
                None
            } else {
                Some(Value::Array(ids.into_iter().map(Value::String).collect()))
            }
        }
        "relation" => {
            let vals: Vec<Value> = match v {
                Value::Array(a) => a.clone(),
                other => vec![other.clone()],
            };
            let ids: Vec<Value> = vals
                .iter()
                .filter(|x| truthy(Some(x)))
                .take(200)
                .map(|x| Value::String(py_str(x).chars().take(32).collect()))
                .collect();
            if ids.is_empty() {
                None
            } else {
                Some(Value::Array(ids))
            }
        }
        "date" => match v {
            Value::String(s) => Some(json!({ "start": s.chars().take(25).collect::<String>() })),
            Value::Object(o) if truthy(o.get("start")) => {
                let mut d = Map::new();
                d.insert(
                    "start".into(),
                    json!(py_str(&o["start"]).chars().take(25).collect::<String>()),
                );
                if truthy(o.get("end")) {
                    d.insert(
                        "end".into(),
                        json!(py_str(&o["end"]).chars().take(25).collect::<String>()),
                    );
                }
                Some(Value::Object(d))
            }
            _ => None,
        },
        "created_time" | "edited_time" => None,
        _ => Some(Value::String(py_str(v).chars().take(10_000).collect())),
    })
}

/// `_option`: the option id for a value given as id or name; an unknown name becomes a new option.
fn option_id(p: &mut Value, v: &Value) -> R<Option<String>> {
    let v = py_str(v).trim().to_string();
    if v.is_empty() {
        return Ok(None);
    }
    if p.get("options").is_none() {
        p["options"] = json!([]);
    }
    let opts = p["options"]
        .as_array_mut()
        .ok_or_else(|| Fail::Invalid("invalid options".into()))?;
    if let Some(o) = opts.iter().find(|o| o["id"] == json!(v)) {
        return Ok(o["id"].as_str().map(str::to_string));
    }
    let lv = v.to_lowercase();
    if let Some(o) = opts
        .iter()
        .find(|o| o["name"].as_str().is_some_and(|n| n.to_lowercase() == lv))
    {
        return Ok(o["id"].as_str().map(str::to_string));
    }
    let color = COLORS[1 + opts.len() % (COLORS.len() - 1)];
    let id = new_id(6);
    opts.push(json!({ "id": id, "name": v.chars().take(200).collect::<String>(), "color": color }));
    Ok(Some(id))
}

/// Python `"%g" % v`.
pub fn fmt_g(v: f64) -> String {
    if !v.is_finite() {
        return if v.is_nan() {
            "nan".into()
        } else if v > 0.0 {
            "inf".into()
        } else {
            "-inf".into()
        };
    }
    if v == 0.0 {
        return if v.is_sign_negative() {
            "-0".into()
        } else {
            "0".into()
        };
    }
    let sci = format!("{:.5e}", v);
    let (mant, exp) = sci.split_once('e').unwrap_or((&sci, "0"));
    let exp: i32 = exp.parse().unwrap_or(0);
    let trim = |s: String| -> String {
        if s.contains('.') {
            s.trim_end_matches('0').trim_end_matches('.').to_string()
        } else {
            s
        }
    };
    if !(-4..6).contains(&exp) {
        let m = trim(mant.to_string());
        format!("{m}e{}{:02}", if exp < 0 { '-' } else { '+' }, exp.abs())
    } else {
        let decimals = (5 - exp).max(0) as usize;
        trim(format!("{:.*}", decimals, v))
    }
}

/// `transfer.display_value` with no page titles (relations show their ids).
pub fn display_value(p: &Value, v: Option<&Value>) -> String {
    let v = match v {
        None | Some(Value::Null) => return String::new(),
        Some(Value::String(s)) if s.is_empty() => return String::new(),
        Some(Value::Array(a)) if a.is_empty() => return String::new(),
        Some(v) => v,
    };
    let t = p.get("type").and_then(Value::as_str).unwrap_or("");
    let opts: Map<String, Value> = p
        .get("options")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|o| Some((o.get("id")?.as_str()?.to_string(), o.get("name")?.clone())))
                .collect()
        })
        .unwrap_or_default();
    let name_of = |x: &Value| -> String {
        x.as_str()
            .and_then(|s| opts.get(s))
            .map(py_str)
            .unwrap_or_default()
    };
    match t {
        "select" | "status" => name_of(v),
        "multi_select" => match v {
            Value::Array(a) => a
                .iter()
                .map(name_of)
                .filter(|s| !s.is_empty())
                .collect::<Vec<_>>()
                .join(", "),
            _ => String::new(),
        },
        "checkbox" => if truthy(Some(v)) {
            "\u{2713}"
        } else {
            "\u{2610}"
        }
        .to_string(),
        "date" => match v {
            Value::Object(o) => {
                let start = o.get("start").map(py_str).unwrap_or_default();
                if truthy(o.get("end")) {
                    format!("{start} \u{2192} {}", py_str(&o["end"]))
                } else {
                    start
                }
            }
            _ => String::new(),
        },
        "relation" => match v {
            Value::Array(a) => a.iter().map(py_str).collect::<Vec<_>>().join(", "),
            _ => String::new(),
        },
        "number" => match v.as_f64() {
            Some(f) if v.is_number() => fmt_g(f),
            _ => py_str(v),
        },
        _ => py_str(v),
    }
}

/// `api._matches`: does a row value match a `?Prop=value` filter.
pub fn matches(prop: &Value, value: Option<&Value>, wanted: &str) -> bool {
    let shown = display_value(prop, value);
    let w = wanted.trim().to_lowercase();
    let t = prop.get("type").and_then(Value::as_str).unwrap_or("");
    match t {
        "checkbox" => truthy(value) == matches!(w.as_str(), "1" | "true" | "yes" | "oui" | "x"),
        "multi_select" => shown.split(',').any(|x| x.trim().to_lowercase() == w),
        "date" => {
            let start = value
                .and_then(|v| v.get("start"))
                .and_then(Value::as_str)
                .unwrap_or("");
            start.starts_with(wanted)
        }
        _ => shown.to_lowercase() == w,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn percent_g_like_python() {
        assert_eq!(fmt_g(3.0), "3");
        assert_eq!(fmt_g(2.5), "2.5");
        assert_eq!(fmt_g(1234567.0), "1.23457e+06");
        assert_eq!(fmt_g(0.0001), "0.0001");
        assert_eq!(fmt_g(0.00001), "1e-05");
    }

    #[test]
    fn options_are_created_once() {
        let mut schema = json!({"title_name": "Name", "properties": [{"id": "st", "name": "Status", "type": "select"}]});
        let props = json!({"Status": "Doing"});
        let out = clean_props(&props, &mut schema).unwrap();
        let oid = out["st"].as_str().unwrap().to_string();
        let again = clean_props(&json!({"st": "doing"}), &mut schema).unwrap();
        assert_eq!(again["st"].as_str().unwrap(), oid);
        assert_eq!(
            schema["properties"][0]["options"].as_array().unwrap().len(),
            1
        );
        assert_eq!(
            schema["properties"][0]["options"][0]["color"],
            json!("gray")
        );
    }
}
