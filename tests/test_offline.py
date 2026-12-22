import json
import tempfile
import unittest
from pathlib import Path

from carnet import offline
from tests.test_ai import ServerCase


class ManifestTests(unittest.TestCase):
    def test_version_follows_the_asset_files(self):
        with tempfile.TemporaryDirectory() as d:
            s = Path(d)
            (s / "assets").mkdir()
            (s / "assets" / "index-abc.js").write_text("x")
            v1, a1 = offline.manifest(s, "1.0.0")
            self.assertEqual(a1, ["assets/index-abc.js"])
            (s / "assets" / "python-def.js").write_text("y")
            v2, a2 = offline.manifest(s, "1.0.0")
            self.assertNotEqual(v1, v2)
            self.assertEqual(a2, ["assets/index-abc.js", "assets/python-def.js"])
            self.assertNotEqual(offline.manifest(s, "1.0.1")[0], v2)

    def test_render_fills_the_template(self):
        with tempfile.TemporaryDirectory() as d:
            s = Path(d)
            (s / "assets").mkdir()
            (s / "assets" / "a.css").write_text("x")
            js = offline.render_sw(s, "1.0.0", "/notes")
            self.assertNotIn("{{", js)
            self.assertIn('"/notes"', js)
            self.assertIn('"assets/a.css"', js)


class OfflineOffTests(ServerCase):
    def test_sw_404_without_the_option(self):
        self.assertEqual(self.raw("GET", "/sw.js")[0], 404)
        _, _, body = self.raw("GET", "/api/bootstrap")
        self.assertFalse(json.loads(body)["info"]["offline"])


class OfflineOnTests(ServerCase):
    config_extra = {"offline": True}

    def test_sw_served(self):
        st, h, body = self.raw("GET", "/sw.js")
        self.assertEqual(st, 200)
        self.assertIn("javascript", h["Content-Type"])
        self.assertEqual(h["Service-Worker-Allowed"], "/")
        self.assertIn("no-cache", h["Cache-Control"])
        self.assertIn(b"importScripts", body)
        st, _, lib = self.raw("GET", "/sw-lib.js")
        self.assertEqual(st, 200)
        self.assertIn(b"CarnetOffline", lib)
        _, _, boot = self.raw("GET", "/api/bootstrap")
        self.assertTrue(json.loads(boot)["info"]["offline"])


SW_HARNESS = r"""
// Runs the rendered service worker in a vm with a stub Cache API. argv: sw.js, sw-lib.js, scenario.
const fs = require("fs"), vm = require("vm");
const [swPath, libPath, scenario] = process.argv.slice(2);
const stores = new Map(), deleted = [], waited = [];
const cache = name => { if (!stores.has(name)) stores.set(name, new Map()); const m = stores.get(name);
  return { put: async (k, r) => { m.set(String(k), r); }, match: async k => m.get(String(k)), delete: async k => m.delete(String(k)) }; };
const listeners = {};
const ctx = { console, URL, Request, Response, Headers, Promise, Date, setTimeout, clearTimeout, location: new URL("http://127.0.0.1/") };
Object.assign(ctx, {
  self: null, caches: { open: async n => cache(n), match: async k => { for (const m of stores.values()) if (m.has(String(k))) return m.get(String(k)); },
    delete: async n => { deleted.push(n); return stores.delete(n); }, keys: async () => [...stores.keys()] },
  importScripts: p => vm.runInContext(fs.readFileSync(libPath, "utf8"), ctx),
  fetch: async () => new Response(scenario === "401" ? "{}" : "{\"tree\":[]}", { status: scenario === "401" ? 401 : 200,
                                                                                 headers: { "Content-Type": "application/json" } }),
});
ctx.self = ctx;
ctx.addEventListener = (t, f) => { listeners[t] = f; };
ctx.skipWaiting = async () => {};
ctx.clients = { claim: async () => {} };
vm.createContext(ctx);
ctx.caches.open("carnet-data").then(() => {});
vm.runInContext(fs.readFileSync(swPath, "utf8"), ctx);
(async () => {
  const ev = (extra) => Object.assign({ waitUntil: p => waited.push(p), respondWith: p => waited.push(p) }, extra);
  // data the app would have cached for the previous user
  await cache("carnet-data").put("x", new Response("secret"));
  await cache("carnet-files").put("y", new Response("secret"));
  if (scenario === "forget") {
    listeners.message(ev({ data: { type: "forget" } }));
  } else {
    listeners.fetch(ev({ request: new Request("http://127.0.0.1/api/bootstrap") }));
  }
  await Promise.all(waited.map(p => Promise.resolve(p).catch(() => null)));
  await new Promise(r => setTimeout(r, 20));
  console.log(JSON.stringify({ deleted: deleted.sort(), left: [...stores.keys()].sort() }));
})();
"""


class ForgetTests(unittest.TestCase):
    """The page sends {type: "forget"} to the service worker on logout; a 401 on an API read clears the same caches
    (a shared device after a logout elsewhere). The worker is run in node with a stub Cache API."""

    def run_sw(self, scenario):
        import shutil
        import subprocess
        if shutil.which("node") is None:
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory() as d:
            s = Path(d)
            (s / "assets").mkdir()
            (s / "assets" / "a.css").write_text("x")
            (s / "sw.js").write_text(offline.render_sw(s, "1.0.0", ""))
            (s / "sw-lib.js").write_text((Path(offline.__file__).parent / "sw-lib.js").read_text())
            (s / "harness.js").write_text(SW_HARNESS)
            out = subprocess.run(["node", str(s / "harness.js"), str(s / "sw.js"), str(s / "sw-lib.js"), scenario],
                                 capture_output=True, text=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            return json.loads(out.stdout.strip().splitlines()[-1])

    def test_forget_message_drops_the_data_and_file_caches(self):
        r = self.run_sw("forget")
        self.assertEqual(r["deleted"], ["carnet-data", "carnet-files"])
        self.assertNotIn("carnet-data", r["left"])
        self.assertNotIn("carnet-files", r["left"])

    def test_401_on_an_api_read_drops_the_same_caches(self):
        r = self.run_sw("401")
        self.assertEqual(r["deleted"], ["carnet-data", "carnet-files"])
        self.assertNotIn("carnet-data", r["left"])

    def test_200_on_an_api_read_keeps_the_caches(self):
        r = self.run_sw("200")
        self.assertEqual(r["deleted"], [])
