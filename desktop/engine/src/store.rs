//! Pages, databases and rows on one `.carnet` connection: the behaviour of `carnet/store.py`.

use crate::props;
use crate::text;
use crate::util::{self, fnum, new_id, now, obj_of, py_dumps, py_int, py_str, str_or, truthy};
use rusqlite::types::Value as SqlVal;
use rusqlite::{params_from_iter, Connection, OptionalExtension, Row};
use serde_json::{json, Map, Value};
use std::cell::Cell;
use std::collections::{HashMap, HashSet};

pub const MAX_VERSIONS: i64 = 200;
pub const VERSION_WINDOW_SECS: f64 = 600.0;
/// `store._clean_content`: refuse pages whose JSON text is larger than this (server limit).
pub const MAX_PAGE_JSON: usize = 20_000_000;

/// A failure with the server's status and error text (see `api.handle`).
#[derive(Debug)]
pub enum Fail {
    NotFound(String),
    Invalid(String),
    Conflict(Value),
    Status(u16, String),
    /// Import refused (ids already present).
    Refused(String),
    Db(String),
}

impl From<rusqlite::Error> for Fail {
    fn from(e: rusqlite::Error) -> Self {
        Fail::Db(e.to_string())
    }
}

pub type R<T> = Result<T, Fail>;

/// Every column of `pages`, in the order `read_page` expects.
pub const COLS: &str =
    "id, parent_id, kind, title, icon, cover, content, props, schema, views, options, position, \
     favorite, is_template, inline, text, rev, created_at, updated_at, trashed_at";

#[derive(Clone, Debug)]
pub struct Page {
    pub id: String,
    pub parent_id: Option<String>,
    pub kind: String,
    pub title: String,
    pub icon: String,
    pub cover: String,
    pub content: String,
    pub props: String,
    pub schema: String,
    pub views: String,
    pub options: String,
    pub position: f64,
    pub favorite: Option<f64>,
    pub is_template: i64,
    pub inline: i64,
    pub text: String,
    pub rev: i64,
    pub created_at: String,
    pub updated_at: String,
    pub trashed_at: Option<String>,
}

fn read_page(r: &Row<'_>) -> rusqlite::Result<Page> {
    Ok(Page {
        id: r.get(0)?,
        parent_id: r.get(1)?,
        kind: r.get(2)?,
        title: r.get(3)?,
        icon: r.get(4)?,
        cover: r.get(5)?,
        content: r.get(6)?,
        props: r.get(7)?,
        schema: r.get(8)?,
        views: r.get(9)?,
        options: r.get(10)?,
        position: r.get(11)?,
        favorite: r.get(12)?,
        is_template: r.get(13)?,
        inline: r.get(14)?,
        text: r.get(15)?,
        rev: r.get(16)?,
        created_at: r.get(17)?,
        updated_at: r.get(18)?,
        trashed_at: r.get(19)?,
    })
}

/// `store.SUMMARY` fields of a page.
pub fn summary(p: &Page) -> Map<String, Value> {
    let mut m = Map::new();
    m.insert("id".into(), json!(p.id));
    m.insert("parent_id".into(), json!(p.parent_id));
    m.insert("kind".into(), json!(p.kind));
    m.insert("title".into(), json!(p.title));
    m.insert("icon".into(), json!(p.icon));
    m.insert("position".into(), fnum(p.position));
    m.insert(
        "favorite".into(),
        p.favorite.map(fnum).unwrap_or(Value::Null),
    );
    m.insert("is_template".into(), json!(p.is_template));
    m.insert("inline".into(), json!(p.inline));
    m.insert("updated_at".into(), json!(p.updated_at));
    m.insert("created_at".into(), json!(p.created_at));
    m
}

/// `_loads(text, [])`: a JSON list, or an empty one.
pub fn loads_list(s: &str) -> Value {
    match serde_json::from_str::<Value>(s) {
        Ok(v @ Value::Array(_)) => v,
        _ => json!([]),
    }
}

/// `_loads(text, {})`: a JSON object, or an empty one.
pub fn loads_obj(s: &str) -> Map<String, Value> {
    serde_json::from_str::<Value>(s)
        .map(obj_of)
        .unwrap_or_default()
}

/// `store.schema_of`: the schema object with its defaults.
pub fn schema_of(p: &Page) -> Value {
    let mut s = loads_obj(&p.schema);
    s.entry("title_name").or_insert_with(|| json!("Name"));
    s.entry("properties").or_insert_with(|| json!([]));
    Value::Object(s)
}

/// Ids of pages that are not in the trash (a page is trashed when it or an ancestor is). `items`: (id, parent, trashed).
pub fn alive_of<'a>(
    items: impl Iterator<Item = (&'a str, Option<&'a str>, bool)>,
) -> HashSet<String> {
    let by_id: HashMap<&str, (Option<&str>, bool)> = items.map(|(i, p, t)| (i, (p, t))).collect();
    let mut memo: HashMap<&str, bool> = HashMap::new();
    fn alive<'b>(
        id: &'b str,
        by_id: &HashMap<&'b str, (Option<&'b str>, bool)>,
        memo: &mut HashMap<&'b str, bool>,
        depth: usize,
    ) -> bool {
        if let Some(v) = memo.get(id) {
            return *v;
        }
        let ok = match by_id.get(id) {
            None => false,
            Some((_, true)) => false,
            Some(_) if depth > 200 => false,
            Some((None, _)) => true,
            Some((Some(parent), _)) => alive(parent, by_id, memo, depth + 1),
        };
        memo.insert(id, ok);
        ok
    }
    let ids: Vec<&str> = by_id.keys().copied().collect();
    ids.into_iter()
        .filter(|id| alive(id, &by_id, &mut memo, 0))
        .map(str::to_string)
        .collect()
}

/// `parent_id or None`
pub fn some_id(s: Option<&str>) -> Option<&str> {
    s.filter(|v| !v.is_empty())
}

/// The store of one open `.carnet` connection. Writes run in transactions; `tx` nests like the server's `_Tx`.
pub struct Store<'a> {
    pub c: &'a Connection,
    depth: Cell<u32>,
}

impl<'a> Store<'a> {
    pub fn new(c: &'a Connection) -> Self {
        Store {
            c,
            depth: Cell::new(0),
        }
    }

    /// Run `f` in one transaction (a nested call joins the outer one). Any error rolls everything back.
    pub fn tx<T>(&self, f: impl FnOnce() -> R<T>) -> R<T> {
        if self.depth.get() > 0 {
            return f();
        }
        self.c.execute_batch("BEGIN IMMEDIATE")?;
        self.depth.set(1);
        let out = f();
        self.depth.set(0);
        match out {
            Ok(v) => match self.c.execute_batch("COMMIT") {
                Ok(()) => Ok(v),
                Err(e) => {
                    // a failed commit leaves the transaction open: close it, so the connection is usable again
                    let _ = self.c.execute_batch("ROLLBACK");
                    Err(e.into())
                }
            },
            Err(e) => {
                let _ = self.c.execute_batch("ROLLBACK");
                Err(e)
            }
        }
    }

    pub fn q<T>(
        &self,
        sql: &str,
        p: impl rusqlite::Params,
        f: impl FnMut(&Row<'_>) -> rusqlite::Result<T>,
    ) -> R<Vec<T>> {
        let mut st = self.c.prepare_cached(sql)?;
        let rows = st.query_map(p, f)?;
        Ok(rows.collect::<rusqlite::Result<Vec<T>>>()?)
    }

    pub fn ex(&self, sql: &str, p: impl rusqlite::Params) -> R<usize> {
        let mut st = self.c.prepare_cached(sql)?;
        Ok(st.execute(p)?)
    }

    pub fn find(&self, id: &str) -> R<Option<Page>> {
        Ok(self
            .c
            .query_row(
                &format!("SELECT {COLS} FROM pages WHERE id=?1"),
                [id],
                read_page,
            )
            .optional()?)
    }

    pub fn load(&self, id: &str) -> R<Page> {
        self.find(id)?.ok_or_else(|| Fail::NotFound(id.to_string()))
    }

    fn parent_of(&self, p: &Page) -> R<Option<Page>> {
        match some_id(p.parent_id.as_deref()) {
            Some(pid) => self.find(pid),
            None => Ok(None),
        }
    }

    pub fn alive_ids(&self) -> R<HashSet<String>> {
        let rows = self.q("SELECT id, parent_id, trashed_at FROM pages", [], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, Option<String>>(1)?,
                r.get::<_, Option<String>>(2)?,
            ))
        })?;
        Ok(alive_of(rows.iter().map(|(i, p, t)| {
            (
                i.as_str(),
                p.as_deref(),
                t.as_deref().is_some_and(|s| !s.is_empty()),
            )
        })))
    }

    pub fn in_trash(&self, pid: &str) -> R<bool> {
        let mut cur = Some(pid.to_string());
        let mut seen: HashSet<String> = HashSet::new();
        while let Some(c) = cur.take() {
            if c.is_empty() || seen.contains(&c) || seen.len() >= 200 {
                break;
            }
            seen.insert(c.clone());
            let row: Option<(Option<String>, Option<String>)> = self
                .c
                .query_row(
                    "SELECT parent_id, trashed_at FROM pages WHERE id=?1",
                    [&c],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            let Some((parent, trashed)) = row else {
                return Ok(false);
            };
            if truthy(trashed.as_ref().map(|s| Value::String(s.clone())).as_ref()) {
                return Ok(true);
            }
            cur = parent;
        }
        Ok(false)
    }

    /// `_check_parent`: the parent must exist and not be trashed; `pid` is the page being moved (no cycles).
    fn check_parent(&self, parent_id: Option<&str>, pid: Option<&str>) -> R<Option<Page>> {
        let Some(parent_id) = parent_id else {
            return Ok(None);
        };
        let p = self.load(parent_id)?;
        if self.in_trash(parent_id)? {
            return Err(Fail::Invalid("the parent page is in the trash".into()));
        }
        if let Some(pid) = pid {
            let mut cur = Some(p.clone());
            let mut seen: HashSet<String> = HashSet::new();
            while let Some(c) = cur.take() {
                if c.id == pid {
                    return Err(Fail::Invalid("a page can't be moved inside itself".into()));
                }
                if seen.contains(&c.id) {
                    break;
                }
                seen.insert(c.id.clone());
                cur = match some_id(c.parent_id.as_deref()) {
                    Some(par) => self.find(par)?,
                    None => None,
                };
            }
        }
        Ok(Some(p))
    }

    pub fn next_position(&self, parent_id: Option<&str>) -> R<f64> {
        let m: Option<f64> = self.c.query_row(
            "SELECT MAX(position) FROM pages WHERE parent_id IS ?1",
            [parent_id],
            |r| r.get(0),
        )?;
        Ok(m.unwrap_or(-1.0) + 1.0)
    }

    /// `store.path`: the ancestors of a page, root first (`id`, `title`, `icon`, `kind`).
    pub fn path(&self, pid: &str) -> R<Vec<Value>> {
        type Node = (String, Option<String>, String, String, String);
        let node = |id: &str| -> R<Option<Node>> {
            Ok(self
                .c
                .query_row(
                    "SELECT id, parent_id, title, icon, kind FROM pages WHERE id=?1",
                    [id],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
                )
                .optional()?)
        };
        let mut out: Vec<Value> = vec![];
        let mut seen: HashSet<String> = HashSet::new();
        let mut cur = node(pid)?;
        while let Some((id, parent, title, icon, kind)) = cur.take() {
            if seen.contains(&id) || out.len() >= 50 {
                break;
            }
            seen.insert(id.clone());
            out.push(json!({"id": id, "title": title, "icon": icon, "kind": kind}));
            cur = match some_id(parent.as_deref()) {
                Some(par) => node(par)?,
                None => None,
            };
        }
        out.reverse();
        Ok(out)
    }

    /// `store.rows(db)`: live rows of a database with their values and a preview.
    pub fn rows(&self, db_id: &str) -> R<Vec<Value>> {
        let pages = self.q(
            &format!("SELECT {COLS} FROM pages WHERE parent_id=?1 AND trashed_at IS NULL ORDER BY position, created_at"),
            [db_id],
            read_page,
        )?;
        Ok(pages
            .iter()
            .map(|r| {
                let mut d = summary(r);
                d.insert("props".into(), Value::Object(loads_obj(&r.props)));
                d.insert("cover".into(), json!(r.cover));
                d.insert("has_content".into(), json!(!r.text.is_empty()));
                d.insert(
                    "preview".into(),
                    json!(r.text.chars().take(240).collect::<String>()),
                );
                Value::Object(d)
            })
            .collect())
    }

    /// `store.page(pid)`: one page with its content, properties, rows (databases), backlinks, children and path.
    pub fn page(&self, pid: &str, with_rows: bool) -> R<Value> {
        let r = self.load(pid)?;
        let mut d = summary(&r);
        d.insert("cover".into(), json!(r.cover));
        d.insert("content".into(), loads_list(&r.content));
        d.insert("props".into(), Value::Object(loads_obj(&r.props)));
        d.insert("options".into(), Value::Object(loads_obj(&r.options)));
        d.insert("rev".into(), json!(r.rev));
        d.insert("trashed_at".into(), json!(r.trashed_at));
        d.insert("path".into(), Value::Array(self.path(pid)?));
        let alive = self.alive_ids()?;
        let in_trash = if r.trashed_at.is_some() {
            true
        } else {
            !alive.contains(pid)
        };
        d.insert("in_trash".into(), json!(in_trash));
        if r.kind == "database" {
            d.insert("schema".into(), schema_of(&r));
            d.insert("views".into(), loads_list(&r.views));
            if with_rows {
                d.insert("rows".into(), Value::Array(self.rows(pid)?));
            }
        }
        if let Some(parent) = self.parent_of(&r)? {
            if parent.kind == "database" {
                d.insert(
                    "database".into(),
                    json!({"id": parent.id, "title": parent.title, "icon": parent.icon, "schema": schema_of(&parent)}),
                );
            }
        }
        let backlinks = self.q(
            &format!(
                "SELECT {} FROM links l JOIN pages p ON p.id = l.src WHERE l.dst=?1 AND l.src<>?1 ORDER BY p.title",
                COLS.split(", ").map(|c| format!("p.{c}")).collect::<Vec<_>>().join(", ")
            ),
            [pid],
            read_page,
        )?;
        let mut links = vec![];
        for b in backlinks.iter().filter(|b| alive.contains(&b.id)) {
            let mut s = summary(b);
            s.insert(
                "snippet".into(),
                json!(text::ref_snippet(&loads_list(&b.content), pid, 140)),
            );
            links.push(Value::Object(s));
        }
        d.insert("backlinks".into(), Value::Array(links));
        let children = self.q(
            &format!("SELECT {COLS} FROM pages WHERE parent_id=?1 AND trashed_at IS NULL ORDER BY position, created_at"),
            [pid],
            read_page,
        )?;
        d.insert(
            "children".into(),
            Value::Array(children.iter().map(|c| Value::Object(summary(c))).collect()),
        );
        Ok(Value::Object(d))
    }

    /// `store.tree()`: every live page without content (sidebar, links, search palette).
    pub fn tree(&self) -> R<Vec<Value>> {
        let rows = self.q(
            &format!("SELECT {COLS} FROM pages ORDER BY position, created_at"),
            [],
            read_page,
        )?;
        let alive = alive_of(rows.iter().map(|r| {
            (
                r.id.as_str(),
                r.parent_id.as_deref(),
                r.trashed_at.as_deref().is_some_and(|s| !s.is_empty()),
            )
        }));
        let kinds: HashMap<&str, &str> = rows
            .iter()
            .map(|r| (r.id.as_str(), r.kind.as_str()))
            .collect();
        let mut out = vec![];
        for r in rows.iter().filter(|r| alive.contains(&r.id)) {
            let mut d = summary(r);
            let is_row =
                some_id(r.parent_id.as_deref()).is_some_and(|p| kinds.get(p) == Some(&"database"));
            d.insert("is_row".into(), json!(is_row));
            out.push(Value::Object(d));
        }
        Ok(out)
    }

    /// `store._index`: the links and the search row of one page.
    pub fn index(&self, pid: &str) -> R<()> {
        let Some(r) = self.find(pid)? else {
            return Ok(());
        };
        let content = loads_list(&r.content);
        self.ex("DELETE FROM links WHERE src=?1", [pid])?;
        let mentions = text::page_refs(&content, true);
        for dst in text::page_refs(&content, false) {
            if dst == pid {
                continue;
            }
            if !mentions.contains(&dst) {
                // a sub-page block pointing at one's own child is structure, not a backlink
                let child: Option<i64> = self
                    .c
                    .query_row(
                        "SELECT 1 FROM pages WHERE id=?1 AND parent_id=?2",
                        [dst.as_str(), pid],
                        |r| r.get(0),
                    )
                    .optional()?;
                if child.is_some() {
                    continue;
                }
            }
            self.ex(
                "INSERT OR IGNORE INTO links(src, dst) VALUES (?1, ?2)",
                [pid, dst.as_str()],
            )?;
        }
        self.ex("DELETE FROM search WHERE id=?1", [pid])?;
        self.ex(
            "INSERT INTO search(id, title, body) VALUES (?1, ?2, ?3)",
            [pid, r.title.as_str(), r.text.as_str()],
        )?;
        Ok(())
    }

    /// `store._in_tree_view` helper: the common UPDATE of columns given as (column, value) pairs.
    fn update_cols(&self, pid: &str, cols: &[(&str, SqlVal)]) -> R<()> {
        let sets: Vec<String> = cols
            .iter()
            .enumerate()
            .map(|(i, (c, _))| format!("{c}=?{}", i + 1))
            .collect();
        let mut args: Vec<SqlVal> = cols.iter().map(|(_, v)| v.clone()).collect();
        args.push(SqlVal::Text(pid.to_string()));
        let sql = format!(
            "UPDATE pages SET {} WHERE id=?{}",
            sets.join(", "),
            cols.len() + 1
        );
        self.ex(&sql, params_from_iter(args))?;
        Ok(())
    }

    fn text_val(s: String) -> SqlVal {
        SqlVal::Text(s)
    }

    /// `store.create`.
    pub fn create(&self, data: &Map<String, Value>) -> R<Value> {
        let g = |k: &str| data.get(k);
        let kind = match g("kind").filter(|v| truthy(Some(v))) {
            None => "page".to_string(),
            Some(Value::String(s)) if s == "page" || s == "database" => s.clone(),
            Some(_) => return Err(Fail::Invalid("kind must be page or database".into())),
        };
        let parent_id: Option<String> = g("parent_id").filter(|v| truthy(Some(v))).map(py_str);
        let parent = self.check_parent(parent_id.as_deref(), None)?;
        let ts = now();
        let pid = match g("id") {
            Some(Value::String(s))
                if (8..=32).contains(&s.len())
                    && s.bytes()
                        .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit())
                    && self.find(s)?.is_none() =>
            {
                s.clone()
            }
            _ => new_id(12),
        };
        if g("content").is_none_or(Value::is_null) {
            if let Some(m) = g("markdown").filter(|v| !v.is_null()) {
                let _ = m;
                return Err(Fail::Status(400, "markdown needs a server".into()));
            }
        }
        let content = clean_content(&match g("content") {
            Some(c) if truthy(Some(c)) => c.clone(),
            _ => json!([]),
        })?;
        let mut schema = match g("schema").filter(|v| truthy(Some(v))) {
            Some(s) => s.clone(),
            None => json!({}),
        };
        let mut views = match g("views").filter(|v| truthy(Some(v))) {
            Some(v) => v.clone(),
            None => json!([]),
        };
        if kind == "database" {
            let base = if truthy(Some(&schema)) {
                schema.clone()
            } else {
                json!({"title_name": str_or(g("title_name"), usize::MAX).chars().collect::<String>().if_empty("Name"), "properties": []})
            };
            schema = props::clean_schema(&base)?;
            let default_views = if truthy(Some(&views)) {
                views.clone()
            } else {
                json!([{"id": new_id(8), "name": str_or(g("view_name"), usize::MAX).if_empty("Table"), "type": "table"}])
            };
            views = props::clean_views(&default_views)?;
        }
        let mut props_out = Map::new();
        if let Some(p) = parent.as_ref().filter(|p| p.kind == "database") {
            let raw = g("props")
                .filter(|v| truthy(Some(v)))
                .cloned()
                .unwrap_or_else(|| json!({}));
            props_out = self.props_for(&p.id, &raw)?;
        }
        let position = match g("position") {
            Some(Value::Number(n)) => n.as_f64().unwrap_or(0.0),
            Some(Value::Bool(b)) => f64::from(u8::from(*b)),
            _ => self.next_position(parent_id.as_deref())?,
        };
        let options = match g("options") {
            Some(o @ Value::Object(_)) => o.clone(),
            _ => json!({}),
        };
        let text_out = text::to_text(&content);
        self.tx(|| {
            self.ex(
                "INSERT INTO pages(id, parent_id, kind, title, icon, cover, content, props, schema, views, options, \
                 position, is_template, inline, text, created_at, updated_at) \
                 VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16,?17)",
                rusqlite::params![
                    pid,
                    parent_id,
                    kind,
                    str_or(g("title"), 2000),
                    str_or(g("icon"), 200),
                    str_or(g("cover"), 2000),
                    py_dumps(&content),
                    py_dumps(&Value::Object(props_out.clone())),
                    py_dumps(&schema),
                    py_dumps(&views),
                    py_dumps(&options),
                    position,
                    i64::from(truthy(g("is_template"))),
                    i64::from(truthy(g("inline"))),
                    text_out,
                    ts,
                    ts,
                ],
            )?;
            self.index(&pid)
        })?;
        self.page(&pid, true)
    }

    /// `store.update`: the revision check and the write share one transaction.
    pub fn update(&self, pid: &str, data: &Map<String, Value>) -> R<Value> {
        self.tx(|| self.update_inner(pid, data))
    }

    fn update_inner(&self, pid: &str, data: &Map<String, Value>) -> R<Value> {
        let r = self.load(pid)?;
        if let (Some(rev), true) = (
            data.get("rev").filter(|v| !v.is_null()),
            data.contains_key("content"),
        ) {
            let n = py_int(rev).ok_or_else(|| {
                Fail::Invalid("invalid request (invalid literal for int() with base 10)".into())
            })?;
            if n != r.rev {
                return Err(Fail::Conflict(self.page(pid, true)?));
            }
        }
        let mut sets: Vec<(&str, SqlVal)> = vec![];
        for (col, limit) in [("title", 2000usize), ("icon", 200), ("cover", 2000)] {
            if let Some(v) = data.get(col) {
                sets.push((col, Self::text_val(str_or(Some(v), limit))));
            }
        }
        let mut content_changed = false;
        if data.contains_key("content") {
            let content = clean_content(&data["content"])?;
            sets.push(("content", Self::text_val(py_dumps(&content))));
            sets.push(("text", Self::text_val(text::to_text(&content))));
            content_changed = true;
        } else if data.get("markdown").is_some_and(|v| !v.is_null()) {
            return Err(Fail::Status(400, "markdown needs a server".into()));
        }
        if data.contains_key("props") {
            let parent = self.parent_of(&r)?;
            let Some(parent) = parent.filter(|p| p.kind == "database") else {
                return Err(Fail::Invalid("only database rows have properties".into()));
            };
            let new_props = data
                .get("props")
                .filter(|v| truthy(Some(v)))
                .cloned()
                .unwrap_or_else(|| json!({}));
            let new_map = match &new_props {
                Value::Object(m) => m.clone(),
                _ => {
                    return Err(Fail::Invalid(
                        "invalid request ('props' is not a mapping)".into(),
                    ))
                }
            };
            let merge = data.get("merge_props").is_none_or(|v| truthy(Some(v)));
            let merged = if merge {
                let mut m = loads_obj(&r.props);
                for (k, v) in new_map {
                    m.insert(k, v);
                }
                Value::Object(m)
            } else {
                Value::Object(new_map)
            };
            let cleaned = self.props_for(&parent.id, &merged)?;
            sets.push(("props", Self::text_val(py_dumps(&Value::Object(cleaned)))));
        }
        if let (Some(s), true) = (data.get("schema"), r.kind == "database") {
            let cleaned = props::clean_schema(s)?;
            sets.push(("schema", Self::text_val(py_dumps(&cleaned))));
        }
        if let (Some(v), true) = (data.get("views"), r.kind == "database") {
            let cleaned = props::clean_views(v)?;
            sets.push(("views", Self::text_val(py_dumps(&cleaned))));
        }
        if let Some(Value::Object(new_opts)) = data.get("options") {
            let mut m = loads_obj(&r.options);
            for (k, v) in new_opts {
                m.insert(k.clone(), v.clone());
            }
            sets.push(("options", Self::text_val(py_dumps(&Value::Object(m)))));
        }
        if let Some(fav) = data.get("favorite") {
            let fav_value = if truthy(Some(fav)) {
                let m: Option<f64> =
                    self.c
                        .query_row("SELECT MAX(favorite) FROM pages", [], |row| row.get(0))?;
                let v = if r.favorite.is_some_and(|f| f != 0.0) {
                    r.favorite.unwrap_or(0.0)
                } else {
                    m.unwrap_or(0.0) + 1.0
                };
                SqlVal::Real(v)
            } else {
                SqlVal::Null
            };
            sets.push(("favorite", fav_value));
        }
        if let Some(t) = data.get("is_template") {
            sets.push(("is_template", SqlVal::Integer(i64::from(truthy(Some(t))))));
        }
        if sets.is_empty() {
            return self.page(pid, true);
        }
        let ts = now();
        sets.push(("updated_at", Self::text_val(ts)));
        self.tx(|| {
            if content_changed || data.contains_key("title") || data.contains_key("props") {
                self.snapshot(&r, false)?;
            }
            self.update_cols(pid, &sets)?;
            self.ex("UPDATE pages SET rev=rev+1 WHERE id=?1", [pid])?;
            self.index(pid)
        })?;
        self.page(pid, true)
    }

    /// `store._props_for`: clean values against the database schema; new option names extend the schema.
    pub fn props_for(&self, db_id: &str, props: &Value) -> R<Map<String, Value>> {
        self.tx(|| {
            let db = self.load(db_id)?;
            let mut schema = schema_of(&db);
            let before = schema.clone();
            let out = props::clean_props(props, &mut schema)?;
            if schema != before {
                self.ex(
                    "UPDATE pages SET schema=?1, updated_at=?2 WHERE id=?3",
                    rusqlite::params![py_dumps(&schema), now(), db_id],
                )?;
            }
            Ok(out)
        })
    }

    /// `store.move`.
    pub fn move_page(&self, pid: &str, parent_id: Option<&str>, index: Option<&Value>) -> R<Value> {
        let r = self.load(pid)?;
        let parent_id = some_id(parent_id);
        let parent = self.check_parent(parent_id, Some(pid))?;
        if parent.as_ref().is_some_and(|p| p.kind == "database") && r.kind == "database" {
            return Err(Fail::Invalid(
                "a database can't be a row of another database".into(),
            ));
        }
        let mut siblings: Vec<String> = self.q(
            "SELECT id FROM pages WHERE parent_id IS ?1 AND id<>?2 ORDER BY position, created_at",
            rusqlite::params![parent_id, pid],
            |row| row.get(0),
        )?;
        let len = siblings.len() as i64;
        let at = match index {
            None | Some(Value::Null) => len,
            Some(v) => {
                let n = py_int(v).ok_or_else(|| {
                    Fail::Invalid("invalid request (invalid literal for int() with base 10)".into())
                })?;
                n.clamp(0, len)
            }
        };
        siblings.insert(at as usize, pid.to_string());
        self.tx(|| {
            for (i, sid) in siblings.iter().enumerate() {
                self.ex(
                    "UPDATE pages SET position=?1 WHERE id=?2",
                    rusqlite::params![i as f64, sid],
                )?;
            }
            if some_id(parent_id) != some_id(r.parent_id.as_deref()) {
                self.ex(
                    "UPDATE pages SET parent_id=?1, inline=0, updated_at=?2 WHERE id=?3",
                    rusqlite::params![parent_id, now(), pid],
                )?;
                if let Some(p) = parent.as_ref().filter(|p| p.kind == "database") {
                    if some_id(r.parent_id.as_deref()).is_some() {
                        self.carry_props(&r, p)?;
                    }
                }
            }
            Ok(())
        })?;
        self.page(pid, true)
    }

    /// `store._carry_props`: a row moved to another database keeps the values whose property exists there.
    fn carry_props(&self, r: &Page, new_db: &Page) -> R<()> {
        let Some(old_db) = self.find(some_id(r.parent_id.as_deref()).unwrap_or_default())? else {
            return Ok(());
        };
        if old_db.kind != "database" || old_db.id == new_db.id {
            return Ok(());
        }
        let old_s = schema_of(&old_db);
        let mut new_s = schema_of(new_db);
        let before = new_s.clone();
        let mine = loads_obj(&r.props);
        let mut out = Map::new();
        let empty = vec![];
        let old_props = old_s["properties"].as_array().unwrap_or(&empty).clone();
        for op in &old_props {
            let Some(op_id) = op["id"].as_str() else {
                continue;
            };
            if !mine.contains_key(op_id) {
                continue;
            }
            let op_name = op["name"].as_str().unwrap_or_default().to_lowercase();
            let op_type = op["type"].as_str().unwrap_or_default();
            let idx = new_s["properties"].as_array().and_then(|ps| {
                ps.iter().position(|q| {
                    q["name"].as_str().unwrap_or_default().to_lowercase() == op_name
                        && q["type"].as_str() == Some(op_type)
                })
            });
            let Some(idx) = idx else { continue };
            let mut v = mine[op_id].clone();
            if matches!(op_type, "select" | "status" | "multi_select") {
                let names: HashMap<&str, &str> = op["options"]
                    .as_array()
                    .map(|a| {
                        a.iter()
                            .filter_map(|o| Some((o["id"].as_str()?, o["name"].as_str()?)))
                            .collect()
                    })
                    .unwrap_or_default();
                v = match &v {
                    Value::Array(xs) => Value::Array(
                        xs.iter()
                            .filter_map(|x| x.as_str().and_then(|s| names.get(s)).map(|n| json!(n)))
                            .collect(),
                    ),
                    Value::String(s) => names
                        .get(s.as_str())
                        .map(|n| json!(n))
                        .unwrap_or(Value::Null),
                    _ => Value::Null,
                };
            }
            let np = &mut new_s["properties"][idx];
            let np_id = np["id"].as_str().unwrap_or_default().to_string();
            if let Some(c) = props::clean_value(np, &v)? {
                out.insert(np_id, c);
            }
        }
        if new_s != before {
            self.ex(
                "UPDATE pages SET schema=?1, updated_at=?2 WHERE id=?3",
                rusqlite::params![py_dumps(&new_s), now(), new_db.id],
            )?;
        }
        out.retain(|_, v| !v.is_null());
        self.ex(
            "UPDATE pages SET props=?1 WHERE id=?2",
            rusqlite::params![py_dumps(&Value::Object(out)), r.id],
        )?;
        Ok(())
    }

    /// `store.reorder_favorites`.
    pub fn reorder_favorites(&self, ids: &Value) -> R<()> {
        let list = match ids {
            Value::Array(a) => a,
            _ => return Err(Fail::Invalid("ids must be a list of page ids".into())),
        };
        let mut strs = vec![];
        for i in list {
            match i {
                Value::String(s) => strs.push(s.clone()),
                _ => return Err(Fail::Invalid("ids must be a list of page ids".into())),
            }
        }
        self.tx(|| {
            for (i, pid) in strs.iter().enumerate() {
                self.ex(
                    "UPDATE pages SET favorite=?1 WHERE id=?2 AND favorite IS NOT NULL",
                    rusqlite::params![(i + 1) as f64, pid],
                )?;
            }
            Ok(())
        })
    }

    pub fn trash(&self, pid: &str) -> R<Value> {
        self.load(pid)?;
        self.ex(
            "UPDATE pages SET trashed_at=?1 WHERE id=?2",
            rusqlite::params![now(), pid],
        )?;
        Ok(json!({"ok": true}))
    }

    pub fn restore(&self, pid: &str) -> R<Value> {
        let r = self.load(pid)?;
        self.ex("UPDATE pages SET trashed_at=NULL WHERE id=?1", [pid])?;
        if let Some(parent_id) = some_id(r.parent_id.as_deref()) {
            // keep the parent, unless it is gone or is itself in the trash: then the page goes back to the root
            let parent: Option<Option<String>> = self
                .c
                .query_row(
                    "SELECT trashed_at FROM pages WHERE id=?1",
                    [parent_id],
                    |row| row.get(0),
                )
                .optional()?;
            if parent.is_none()
                || parent
                    .is_some_and(|t| truthy(t.as_ref().map(|s| Value::String(s.clone())).as_ref()))
            {
                self.ex(
                    "UPDATE pages SET parent_id=NULL, inline=0 WHERE id=?1",
                    [pid],
                )?;
            }
        }
        self.page(pid, true)
    }

    pub fn trashed(&self) -> R<Vec<Value>> {
        let rows = self.q(
            &format!(
                "SELECT {COLS} FROM pages WHERE trashed_at IS NOT NULL ORDER BY trashed_at DESC"
            ),
            [],
            read_page,
        )?;
        let mut out = vec![];
        for r in rows {
            let mut d = summary(&r);
            d.insert("trashed_at".into(), json!(r.trashed_at));
            let path = match some_id(r.parent_id.as_deref()) {
                Some(p) => self.path(p)?,
                None => vec![],
            };
            d.insert("path".into(), Value::Array(path));
            out.push(Value::Object(d));
        }
        Ok(out)
    }

    /// `store.descendants`: every page under `pid`; `live` skips trashed pages and what is under them.
    pub fn descendants(&self, pid: &str, live: bool) -> R<Vec<String>> {
        let mut out: Vec<String> = vec![];
        let mut todo = vec![pid.to_string()];
        while let Some(cur) = todo.pop() {
            let kids: Vec<(String, Option<String>)> = self.q(
                "SELECT id, trashed_at FROM pages WHERE parent_id=?1",
                [cur.as_str()],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )?;
            for (cid, trashed) in kids {
                if live && truthy(trashed.as_ref().map(|s| Value::String(s.clone())).as_ref()) {
                    continue;
                }
                if !out.contains(&cid) && cid != pid {
                    out.push(cid.clone());
                    todo.push(cid);
                }
            }
        }
        Ok(out)
    }

    /// `store.delete_forever`.
    pub fn delete_forever(&self, pid: &str) -> R<Value> {
        self.load(pid)?;
        let n = self.purge(&[pid.to_string()])?;
        Ok(json!({"ok": true, "deleted": n}))
    }

    /// `store._purge`: delete pages and everything under them, then the files only they referenced.
    pub fn purge(&self, roots: &[String]) -> R<usize> {
        self.tx(|| {
            let mut ids: Vec<String> = vec![];
            for root in roots {
                if self.find(root)?.is_none() {
                    continue;
                }
                let mut all = vec![root.clone()];
                all.extend(self.descendants(root, false)?);
                for i in all {
                    if !ids.contains(&i) {
                        ids.push(i);
                    }
                }
            }
            for i in &ids {
                self.ex("DELETE FROM pages WHERE id=?1", [i])?;
                self.ex("DELETE FROM versions WHERE page_id=?1", [i])?;
                self.ex("DELETE FROM links WHERE src=?1 OR dst=?1", [i])?;
                self.ex("DELETE FROM shares WHERE page_id=?1", [i])?;
                self.ex("DELETE FROM collab WHERE page_id=?1", [i])?;
                self.ex("DELETE FROM collab_meta WHERE page_id=?1", [i])?;
                self.ex("DELETE FROM search WHERE id=?1", [i])?;
            }
            let mut dropped: Vec<String> = vec![];
            for i in &ids {
                let files: Vec<String> =
                    self.q("SELECT id FROM files WHERE page_id=?1", [i], |r| r.get(0))?;
                for f in files {
                    if !dropped.contains(&f) && !self.referenced(&f)? {
                        dropped.push(f);
                    }
                }
            }
            for fid in &dropped {
                self.ex("DELETE FROM files WHERE id=?1", [fid])?;
                self.ex("DELETE FROM blobs WHERE id=?1", [fid])?;
            }
            Ok(ids.len())
        })
    }

    /// `store._referenced`: any stored text mentioning the file id counts as a reference.
    fn referenced(&self, fid: &str) -> R<bool> {
        let a: Option<i64> = self
            .c
            .query_row(
                "SELECT 1 FROM pages WHERE instr(title || icon || cover || content || props || schema || views || options, ?1) > 0 LIMIT 1",
                [fid],
                |r| r.get(0),
            )
            .optional()?;
        if a.is_some() {
            return Ok(true);
        }
        let b: Option<i64> = self
            .c
            .query_row(
                "SELECT 1 FROM versions WHERE instr(title || icon || content || props, ?1) > 0 LIMIT 1",
                [fid],
                |r| r.get(0),
            )
            .optional()?;
        Ok(b.is_some())
    }

    pub fn empty_trash(&self) -> R<usize> {
        let ids: Vec<String> = self.q(
            "SELECT id FROM pages WHERE trashed_at IS NOT NULL",
            [],
            |r| r.get(0),
        )?;
        self.purge(&ids)
    }

    /// `store.duplicate` (and `from_template` with `to = Some(parent)`, `as_template = Some(false)`).
    pub fn duplicate(
        &self,
        pid: &str,
        to: Option<Option<&str>>,
        as_template: Option<bool>,
        title: Option<String>,
    ) -> R<Value> {
        let r = self.load(pid)?;
        let mut ids = vec![pid.to_string()];
        ids.extend(self.descendants(pid, true)?);
        let mapping: HashMap<String, String> =
            ids.iter().map(|i| (i.clone(), new_id(12))).collect();
        let target_parent: Option<String> = match to {
            None => some_id(r.parent_id.as_deref()).map(str::to_string),
            Some(p) => some_id(p).map(str::to_string),
        };
        self.check_parent(target_parent.as_deref(), None)?;
        let ts = now();
        let same_parent = target_parent.as_deref() == some_id(r.parent_id.as_deref());
        self.tx(|| {
            for i in &ids {
                let src = self.load(i)?;
                let content = remap(&loads_list(&src.content), &mapping);
                let props_v = remap(&Value::Object(loads_obj(&src.props)), &mapping);
                let (parent, pos, t, tmpl) = if i == pid {
                    let pos = if same_parent {
                        src.position + 0.5
                    } else {
                        self.next_position(target_parent.as_deref())?
                    };
                    let t = title.clone().unwrap_or_else(|| src.title.clone());
                    let tmpl = match as_template {
                        Some(b) => i64::from(b),
                        None => src.is_template,
                    };
                    (target_parent.clone(), pos, t, tmpl)
                } else {
                    let parent = some_id(src.parent_id.as_deref())
                        .map(|p| mapping.get(p).cloned().unwrap_or_else(|| p.to_string()));
                    (parent, src.position, src.title.clone(), src.is_template)
                };
                self.ex(
                    "INSERT INTO pages(id, parent_id, kind, title, icon, cover, content, props, schema, views, options, \
                     position, is_template, inline, text, created_at, updated_at) \
                     VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16,?17)",
                    rusqlite::params![
                        mapping[i],
                        parent,
                        src.kind,
                        t,
                        src.icon,
                        src.cover,
                        py_dumps(&content),
                        py_dumps(&props_v),
                        src.schema,
                        src.views,
                        src.options,
                        pos,
                        tmpl,
                        src.inline,
                        src.text,
                        ts,
                        ts,
                    ],
                )?;
            }
            for i in &ids {
                self.index(&mapping[i])?;
            }
            if same_parent {
                let sib: Vec<String> = self.q(
                    "SELECT id FROM pages WHERE parent_id IS ?1 ORDER BY position, created_at",
                    [target_parent.as_deref()],
                    |row| row.get(0),
                )?;
                for (n, sid) in sib.iter().enumerate() {
                    self.ex("UPDATE pages SET position=?1 WHERE id=?2", rusqlite::params![n as f64, sid])?;
                }
            }
            Ok(())
        })?;
        self.page(&mapping[pid], true)
    }

    /// `store._snapshot`: keep the state before an edit, one entry per editing window.
    pub fn snapshot(&self, r: &Page, force: bool) -> R<()> {
        let last: Option<(i64, String)> = self
            .c
            .query_row(
                "SELECT id, created_at FROM versions WHERE page_id=?1 ORDER BY id DESC LIMIT 1",
                [&r.id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;
        if !force {
            if let Some((_, created)) = last {
                if let Some(secs) = util::parse_ts_secs(&created) {
                    if util::now_secs() - (secs as f64) < VERSION_WINDOW_SECS {
                        return Ok(());
                    }
                }
            }
        }
        self.insert_version(r)?;
        self.ex(
            "DELETE FROM versions WHERE page_id=?1 AND id NOT IN \
             (SELECT id FROM versions WHERE page_id=?1 ORDER BY id DESC LIMIT ?2)",
            rusqlite::params![r.id, MAX_VERSIONS],
        )?;
        Ok(())
    }

    pub fn insert_version(&self, r: &Page) -> R<()> {
        self.ex(
            "INSERT INTO versions(page_id, created_at, title, icon, content, props) VALUES (?1,?2,?3,?4,?5,?6)",
            rusqlite::params![r.id, r.updated_at, r.title, r.icon, r.content, r.props],
        )?;
        Ok(())
    }

    /// `store.versions`.
    pub fn versions(&self, pid: &str) -> R<Vec<Value>> {
        self.load(pid)?;
        let rows: Vec<(i64, String, String, String)> = self.q(
            "SELECT id, created_at, title, content FROM versions WHERE page_id=?1 ORDER BY id DESC",
            [pid],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )?;
        Ok(rows
            .into_iter()
            .map(|(id, created, title, content)| {
                json!({"id": id, "created_at": created, "title": title, "words": content.chars().count() / 6})
            })
            .collect())
    }

    /// `store.version`: one history entry, full.
    pub fn version(&self, vid: i64) -> R<Value> {
        let v: Option<(i64, String, String, String, String, String, String)> = self
            .c
            .query_row(
                "SELECT id, page_id, created_at, title, icon, content, props FROM versions WHERE id=?1",
                [vid],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?, r.get(5)?, r.get(6)?)),
            )
            .optional()?;
        let (id, page_id, created_at, title, icon, content, props) =
            v.ok_or_else(|| Fail::NotFound(vid.to_string()))?;
        Ok(json!({
            "id": id, "page_id": page_id, "created_at": created_at, "title": title, "icon": icon,
            "content": loads_list(&content), "props": Value::Object(loads_obj(&props)),
        }))
    }

    /// `store.restore_version`.
    pub fn restore_version(&self, vid: i64) -> R<Value> {
        let v = self.version(vid)?;
        let pid = v["page_id"].as_str().unwrap_or_default().to_string();
        let r = self.load(&pid)?;
        self.insert_version(&r)?;
        let mut data = Map::new();
        data.insert("title".into(), v["title"].clone());
        data.insert("icon".into(), v["icon"].clone());
        data.insert("content".into(), v["content"].clone());
        let mut page = self.update(&pid, &data)?;
        let props = v["props"].as_object().cloned().unwrap_or_default();
        if !props.is_empty() && page.get("database").is_some() {
            let mut d = Map::new();
            d.insert("props".into(), Value::Object(props));
            d.insert("merge_props".into(), json!(false));
            page = self.update(&pid, &d)?;
        }
        Ok(page)
    }

    /// `store.search`: FTS5 with snippets (`\u0002`/`\u0003` markers), falling back to LIKE.
    pub fn search(&self, query: &str, limit: usize) -> R<Vec<Value>> {
        let query = query.trim();
        let alive = self.alive_ids()?;
        if query.is_empty() {
            let rows = self.q(
                &format!("SELECT {COLS} FROM pages WHERE trashed_at IS NULL ORDER BY updated_at DESC LIMIT ?1"),
                [(limit * 2) as i64],
                read_page,
            )?;
            let mut out = vec![];
            for r in rows.iter().filter(|r| alive.contains(&r.id)).take(limit) {
                out.push(self.hit(r, "")?);
            }
            return Ok(out);
        }
        let terms: Vec<String> = query
            .chars()
            .map(|c| if c.is_alphanumeric() { c } else { ' ' })
            .collect::<String>()
            .split_whitespace()
            .map(str::to_string)
            .collect();
        let mut rows: Vec<(Page, String)> = vec![];
        if !terms.is_empty() {
            let fts_q = terms
                .iter()
                .map(|t| format!("\"{}\"*", t.replace('"', "")))
                .collect::<Vec<_>>()
                .join(" ");
            let cols = COLS
                .split(", ")
                .map(|c| format!("p.{c}"))
                .collect::<Vec<_>>()
                .join(", ");
            let sql = format!(
                "SELECT {cols}, snippet(search, 2, '\u{2}', '\u{3}', '\u{2026}', 12) AS snip, bm25(search, 0, 8.0, 1.0) AS score \
                 FROM search JOIN pages p ON p.id = search.id WHERE search MATCH ?1 ORDER BY score LIMIT ?2"
            );
            let got = self.q(&sql, rusqlite::params![fts_q, (limit * 3) as i64], |r| {
                Ok((read_page(r)?, r.get::<_, String>(20)?))
            });
            rows = got.unwrap_or_default();
        }
        if rows.is_empty() {
            let like = format!("%{}%", query.replace(['%', '_'], ""));
            let got = self.q(
                &format!("SELECT {COLS}, '' AS snip FROM pages WHERE title LIKE ?1 OR text LIKE ?1 ORDER BY updated_at DESC LIMIT ?2"),
                rusqlite::params![like, (limit * 3) as i64],
                |r| Ok((read_page(r)?, r.get::<_, String>(20)?)),
            )?;
            rows = got;
        }
        let mut out = vec![];
        for (r, snip) in rows
            .iter()
            .filter(|(r, _)| alive.contains(&r.id))
            .take(limit)
        {
            out.push(self.hit(r, snip)?);
        }
        Ok(out)
    }

    fn hit(&self, r: &Page, snip: &str) -> R<Value> {
        let mut d = summary(r);
        d.insert("snippet".into(), json!(snip));
        let path: Vec<Value> = match some_id(r.parent_id.as_deref()) {
            Some(p) => self.path(p)?,
            None => vec![],
        };
        d.insert(
            "path".into(),
            Value::Array(path.iter().map(|p| p["title"].clone()).collect()),
        );
        Ok(Value::Object(d))
    }
}

trait IfEmpty {
    fn if_empty(self, default: &str) -> String;
}

impl IfEmpty for String {
    fn if_empty(self, default: &str) -> String {
        if self.is_empty() {
            default.to_string()
        } else {
            self
        }
    }
}

/// `store._clean_content`.
pub fn clean_content(content: &Value) -> R<Value> {
    let Value::Array(items) = content else {
        return Err(Fail::Invalid("content must be a list of blocks".into()));
    };
    if items.iter().any(|b| !b.is_object()) {
        return Err(Fail::Invalid("each block must be an object".into()));
    }
    if py_dumps(content).len() > MAX_PAGE_JSON {
        return Err(Fail::Invalid("page too large".into()));
    }
    Ok(content.clone())
}

/// `store._remap`: page ids inside blocks / props follow a copy.
pub fn remap(v: &Value, mapping: &HashMap<String, String>) -> Value {
    match v {
        Value::Object(o) => Value::Object(
            o.iter()
                .map(|(k, x)| {
                    let val = match (k.as_str(), x) {
                        ("pageId" | "page_id", Value::String(s)) => {
                            Value::String(mapping.get(s).cloned().unwrap_or_else(|| s.clone()))
                        }
                        _ => remap(x, mapping),
                    };
                    (k.clone(), val)
                })
                .collect(),
        ),
        Value::Array(a) => Value::Array(a.iter().map(|x| remap(x, mapping)).collect()),
        other => other.clone(),
    }
}

/// Opens (or creates) a store connection for tests and for `Engine`.
pub fn connection_ready(c: &Connection) -> rusqlite::Result<()> {
    crate::schema::configure(c)?;
    crate::schema::init(c)
}
