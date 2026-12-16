"""Owner share management on the main entry: /api/shares and the scope rules that close guest streams."""
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_ai import ServerCase


def _boot_of(case, cls_path=None):
    """The window.BOOT object of the main entry page."""
    with tempfile.TemporaryDirectory() as d:
        Path(d, "index.html").write_text('<html><script>window.BOOT={{BOOT}}</script></html>', encoding="utf-8")
        with mock.patch("carnet.server.STATIC", Path(d)):
            st, _, body = case.raw("GET", "/")
    case.assertEqual(st, 200)
    return json.loads(re.search(r"window\.BOOT=(\{.*\})</script>", body.decode()).group(1))


class SharesOffTests(ServerCase):
    def test_boot_says_sharing_is_off(self):
        self.assertIs(_boot_of(self)["share"], False)

    def test_create_is_409_when_the_share_port_is_not_configured(self):
        pid = self.app.store.create({"title": "A"})["id"]
        st, _, body = self.raw("POST", "/api/shares", body={"page_id": pid, "kind": "read"})
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(body), {"error": "sharing is off"})

    def test_list_is_empty_and_revoke_of_unknown_is_404(self):
        st, _, body = self.raw("GET", "/api/shares")
        self.assertEqual((st, json.loads(body)), (200, {"results": []}))
        self.assertEqual(self.raw("DELETE", "/api/shares/nosuchshare")[0], 404)


class SharesOnTests(ServerCase):
    config_extra = {"share_port": 8099, "share_origin": "https://share.example.org/"}

    def test_boot_says_sharing_is_on(self):
        self.assertIs(_boot_of(self)["share"], True)

    def setUp(self):
        super().setUp()
        self.store = self.app.store
        self.root = self.store.create({"title": "Root"})["id"]
        self.child = self.store.create({"title": "Child", "parent_id": self.root})["id"]
        self.other = self.store.create({"title": "Other", "parent_id": self.root})["id"]

    def create(self, pid, kind="read"):
        st, _, body = self.raw("POST", "/api/shares", body={"page_id": pid, "kind": kind})
        self.assertEqual(st, 200, body)
        return json.loads(body)

    def test_create_returns_url_and_the_token_is_never_listed(self):
        out = self.create(self.root)
        url = out["url"]
        self.assertTrue(url.startswith("https://share.example.org/s/"), url)
        token = url.rsplit("/s/", 1)[1]
        self.assertEqual(out["share"]["kind"], "read")
        self.assertNotIn("token", out["share"])
        st, _, body = self.raw("GET", f"/api/shares?page_id={self.root}")
        self.assertEqual(st, 200)
        self.assertNotIn(token, body.decode())
        results = json.loads(body)["results"]
        self.assertEqual([r["id"] for r in results], [out["share"]["id"]])
        self.assertNotIn("token_hash", results[0])

    def test_invalid_kind_and_unknown_page(self):
        self.assertEqual(self.raw("POST", "/api/shares", body={"page_id": self.root, "kind": "admin"})[0], 400)
        self.assertEqual(self.raw("POST", "/api/shares", body={"page_id": "nosuchpage1", "kind": "read"})[0], 404)

    def test_revoke_closes_streams_joined_with_that_share(self):
        share = self.create(self.root)["share"]
        guest = self.app.hub.join(self.child, share["id"], False, "guest")
        st, _, body = self.raw("DELETE", f"/api/shares/{share['id']}")
        self.assertEqual(st, 200)
        self.assertTrue(guest.closed.is_set())
        self.assertEqual(list(guest.q.queue)[-1], ("closed", {"reason": "revoked"}))
        self.assertEqual(json.loads(self.raw("GET", f"/api/shares?page_id={self.root}")[2])["results"], [])

    def test_moving_a_page_out_of_the_shared_tree_closes_its_guest_stream(self):
        share = self.create(self.root)["share"]
        guest = self.app.hub.join(self.child, share["id"], True, "guest")
        st, _, _ = self.raw("POST", f"/api/pages/{self.child}/move", body={"parent_id": None})
        self.assertEqual(st, 200)
        self.assertTrue(guest.closed.is_set())
        self.assertEqual(list(guest.q.queue)[-1], ("closed", {"reason": "scope"}))

    def test_moving_inside_the_tree_keeps_the_stream(self):
        share = self.create(self.root)["share"]
        guest = self.app.hub.join(self.child, share["id"], True, "guest")
        st, _, _ = self.raw("POST", f"/api/pages/{self.child}/move", body={"parent_id": self.other})
        self.assertEqual(st, 200)
        self.assertFalse(guest.closed.is_set())

    def test_trash_closes_guest_streams(self):
        share = self.create(self.root)["share"]
        guest = self.app.hub.join(self.child, share["id"], True, "guest")
        self.assertEqual(self.raw("DELETE", f"/api/pages/{self.root}")[0], 200)
        self.assertTrue(guest.closed.is_set())
        self.assertEqual(list(guest.q.queue)[-1], ("closed", {"reason": "scope"}))

    def test_delete_forever_of_a_guest_page_closes_its_stream(self):
        share = self.create(self.root)["share"]
        guest = self.app.hub.join(self.child, share["id"], True, "guest")
        self.assertEqual(self.raw("DELETE", f"/api/pages/{self.child}?forever=1")[0], 200)
        self.assertEqual(list(guest.q.queue)[-1], ("closed", {"reason": "scope"}))


if __name__ == "__main__":
    unittest.main()
