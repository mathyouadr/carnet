import hashlib
import os
import sqlite3
import tempfile
import unittest

from carnet import store as store_mod
from carnet.store import Invalid, NotFound, Store


class ShareStoreTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.a = self.s.create({"title": "A"})["id"]
        self.b = self.s.create({"title": "B", "parent_id": self.a})["id"]
        self.c = self.s.create({"title": "C", "parent_id": self.b})["id"]
        self.d = self.s.create({"title": "D"})["id"]

    def tearDown(self):
        self.s.close()

    def test_token_is_stored_hashed(self):
        pid = self.a
        _, token = self.s.create_share(pid, "read")
        rows = self.s.q("SELECT * FROM shares")
        self.assertEqual(len(rows), 1)
        for col in rows[0].keys():
            self.assertNotIn(token, str(rows[0][col]))
        self.assertEqual(rows[0]["token_hash"], hashlib.sha256(token.encode()).hexdigest())
        self.assertEqual(self.s.share_by_token(token)["page_id"], pid)

    def test_revoked_token_is_unknown(self):
        share, token = self.s.create_share(self.a, "edit")
        self.assertIsNotNone(self.s.share_by_token(token))
        self.s.revoke_share(share["id"])
        self.assertIsNone(self.s.share_by_token(token))
        self.assertNotIn(share["id"], [x["id"] for x in self.s.shares()])

    def test_shares_listing_filters_by_page(self):
        s1, _ = self.s.create_share(self.a, "read")
        s2, _ = self.s.create_share(self.d, "read")
        self.assertEqual([x["id"] for x in self.s.shares(self.a)], [s1["id"]])
        self.assertEqual({x["id"] for x in self.s.shares()}, {s1["id"], s2["id"]})
        self.assertEqual(set(self.s.shares()[0].keys()),
                         {"id", "page_id", "kind", "created_at", "last_seen_at"})

    def test_touch_share_throttled(self):
        share, _ = self.s.create_share(self.a, "read")
        self.s.touch_share(share["id"])
        first = self.s.q1("SELECT last_seen_at FROM shares WHERE id=?", (share["id"],))["last_seen_at"]
        self.assertIsNotNone(first)
        self.s.touch_share(share["id"])          # within 60 s: no write
        again = self.s.q1("SELECT last_seen_at FROM shares WHERE id=?", (share["id"],))["last_seen_at"]
        self.assertEqual(first, again)
        self.s.x("UPDATE shares SET last_seen_at='2000-01-01T00:00:00.000Z' WHERE id=?", (share["id"],))
        self.s.touch_share(share["id"])          # old stamp: refreshed
        later = self.s.q1("SELECT last_seen_at FROM shares WHERE id=?", (share["id"],))["last_seen_at"]
        self.assertNotEqual(later, "2000-01-01T00:00:00.000Z")

    def test_in_tree(self):
        self.assertTrue(self.s.in_tree(self.a, self.c))
        self.assertFalse(self.s.in_tree(self.a, self.d))
        self.assertFalse(self.s.in_tree(self.b, self.a))
        self.s.move(self.c, self.d)
        self.assertFalse(self.s.in_tree(self.a, self.c))

    def test_trashed_child_still_in_tree(self):
        self.s.trash(self.b)
        self.assertTrue(self.s.in_tree(self.a, self.b))
        self.assertIn(self.b, self.s.tree_ids(self.a))
        self.assertIn(self.c, self.s.tree_ids(self.a))
        self.assertNotIn(self.d, self.s.tree_ids(self.a))

    def test_shared_roots_of(self):
        share, _ = self.s.create_share(self.a, "read")
        roots = self.s.shared_roots_of(self.c)
        self.assertEqual([r["id"] for r in roots], [share["id"]])
        self.assertEqual(self.s.shared_roots_of(self.d), [])

    def test_collab_log(self):
        self.assertEqual([self.s.collab_append(self.a, bytes([i])) for i in (1, 2, 3)], [1, 2, 3])
        self.assertEqual([seq for seq, _ in self.s.collab_since(self.a, 1)], [2, 3])
        self.s.collab_compact(self.a, upto=2, state=b"S")
        got = self.s.collab_since(self.a, 0)
        self.assertEqual(got[0], (2, b"S"))
        self.assertEqual([seq for seq, _ in got], [2, 3])
        self.assertEqual(self.s.collab_epoch(self.a), 1)
        self.assertEqual(self.s.collab_reset(self.a), 2)
        self.assertEqual(self.s.collab_epoch(self.a), 2)
        self.assertEqual(self.s.collab_since(self.a, 0), [])
        self.assertEqual(self.s.collab_append(self.a, b"x"), 1)

    def test_share_rejects_markdown_folder_and_bad_kind(self):
        with self.assertRaises(Invalid):
            self.s.create_share(self.a, "admin")
        with self.assertRaises(NotFound):
            self.s.create_share("nopage000000", "read")

    def test_share_rejects_template(self):
        t = self.s.create({"title": "T", "is_template": True})["id"]
        with self.assertRaises(Invalid):
            self.s.create_share(t, "read")

    def test_schema_upgrade_is_additive(self):
        # A database written before this change (the SCHEMA prefix that ends at `settings`) must open
        # with the new Store, keep its rows, and gain the new tables without any migration step.
        old_schema = store_mod.SCHEMA.split("CREATE TABLE IF NOT EXISTS shares")[0]
        self.assertNotIn("shares", old_schema)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "old.db")
            old = sqlite3.connect(path)
            old.executescript(old_schema)
            old.execute("INSERT INTO pages(id, title, created_at, updated_at) VALUES "
                        "('oldpage00001', 'Old', '2026-01-01T00:00:00.000Z', '2026-01-01T00:00:00.000Z')")
            old.commit()
            old.close()

            s = Store(path)
            try:
                self.assertEqual(s.q1("SELECT title FROM pages WHERE id='oldpage00001'")["title"], "Old")
                names = {r["name"] for r in s.q("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertTrue({"shares", "collab", "collab_meta"} <= names)
                share, token = s.create_share("oldpage00001", "read")
                self.assertEqual(s.share_by_token(token)["page_id"], "oldpage00001")
                self.assertEqual(s.collab_append("oldpage00001", b"u"), 1)
                self.assertEqual(s.collab_epoch("oldpage00001"), 1)
            finally:
                s.close()


class ShareConfigTest(unittest.TestCase):
    def test_defaults_and_env(self):
        import os
        from unittest import mock
        from carnet.config import Config
        env = {k: v for k, v in os.environ.items() if not k.startswith("CARNET_SHARE_")}
        with mock.patch.dict(os.environ, env, clear=True):
            c = Config.from_env(env_file="/nonexistent/none.env")
            self.assertEqual(c.share_host, "127.0.0.1")
            self.assertIsNone(c.share_port)
            self.assertEqual(c.share_origin, "")
            self.assertEqual(c.share_trusted_proxy, "")
            self.assertEqual(c.share_max_upload_mb, 20)
            self.assertEqual(c.share_quota_mb, 500)
        with mock.patch.dict(os.environ, {"CARNET_SHARE_PORT": "8051", "CARNET_SHARE_HOST": "0.0.0.0",
                                          "CARNET_SHARE_ORIGIN": "https://share.example.org",
                                          "CARNET_SHARE_TRUSTED_PROXY": "10.0.0.1",
                                          "CARNET_SHARE_MAX_UPLOAD_MB": "5",
                                          "CARNET_SHARE_QUOTA_MB": "100"}):
            c = Config.from_env(env_file="/nonexistent/none.env")
            self.assertEqual(c.share_port, 8051)
            self.assertEqual(c.share_host, "0.0.0.0")
            self.assertEqual(c.share_origin, "https://share.example.org")
            self.assertEqual(c.share_trusted_proxy, "10.0.0.1")
            self.assertEqual(c.share_max_upload_mb, 5)
            self.assertEqual(c.share_quota_mb, 100)


class DuplicateSkipsTrashedTest(unittest.TestCase):
    """M4: a copy of a page does not revive trashed descendants (their subtrees are skipped too)."""

    def test_trashed_child_and_its_subtree_are_not_copied(self):
        s = Store(":memory:")
        try:
            a = s.create({"title": "A"})["id"]
            b = s.create({"title": "B", "parent_id": a})["id"]
            s.create({"title": "C", "parent_id": b})
            x = s.create({"title": "X", "parent_id": a})["id"]
            s.create({"title": "Y", "parent_id": x})
            s.trash(x)
            s.duplicate(a)
            counts = {r["title"]: r["n"] for r in s.q("SELECT title, COUNT(*) AS n FROM pages GROUP BY title")}
            self.assertEqual(counts, {"A": 2, "B": 2, "C": 2, "X": 1, "Y": 1})
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
