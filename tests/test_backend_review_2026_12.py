"""Regression tests for the backend bugs of the review of 2026-12-22 (one class per area)."""
import http.client
import socket
import time
import unittest
from unittest import mock

from carnet.config import Config
from carnet.server import make_server
from carnet.store import Invalid, Store, Taken
from tests.test_backend_fixes import ServerCase


def _nest(depth):
    node = {"type": "paragraph"}
    for _ in range(depth):
        node = {"type": "x", "children": [node]}
    return node


class OverflowAndInputTests(ServerCase):
    def test_overflowing_rev_is_400_not_500(self):
        st, p = self.call("POST", "/api/pages", {"title": "a"})
        body = b'{"rev":1e400,"content":[]}'
        st, _, out = self.raw("POST", f"/api/pages/{p['id']}", body, {"Content-Type": "application/json"})
        self.assertEqual(st, 400, out)

    def test_overflowing_index_on_move_is_400_not_500(self):
        st, p = self.call("POST", "/api/pages", {"title": "a"})
        st, _, out = self.raw("POST", f"/api/pages/{p['id']}/move", b'{"index":1e400}',
                              {"Content-Type": "application/json"})
        self.assertEqual(st, 400, out)

    def test_non_string_parent_id_is_400_not_500(self):
        st, out = self.call("POST", "/api/pages", {"title": "x", "parent_id": [1]})
        self.assertEqual(st, 400, out)

    def test_range_with_superscript_digit_is_not_a_500(self):
        blob = bytes(range(256)) * 4
        st, _, data = self.raw("POST", "/api/files", blob, {
            "X-Carnet-Upload": "1", "X-Filename": "r.bin", "Content-Type": "application/octet-stream"})
        import json
        url = json.loads(data)["url"]
        st, _, got = self.raw("GET", url, headers={"Range": "bytes=²-"})
        self.assertIn(st, (200, 416), st)
        self.assertNotEqual(st, 500)

    def test_deeply_nested_blocks_over_http_are_400(self):
        body = b'{"title":"x","content":[' + b"[" * 5000 + b"]" * 5000 + b"]}"
        st, _, data = self.raw("POST", "/api/pages", body, {"Content-Type": "application/json"})
        self.assertEqual(st, 400, data[:200])


class StoreBugTests(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")

    def tearDown(self):
        self.s.close()

    def test_deeply_nested_blocks_are_refused_with_invalid(self):
        with self.assertRaises(Invalid):
            self.s.create({"title": "x", "content": [_nest(5000)]})

    def test_reasonable_nesting_is_kept(self):
        p = self.s.create({"title": "x", "content": [_nest(20)]})
        self.assertEqual(len(p["content"]), 1)

    def test_duplicate_of_trashed_page_is_refused(self):
        p = self.s.create({"title": "a"})
        self.s.trash(p["id"])
        with self.assertRaises(Invalid):
            self.s.duplicate(p["id"])
        self.assertEqual(len([r for r in self.s.all_rows() if r["title"] == "a"]), 1)

    def test_trashing_a_trashed_page_keeps_its_trash_date(self):
        p = self.s.create({"title": "a"})
        self.s.trash(p["id"])
        first = self.s.q1("SELECT trashed_at FROM pages WHERE id=?", (p["id"],))["trashed_at"]
        time.sleep(0.01)
        self.s.trash(p["id"])
        again = self.s.q1("SELECT trashed_at FROM pages WHERE id=?", (p["id"],))["trashed_at"]
        self.assertEqual(first, again)

    def test_nesting_deeper_than_the_alive_walk_is_refused(self):
        parent = None
        for i in range(201):                          # depths 0..200: the deepest page still counts as alive
            parent = self.s.create({"title": f"p{i}", "parent_id": parent and parent["id"]})
        self.assertIn(parent["id"], self.s.alive_ids())
        with self.assertRaises(Invalid):
            self.s.create({"title": "too deep", "parent_id": parent["id"]})

    def test_client_id_race_is_409_not_500(self):
        first = self.s.create({"title": "one", "id": "abcdefgh1234"})
        orig = self.s.q1

        def hide_existing(sql, *a):                  # the other request's insert lands between check and write
            if sql.startswith("SELECT 1 FROM pages WHERE id"):
                return None
            return orig(sql, *a)

        with mock.patch.object(self.s, "q1", side_effect=hide_existing):
            with self.assertRaises(Taken):
                self.s.create({"title": "two", "id": first["id"]})


class CollabEmptyCheckTests(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.p = self.s.create({"title": "c"})["id"]

    def tearDown(self):
        self.s.close()

    def test_collab_has_reports_an_empty_log(self):
        self.assertFalse(self.s.collab_has(self.p))
        self.s.collab_append(self.p, b"u")
        self.assertTrue(self.s.collab_has(self.p))

    def test_hub_join_does_not_load_the_whole_log(self):
        from carnet.collab import CollabHub
        hub = CollabHub(self.s)
        self.s.collab_append(self.p, b"u" * 1000)
        with mock.patch.object(self.s, "collab_since", side_effect=AssertionError("loads the log")):
            sub = hub.join(self.p, None, True, "a")
        hello = sub.q.get()[1]
        self.assertFalse(hello["empty"])


class ReadLinkTests(unittest.TestCase):
    def test_read_link_subscriber_writes_no_state(self):
        from carnet.collab import CollabHub
        s = Store(":memory:")
        try:
            pid = s.create({"title": "shared"})["id"]
            hub = CollabHub(s)
            sub = hub.join(pid, "share-1", False, "guest")
            self.assertFalse(sub.needs_snapshot)
            self.assertIsNone(s.collab_last_snapshot(pid))
            self.assertFalse(s.collab_has(pid))
        finally:
            s.close()


class SessionTests(ServerCase):
    def test_non_ascii_session_cookie_is_refused_not_a_crash(self):
        self.assertFalse(self.app.check_session("1999999999.é"))
        self.assertFalse(self.app.check_session("é.é"))


class LoginBodyTests(ServerCase):
    config_kwargs = {"password": "pw"}

    def test_login_body_over_4_kib_is_refused(self):
        body = b'{"password":"' + b"a" * 5000 + b'"}'
        st, _, data = self.raw("POST", "/api/login", body, {"Content-Type": "application/json"})
        self.assertEqual(st, 413, data[:200])

    def test_small_login_still_works(self):
        st, out = self.call("POST", "/api/login", {"password": "pw"})
        self.assertEqual(st, 200, out)

    def test_login_refuses_declared_big_body_without_reading_it(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest("POST", "/api/login")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(10_000_000))
            conn.endheaders()                          # no body sent: the server must answer without waiting
            res = conn.getresponse()
            self.assertEqual(res.status, 413)
        except socket.timeout:
            self.fail("the server waited for a 10 MB login body")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
