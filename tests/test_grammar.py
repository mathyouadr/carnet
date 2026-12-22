import json
import threading
import time
import unittest
from unittest import mock
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from carnet import grammar
from tests.test_ai import ServerCase
from tests.test_share_entry import ShareCase


class FakeLT(BaseHTTPRequestHandler):
    """Flags every "sui" as a mistake, like LanguageTool would."""
    seen: list = []

    def do_POST(self):
        form = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        text = form["text"][0]
        FakeLT.seen.append((text, form["language"][0]))
        matches, i = [], text.find("sui")
        while i >= 0:
            matches.append({"offset": i, "length": 3, "message": "Faute", "replacements": [{"value": "suis"}],
                            "rule": {"id": "JE_SUI", "issueType": "grammar", "category": {"id": "GRAMMAR"}}})
            i = text.find("sui", i + 1)
        body = json.dumps({"matches": matches}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


class ChunkTests(unittest.TestCase):
    def test_chunks_cover_the_text_and_cut_at_paragraphs(self):
        text = ("a" * 40 + "\n\n") * 10
        parts = grammar.chunks(text, 100)
        self.assertEqual("".join(p for _, p in parts), text)
        for off, p in parts:
            self.assertEqual(text[off:off + len(p)], p)
            self.assertTrue(p.endswith("\n\n"))


class GrammarOffTests(ServerCase):
    def test_off_by_default(self):
        st, _, body = self.raw("GET", "/api/bootstrap")
        self.assertFalse(json.loads(body)["info"]["grammar"])
        self.assertEqual(self.raw("POST", "/api/grammar", {"text": "x"})[0], 404)


class GrammarTests(ServerCase):
    def make_config(self):
        self.lt = ThreadingHTTPServer(("127.0.0.1", 0), FakeLT)
        threading.Thread(target=self.lt.serve_forever, daemon=True).start()
        return {"grammar_url": f"http://127.0.0.1:{self.lt.server_address[1]}", "grammar_lang": "fr"}

    def tearDown(self):
        super().tearDown()
        if self.lt:
            self.lt.shutdown()
            self.lt.server_close()

    def test_check_and_offsets_across_chunks(self):
        self.assertTrue(json.loads(self.raw("GET", "/api/bootstrap")[2])["info"]["grammar"])
        text = "Je sui là.\n\n" + "b" * (grammar.CHUNK) + "\n\nTu sui"
        st, _, body = self.raw("POST", "/api/grammar", {"text": text})
        self.assertEqual(st, 200)
        ms = json.loads(body)["matches"]
        self.assertEqual([text[m["offset"]:m["offset"] + m["length"]] for m in ms], ["sui", "sui"])
        self.assertEqual(ms[0]["replacements"], ["suis"])
        self.assertEqual(FakeLT.seen[-1][1], "fr")

    def test_bad_requests(self):
        self.assertEqual(self.raw("POST", "/api/grammar", {"text": 3})[0], 400)
        self.assertEqual(self.raw("POST", "/api/grammar", {"text": "x", "language": "zz"})[0], 400)
        self.assertEqual(self.raw("POST", "/api/grammar", {"text": "x" * (grammar.MAX_TEXT + 1)})[0], 413)
        self.assertEqual(self.raw("GET", "/api/grammar")[0], 405)

    def test_server_down(self):
        self.lt.shutdown()
        self.lt.server_close()
        self.lt = None
        self.app.c.grammar_url = "http://127.0.0.1:9"
        self.assertEqual(self.raw("POST", "/api/grammar", {"text": "Je sui"})[0], 502)



class SlowLT(FakeLT):
    def do_POST(self):
        time.sleep(0.4)
        try:
            super().do_POST()
        except (BrokenPipeError, ConnectionResetError):      # the client gave up first: that's the point of the test
            pass


def serve(handler):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


class OffsetsAndBudgetTests(unittest.TestCase):
    def test_offsets_after_an_emoji_are_utf16_units(self):
        # LanguageTool counts UTF-16 units: each emoji is 2 of them, 1 code point. The second chunk starts at 6.
        httpd, url = serve(FakeLT)
        try:
            text = "\U0001F600\U0001F600\n\nJe sui"
            ms = grammar.check(url, text, size=6)
        finally:
            httpd.shutdown()
            httpd.server_close()
        self.assertEqual(len(ms), 1)
        units = text.encode("utf-16-le")
        self.assertEqual(units[ms[0]["offset"] * 2:(ms[0]["offset"] + ms[0]["length"]) * 2].decode("utf-16-le"), "sui")
        self.assertEqual(ms[0]["offset"], 9)

    def test_whole_check_has_a_total_time_budget(self):
        httpd, url = serve(SlowLT)
        try:
            t0 = time.monotonic()
            with self.assertRaises(Exception):
                grammar.check(url, "a\n\n" * 5, total=0.5, size=3)
            self.assertLess(time.monotonic() - t0, 1.5)
        finally:
            httpd.shutdown()
            httpd.server_close()


class GuestGrammarTests(ShareCase):
    def setUp(self):
        super().setUp()
        self.lt, url = serve(FakeLT)
        self.app.c.grammar_url, self.app.c.grammar_lang = url, "fr"

    def tearDown(self):
        self.lt.shutdown()
        self.lt.server_close()
        super().tearDown()

    def test_guest_text_is_capped_at_20000_characters(self):
        self.assertEqual(self.edit("POST", "/api/grammar", {"text": "x" * 20001})[0], 413)
        self.assertEqual(self.edit("POST", "/api/grammar", {"text": "Je sui"})[0], 200)

    def test_guest_checks_are_limited_in_concurrency(self):
        with mock.patch("carnet.share.GRAMMAR_SLOTS", threading.Semaphore(0)):
            self.assertEqual(self.edit("POST", "/api/grammar", {"text": "Je sui"})[0], 429)


if __name__ == "__main__":
    unittest.main()
