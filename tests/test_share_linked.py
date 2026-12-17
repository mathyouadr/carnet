"""A shared page that shows a linked view of a database outside its tree: the guest reads that view's rows."""
import json

from tests.test_share_entry import ShareCase


class LinkedViewShare(ShareCase):
    def setUp(self):
        super().setUp()
        s = self.store
        schema = {"title_name": "Name", "properties": [
            {"id": "mat", "name": "Mat", "type": "select", "options": [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}]}]}
        views = [{"id": "v-a", "name": "A only", "type": "gallery", "embed_only": True,
                  "filters": [{"prop": "mat", "op": "is", "value": "a"}]},
                 {"id": "v-x", "name": "weird", "type": "gallery", "filters": [{"prop": "mat", "op": "regex", "value": "a"}]}]
        self.db = s.create({"title": "Base", "kind": "database", "schema": schema, "views": views})["id"]
        self.row_a = s.create({"title": "RowA", "parent_id": self.db, "kind": "page", "props": {"mat": "a"}})["id"]
        self.row_b = s.create({"title": "RowB", "parent_id": self.db, "kind": "page", "props": {"mat": "b"}})["id"]
        self.sub_a = s.create({"title": "SubA", "parent_id": self.row_a})["id"]
        s.update(self.root, {"content": [{"type": "database", "props": {"pageId": self.db, "viewId": "v-a"}, "children": []}]})

    def get(self, pid):
        return self.sreq("GET", f"/s/{self.read_tok}/api/pages/{pid}")[0]

    def test_linked_rows_are_readable(self):
        self.assertEqual(self.get(self.db), 200)
        self.assertEqual(self.get(self.row_a), 200)
        self.assertEqual(self.get(self.sub_a), 200)

    def test_rows_outside_the_view_stay_hidden(self):
        self.assertEqual(self.get(self.row_b), 404)
        st, _, body = self.sreq("GET", f"/s/{self.read_tok}/api/databases/{self.db}/rows")
        self.assertEqual([r["title"] for r in json.loads(body)["results"]], ["RowA"])

    def test_linked_pages_are_read_only(self):
        st, _, _ = self.edit("POST", f"/api/pages/{self.row_a}", {"title": "x"})
        self.assertIn(st, (403, 404))
        self.assertEqual(self.store.page(self.row_a)["title"], "RowA")

    def test_unknown_filter_shares_nothing(self):
        self.store.update(self.root, {"content": [{"type": "database", "props": {"pageId": self.db, "viewId": "v-x"}, "children": []}]})
        self.assertEqual(self.get(self.row_a), 404)

    def test_sidebar_does_not_list_linked_pages(self):
        st, _, body = self.sreq("GET", f"/s/{self.read_tok}/api/bootstrap")
        ids = {p["id"] for p in json.loads(body)["tree"]}
        self.assertNotIn(self.db, ids)
        self.assertNotIn(self.row_a, ids)
