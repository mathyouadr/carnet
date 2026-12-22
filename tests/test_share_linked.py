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


class HiddenPropertyLeakTests(LinkedViewShare):
    """A database outside the tree shows only the properties its shared view does not hide: names, options and
    values of the others never reach a guest, and a guest's write-back can't erase them."""

    def setUp(self):
        super().setUp()
        schema = {"title_name": "Name", "properties": [
            {"id": "mat", "name": "Mat", "type": "select", "options": [{"id": "a", "name": "A"}, {"id": "b", "name": "B"}]},
            {"id": "sec", "name": "SecretProp", "type": "select", "options": [{"id": "so", "name": "SecretOpt"}]}]}
        views = [{"id": "v-a", "name": "A only", "type": "gallery", "embed_only": True, "hidden": ["sec"],
                  "filters": [{"prop": "mat", "op": "is", "value": "a"}]},
                 {"id": "v-x", "name": "weird", "type": "gallery", "filters": [{"prop": "mat", "op": "regex", "value": "a"}]}]
        self.store.update(self.db, {"schema": schema, "views": views})
        self.store.update(self.row_a, {"props": {"mat": "a", "sec": "so"}})

    def test_get_page_of_outside_database_hides_hidden_property_names_and_options(self):
        st, _, body = self.sreq("GET", f"/s/{self.read_tok}/api/pages/{self.db}")
        text = body.decode()
        self.assertEqual(st, 200)
        self.assertNotIn("SecretProp", text)
        self.assertNotIn("SecretOpt", text)
        self.assertEqual([p["id"] for p in json.loads(body)["schema"]["properties"]], ["mat"])

    def test_rows_of_outside_database_hide_hidden_property_values(self):
        st, _, body = self.sreq("GET", f"/s/{self.read_tok}/api/databases/{self.db}/rows")
        data = json.loads(body)
        self.assertEqual(st, 200)
        self.assertNotIn("SecretProp", body.decode())
        self.assertEqual([p["id"] for p in data["schema"]["properties"]], ["mat"])
        self.assertEqual([r["props"] for r in data["results"]], [{"mat": "a"}])

    def test_guest_write_back_keeps_hidden_values(self):
        # the share's root is row_a itself and shows the database through a view that hides "sec"
        self.store.update(self.row_a, {"content": [{"type": "database", "props": {"pageId": self.db, "viewId": "v-a"}, "children": []}]})
        _, tok = self.store.create_share(self.row_a, "edit")
        st, _, body = self.sreq("GET", f"/s/{tok}/api/pages/{self.row_a}")
        self.assertEqual(st, 200)
        self.assertNotIn("sec", json.loads(body)["props"])
        st, _, _ = self.sreq("POST", f"/s/{tok}/api/pages/{self.row_a}", {"props": {"mat": "b"}})
        self.assertEqual(st, 200)
        self.assertEqual(self.store.page(self.row_a)["props"], {"mat": "b", "sec": "so"})
        st, _, _ = self.sreq("POST", f"/s/{tok}/api/pages/{self.row_a}", {"props": {"mat": "a", "sec": "x"}})
        self.assertEqual(st, 200)
        self.assertEqual(self.store.page(self.row_a)["props"], {"mat": "a", "sec": "so"})

    def test_views_of_outside_database_keep_only_shown_ones_and_no_hidden_property_refs(self):
        self.store.update(self.db, {"views": [
            {"id": "v-a", "name": "A only", "type": "gallery", "hidden": ["sec"], "sorts": [{"prop": "sec", "dir": "asc"}],
             "filters": [{"prop": "mat", "op": "is", "value": "a"}, {"prop": "sec", "op": "is", "value": "so"}]},
            {"id": "v-own", "name": "Owner private", "type": "table"}]})
        st, _, body = self.sreq("GET", f"/s/{self.read_tok}/api/pages/{self.db}")
        self.assertEqual(st, 200)
        self.assertNotIn("Owner private", body.decode())
        views = json.loads(body)["views"]
        self.assertEqual([v["id"] for v in views], ["v-a"])
        self.assertEqual(views[0]["filters"], [{"prop": "mat", "op": "is", "value": "a"}])
        self.assertEqual(views[0]["sorts"], [])
