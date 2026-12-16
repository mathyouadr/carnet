import unittest

from carnet import markdown as md
from carnet.sanitize import BLOCK_PROPS, clean_blocks, safe_href, safe_url
from carnet.store import Invalid


def text(t, **styles):
    return {"type": "text", "text": t, "styles": styles}


class SafeUrlTest(unittest.TestCase):
    def test_media_allowed(self):
        for ok in ("https://a.b/x?y=1", "http://a.b", "/files/abc/x.pdf", "/files/AB_c-1/x.pdf", "pic.png",
                   "images/pic.png"):
            self.assertEqual(safe_url(ok), ok)

    def test_media_refused(self):
        for bad in ("javascript:alert(1)", "JaVaScRiPt:alert(1)", " java\tscript:alert(1)", "data:text/html,x",
                    "data:image/png;base64,AAAA", "vbscript:x", "mailto:me@a.b", "tel:+33", "obsidian://x",
                    "//evil.example/x", "/files/../etc", "/files/x", "https://a.b\n<script>", "", None, 3):
            self.assertEqual(safe_url(bad), "", bad)

    def test_embed_only_web_or_files(self):
        self.assertEqual(safe_url("https://www.youtube.com/watch?v=x", embed=True), "https://www.youtube.com/watch?v=x")
        self.assertEqual(safe_url("/files/abc/x.pdf", embed=True), "/files/abc/x.pdf")
        for bad in ("pic.png", "site.fr", "images/x", "JaVaScRiPt:alert(1)", "data:text/html,x", "mailto:a@b.c"):
            self.assertEqual(safe_url(bad, embed=True), "", bad)

    def test_href_schemes(self):
        for ok in ("https://a.b", "HTTP://a.b", "mailto:me@a.b", "tel:+33612345678", "TEL:+33"):
            self.assertEqual(safe_href(ok), ok)

    def test_href_schemeless_kept_unchanged(self):
        for ok in ("site.fr", "pic.png", "/files/abc/x.pdf", "docs/note.md"):
            self.assertEqual(safe_href(ok), ok)

    def test_href_other_schemes_refused(self):
        for bad in ("javascript:alert(1)", "JaVaScRiPt:alert(1)", "data:text/html,x", "vbscript:x",
                    "obsidian:Note", "file:///etc/passwd", " java\tscript:x", "", None):
            self.assertEqual(safe_href(bad), "", bad)


class CleanBlocksTest(unittest.TestCase):
    def test_unknown_block_dropped_and_children_lifted(self):
        blocks = [{"type": "weird", "content": [text("x")], "children": [
            {"type": "paragraph", "props": {}, "content": [text("kept")], "children": []}]}]
        self.assertEqual(clean_blocks(blocks), [
            {"type": "paragraph", "props": {}, "content": [text("kept")], "children": []}])

    def test_unknown_prop_removed(self):
        b = [{"type": "paragraph", "props": {"textColor": "red", "onclick": "x"}, "content": [], "children": []}]
        self.assertEqual(clean_blocks(b)[0]["props"], {"textColor": "red"})

    def test_unknown_top_level_key_removed(self):
        b = [{"type": "paragraph", "props": {}, "content": [], "children": [], "evil": "<img>"}]
        self.assertNotIn("evil", clean_blocks(b)[0])

    def test_javascript_link_becomes_plain_text(self):
        b = [{"type": "paragraph", "props": {}, "children": [], "content": [
            {"type": "link", "href": "javascript:alert(1)", "content": [text("hi", bold=True)]}]}]
        self.assertEqual(clean_blocks(b)[0]["content"], [text("hi", bold=True)])

    def test_safe_link_kept(self):
        link = {"type": "link", "href": "https://a.b", "content": [text("lien")]}
        b = [{"type": "paragraph", "props": {}, "children": [], "content": [link]}]
        self.assertEqual(clean_blocks(b)[0]["content"], [link])

    def test_tel_and_schemeless_links_kept_unchanged(self):
        links = [{"type": "link", "href": h, "content": [text(h)]} for h in ("tel:+33612345678", "site.fr", "pic.png")]
        b = [{"type": "paragraph", "props": {}, "children": [], "content": links}]
        self.assertEqual(clean_blocks(b)[0]["content"], links)

    def test_schemed_link_refused_text_kept(self):
        b = [{"type": "paragraph", "props": {}, "children": [], "content": [
            {"type": "link", "href": "JaVaScRiPt:alert(1)", "content": [text("x")]}]}]
        self.assertEqual(clean_blocks(b)[0]["content"], [text("x")])

    def test_relative_image_kept(self):
        b = [{"type": "image", "props": {"url": "pic.png", "name": "pic.png", "caption": ""}, "children": []}]
        self.assertEqual(clean_blocks(b)[0]["props"]["url"], "pic.png")

    def test_relative_embed_emptied(self):
        b = [{"type": "embed", "props": {"url": "pic.png"}, "children": []}]
        self.assertEqual(clean_blocks(b)[0]["props"]["url"], "")

    def test_data_image_refused(self):
        b = [{"type": "image", "props": {"url": "data:image/svg+xml,<svg/>"}, "children": []}]
        self.assertEqual(clean_blocks(b)[0]["props"]["url"], "")

    def test_non_string_block_type_is_dropped_not_a_crash(self):
        # a guest-supplied list or dict as `type` must not raise TypeError (unhashable): it is an unknown block
        para = {"type": "paragraph", "props": {}, "content": [text("kept")], "children": []}
        for t in (["paragraph"], {}, 1, None, True):
            self.assertEqual(clean_blocks([{"type": t, "children": [para]}]), [para], repr(t))
            self.assertEqual(clean_blocks([{"type": t}]), [], repr(t))

    def test_non_string_inline_type_is_dropped(self):
        b = [{"type": "paragraph", "props": {}, "children": [], "content": [
            {"type": ["text"], "text": "a"}, {"type": {}, "text": "b"}, {"type": 3, "text": "c"},
            {"type": "pageMention", "props": {"pageId": ["x"]}}, text("d")]}]
        self.assertEqual(clean_blocks(b)[0]["content"], [{"type": "pageMention", "props": {"pageId": ["x"]}}, text("d")])

    def test_non_string_values_in_props_and_styles_do_not_crash(self):
        b = [{"type": "image", "props": {"url": ["https://a.b"], "name": {}, "caption": 3}, "children": []},
             {"type": "embed", "props": {"url": {"u": 1}}, "children": []},
             {"type": "paragraph", "props": {"textColor": ["red"]}, "children": [], "content": [
                 {"type": "link", "href": {"x": 1}, "content": [text("L")]},
                 {"type": "text", "text": ["not", "a", "string"], "styles": {"bold": ["x"], "textColor": 5}},
                 {"type": "text", "text": "s", "styles": ["bold"]}]}]
        out = clean_blocks(b)
        self.assertEqual(out[0]["props"]["url"], "")
        self.assertEqual(out[0]["props"]["name"], {})
        self.assertEqual(out[1]["props"]["url"], "")
        self.assertEqual(out[2]["props"], {"textColor": ["red"]})
        self.assertEqual(out[2]["content"], [text("L"), text("", ), text("s")])

    def test_table_with_non_string_values_does_not_crash(self):
        t = {"type": "table", "props": {}, "children": [], "content": {"type": "tableContent", "rows": [
            {"cells": [{"type": ["tableCell"], "content": {"x": 1}, "props": ["x"]}, ["junk"]]}]}}
        cells = clean_blocks([t])[0]["content"]["rows"][0]["cells"]
        self.assertEqual(cells[0], {"type": "tableCell", "content": []})
        self.assertEqual(cells[1], [])

    def test_nesting_depth_is_bounded_with_invalid(self):
        def nest(n):
            node = {"type": "paragraph", "props": {}, "content": [], "children": []}
            for _ in range(n):
                node = {"type": "paragraph", "props": {}, "content": [], "children": [node]}
            return [node]
        self.assertEqual(len(clean_blocks(nest(10))), 1)
        with self.assertRaises(Invalid):
            clean_blocks(nest(200))

    def test_deeply_nested_link_content_does_not_recurse(self):
        node = text("core")
        for _ in range(5000):
            node = {"type": "link", "href": "https://a.b", "content": [node]}
        b = [{"type": "paragraph", "props": {}, "children": [], "content": [node]}]
        self.assertEqual(clean_blocks(b)[0]["content"][0]["type"], "link")

    def test_image_data_url_is_emptied(self):
        b = [{"type": "image", "props": {"url": "data:text/html,<script>", "name": "n", "caption": ""}, "children": []}]
        self.assertEqual(clean_blocks(b)[0]["props"]["url"], "")

    def test_embed_https_kept_and_file_kept(self):
        b = [{"type": "embed", "props": {"url": "https://www.youtube.com/watch?v=x", "height": 300}, "children": []},
             {"type": "file", "props": {"url": "/files/abc/x.pdf", "name": "x.pdf"}, "children": []}]
        out = clean_blocks(b)
        self.assertEqual(out[0]["props"], {"url": "https://www.youtube.com/watch?v=x", "height": 300})
        self.assertEqual(out[1]["props"]["url"], "/files/abc/x.pdf")

    def test_embed_javascript_url_emptied(self):
        b = [{"type": "embed", "props": {"url": "javascript:alert(1)"}, "children": []}]
        self.assertEqual(clean_blocks(b)[0]["props"]["url"], "")

    def test_nested_children_are_cleaned(self):
        inner = {"type": "heading", "props": {"level": 2, "evil": 1}, "content": [text("h")], "children": []}
        outer = {"type": "toggleListItem", "props": {}, "content": [text("t")], "children": [
            {"type": "toggleListItem", "props": {}, "content": [text("u")], "children": [
                {"type": "nope", "children": [inner]}]}]}
        out = clean_blocks([outer])
        self.assertEqual(out[0]["children"][0]["children"][0], {**inner, "props": {"level": 2}})

    def test_code_mark_excludes_other_styles(self):
        b = [{"type": "paragraph", "props": {}, "children": [], "content": [text("s", bold=True, code=True)]}]
        self.assertEqual(clean_blocks(b)[0]["content"], [text("s", code=True)])

    def test_unknown_inline_node_dropped_text_kept(self):
        b = [{"type": "paragraph", "props": {}, "children": [], "content": [
            {"type": "mystery", "props": {"x": 1}}, {"type": "pageMention", "props": {"pageId": "p", "title": "T", "x": 1}}]}]
        self.assertEqual(clean_blocks(b)[0]["content"], [{"type": "pageMention", "props": {"pageId": "p", "title": "T"}}])

    def test_table_cells_cleaned(self):
        table = {"type": "table", "props": {"textColor": "default"}, "children": [], "content": {
            "type": "tableContent", "columnWidths": [None], "headerRows": 1, "rows": [
                {"cells": [{"type": "tableCell", "content": [text("c", italic=True, code=True, bold=True)],
                            "props": {"colspan": 1, "rowspan": 1, "evil": 1}}]}]}}
        cell = clean_blocks([table])[0]["content"]["rows"][0]["cells"][0]
        self.assertEqual(cell["content"], [text("c", code=True)])
        self.assertEqual(cell["props"], {"colspan": 1, "rowspan": 1})

    def test_columns_kept(self):
        b = [{"type": "columnList", "props": {}, "children": [
            {"type": "column", "props": {"width": 0.5}, "children": [
                {"type": "paragraph", "props": {}, "content": [text("a")], "children": []}]}]}]
        self.assertEqual(clean_blocks(b), b)

    def test_invalid_input_raises(self):
        for bad in ("x", {"type": "paragraph"}, None, [1], ["paragraph"]):
            with self.assertRaises(Invalid, msg=repr(bad)):
                clean_blocks(bad)

    def test_block_props_cover_editor_schema(self):
        self.assertEqual(BLOCK_PROPS["heading"], {"backgroundColor", "textColor", "textAlignment", "level", "isToggleable"})
        self.assertEqual(BLOCK_PROPS["numberedListItem"] & {"start"}, {"start"})
        self.assertEqual(BLOCK_PROPS["checkListItem"] & {"checked"}, {"checked"})
        self.assertEqual(BLOCK_PROPS["codeBlock"], {"language"})
        self.assertEqual(BLOCK_PROPS["callout"] & {"emoji", "color"}, {"emoji", "color"})
        for t in ("paragraph", "heading", "quote", "bulletListItem", "numberedListItem", "checkListItem",
                  "toggleListItem", "codeBlock", "table", "image", "video", "audio", "file", "divider",
                  "column", "columnList", "math", "callout", "pageLink", "database", "embed", "toc",
                  "diagram", "whiteboard", "pageMention", "inlineMath"):
            self.assertIn(t, BLOCK_PROPS)

    def test_markdown_import_round_trips_unchanged(self):
        sample = (
            "# Titre\n\n"
            "Texte **gras** et *ital* `code` [lien](https://a.b) voir [[Page]] et $x^2$ ![alt](pic.png)\n\n"
            "- a\n  - a1\n- [x] fait\n1. un\n2. deux\n\n"
            "> [!tip] Astuce\n> corps\n\n"
            "> une citation\n\n"
            "```python\nprint(\"hi\")\n```\n\n"
            "$$\nE = mc^2\n$$\n\n"
            "| a | b |\n| --- | --- |\n| 1 | 2 |\n\n"
            "![[pic.png]]\n\n"
            "---\n")
        blocks = md.to_blocks(sample, resolve=lambda t: "p1" if t == "Page" else None,
                              resolve_file=lambda n: "/files/abc/pic.png" if n == "pic.png" else None)
        self.assertIn("image", [b["type"] for b in blocks])
        self.assertEqual(clean_blocks(blocks), blocks)


if __name__ == "__main__":
    unittest.main()
