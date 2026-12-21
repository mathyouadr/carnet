"""Transfers between the Python server (the bench) and a `.carnet` file through the local front (Task 4).

A server subtree is exported to a file, the file is sent back, and the normalised trees must be equal: the ids
differ (copies get new ids) but titles, content, props, schema and views, the order of the sub-pages, and the
references between the pages (page mentions, database relations, file URLs) must match. Skipped when the engine
binary is not built (`cargo build -j2 -p carnet-engine` in desktop/).
"""
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests.test_engine_parity import ENGINE, ROOT, Proc, free_port, para

FILE_BYTES = b"\x89PNG-test-bytes"


class Http:
    def __init__(self, port, cookie=None, prefix=""):
        self.port, self.cookie, self.prefix = port, cookie, prefix

    def req(self, method, path, body=None, raw=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        hdrs = {"Host": f"127.0.0.1:{self.port}", **(headers or {})}
        if self.cookie:
            hdrs["Cookie"] = self.cookie
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, self.prefix + path, body=data, headers=hdrs)
        r = conn.getresponse()
        out = (r.status, r.read())
        conn.close()
        return out

    def j(self, method, path, body=None, raw=None, headers=None):
        status, payload = self.req(method, path, body=body, raw=raw, headers=headers)
        return status, (json.loads(payload) if payload else None)


def build_source(srv, base):
    """A subtree on the server: a page with a mention and a file, a sub-page, a database with a relation to another
    database, and rows (with relation values pointing into the tree)."""
    _, root = srv.j("POST", "/api/pages", {"title": "Plan", "parent_id": None,
                                           "icon": "🗺", "content": [para("start")]})
    root = root["id"]
    _, child = srv.j("POST", "/api/pages", {"title": "Notes", "parent_id": root, "content": [para("notes body")]})
    child = child["id"]
    _, up = srv.j("POST", "/api/files", raw=FILE_BYTES, headers={
        "X-Carnet-Upload": "1", "X-Filename": "pic.png", "X-Page-Id": root, "Content-Type": "image/png"})
    img_url = up["url"]
    _, projects = srv.j("POST", "/api/pages", {"title": "Projects", "parent_id": root, "kind": "database",
                                               "schema": {"title_name": "Name", "properties": [
                                                   {"id": "area", "name": "Area", "type": "select",
                                                    "options": [{"id": "web", "name": "Web", "color": "blue"}]}]}})
    projects = projects["id"]
    _, p1 = srv.j("POST", f"/api/databases/{projects}/rows", {"title": "Website", "props": {"Area": "Web"}})
    _, tasks = srv.j("POST", "/api/pages", {"title": "Tasks", "parent_id": root, "kind": "database",
                                            "schema": {"title_name": "Task", "properties": [
                                                {"name": "Done", "type": "checkbox"},
                                                {"name": "Project", "type": "relation", "database_id": projects}]}})
    tasks = tasks["id"]
    srv.j("POST", f"/api/databases/{tasks}/rows", {"title": "Write", "props": {
        "Done": True, "Project": [p1["id"]]}})
    _, page = srv.j("GET", f"/api/pages/{root}")
    content = [para("start"),
               {"type": "paragraph", "content": [{"type": "pageMention", "props": {"pageId": child, "title": "Notes"}}],
                "props": {}, "children": []},
               {"type": "image", "props": {"url": img_url, "name": "pic.png"}, "content": [], "children": []},
               {"type": "databaseBlock", "props": {"pageId": tasks, "viewId": ""}, "content": [], "children": []}]
    srv.j("POST", f"/api/pages/{root}", {"content": content, "rev": page["rev"]})
    return root


def normalise(get, root):
    """The subtree as a list of pages in traversal order: each id becomes its position, so two copies compare."""
    order = []
    stack = [root]
    while stack:
        pid = stack.pop(0)
        order.append(pid)
        _, page = get(pid)
        kids = [c["id"] for c in page.get("children", [])]
        stack[:0] = kids
    label = {pid: f"P{i}" for i, pid in enumerate(order)}
    out = []
    for pid in order:
        _, page = get(pid)
        row = {"title": page["title"], "kind": page["kind"], "icon": page["icon"],
               "content": page["content"], "props": page["props"], "options": page.get("options", {})}
        if page["kind"] == "database":
            row["schema"] = page["schema"]
            row["views"] = page.get("views", [])
        out.append(replace_ids(row, label))
    return out


def replace_ids(v, label):
    if isinstance(v, dict):
        return {k: replace_ids(x, label) for k, x in v.items()}
    if isinstance(v, list):
        return [replace_ids(x, label) for x in v]
    if isinstance(v, str):
        if v in label:
            return label[v]
        if "/files/" in v:
            # /files/<id>/name: the id is the file's, its position among the references is what matters
            parts = v.split("/files/", 1)
            rest = parts[1].split("/", 1)
            return parts[0] + "/files/FILE/" + (rest[1] if len(rest) > 1 else "")
    return v


@unittest.skipUnless(ENGINE, "carnet-engine not built: cargo build -j2 -p carnet-engine (in desktop/)")
class Transfers(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="transfer-", dir=os.environ.get("TMPDIR")))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.py_port, self.eng_port = free_port(), free_port()
        env = {**os.environ, "CARNET_DATA_DIR": str(self.tmp / "data"), "CARNET_PORT": str(self.py_port),
               "CARNET_BASE_PATH": "/notes"}
        self.py = Proc([sys.executable, "-m", "carnet", "--env", "/dev/null", "serve"], env, self.py_port,
                       open(self.tmp / "py.log", "w"))
        self.addCleanup(self.py.stop)
        self.py.wait_ready()
        self.srv = Http(self.py_port, prefix="/notes")
        self.server_url = f"http://127.0.0.1:{self.py_port}/notes"

    def start_front(self, server):
        args = [str(ENGINE), "serve", "--allow-paths", "--port", str(self.eng_port)]
        if server:
            args += ["--server", self.server_url]
        proc = Proc(args, os.environ, self.eng_port, open(self.tmp / "front.log", "w"))
        self.addCleanup(proc.stop)
        for _ in range(100):
            if Path(proc.log_path).read_text().strip():
                break
            time.sleep(0.1)
        url = Path(proc.log_path).read_text().splitlines()[0].strip()
        token = url.split("?k=")[1]
        conn = http.client.HTTPConnection("127.0.0.1", self.eng_port, timeout=30)
        conn.request("GET", f"/?k={token}", headers={"Host": f"127.0.0.1:{self.eng_port}"})
        r = conn.getresponse()
        cookie = r.getheader("Set-Cookie").split(";")[0]
        r.read()
        conn.close()
        return Http(self.eng_port, cookie)

    def test_export_then_send_back_keeps_the_tree(self):
        root = build_source(self.srv, self.server_url)
        front = self.start_front(server=True)
        before = normalise(lambda pid: self.srv.j("GET", f"/api/pages/{pid}"), root)
        target = str(self.tmp / "plan.carnet")
        st, out = front.j("POST", "/api/local/export", {"page_id": root, "path": target})
        self.assertEqual(st, 200, out)
        local_root, key = out["root"], out["key"]
        self.assertNotEqual(local_root, root)
        local = normalise(lambda pid: front.j("GET", f"/api/pages/{pid}"), local_root)
        self.assertEqual(local, before, "the file holds the same tree")
        # sent back: a second copy on the server, same normalised tree, the references point into it
        st, sent = front.j("POST", "/api/local/send", {"key": key})
        self.assertEqual(st, 200, sent)
        copy = normalise(lambda pid: self.srv.j("GET", f"/api/pages/{pid}"), sent["root"])
        self.assertEqual(copy, before, "the sent copy has the same tree")
        # the database relation points to a row or page of the copy, not of the original
        _, copy_root = self.srv.j("GET", f"/api/pages/{sent['root']}")
        ids_copy = {c["id"] for c in copy_root["children"]}
        self.assertNotIn(root, ids_copy)

    def test_send_twice_makes_two_copies(self):
        root = build_source(self.srv, self.server_url)
        front = self.start_front(server=True)
        target = str(self.tmp / "twice.carnet")
        _, out = front.j("POST", "/api/local/export", {"page_id": root, "path": target})
        key = out["key"]
        _, a = front.j("POST", "/api/local/send", {"key": key})
        _, b = front.j("POST", "/api/local/send", {"key": key})
        self.assertNotEqual(a["root"], b["root"])
        titles = [p["title"] for p in self.srv.j("GET", "/api/pages")[1]["results"] if p["parent_id"] is None]
        self.assertEqual(titles.count("Plan"), 3, "the original and the two copies")

    def test_no_server_refuses_transfer(self):
        root = build_source(self.srv, self.server_url)
        front = self.start_front(server=False)
        st, out = front.j("POST", "/api/local/export", {"page_id": root, "path": str(self.tmp / "x.carnet")})
        self.assertEqual(st, 400)
        self.assertEqual(out["error"], "no server")
