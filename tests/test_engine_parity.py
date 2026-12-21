"""The local engine (desktop/engine, `carnet-engine serve`) answers the page/database API like the Python server.

The same scenario runs against the Python server and against the engine binary; every answer is normalised
(ids by order of first appearance, timestamps) and the two transcripts must be equal. Skipped when the engine
binary is not built: `cargo build -j2 -p carnet-engine` in desktop/.
"""
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = next((p for p in (ROOT / "desktop/target/debug/carnet-engine", ROOT / "desktop/target/release/carnet-engine")
               if p.is_file()), None)

TS = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")
TOKEN = re.compile(r"[a-z0-9]{6,32}")
FILE_RX = re.compile(r"/files/([a-z0-9]{16})/")
KEPT_HEADERS = ("content-type", "content-range", "content-length", "content-disposition", "accept-ranges",
                "content-security-policy", "cache-control", "x-content-type-options")


class Norm:
    """Labels real ids ID1, ID2... in the order they first appear in the answers (keys walked sorted)."""

    def __init__(self):
        self.labels = {}

    def _register(self, real):
        if real not in self.labels:
            self.labels[real] = f"ID{len(self.labels) + 1}"

    def _collect(self, obj):
        if isinstance(obj, dict):
            for k in sorted(obj):
                if k == "id" and isinstance(obj[k], str):
                    self._register(obj[k])
                self._collect(obj[k])
        elif isinstance(obj, list):
            for x in obj:
                self._collect(x)
        elif isinstance(obj, str):
            for m in FILE_RX.finditer(obj):
                self._register(m.group(1))

    def _apply(self, obj):
        if isinstance(obj, dict):
            return {self._apply(k): self._apply(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self._apply(x) for x in obj]
        if isinstance(obj, str):
            s = TS.sub("<ts>", obj)
            return TOKEN.sub(lambda m: self.labels.get(m.group(0), m.group(0)), s)
        return obj

    def normalise(self, obj):
        self._collect(obj)
        return self._apply(obj)


class Srv:
    """One server (Python or engine), with a transcript of normalised answers. The engine is reached through its
    front: ``cookie`` is the session cookie the front set on its first navigation (None for the Python server)."""

    def __init__(self, base_port, cookie=None):
        self.port = base_port
        self.cookie = cookie
        self.norm = Norm()
        self.log = []

    def req(self, method, path, body=None, raw=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        hdrs = {"Accept-Encoding": "identity", **(headers or {})}
        if self.cookie:
            hdrs["Cookie"] = self.cookie
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=data, headers=hdrs)
        r = conn.getresponse()
        out = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
        conn.close()
        return out

    def j(self, name, method, path, body=None, raw=None, headers=None, unordered=None, status_only=False):
        """A JSON call: logged (normalised) and returned with its real ids for the next steps. ``unordered``: a key
        whose list is ordered by real ids on both servers (so it is compared as a multiset)."""
        status, _, payload = self.req(method, path, body=body, raw=raw, headers=headers)
        try:
            data = json.loads(payload) if payload else None
        except ValueError:
            data = payload.decode(errors="replace")
        norm = self.norm.normalise(data)
        if status_only:          # the parser's own wording (json.loads vs serde) is not mirrored: status only
            norm = None
        if unordered and isinstance(norm, dict) and isinstance(norm.get(unordered), list):
            norm[unordered] = sorted(norm[unordered], key=lambda x: json.dumps(x, sort_keys=True))
        self.log.append((name, status, norm))
        return status, data

    def bytes(self, name, method, path, headers=None):
        status, hdrs, payload = self.req(method, path, headers=headers)
        kept = {k: self.norm.normalise(hdrs[k]) if k == "content-disposition" else hdrs[k]
                for k in KEPT_HEADERS if k in hdrs}
        self.log.append((name, status, {"len": len(payload), "sha": hashlib.sha256(payload).hexdigest(),
                                         "headers": kept}))
        return status, payload


def para(text):
    return {"type": "paragraph", "content": [{"type": "text", "text": text, "styles": {}}],
            "props": {"backgroundColor": "default", "textColor": "default", "textAlignment": "left"}, "children": []}


def mention(page_id, title):
    return {"type": "paragraph", "content": [{"type": "pageMention", "props": {"pageId": page_id, "title": title}}],
            "props": {}, "children": []}


def scenario(s, root):
    """The same requests against either server. Ids come from each server's own answers."""
    s.j("tree", "GET", "/api/pages")
    _, notes = s.j("create notes", "POST", "/api/pages", {"title": "Notes", "parent_id": root,
                                                          "content": [para("intro text")]})
    notes = notes["id"]
    _, ideas = s.j("create ideas", "POST", "/api/pages", {"title": "Ideas", "parent_id": notes, "icon": "💡",
                                                          "content": [para("alpha beta")]})
    ideas = ideas["id"]
    s.j("get notes", "GET", f"/api/pages/{notes}")
    _, projects = s.j("create projects db", "POST", "/api/pages", {
        "title": "Projects", "parent_id": root, "kind": "database",
        "schema": {"title_name": "Name", "properties": [{"name": "Area", "type": "select"}]}})
    projects = projects["id"]
    _, tasks = s.j("create tasks db", "POST", "/api/pages", {
        "title": "Tasks", "parent_id": root, "kind": "database",
        "schema": {"title_name": "Task", "properties": [
            {"id": "stat", "name": "Status", "type": "select", "options": [{"id": "todo", "name": "Todo", "color": "red"}]},
            {"name": "Tags", "type": "multi_select"}, {"name": "Done", "type": "checkbox"},
            {"name": "Due", "type": "date"}, {"name": "Score", "type": "number", "format": "percent"},
            {"name": "Project", "type": "relation", "database_id": projects}]},
        "views": [{"name": "All", "type": "table"}, {"name": "Board", "type": "board", "group_by": "stat"}]})
    tasks = tasks["id"]
    s.j("get tasks db", "GET", f"/api/pages/{tasks}")
    _, p_web = s.j("row project web", "POST", f"/api/databases/{projects}/rows",
                   {"title": "Website", "props": {"Area": "Web"}})
    _, p_garden = s.j("row project garden", "POST", f"/api/databases/{projects}/rows",
                      {"title": "Garden", "props": {"Area": "Home"}})
    _, t1 = s.j("row t1", "POST", f"/api/databases/{tasks}/rows", {"title": "Write docs", "props": {
        "Status": "Todo", "Tags": ["a", "b"], "Done": False, "Due": "2026-12-24", "Score": 0.5,
        "Project": [p_web["id"]]}})
    t1 = t1["id"]
    _, t2 = s.j("row t2", "POST", f"/api/databases/{tasks}/rows", {"title": "Buy seeds", "props": {
        "Status": "Doing", "Tags": "x, y", "Done": True, "Due": {"start": "2026-12-22", "end": "2026-12-23"},
        "Score": "30", "Project": p_garden["id"]}})
    t2 = t2["id"]
    s.j("row t3", "POST", f"/api/databases/{tasks}/rows", {"title": "Call mum", "props": {"Status": "Todo", "Done": "yes"}})
    s.j("rows all", "GET", f"/api/databases/{tasks}/rows")
    s.j("rows by name", "GET", f"/api/databases/{tasks}/rows?Status=Todo")
    s.j("rows by id", "GET", f"/api/databases/{tasks}/rows?stat=todo")
    s.j("rows by title", "GET", f"/api/databases/{tasks}/rows?title=call")
    s.j("rows checkbox", "GET", f"/api/databases/{tasks}/rows?Done=true")
    s.j("rows date", "GET", f"/api/databases/{tasks}/rows?Due=2026-12-22")
    s.j("rows multi", "GET", f"/api/databases/{tasks}/rows?Tags=a")
    s.j("rows of a page", "GET", f"/api/databases/{notes}/rows")
    s.j("row props merge", "POST", f"/api/pages/{t1}", {"title": "Write docs v2", "props": {"Done": True}})
    s.j("notes save 1", "POST", f"/api/pages/{notes}", {"content": [para("first text")], "rev": 1})
    s.j("notes save stale", "POST", f"/api/pages/{notes}", {"content": [para("second")], "rev": 1})
    s.j("notes save 2", "POST", f"/api/pages/{notes}", {"content": [para("third")], "rev": 2})
    _, versions = s.j("versions", "GET", f"/api/pages/{notes}/versions")
    vid = versions["results"][0]["id"]
    s.j("version", "GET", f"/api/versions/{vid}")
    s.j("version restore", "POST", f"/api/versions/{vid}/restore")
    s.j("move ideas to root", "POST", f"/api/pages/{ideas}/move", {"parent_id": root, "index": 0})
    _, archive = s.j("create archive db", "POST", "/api/pages", {
        "title": "Archive", "parent_id": root, "kind": "database",
        "schema": {"title_name": "Name", "properties": [
            {"id": "ast", "name": "status", "type": "select", "options": [{"id": "o1", "name": "Todo"}]},
            {"name": "Done", "type": "checkbox"}]}})
    archive = archive["id"]
    s.j("move row to other db", "POST", f"/api/pages/{t1}/move", {"parent_id": archive, "index": 0})
    s.j("get moved row", "GET", f"/api/pages/{t1}")
    _, par = s.j("create parent", "POST", "/api/pages", {"title": "Parent", "parent_id": root,
                                                         "content": [mention(ideas, "Ideas"), para("see above")]})
    par = par["id"]
    _, child = s.j("create child", "POST", "/api/pages", {"title": "Child", "parent_id": par, "content": [para("kid")]})
    child = child["id"]
    _, dup = s.j("duplicate parent", "POST", f"/api/pages/{par}/duplicate")
    dup = dup["id"]
    s.j("children of dup", "GET", f"/api/pages?parent_id={dup}")
    _, tpl = s.j("create template", "POST", "/api/pages", {"title": "Tpl", "parent_id": root,
                                                           "is_template": True, "content": [para("tpl body")]})
    tpl = tpl["id"]
    s.j("use template", "POST", f"/api/templates/{tpl}/use", {"parent_id": root, "title": "From template"})
    s.j("templates", "GET", "/api/pages?templates=1")
    s.j("root children", "GET", f"/api/pages?parent_id={root}")
    s.j("filter title", "GET", "/api/pages?q=idea")
    s.j("trash ideas", "DELETE", f"/api/pages/{ideas}")
    s.j("trash list", "GET", "/api/trash")
    s.j("restore ideas", "POST", f"/api/pages/{ideas}/restore")
    s.j("trash dup", "DELETE", f"/api/pages/{dup}")
    s.j("dup in trash", "GET", f"/api/pages/{dup}")
    s.j("empty trash", "POST", "/api/trash/empty")
    s.j("delete template forever", "DELETE", f"/api/pages/{tpl}?forever=1")
    _, gone = s.j("create gone", "POST", "/api/pages", {"title": "Gone", "parent_id": root})
    s.j("gone forever", "DELETE", f"/api/pages/{gone['id']}?forever=1")
    s.j("search beta", "GET", "/api/search?q=beta")
    s.j("search row", "GET", "/api/search?q=mum&limit=5")
    s.j("search empty", "GET", "/api/search?q=")
    _, up = s.j("upload", "POST", "/api/files", raw=bytes(range(256)) + b"hello", headers={
        "Content-Type": "image/png", "X-Filename": "pic%20one.png", "X-Page-Id": notes})
    url = up["url"]
    s.bytes("file whole", "GET", url)
    s.bytes("file range", "GET", url, headers={"Range": "bytes=10-19"})
    s.bytes("file range tail", "GET", url, headers={"Range": "bytes=-4"})
    s.bytes("file range out", "GET", url, headers={"Range": "bytes=500-"})
    s.j("favorite", "POST", f"/api/pages/{notes}", {"favorite": True})
    s.j("favorite order", "POST", "/api/favorites/order", {"ids": [notes, ideas]})
    s.j("links page", "POST", "/api/pages", {"title": "Links", "parent_id": root, "content": [mention(ideas, "Ideas")]})
    s.j("rename ideas", "POST", f"/api/pages/{ideas}", {"title": "Ideas 2"})
    s.j("backlinks of ideas", "GET", f"/api/pages/{ideas}")
    s.j("graph", "GET", "/api/graph", unordered="links")
    s.j("cycle refused", "POST", f"/api/pages/{par}/move", {"parent_id": child})
    s.j("bad kind", "POST", "/api/pages", {"title": "x", "kind": "folder", "parent_id": root})
    s.j("bad parent", "POST", "/api/pages", {"title": "x", "parent_id": "zzzzzzzzzzzz"})
    s.j("bad content", "POST", "/api/pages", {"title": "x", "content": "nope", "parent_id": root})
    s.j("props on a page", "POST", f"/api/pages/{notes}", {"props": {"x": 1}})
    s.j("bad favorite ids", "POST", "/api/favorites/order", {"ids": "x"})
    s.j("missing version", "GET", "/api/versions/999999")
    s.j("rows of a page POST", "POST", f"/api/databases/{ideas}/rows", {"title": "x"})
    s.j("missing page", "GET", "/api/pages/zzzzzzzzzzzz")
    s.j("unknown route", "GET", "/api/nope")
    s.j("wrong method", "PUT", "/api/search")
    s.j("bad json", "POST", "/api/pages", raw=b"{nope", status_only=True)
    s.j("bad limit", "GET", "/api/search?q=a&limit=x")


class Proc:
    def __init__(self, args, env, port, log):
        self.port = port
        self.log_path = log.name
        self.proc = subprocess.Popen(args, cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT)
        log.close()                                # the child keeps its own handle

    def first_line(self, timeout=60):
        """The URL the binary prints (its front, with the session token), read from its log file."""
        end = time.time() + timeout
        while time.time() < end:
            text = Path(self.log_path).read_text()
            if text.strip():
                return text.splitlines()[0].strip()
            time.sleep(0.1)
        raise RuntimeError("no URL printed")

    def wait_ready(self, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError(f"server on port {self.port} did not start")

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(ENGINE, "carnet-engine not built: cargo build -j2 -p carnet-engine (in desktop/)")
class EngineParity(unittest.TestCase):
    def test_same_answers_as_the_python_server(self):
        tmp = Path(tempfile.mkdtemp(prefix="parity-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        py_port, eng_port = free_port(), free_port()
        env = {**os.environ, "CARNET_DATA_DIR": str(tmp / "py"), "CARNET_PORT": str(py_port)}
        py = Proc([sys.executable, "-m", "carnet", "--env", "/dev/null", "serve"], env, py_port,
                  open(tmp / "py.log", "w"))
        eng = Proc([str(ENGINE), "serve", "--new", str(tmp / "t.carnet"), "--allow-paths", "--port", str(eng_port)],
                   os.environ, eng_port, open(tmp / "eng.log", "w"))
        self.addCleanup(py.stop)
        self.addCleanup(eng.stop)
        py.wait_ready()
        eng.wait_ready()
        # the front's first navigation sets the session cookie; every later request carries it
        url = eng.first_line()
        token = url.split("?k=")[1]
        conn = http.client.HTTPConnection("127.0.0.1", eng_port, timeout=30)
        conn.request("GET", f"/?k={token}", headers={"Host": f"127.0.0.1:{eng_port}"})
        r = conn.getresponse()
        cookie = r.getheader("Set-Cookie").split(";")[0]
        r.read()
        conn.close()
        py_srv, eng_srv = Srv(py_port), Srv(eng_port, cookie)
        # the root page: created here on the Python server (not compared), already there in a new engine file
        py_srv.req("POST", "/api/pages", body={"title": "Carnet", "icon": ""})
        root = json.loads(py_srv.req("GET", "/api/pages")[2])["results"][0]["id"]
        root_eng = json.loads(eng_srv.req("GET", "/api/pages")[2])["results"][0]["id"]
        scenario(py_srv, root)
        scenario(eng_srv, root_eng)
        self.assertEqual(len(py_srv.log), len(eng_srv.log))
        for a, b in zip(py_srv.log, eng_srv.log):
            self.assertEqual(a, b, f"step {a[0]!r} differs")
        self.assertGreater(len(py_srv.log), 60)
        statuses = {st for _, st, _ in py_srv.log}
        for code in (200, 206, 400, 404, 405, 409, 416):   # the scenario reaches these answers
            self.assertIn(code, statuses)
