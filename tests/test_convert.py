"""POST /api/convert/markdown and /api/convert/blocks: the desktop app's Markdown <-> blocks, without AI, owner only."""
import json
import unittest
from unittest import mock

from carnet import server
from tests.test_ai import ServerCase
from tests.test_share_entry import ShareCase


class ConvertTests(ServerCase):
    def convert(self, path, body=None, data=None, headers=None):
        return self.raw("POST", path, body=body, data=data, headers=headers)

    def test_works_without_ai(self):
        self.assertFalse(self.app.c.ai_enabled)
        st, _, b = self.convert("/api/convert/blocks", {"markdown": "# Titre\n\nTexte **gras**"})
        self.assertEqual(st, 200)
        blocks = json.loads(b)["blocks"]
        self.assertEqual(blocks[0]["type"], "heading")
        st, _, b = self.convert("/api/convert/markdown", {"blocks": blocks})
        self.assertEqual(st, 200)
        md = json.loads(b)["markdown"]
        self.assertIn("# Titre", md)
        self.assertIn("**gras**", md)

    def test_blocks_roundtrip_is_stable(self):
        _, _, b = self.convert("/api/convert/blocks", {"markdown": "- a\n- b\n\n$$x^2$$\n"})
        blocks = json.loads(b)["blocks"]
        _, _, b2 = self.convert("/api/convert/markdown", {"blocks": blocks})
        md = json.loads(b2)["markdown"]
        _, _, b3 = self.convert("/api/convert/blocks", {"markdown": md})
        self.assertEqual(json.loads(b3)["blocks"], blocks)

    def test_empty_inputs(self):
        st, _, b = self.convert("/api/convert/markdown", {"blocks": []})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(b)["markdown"].strip(), "")
        st, _, b = self.convert("/api/convert/blocks", {"markdown": ""})
        self.assertEqual((st, json.loads(b)), (200, {"blocks": []}))

    def test_bad_types_are_400(self):
        cases = [
            ("/api/convert/markdown", {}),
            ("/api/convert/markdown", {"blocks": "x"}),
            ("/api/convert/markdown", {"blocks": [1, 2]}),
            ("/api/convert/blocks", {}),
            ("/api/convert/blocks", {"markdown": ["a"]}),
            ("/api/convert/blocks", {"markdown": 3}),
        ]
        for path, body in cases:
            st, _, b = self.convert(path, body)
            self.assertEqual(st, 400, (path, body, b))
            self.assertIn("error", json.loads(b))

    def test_bad_json_is_400(self):
        st, _, _ = self.convert("/api/convert/blocks", data=b"[1, 2]")
        self.assertEqual(st, 400)
        st, _, _ = self.convert("/api/convert/blocks", data=b"{nope")
        self.assertEqual(st, 400)
        st, _, _ = self.convert("/api/convert/blocks", data=b'{"markdown": NaN}')
        self.assertEqual(st, 400)

    def test_oversized_body_is_413(self):
        with mock.patch.object(server, "MAX_JSON", 1000):
            big = {"markdown": "x" * 5000}
            st, _, b = self.convert("/api/convert/blocks", big)
            self.assertEqual(st, 413)
            self.assertEqual(json.loads(b), {"error": "request body too large"})

    def test_get_is_405(self):
        self.assertEqual(self.raw("GET", "/api/convert/blocks")[0], 405)
        self.assertEqual(self.raw("GET", "/api/convert/markdown")[0], 405)

    def test_cross_site_and_form_posts_refused(self):
        st, _, _ = self.convert("/api/convert/blocks", {"markdown": "x"},
                                headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(st, 403)
        st, _, _ = self.convert("/api/convert/blocks", data=b"markdown=x",
                                headers={"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(st, 415)

    def test_unknown_convert_path_is_404(self):
        self.assertEqual(self.convert("/api/convert/pdf", {"markdown": "x"})[0], 404)


class ConvertProtectedTests(ServerCase):
    def make_config(self):
        return {"password": "s3cret-pass"}

    def test_needs_auth(self):
        st, _, _ = self.raw("POST", "/api/convert/blocks", {"markdown": "x"})
        self.assertEqual(st, 401)


class ConvertNotOnShareEntryTests(ShareCase):
    def test_share_guests_get_404(self):
        for tok in (self.read_tok, self.edit_tok):
            for path in ("/api/convert/markdown", "/api/convert/blocks"):
                st, _, _ = self.sreq("POST", f"/s/{tok}{path}", {"markdown": "x", "blocks": []})
                self.assertEqual(st, 404, (tok, path))

    def test_bare_share_listener_404(self):
        for path in ("/api/convert/markdown", "/api/convert/blocks"):
            self.assertEqual(self.sreq("POST", path, {"markdown": "x", "blocks": []})[0], 404)


if __name__ == "__main__":
    unittest.main()
