"""The share entry: allowlisted router, scope guard, guest API, limits, headers. One App, two listeners."""
import http.client
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from carnet.server import make_share_server
from tests.test_ai import ServerCase

MB = 1024 * 1024
INDEX = ("<!doctype html><html><head><!--BASE--><title>{{TITLE}}</title><!--EXTRA_HEAD--></head>"
         "<body><script>window.BOOT={{BOOT}}</script><!--EXTRA_BODY--></body></html>")


class ShareCase(ServerCase):
    """Main listener and share listener on free ports, one App. The rate limiter is lenient here: the
    dedicated limiter tests set their own."""

    def setUp(self):
        super().setUp()
        from carnet.share import RateLimiter
        self.share = make_share_server(self.app.c, self.app, 0)
        self.share.RequestHandlerClass.limits = RateLimiter(rate=1e9, burst=10 **9)
        self.sport = self.share.server_address[1]
        threading.Thread(target=self.share.serve_forever, daemon=True).start()
        s = self.store = self.app.store
        self.top = s.create({"title": "Top"})["id"]
        self.root = s.create({"title": "Root", "parent_id": self.top})["id"]
        self.child = s.create({"title": "Child", "parent_id": self.root})["id"]
        self.grand = s.create({"title": "Grand", "parent_id": self.child})["id"]
        self.outside = s.create({"title": "Outside"})["id"]
        self.read_share, self.read_tok = s.create_share(self.root, "read")
        self.edit_share, self.edit_tok = s.create_share(self.root, "edit")

    def tearDown(self):
        self.share.shutdown()
        self.share.server_close()
        super().tearDown()

    def sreq(self, method, path, body=None, data=None, headers=None):
        """-> (status, headers, bytes) from the share listener."""
        if data is None and body is not None:
            data = json.dumps(body).encode()
        h = {"Content-Type": "application/json"} if data is not None else {}
        h.update(headers or {})
        r = urllib.request.Request(f"http://127.0.0.1:{self.sport}{path}", data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(r, timeout=30) as res:
                return res.status, res.headers, res.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def edit(self, method, path, body=None, headers=None, data=None):
        return self.sreq(method, f"/s/{self.edit_tok}{path}", body=body, headers=headers, data=data)

    def read(self, method, path, body=None, headers=None, data=None):
        return self.sreq(method, f"/s/{self.read_tok}{path}", body=body, headers=headers, data=data)

    def jbody(self, out):
        return json.loads(out[2])


class AllowlistCrawlTests(ShareCase):
    """Every route of the main API, and the special paths of the main router, asked bare and under a valid link."""

    def test_only_allowlisted_routes_answer_200_on_the_share_entry(self):
        fid = self.store.add_file("x.txt", "text/plain", 3, self.outside)
        (self.app.c.files_dir).mkdir(parents=True, exist_ok=True)
        (self.app.c.files_dir / fid).write_bytes(b"abc")
        paths = []
        for _method, rx, _fn in self.app.api.routes:
            p = rx.pattern[1:-1].replace("([a-z0-9]{4,32})", self.child).replace(r"(\d+)", "1")
            self.assertNotIn("(", p, p)
            paths.append(p)
        paths += ["/api/ai", "/api/ai/chat", "/api/export.zip", "/api/import", "/api/search?q=a",
                  "/api/trash/empty", "/api/settings", f"/files/{fid}/x", "/healthz", "/notes/",
                  "/api/client-log", "/api/login", "/api/logout", "/sw.js", "/manifest.webmanifest",
                  "/api/grammar", "/api/files", "/"]
        allowed = {"/", "/api/bootstrap", "/api/pages/{id}", "/api/databases/{id}/rows", "/api/trash"}
        seen_200 = set()
        for path in paths:
            for method in ("GET", "POST", "DELETE"):
                st, _, _ = self.sreq(method, path)
                self.assertEqual(st, 404, f"bare {method} {path} -> {st}")
                st, _, _ = self.sreq(method, f"/s/{self.read_tok}{path}")
                if st == 200:
                    seen_200.add((method, path.split("?")[0].replace(self.child, "{id}")))
        self.assertTrue(all(m == "GET" for m, _ in seen_200), seen_200)
        self.assertLessEqual({p for _, p in seen_200}, allowed, seen_200)


class ReadLinkTests(ShareCase):
    def test_reads_in_tree_and_refuses_outside(self):
        st, _, body = self.read("GET", f"/api/pages/{self.child}")
        self.assertEqual(st, 200, body)
        self.assertEqual(self.jbody((st, _, body))["title"], "Child")
        self.assertEqual(self.read("GET", f"/api/pages/{self.outside}")[0], 404)
        self.assertEqual(self.read("GET", "/api/pages/nosuchpage1")[0], 404)

    def test_read_link_cannot_write_in_tree_page(self):
        self.assertEqual(self.read("POST", f"/api/pages/{self.child}", {"title": "x"})[0], 403)
        self.assertEqual(self.read("DELETE", f"/api/pages/{self.child}")[0], 403)
        self.assertEqual(self.read("POST", "/api/pages", {"parent_id": self.child, "title": "x"})[0], 403)
        self.assertEqual(self.store.q1("SELECT title FROM pages WHERE id=?", (self.child,))["title"], "Child")

    def test_root_is_the_top_of_the_path_and_outer_pages_are_not_listed(self):
        mentioner = self.store.create({"title": "Mentioner", "content": [
            {"id": "m1", "type": "paragraph", "props": {}, "children": [], "content": [
                {"type": "pageMention", "props": {"pageId": self.grand}}]}]})["id"]
        self.assertIn(mentioner, [b["id"] for b in self.store.page(self.grand)["backlinks"]])
        st, _, body = self.read("GET", f"/api/pages/{self.grand}")
        page = json.loads(body)
        self.assertEqual([p["title"] for p in page["path"]], ["Root", "Child", "Grand"])
        self.assertNotIn(mentioner, [b["id"] for b in page["backlinks"]])
        st, _, body = self.read("GET", f"/api/pages/{self.root}")
        self.assertEqual([p["title"] for p in json.loads(body)["path"]], ["Root"])
        self.assertEqual(json.loads(body)["parent_id"], None)

    def test_mention_of_an_outside_page_is_404(self):
        self.store.update(self.child, {"content": [
            {"id": "c1", "type": "paragraph", "props": {}, "children": [], "content": [
                {"type": "pageMention", "props": {"pageId": self.outside}}]}]})
        self.assertEqual(self.read("GET", f"/api/pages/{self.child}")[0], 200)
        self.assertEqual(self.read("GET", f"/api/pages/{self.outside}")[0], 404)

    def test_collab_stream_of_an_outside_page_is_404(self):
        self.assertEqual(self.read("GET", f"/api/collab/{self.outside}?since=0")[0], 404)

    def test_relation_values_and_targets_outside_the_tree_are_blanked(self):
        other_db = self.store.create({"title": "Other", "kind": "database", "parent_id": self.top,
                                      "schema": {"title_name": "Name", "properties": []}})["id"]
        outside_row = self.store.create({"title": "far", "parent_id": other_db})["id"]
        db = self.store.create({"title": "Tasks", "kind": "database", "parent_id": self.root, "schema": {
            "title_name": "Name", "properties": [{"id": "rel1", "name": "Link", "type": "relation",
                                                  "database_id": other_db}]}})["id"]
        row = self.store.create({"title": "r", "parent_id": db,
                                 "props": {"rel1": [self.child, outside_row]}})["id"]
        st, _, body = self.read("GET", f"/api/pages/{db}")
        page = json.loads(body)
        self.assertEqual(page["schema"]["properties"][0]["database_id"], "")
        self.assertEqual(page["rows"][0]["props"], {"rel1": [self.child]})
        st, _, body = self.read("GET", f"/api/pages/{row}")
        self.assertEqual(json.loads(body)["props"], {"rel1": [self.child]})
        self.assertEqual(json.loads(body)["database"]["schema"]["properties"][0]["database_id"], "")
        st, _, body = self.read("GET", f"/api/databases/{db}/rows")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["results"][0]["props"], {"rel1": [self.child]})

    def test_row_of_an_outside_database_hides_its_title(self):
        db = self.store.create({"title": "Secret DB", "kind": "database", "parent_id": self.top,
                                "schema": {"title_name": "Name", "properties": []}})["id"]
        row = self.store.create({"title": "shared row", "parent_id": db})["id"]
        share, tok = self.store.create_share(row, "read")
        st, _, body = self.sreq("GET", f"/s/{tok}/api/pages/{row}")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["database"]["title"], "")
        self.assertNotIn("Secret DB", body.decode())

    def test_guest_html_boot_headers_and_no_host_skin(self):
        self.app.c.extra_head = "<meta name=\"host-marker\">"
        self.app.c.extra_body = "<div id=\"host-marker-body\"></div>"
        with tempfile.TemporaryDirectory() as d:
            Path(d, "index.html").write_text(INDEX, encoding="utf-8")
            with mock.patch("carnet.server.STATIC", Path(d)):
                st, hdrs, body = self.sreq("GET", f"/s/{self.read_tok}/")
                st2, _, body2 = self.sreq("GET", f"/s/{self.read_tok}/p/{self.child}")
        self.assertEqual(st, 200)
        text = body.decode()
        self.assertIn('"guest"', text)
        self.assertIn(f'<base href="/s/{self.read_tok}/">', text)
        self.assertNotIn("host-marker", text)
        self.assertEqual(st2, 200)
        self.assertEqual(hdrs["X-Robots-Tag"], "noindex")
        self.assertEqual(hdrs["Referrer-Policy"], "no-referrer")
        self.assertEqual(hdrs["X-Frame-Options"], "DENY")
        self.assertIsNone(hdrs.get("Set-Cookie"))
        self.assertIn("connect-src 'self'", hdrs["Content-Security-Policy"])

    def test_bootstrap_lists_only_the_tree_and_no_settings(self):
        self.store.set_settings({"theme": "x"})
        st, _, body = self.read("GET", "/api/bootstrap")
        data = json.loads(body)
        self.assertEqual(st, 200)
        self.assertEqual(sorted(p["title"] for p in data["tree"]), ["Child", "Grand", "Root"])
        self.assertEqual(data["settings"], {})
        self.assertFalse(data["info"]["ai"]["enabled"])
        self.assertFalse(data["info"]["offline"])
        self.assertEqual(data["info"]["guest"]["root"], self.root)
        self.assertEqual(data["info"]["guest"]["kind"], "read")

    def test_logs_never_carry_the_token(self):
        with self.assertLogs("carnet", "INFO") as logs:
            self.read("GET", f"/api/pages/{self.child}")
        self.assertTrue(logs.output)
        self.assertFalse(any(self.read_tok in line for line in logs.output), logs.output)


class EditLinkTests(ShareCase):
    def test_create_trash_and_restore_a_sub_page(self):
        st, _, body = self.edit("POST", "/api/pages", {"parent_id": self.root, "title": "Made"})
        self.assertEqual(st, 200, body)
        made = json.loads(body)
        self.assertEqual([p["title"] for p in made["path"]], ["Root", "Made"])
        self.assertEqual(self.edit("DELETE", f"/api/pages/{made['id']}")[0], 200)
        self.assertEqual([t["id"] for t in json.loads(self.edit("GET", "/api/trash")[2])["results"]], [made["id"]])
        self.assertEqual(self.edit("GET", f"/api/pages/{made['id']}")[0], 404)
        self.assertEqual(self.edit("POST", f"/api/pages/{made['id']}/restore")[0], 200)
        self.assertEqual(self.edit("GET", f"/api/pages/{made['id']}")[0], 200)

    def test_forever_and_trashing_the_root_are_refused(self):
        self.assertEqual(self.edit("DELETE", f"/api/pages/{self.child}?forever=1")[0], 403)
        self.assertEqual(self.store.q1("SELECT 1 FROM pages WHERE id=?", (self.child,)) is not None, True)
        self.assertEqual(self.edit("DELETE", f"/api/pages/{self.root}")[0], 403)
        self.assertEqual(self.edit("POST", f"/api/pages/{self.root}/move", {"parent_id": self.child})[0], 403)

    def test_move_to_an_outside_parent_is_404_and_the_page_stays(self):
        self.assertEqual(self.edit("POST", f"/api/pages/{self.child}/move", {"parent_id": self.outside})[0], 404)
        self.assertEqual(self.edit("POST", f"/api/pages/{self.child}/move", {})[0], 404)
        self.assertTrue(self.store.in_tree(self.root, self.child))

    def test_move_and_duplicate_inside_the_tree(self):
        st, _, body = self.edit("POST", f"/api/pages/{self.grand}/move", {"parent_id": self.root})
        self.assertEqual(st, 200, body)
        self.assertTrue(self.store.in_tree(self.root, self.grand))
        st, _, body = self.edit("POST", f"/api/pages/{self.child}/duplicate")
        self.assertEqual(st, 200, body)
        self.assertTrue(self.store.in_tree(self.root, json.loads(body)["id"]))

    def test_body_keys_are_limited_and_a_guest_cannot_pass_parent_or_favorite(self):
        st, _, body = self.edit("POST", f"/api/pages/{self.child}", {
            "title": "New", "favorite": 1, "parent_id": self.outside, "is_template": 1, "append": True})
        self.assertEqual(st, 200, body)
        row = self.store.page(self.child)
        self.assertEqual(row["title"], "New")
        self.assertIsNone(row["favorite"])
        self.assertEqual(row["parent_id"], self.root)
        self.assertFalse(row["is_template"])

    def test_pasted_javascript_link_comes_back_as_plain_text(self):
        block = {"id": "p1", "type": "paragraph", "props": {}, "children": [], "content": [
            {"type": "link", "href": "javascript:alert(1)",
             "content": [{"type": "text", "text": "click me", "styles": {}}]}]}
        st, _, body = self.edit("POST", f"/api/pages/{self.child}", {"content": [block]})
        self.assertEqual(st, 200, body)
        st, _, body = self.read("GET", f"/api/pages/{self.child}")
        self.assertNotIn("javascript", body.decode())
        self.assertIn("click me", body.decode())

    def test_restoring_under_a_trashed_parent_is_refused(self):
        self.assertEqual(self.edit("DELETE", f"/api/pages/{self.grand}")[0], 200)
        self.assertEqual(self.edit("DELETE", f"/api/pages/{self.child}")[0], 200)
        self.assertEqual(self.edit("POST", f"/api/pages/{self.grand}/restore")[0], 409)
        self.assertEqual(self.edit("POST", f"/api/pages/{self.child}/restore")[0], 200)
        self.assertEqual(self.edit("POST", f"/api/pages/{self.grand}/restore")[0], 200)

    def test_trash_list_is_limited_to_the_tree(self):
        self.store.trash(self.outside)
        self.edit("DELETE", f"/api/pages/{self.grand}")
        ids = [t["id"] for t in json.loads(self.edit("GET", "/api/trash")[2])["results"]]
        self.assertEqual(ids, [self.grand])

    def test_database_row_creation_and_relation_scope(self):
        db = self.store.create({"title": "Tasks", "kind": "database", "parent_id": self.root,
                                "schema": {"title_name": "Name", "properties": [
                                    {"id": "u1", "name": "Site", "type": "url"}]}})["id"]
        st, _, body = self.edit("POST", f"/api/databases/{db}/rows",
                                {"title": "row", "props": {"Site": "javascript:alert(2)"}})
        self.assertEqual(st, 200, body)
        self.assertEqual(json.loads(body)["props"], {})
        self.assertEqual(self.edit("POST", f"/api/databases/{self.outside}/rows", {"title": "x"})[0], 404)

    def test_template_use_needs_template_and_parent_in_tree(self):
        tpl = self.store.create({"title": "Tpl", "parent_id": self.root, "is_template": True})["id"]
        st, _, body = self.edit("POST", f"/api/templates/{tpl}/use", {"parent_id": self.child, "title": "From"})
        self.assertEqual(st, 200, body)
        self.assertEqual(self.edit("POST", f"/api/templates/{tpl}/use", {"parent_id": self.outside})[0], 404)


class UploadTests(ShareCase):
    def test_upload_into_the_tree_is_served_under_the_link(self):
        st, _, body = self.edit("POST", "/api/files", headers={"X-Page-Id": self.child, "X-Filename": "a.txt"},
                                data=b"hello")
        self.assertEqual(st, 200, body)
        url = json.loads(body)["url"]
        self.assertTrue(url.startswith("/files/") and url.endswith("/a.txt"), url)   # the canonical form
        st, _, data = self.sreq("GET", f"/s/{self.read_tok}{url}")                 # what fileUrl() requests
        self.assertEqual((st, data), (200, b"hello"))
        self.assertEqual(self.sreq("GET", url)[0], 404)                              # un-prefixed: not allowlisted

    def test_upload_to_outside_page_or_by_read_link_refused(self):
        self.assertEqual(self.edit("POST", "/api/files", headers={"X-Page-Id": self.outside}, data=b"x")[0], 404)
        self.assertEqual(self.edit("POST", "/api/files", data=b"x")[0], 400)
        self.assertEqual(self.read("POST", "/api/files", headers={"X-Page-Id": self.child}, data=b"x")[0], 403)

    def test_file_of_an_outside_page_is_404_even_if_referenced(self):
        fid = self.store.add_file("secret.txt", "text/plain", 3, self.outside)
        self.app.c.files_dir.mkdir(parents=True, exist_ok=True)
        (self.app.c.files_dir / fid).write_bytes(b"abc")
        self.store.update(self.child, {"content": [{"id": "i1", "type": "image", "props": {
            "url": f"/files/{fid}/secret.txt"}, "children": []}]})
        self.assertEqual(self.read("GET", f"/files/{fid}/secret.txt")[0], 404)

    def test_twenty_mb_plus_one_is_413(self):
        st, _, _ = self.edit("POST", "/api/files", headers={"X-Page-Id": self.child},
                             data=b"\0" * (20 * MB + 1))
        self.assertEqual(st, 413)

    def test_quota_is_per_share_and_refused_with_413(self):
        self.app.c.share_quota_mb = 1
        self.assertEqual(self.edit("POST", "/api/files", headers={"X-Page-Id": self.child},
                                   data=b"a" * 600_000)[0], 200)
        self.assertEqual(self.edit("POST", "/api/files", headers={"X-Page-Id": self.child},
                                   data=b"a" * 600_000)[0], 413)


class TokenAndLimitTests(ShareCase):
    def test_revoked_token_is_404(self):
        self.assertEqual(self.read("GET", f"/api/pages/{self.child}")[0], 200)
        self.store.revoke_share(self.read_share["id"])
        self.assertEqual(self.read("GET", f"/api/pages/{self.child}")[0], 404)

    def test_a_revoked_link_reloaded_many_times_never_locks_the_school_out(self):
        self.app.c.share_trusted_proxy = "127.0.0.1"
        self.store.revoke_share(self.read_share["id"])
        school = {"X-Forwarded-For": "198.51.100.9"}
        for _ in range(25):
            self.assertEqual(self.sreq("GET", f"/s/{self.read_tok}/api/bootstrap", headers=school)[0], 404)
        _, edit_tok = self.store.create_share(self.root, "edit")
        self.assertEqual(self.sreq("GET", f"/s/{edit_tok}/api/bootstrap", headers=school)[0], 200)

    def test_bad_tokens_lock_out_the_ip_only(self):
        """Ten guesses lock the address for guessing (unknown tokens get 429). Its valid links keep working, and
        other addresses are not touched."""
        self.app.c.share_trusted_proxy = "127.0.0.1"
        bogus = "A" * 22
        for _ in range(10):
            st, _, _ = self.sreq("GET", f"/s/{bogus}/api/bootstrap", headers={"X-Forwarded-For": "198.51.100.7"})
            self.assertEqual(st, 404)
        st, _, _ = self.sreq("GET", f"/s/{bogus}/api/bootstrap", headers={"X-Forwarded-For": "198.51.100.7"})
        self.assertEqual(st, 429)
        st, _, _ = self.sreq("GET", f"/s/{self.read_tok}/api/bootstrap",
                             headers={"X-Forwarded-For": "198.51.100.7"})
        self.assertEqual(st, 200)
        st, _, _ = self.sreq("GET", f"/s/{self.read_tok}/api/bootstrap",
                             headers={"X-Forwarded-For": "198.51.100.8"})
        self.assertEqual(st, 200)

    def test_a_locked_address_keeps_its_valid_links(self):
        """Without a trusted proxy every guest shares the proxy's address: ten unknown tokens from it must not lock
        out the guests holding a valid link. Only the guessing is refused."""
        self.assertEqual(self.sreq("GET", "/s/" + "A" * 22 + "/api/bootstrap")[0], 404)  # peer 127.0.0.1, no proxy set
        for _ in range(9):
            self.sreq("GET", "/s/" + "A" * 22 + "/api/bootstrap")
        self.assertEqual(self.sreq("GET", "/s/" + "B" * 22 + "/api/bootstrap")[0], 429)   # locked for guessing
        self.assertEqual(self.read("GET", "/api/bootstrap")[0], 200)                       # known link still works
        self.assertEqual(self.sreq("GET", "/s/" + "C" * 22 + "/api/bootstrap")[0], 429)

    def test_share_entry_warns_at_start_when_exposed_without_a_trusted_proxy(self):
        from carnet.share import check_config
        self.app.c.share_host = "0.0.0.0"
        self.app.c.share_trusted_proxy = ""
        with self.assertLogs("carnet", "WARNING") as cm:
            check_config(self.app.c)
        self.assertIn("CARNET_SHARE_TRUSTED_PROXY", cm.output[0])

    def test_no_start_warning_on_loopback_or_with_a_trusted_proxy(self):
        from carnet.share import check_config
        for host, proxy in (("127.0.0.1", ""), ("0.0.0.0", "127.0.0.1")):
            self.app.c.share_host, self.app.c.share_trusted_proxy = host, proxy
            with self.assertNoLogs("carnet", "WARNING"):
                check_config(self.app.c)

    def test_untrusted_peer_gets_no_answer_when_a_proxy_is_set(self):
        self.app.c.share_trusted_proxy = "10.9.9.9"
        with self.assertRaises((http.client.HTTPException, ConnectionError)):
            conn = http.client.HTTPConnection("127.0.0.1", self.sport, timeout=10)
            conn.request("GET", f"/s/{self.read_tok}/api/bootstrap")
            conn.getresponse()

    def test_unexpected_error_is_a_generic_500(self):
        with mock.patch("carnet.share.ShareAPI.handle", side_effect=RuntimeError("secret-detail")), \
                self.assertLogs("carnet", "ERROR"):
            st, hdrs, body = self.read("GET", "/api/bootstrap")
        self.assertEqual(st, 500)
        self.assertEqual(json.loads(body), {"error": "internal error"})
        self.assertNotIn(b"secret-detail", body)
        self.assertEqual(hdrs["X-Robots-Tag"], "noindex")

    def test_deep_or_broken_json_is_400_never_500(self):
        deep = ("[" * 100_000 + "]" * 100_000).encode()
        self.assertEqual(self.edit("POST", f"/api/pages/{self.child}", data=deep)[0], 400)
        self.assertEqual(self.edit("POST", f"/api/pages/{self.child}", data=b"\xff\xfe{")[0], 400)
        self.assertEqual(self.edit("POST", f"/api/pages/{self.child}", data=b"{")[0], 400)
        self.assertEqual(self.edit("POST", f"/api/pages/{self.child}", data=b"[1]")[0], 400)

    def test_paths_outside_the_link_and_unknown_tokens_are_404(self):
        self.assertEqual(self.sreq("GET", "/s/short")[0], 404)
        self.assertEqual(self.sreq("GET", f"/s/{'B' * 22}/api/bootstrap")[0], 404)
        self.assertEqual(self.sreq("GET", f"/s/{self.read_tok}/../api/bootstrap")[0], 404)


class LimiterUnitTests(unittest.TestCase):
    def test_token_bucket_burst_and_refill_per_ip(self):
        from carnet.share import RateLimiter
        now = [0.0]
        rl = RateLimiter(clock=lambda: now[0])
        self.assertEqual(sum(rl.allow("1.2.3.4") for _ in range(500)), 400)
        now[0] += 1.0
        self.assertEqual(sum(rl.allow("1.2.3.4") for _ in range(500)), 60)
        self.assertTrue(rl.allow("5.6.7.8"))

    def test_lockout_after_ten_bad_tokens_for_15_minutes(self):
        from carnet.share import RateLimiter
        now = [0.0]
        rl = RateLimiter(clock=lambda: now[0])
        for _ in range(9):
            rl.bad_token("ip")
        self.assertFalse(rl.locked("ip"))
        rl.bad_token("ip")
        self.assertTrue(rl.locked("ip"))
        self.assertFalse(rl.locked("other"))
        now[0] += 899
        self.assertTrue(rl.locked("ip"))
        now[0] += 2
        self.assertFalse(rl.locked("ip"))

    def test_sse_streams_capped_per_ip_and_per_page(self):
        from carnet.share import RateLimiter
        rl = RateLimiter()
        for i in range(40):                       # a whole class behind one school address
            self.assertTrue(rl.open_stream("ip", f"p{i}"))
        self.assertFalse(rl.open_stream("ip", "p99"))
        rl.close_stream("ip", "p0")
        self.assertTrue(rl.open_stream("ip", "p99"))
        for i in range(60):
            self.assertTrue(rl.open_stream(f"x{i}", "same"))
        self.assertFalse(rl.open_stream("fresh", "same"))

    def test_memory_stays_bounded(self):
        from carnet.share import RateLimiter
        rl = RateLimiter()
        for i in range(RateLimiter.MAX_KEYS + 500):
            ip = f"10.{i // 65536 % 256}.{i // 256 % 256}.{i % 256}"
            rl.allow(ip)
            rl.bad_token(ip)
        self.assertLessEqual(len(rl._buckets), RateLimiter.MAX_KEYS)
        self.assertLessEqual(len(rl._bad), RateLimiter.MAX_KEYS)


class FixRound1Tests(ShareCase):
    """Review fix round 1: leaks (I1-I3), reservations (I4), limits (M1, M3, M8)."""

    def setUp(self):
        super().setUp()
        self.app.c.ai_name = "SecretAI"
        self.app.c.ai_model = "secret-model-x"
        self.app.c.base_path = "/owner-base-zz"

    def test_I1_bootstrap_and_boot_leak_no_ai_config_or_owner_base(self):
        st, _, body = self.read("GET", "/api/bootstrap")
        text = body.decode()
        info = json.loads(body)["info"]
        self.assertEqual(st, 200)
        self.assertEqual(info["ai"], {"enabled": False})
        self.assertEqual(set(info) - {"guest"}, {"version", "title", "lang", "theme", "max_upload_mb",
                                                 "grammar", "offline", "ai"})
        for absent in ("SecretAI", "secret-model-x", "owner-base-zz"):
            self.assertNotIn(absent, text)
        with tempfile.TemporaryDirectory() as d:
            Path(d, "index.html").write_text(INDEX, encoding="utf-8")
            with mock.patch("carnet.server.STATIC", Path(d)):
                _, _, html_body = self.sreq("GET", f"/s/{self.read_tok}/")
        html_text = html_body.decode()
        for absent in ("models", "SecretAI", "secret-model-x", "owner-base-zz"):
            self.assertNotIn(absent, html_text)
        self.assertIn(f'"base": "/s/{self.read_tok}"', html_text)

    def test_I2_row_of_outside_database_hides_schema_names_options_and_ids(self):
        db = self.store.create({"title": "Payroll", "kind": "database", "parent_id": self.top, "schema": {
            "title_name": "Name", "properties": [
                {"id": "sec1", "name": "SecretProp", "type": "select",
                 "options": [{"id": "o1", "name": "SecretOpt", "color": "red"}]}]}})["id"]
        row = self.store.create({"title": "shared row", "parent_id": db, "props": {"sec1": ["o1"]}})["id"]
        _, tok = self.store.create_share(row, "read")
        st, _, body = self.sreq("GET", f"/s/{tok}/api/pages/{row}")
        text = body.decode()
        self.assertEqual(st, 200)
        for absent in ("SecretProp", "SecretOpt", "Payroll", db):
            self.assertNotIn(absent, text)
        page = json.loads(body)
        self.assertEqual(page["database"]["schema"], {"title_name": "", "properties": []})
        self.assertNotIn("props", page)

    def test_I3_titled_mention_of_outside_page_is_blanked_wherever_it_sits(self):
        self.store.update(self.child, {"content": [
            {"id": "p1", "type": "paragraph", "props": {}, "content": [
                {"type": "pageMention", "props": {"pageId": self.outside, "title": "TopSecretTitle"}}],
             "children": [
                {"id": "p2", "type": "paragraph", "props": {}, "children": [], "content": [
                    {"type": "pageMention", "props": {"pageId": self.grand, "title": "InTreeTitle"}}]}]}]})
        st, _, body = self.read("GET", f"/api/pages/{self.child}")
        text = body.decode()
        self.assertEqual(st, 200)
        self.assertNotIn("TopSecretTitle", text)
        self.assertIn(self.outside, text)                  # the node and its pageId stay (greyed in the UI)
        self.assertIn("InTreeTitle", text)                 # in-tree titles are unchanged

    def test_I4_concurrent_uploads_cannot_overshoot_the_quota(self):
        self.app.c.share_quota_mb = 1                      # 1 MiB; each upload declares 600 000 bytes
        results: list[int] = []

        def go():
            results.append(self.edit("POST", "/api/files", headers={"X-Page-Id": self.child},
                                     data=b"a" * 600_000)[0])
        threads = [threading.Thread(target=go) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(200), 1, results)
        self.assertLessEqual(self.edit_quota_bytes(), 1024 * 1024)

    def edit_quota_bytes(self):
        ids = list(self.store.tree_ids(self.root))
        marks = ",".join("?" * len(ids))
        return self.store.q1(f"SELECT COALESCE(SUM(size),0) AS n FROM files WHERE page_id IN ({marks})",
                             tuple(ids))["n"]

    def test_I4_upload_without_content_length_is_411(self):
        import socket
        s = socket.create_connection(("127.0.0.1", self.sport), timeout=10)
        s.sendall((f"POST /s/{self.edit_tok}/api/files HTTP/1.1\r\nHost: x\r\nX-Page-Id: {self.child}\r\n"
                   "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n3\r\nabc\r\n0\r\n\r\n").encode())
        reply = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            reply += chunk
        s.close()
        self.assertTrue(reply.startswith(b"HTTP/1.1 411"), reply[:80])

    def test_M1_read_link_is_refused_on_every_write_route_of_the_tree(self):
        self.assertEqual(self.read("POST", f"/api/pages/{self.child}/move", {"parent_id": self.root})[0], 403)
        self.assertEqual(self.read("POST", f"/api/pages/{self.child}/duplicate")[0], 403)
        self.assertEqual(self.read("POST", f"/api/databases/{self.child}/rows", {"title": "x"})[0], 403)
        self.assertEqual(self.read("POST", "/api/files", headers={"X-Page-Id": self.child}, data=b"x")[0], 403)

    def test_M3_recursion_in_the_api_is_400(self):
        from carnet.share import ShareAPI
        with mock.patch.object(ShareAPI, "_route", side_effect=RecursionError):
            st, _, body = self.edit("GET", f"/api/pages/{self.child}")
        self.assertEqual(st, 400)
        self.assertNotIn(b"Traceback", body)

    def test_M8_the_store_hears_about_a_share_at_most_once_a_minute_per_process(self):
        with mock.patch.object(self.store, "touch_share", wraps=self.store.touch_share) as touch:
            for _ in range(5):
                self.assertEqual(self.read("GET", f"/api/pages/{self.child}")[0], 200)
        self.assertEqual(touch.call_count, 1)


class FixRound2Tests(ShareCase):
    """Review fix round 2: snippets and previews from blanked content (I3), guest writes keep hidden values,
    /init needs an edit link, relation filters ignored for guests."""

    def para(self, *inline):
        return [{"id": "x1", "type": "paragraph", "props": {}, "children": [], "content": list(inline)}]

    def text(self, t):
        return {"type": "text", "text": t, "styles": {}}

    def mention(self, pid, title):
        return {"type": "pageMention", "props": {"pageId": pid, "title": title}}

    def test_F1_backlink_snippet_carries_no_outside_title(self):
        self.store.update(self.grand, {"content": self.para(
            self.text("see "), self.mention(self.child, "Child"), self.text(" and "),
            self.mention(self.outside, "OutsideSecretTitle"))})
        self.assertIn("OutsideSecretTitle", self.store.page(self.child)["backlinks"][0]["snippet"])   # owner: real
        st, _, body = self.read("GET", f"/api/pages/{self.child}")
        bl = json.loads(body)["backlinks"]
        self.assertEqual(st, 200)
        self.assertEqual([b["id"] for b in bl], [self.grand])
        self.assertIn("see", bl[0]["snippet"])
        self.assertNotIn("OutsideSecretTitle", bl[0]["snippet"])
        self.assertNotIn("OutsideSecretTitle", body.decode())

    def test_F1_row_preview_carries_no_outside_title_on_rows_and_db_page(self):
        db = self.store.create({"title": "Tasks", "kind": "database", "parent_id": self.root,
                                "schema": {"title_name": "Name", "properties": []}})["id"]
        row = self.store.create({"title": "r", "parent_id": db})["id"]
        self.store.update(row, {"content": self.para(self.text("ref "), self.mention(self.outside,
                                                                                     "OutsideSecretTitle"))})
        self.assertIn("OutsideSecretTitle", self.store.rows(db)[0]["preview"])                     # owner: real
        st, _, body = self.read("GET", f"/api/databases/{db}/rows")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["results"][0]["preview"], "ref")
        st, _, body = self.read("GET", f"/api/pages/{db}")
        self.assertNotIn("OutsideSecretTitle", body.decode())
        self.assertEqual(json.loads(body)["rows"][0]["preview"], "ref")

    def test_F2_guest_save_keeps_the_real_outside_title(self):
        self.store.update(self.child, {"content": self.para(self.mention(self.outside, "OutsideRealTitle"))})
        st, _, body = self.edit("GET", f"/api/pages/{self.child}")
        content = json.loads(body)["content"]
        self.assertNotIn("OutsideRealTitle", body.decode())
        st, _, body = self.edit("POST", f"/api/pages/{self.child}", {"content": content})
        self.assertEqual(st, 200, body)
        self.assertIn('"title": "Outside"', json.dumps(self.store.page(self.child)["content"]))   # the page's real title
        # a client that sends a made-up title does not overwrite the real one either
        forged = self.para(self.mention(self.outside, "ForgedTitle"))
        self.assertEqual(self.edit("POST", f"/api/pages/{self.child}", {"content": forged})[0], 200)
        stored = json.dumps(self.store.page(self.child)["content"])
        self.assertIn('"title": "Outside"', stored)
        self.assertNotIn("ForgedTitle", stored)

    def test_F2_guest_save_keeps_relations_to_outside_pages(self):
        rdb = self.store.create({"title": "Tasks", "kind": "database", "parent_id": self.root, "schema": {
            "title_name": "Name", "properties": [{"id": "rel1", "name": "Link", "type": "relation",
                                                  "database_id": ""}]}})["id"]
        row = self.store.create({"title": "row", "parent_id": rdb,
                                 "props": {"rel1": [self.outside, self.child]}})["id"]
        self.assertEqual(json.loads(self.edit("GET", f"/api/pages/{row}")[2])["props"], {"rel1": [self.child]})
        st, _, body = self.edit("POST", f"/api/pages/{row}", {"title": "row2", "props": {"rel1": []}})
        self.assertEqual(st, 200, body)
        self.assertEqual(self.store.page(row)["title"], "row2")
        self.assertEqual(self.store.page(row)["props"], {"rel1": [self.outside]})

    def test_F2_guest_save_of_a_row_in_an_outside_database_keeps_its_values(self):
        odb = self.store.create({"title": "Secret", "kind": "database", "parent_id": self.top,
                                 "schema": {"title_name": "Name", "properties": [
                                     {"id": "x", "name": "X", "type": "text"}]}})["id"]
        row = self.store.create({"title": "r", "parent_id": odb, "props": {"x": "hidden value"}})["id"]
        _, tok = self.store.create_share(row, "edit")
        st, _, _ = self.sreq("POST", f"/s/{tok}/api/pages/{row}", {"title": "r2", "props": {}})
        self.assertEqual(st, 200)
        self.assertEqual(self.store.page(row)["props"], {"x": "hidden value"})

    def test_F2_guest_schema_keeps_a_hidden_relation_target(self):
        other = self.store.create({"title": "Other", "kind": "database", "parent_id": self.top,
                                   "schema": {"title_name": "Name", "properties": []}})["id"]
        rdb = self.store.create({"title": "Tasks", "kind": "database", "parent_id": self.root, "schema": {
            "title_name": "Name", "properties": [{"id": "rel1", "name": "Link", "type": "relation",
                                                  "database_id": other}]}})["id"]
        schema = json.loads(self.edit("GET", f"/api/pages/{rdb}")[2])["schema"]
        self.assertEqual(schema["properties"][0]["database_id"], "")
        self.assertEqual(self.edit("POST", f"/api/pages/{rdb}", {"schema": schema})[0], 200)
        self.assertEqual(self.store.page(rdb)["schema"]["properties"][0]["database_id"], other)

    def test_F3_init_needs_an_edit_link_awareness_does_not(self):
        st, _, body = self.read("POST", f"/api/collab/{self.child}/init", {})
        self.assertEqual(st, 403)
        st, _, body = self.read("POST", f"/api/collab/{self.child}/awareness", {"data": ""})
        self.assertNotIn(b"read-only", body)

    def test_F4_relation_filters_are_ignored_for_guests(self):
        rdb = self.store.create({"title": "Tasks", "kind": "database", "parent_id": self.root, "schema": {
            "title_name": "Name", "properties": [{"id": "rel1", "name": "Link", "type": "relation",
                                                  "database_id": ""}]}})["id"]
        self.store.create({"title": "linked", "parent_id": rdb, "props": {"rel1": [self.outside]}})
        self.store.create({"title": "plain", "parent_id": rdb})
        for key in ("rel1", "Link"):
            st, _, body = self.read("GET", f"/api/databases/{rdb}/rows?{key}={self.outside}")
            self.assertEqual(st, 200)
            self.assertEqual(sorted(r["title"] for r in json.loads(body)["results"]), ["linked", "plain"], key)

    def test_F5_guest_can_clear_an_in_tree_relation(self):
        rdb = self.store.create({"title": "Tasks", "kind": "database", "parent_id": self.root, "schema": {
            "title_name": "Name", "properties": [{"id": "rel1", "name": "Link", "type": "relation",
                                                  "database_id": ""}]}})["id"]
        row = self.store.create({"title": "row", "parent_id": rdb, "props": {"rel1": [self.child]}})["id"]
        st, _, body = self.edit("POST", f"/api/pages/{row}", {"props": {"rel1": []}})
        self.assertEqual(st, 200, body)
        self.assertEqual(self.store.page(row)["props"].get("rel1") or [], [])

    def test_F5_clearing_keeps_the_outside_value_only(self):
        rdb = self.store.create({"title": "Tasks", "kind": "database", "parent_id": self.root, "schema": {
            "title_name": "Name", "properties": [{"id": "rel1", "name": "Link", "type": "relation",
                                                  "database_id": ""}]}})["id"]
        row = self.store.create({"title": "row", "parent_id": rdb,
                                 "props": {"rel1": [self.outside, self.child]}})["id"]
        self.assertEqual(self.edit("POST", f"/api/pages/{row}", {"props": {"rel1": []}})[0], 200)
        self.assertEqual(self.store.page(row)["props"], {"rel1": [self.outside]})

    def test_F5_guest_create_refuses_an_outside_relation_target(self):
        other = self.store.create({"title": "Other", "kind": "database", "parent_id": self.top,
                                   "schema": {"title_name": "Name", "properties": []}})["id"]
        st, _, body = self.edit("POST", "/api/pages", {"parent_id": self.root, "kind": "database", "title": "New",
                                                        "schema": {"title_name": "Name", "properties": [
                                                            {"id": "r1", "name": "Link", "type": "relation",
                                                             "database_id": other}]}})
        self.assertEqual(st, 200, body)
        new = json.loads(body)["id"]
        self.assertEqual(self.store.page(new)["schema"]["properties"][0]["database_id"], "")

    def test_F6_hidden_view_filter_is_not_shown_and_survives_guest_saves(self):
        rdb = self.store.create({"title": "Tasks", "kind": "database", "parent_id": self.root, "schema": {
            "title_name": "Name", "properties": [{"id": "rel1", "name": "Link", "type": "relation",
                                                  "database_id": ""}]}})["id"]
        hidden = {"prop": "rel1", "op": "contains", "value": [self.outside]}
        title_f = {"prop": "__title", "op": "contains", "value": "x"}
        self.store.update(rdb, {"views": [{"id": "v1", "name": "Table", "type": "table",
                                           "filters": [hidden, title_f]}]})
        st, _, body = self.edit("GET", f"/api/pages/{rdb}")
        self.assertEqual(st, 200)
        self.assertNotIn(self.outside, body.decode())
        views = json.loads(body)["views"]
        self.assertEqual(views[0]["filters"], [title_f])
        # the guest saves its view back unchanged: the hidden filter stays
        self.assertEqual(self.edit("POST", f"/api/pages/{rdb}", {"views": views})[0], 200)
        self.assertEqual(self.store.page(rdb)["views"][0]["filters"], [title_f, hidden])
        # the guest removes its own filter: the hidden one still stays
        views[0]["filters"] = []
        self.assertEqual(self.edit("POST", f"/api/pages/{rdb}", {"views": views})[0], 200)
        self.assertEqual(self.store.page(rdb)["views"][0]["filters"], [hidden])
        # a guest-sent filter naming an outside page is not stored
        views[0]["filters"] = [{"prop": "rel1", "op": "contains", "value": [self.outside]}]
        self.assertEqual(self.edit("POST", f"/api/pages/{rdb}", {"views": views})[0], 200)
        self.assertEqual(self.store.page(rdb)["views"][0]["filters"], [hidden])


class FixRound4Tests(ShareCase):
    """Review fix round 4: guest prop keys are canonical ids before any protection runs; guest views are normalised."""

    def rel_db(self):
        rdb = self.store.create({"title": "Tasks", "kind": "database", "parent_id": self.root, "schema": {
            "title_name": "Name", "properties": [{"id": "rel1", "name": "Link", "type": "relation",
                                                  "database_id": ""}]}})["id"]
        row = self.store.create({"title": "row", "parent_id": rdb,
                                 "props": {"rel1": [self.outside, self.child]}})["id"]
        return rdb, row

    def test_R4_alias_key_clears_only_the_in_tree_value(self):
        _, row = self.rel_db()
        st, _, body = self.edit("POST", f"/api/pages/{row}", {"props": {"LINK": []}})
        self.assertEqual(st, 200, body)
        self.assertEqual(self.store.page(row)["props"], {"rel1": [self.outside]})

    def test_R4_duplicate_keys_for_one_property_are_refused(self):
        _, row = self.rel_db()
        st, _, body = self.edit("POST", f"/api/pages/{row}", {"props": {"rel1": [], "Link": [self.child]}})
        self.assertEqual(st, 400, body)
        self.assertEqual(self.store.page(row)["props"], {"rel1": [self.outside, self.child]})

    def test_R4_unknown_prop_keys_are_dropped(self):
        rdb, row = self.rel_db()
        st, _, body = self.edit("POST", f"/api/pages/{row}", {"props": {"LINK": [], "ghost": "x"}})
        self.assertEqual(st, 200, body)
        self.assertEqual(self.store.page(row)["props"], {"rel1": [self.outside]})

    def test_R4_non_object_props_are_400(self):
        _, row = self.rel_db()
        self.assertEqual(self.edit("POST", f"/api/pages/{row}", {"props": ["rel1"]})[0], 400)

    def test_R4_views_with_junk_filters_are_normalised_on_read(self):
        rdb = self.store.create({"title": "Tasks", "kind": "database", "parent_id": self.root, "schema": {
            "title_name": "Name", "properties": []}})["id"]
        title_f = {"prop": "__title", "op": "contains", "value": "x"}
        self.store.update(rdb, {"views": [{"id": "v1", "name": "T", "type": "table", "filters": [title_f]}]})
        with self.store.tx():
            self.store.x("UPDATE pages SET views=? WHERE id=?", (json.dumps([
                {"id": "v1", "name": "T", "type": "table", "filters": [self.outside, title_f, 7]},
                {"id": "v2", "name": "U", "type": "table", "filters": "junk"},
                "not a view"]), rdb))
        st, _, body = self.edit("GET", f"/api/pages/{rdb}")
        self.assertEqual(st, 200)
        self.assertNotIn(self.outside, body.decode())
        views = json.loads(body)["views"]
        self.assertEqual(views, [{"id": "v1", "name": "T", "type": "table", "filters": [title_f]},
                                 {"id": "v2", "name": "U", "type": "table", "filters": []}])

    def test_R4_guest_views_with_junk_filters_are_not_stored(self):
        rdb = self.store.create({"title": "Tasks", "kind": "database", "parent_id": self.root, "schema": {
            "title_name": "Name", "properties": []}})["id"]
        title_f = {"prop": "__title", "op": "contains", "value": "x"}
        st, _, body = self.edit("POST", f"/api/pages/{rdb}", {"views": [
            {"id": "v1", "name": "T", "type": "table", "filters": [self.outside, title_f, 7]},
            {"id": "v2", "name": "U", "type": "table", "filters": "junk"},
            "not a view"]})
        self.assertEqual(st, 200, body)
        self.assertNotIn(self.outside, json.dumps(self.store.page(rdb)["views"]))
        stored = [v for v in self.store.page(rdb)["views"]]
        self.assertEqual([v["id"] for v in stored], ["v1", "v2"])
        self.assertEqual(stored[0]["filters"], [title_f])
        self.assertEqual(stored[1]["filters"], [])


if __name__ == "__main__":
    unittest.main()


class StreamRevokeRaceTests(ShareCase):
    """A revoke between the token check and hub.join must still end the guest stream."""

    def _race(self, page, tok, do_race):
        from unittest import mock
        orig_join = self.app.hub.join

        def racing_join(*a, **k):
            do_race()                                   # the revoke lands in the window: no subscriber to close yet
            return orig_join(*a, **k)

        out = {}

        def get():
            out["r"] = self.sreq("GET", f"/s/{tok}/api/collab/{page}?since=0")

        with mock.patch.object(self.app.hub, "join", side_effect=racing_join):
            t = threading.Thread(target=get, daemon=True)
            t.start()
            t.join(10)
        # a stream that is not closed keeps pinging, so it would never end: fail fast instead of hanging
        self.assertFalse(t.is_alive(), "the guest stream did not end after the revoke")
        st, _, body = out["r"]
        return st, body.decode()

    def test_revoke_between_token_check_and_join_closes_the_stream(self):
        st, body = self._race(self.root, self.read_tok,
                              lambda: self.store.revoke_share(self.read_share["id"]))
        self.assertEqual(st, 200)
        self.assertIn("event: closed", body)
        self.assertIn('"reason":"revoked"', body)
        self.assertNotIn("event: update", body)

    def test_page_moved_out_of_the_share_between_check_and_join_closes_the_stream(self):
        def move_out():
            self.store.x("UPDATE pages SET parent_id=NULL WHERE id=?", (self.child,))

        st, body = self._race(self.child, self.edit_tok, move_out)
        self.assertIn("event: closed", body)
        self.assertIn('"reason":"scope"', body)


class LinkPreviewTests(ShareCase):
    """Open Graph / Twitter tags for link unfurling: only what the link itself shows."""

    def setUp(self):
        super().setUp()
        import carnet.server as server
        if not (server.STATIC / "index.html").is_file():  # CI runs the tests without building the web app
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            (Path(tmp.name) / "index.html").write_text(
                "<!doctype html><html><head><!--BASE--><title>{{TITLE}}</title><!--EXTRA_HEAD--></head>"
                "<body><script>window.BOOT={{BOOT}}</script><!--EXTRA_BODY--></body></html>", encoding="utf-8")
            patcher = mock.patch.object(server, "STATIC", Path(tmp.name))
            patcher.start()
            self.addCleanup(patcher.stop)

    def meta(self, tok, path="/"):
        st, _, body = self.sreq("GET", f"/s/{tok}{path}")
        self.assertEqual(st, 200)
        return body.decode()

    def test_root_page_has_title_description_and_image(self):
        self.store.update(self.root, {"icon": "📘", "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "Réseau <b>OSPF</b> & cours", "styles": {}}]}]})
        t = self.meta(self.read_tok)
        self.assertIn('<meta property="og:title" content="📘 Root">', t)
        self.assertIn("<title>📘 Root</title>", t)
        self.assertIn("Réseau &lt;b&gt;OSPF&lt;/b&gt; &amp; cours", t)
        self.assertIn(f'property="og:image" content="http://127.0.0.1:{self.sport}/s/{self.read_tok}/assets/og.png"', t)
        self.assertIn('name="twitter:card" content="summary_large_image"', t)

    def test_child_page_url_uses_the_child(self):
        t = self.meta(self.edit_tok, f"/p/{self.child}")
        self.assertIn('og:title" content="Child"', t)
        self.assertIn("read and edit it together", t)

    def test_outside_page_leaks_nothing(self):
        t = self.meta(self.read_tok, f"/p/{self.outside}")
        self.assertNotIn("Outside", t)
        self.assertIn('og:title" content="Carnet"', t)

    def test_trashed_or_unknown_page_leaks_nothing(self):
        t = self.meta(self.read_tok, "/p/zzzzzzzz")
        self.assertIn('og:title" content="Carnet"', t)

    def test_origin_comes_from_config_when_set(self):
        self.app.c.share_origin = "https://share.example.org:8443"
        t = self.meta(self.read_tok)
        self.assertIn(f'og:image" content="https://share.example.org:8443/s/{self.read_tok}/assets/og.png"', t)

    def test_title_is_escaped(self):
        self.store.update(self.root, {"title": '"><script>x</script>'})
        t = self.meta(self.read_tok)
        self.assertNotIn("<script>x", t)


class ScopeCacheTests(ShareCase):
    """The guest scope (tree + linked pages) is reused between requests while the store is not written to. Any
    write drops it at once. Tokens are never cached: a revoked link is refused on the very next request."""

    def test_scope_is_not_recomputed_while_nothing_is_written(self):
        self.assertEqual(self.read("GET", f"/api/pages/{self.child}")[0], 200)
        with mock.patch.object(self.store, "linked_ids", wraps=self.store.linked_ids) as linked:
            for _ in range(3):
                self.assertEqual(self.read("GET", f"/api/pages/{self.child}")[0], 200)
        self.assertEqual(linked.call_count, 0)

    def test_a_write_drops_the_cached_scope(self):
        self.assertEqual(self.read("GET", f"/api/pages/{self.child}")[0], 200)
        self.store.create({"title": "later", "parent_id": self.child})
        with mock.patch.object(self.store, "linked_ids", wraps=self.store.linked_ids) as linked:
            st, _, body = self.read("GET", f"/api/pages/{self.child}")
        self.assertEqual(st, 200)
        self.assertEqual(linked.call_count, 1)
        self.assertIn("later", body.decode())

    def test_a_page_moved_out_of_the_share_is_refused_on_the_next_request(self):
        self.assertEqual(self.read("GET", f"/api/pages/{self.child}")[0], 200)
        self.store.move(self.child, None)
        self.assertEqual(self.read("GET", f"/api/pages/{self.child}")[0], 404)

    def test_revoked_link_is_refused_at_once_even_with_a_warm_scope(self):
        self.assertEqual(self.read("GET", f"/api/pages/{self.child}")[0], 200)
        self.store.revoke_share(self.read_share["id"])
        self.assertEqual(self.read("GET", f"/api/pages/{self.child}")[0], 404)


class GuestFileCacheTests(ShareCase):
    def test_guest_file_is_not_cached_for_a_year(self):
        """A browser keeping a guest's file for a year would show it after the link is revoked."""
        st, _, body = self.edit("POST", "/api/files", headers={"X-Page-Id": self.child, "X-Filename": "a.txt"},
                                data=b"hello")
        url = json.loads(body)["url"]
        st, hdrs, data = self.sreq("GET", f"/s/{self.read_tok}{url}")
        self.assertEqual((st, data), (200, b"hello"))
        cache = hdrs.get("Cache-Control")
        self.assertNotIn("immutable", cache)
        self.assertNotIn("max-age=31536000", cache)
        self.assertIn("no-cache", cache)
