"""HTTP side of live co-editing on the main entry: the SSE stream, the POST relay and the resets."""
import base64
import http.client
import json
import queue
import socket
import threading
import time
import unittest
from unittest import mock

from tests.test_ai import ServerCase

MAX_UPDATE = 2 * 1024 * 1024
MAX_AWARENESS = 16 * 1024


class Stream:
    """An SSE connection read by a thread. Events land in ``events`` as (kind, payload); comments count as pings."""

    def __init__(self, port, path, timeout=5):
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        self.conn.request("GET", path)
        self.sock = self.conn.sock                 # getresponse() detaches it for a close-delimited body
        self.resp = self.conn.getresponse()
        self.events = queue.Queue()
        self.pings = 0
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        kind, data = None, []
        try:
            while True:
                line = self.resp.readline()
                if not line:
                    break
                line = line.decode("utf-8").rstrip("\r\n")
                if line == "":
                    if kind is not None:
                        self.events.put((kind, json.loads("\n".join(data))))
                    kind, data = None, []
                elif line.startswith("event: "):
                    kind = line[len("event: "):]
                elif line.startswith("data: "):
                    data.append(line[len("data: "):])
                elif line.startswith(":"):
                    self.pings += 1
        except Exception:                          # the socket was closed under us by the test
            pass
        self.events.put(("eof", {}))

    def next(self, timeout=3):
        return self.events.get(timeout=timeout)

    def until(self, kind, timeout=3):
        """Read events until one of this kind arrives; returns its payload."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            k, payload = self.next(timeout=max(0.1, deadline - time.time()))
            if k == kind:
                return payload
            if k == "eof":
                break
        self.fail_now(kind)

    def fail_now(self, kind):
        raise AssertionError(f"no {kind!r} event")

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)          # sends the FIN even while the reader holds the file
        except OSError:
            pass
        self.conn.close()
        self.resp.close()


def drain(sub):
    out = []
    while True:
        try:
            out.append(sub.q.get_nowait())
        except queue.Empty:
            return out


class CollabHTTPTests(ServerCase):
    def setUp(self):
        super().setUp()
        self.store = self.app.store
        self.hub = self.app.hub
        self.pid = self.store.create({"title": "Note", "content": [{"type": "paragraph", "content": []}]})["id"]
        self.streams = []

    def tearDown(self):
        for s in self.streams:
            s.close()
        super().tearDown()

    def stream(self, pid=None, since=None, name=None):
        q = f"?since={since}" if since is not None else ""
        if name:
            q += ("&" if q else "?") + f"name={name}"
        s = Stream(self.port, f"/api/collab/{pid or self.pid}{q}")
        self.streams.append(s)
        return s

    def post(self, path, data, client, epoch=None, extra=None):
        h = {"X-Collab-Client": client, "Content-Type": "application/octet-stream"}
        if epoch is not None:
            h["X-Carnet-Collab"] = str(epoch)
        h.update(extra or {})
        return self.raw("POST", path, headers=h, data=data)

    def epoch(self):
        return self.store.collab_epoch(self.pid)

    # ------------------------------------------------------------------ streams and relay
    def test_two_streams_relay_update_with_same_bytes_and_seq(self):
        a = self.stream()
        hello_a = a.until("hello")
        b = self.stream()
        b.until("hello")
        st, _, body = self.post(f"/api/collab/{self.pid}/update", b"\x01\x02\x03", hello_a["client"], self.epoch())
        self.assertEqual(st, 200)
        seq = json.loads(body)["seq"]
        up = b.until("update")
        self.assertEqual(up["seq"], seq)
        self.assertEqual(base64.b64decode(up["data"]), b"\x01\x02\x03")
        self.assertEqual(up["from"], hello_a["client"])

    def test_hello_is_the_first_event(self):
        a = self.stream()
        kind, payload = a.next()
        self.assertEqual(kind, "hello")
        self.assertTrue(payload["saver"])
        self.assertIn("epoch", payload)

    def test_since_replays_only_later_updates_before_live_ones(self):
        sub = self.hub.join(self.pid, None, True, "a")
        for n in (b"one", b"two", b"three"):
            self.post(f"/api/collab/{self.pid}/update", n, sub.id, self.epoch())
        c = self.stream(since=1)
        self.assertEqual(c.next()[0], "hello")
        k1, p1 = c.next()
        k2, p2 = c.next()
        self.assertEqual((k1, p1["seq"], p1["from"]), ("update", 2, None))
        self.assertEqual(base64.b64decode(p1["data"]), b"two")
        self.assertEqual((k2, p2["seq"]), ("update", 3))
        self.post(f"/api/collab/{self.pid}/update", b"four", sub.id, self.epoch())
        live = c.until("update")
        self.assertEqual(live["seq"], 4)

    def test_no_update_is_lost_or_doubled_between_replay_and_live(self):
        sub = self.hub.join(self.pid, None, True, "a")
        self.post(f"/api/collab/{self.pid}/update", b"x", sub.id, self.epoch())
        c = self.stream(since=0)
        c.until("hello")
        self.post(f"/api/collab/{self.pid}/update", b"y", sub.id, self.epoch())
        seqs = [c.until("update")["seq"], c.until("update")["seq"]]
        self.assertEqual(seqs, [1, 2])

    def test_stale_epoch_is_409_with_current_epoch(self):
        sub = self.hub.join(self.pid, None, True, "a")
        st, _, body = self.post(f"/api/collab/{self.pid}/update", b"x", sub.id, epoch=self.epoch() + 5)
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(body), {"error": "stale", "epoch": self.epoch()})

    def test_update_2mb_plus_one_is_413_and_2mb_is_accepted(self):
        sub = self.hub.join(self.pid, None, True, "a")
        st, _, _ = self.post(f"/api/collab/{self.pid}/update", b"\0" * (MAX_UPDATE + 1), sub.id, self.epoch())
        self.assertEqual(st, 413)
        st, _, _ = self.post(f"/api/collab/{self.pid}/update", b"\0" * MAX_UPDATE, sub.id, self.epoch())
        self.assertEqual(st, 200)

    def test_read_only_subscriber_cannot_post_update(self):
        ro = self.hub.join(self.pid, None, False, "r")
        st, _, _ = self.post(f"/api/collab/{self.pid}/update", b"x", ro.id, self.epoch())
        self.assertEqual(st, 403)

    def test_awareness_fans_out_to_everyone_else_and_is_capped(self):
        a = self.hub.join(self.pid, None, False, "a")
        b = self.hub.join(self.pid, None, False, "b")
        drain(a)
        drain(b)
        st, _, _ = self.post(f"/api/collab/{self.pid}/awareness", b"cur", a.id)
        self.assertEqual(st, 204)
        kind, payload = drain(b)[-1]
        self.assertEqual((kind, payload["from"]), ("awareness", a.id))
        self.assertEqual(base64.b64decode(payload["data"]), b"cur")
        self.assertEqual(drain(a), [])                      # never echoed back to the sender
        st, _, _ = self.post(f"/api/collab/{self.pid}/awareness", b"\0" * (MAX_AWARENESS + 1), a.id)
        self.assertEqual(st, 413)

    def test_unknown_foreign_or_share_bound_client_is_404(self):
        other = self.store.create({"title": "Other"})["id"]
        foreign = self.hub.join(other, None, True, "f")
        self.assertEqual(self.post(f"/api/collab/{self.pid}/update", b"x", foreign.id, self.epoch())[0], 404)
        self.assertEqual(self.post(f"/api/collab/{self.pid}/update", b"x", "nope", self.epoch())[0], 404)
        guest = self.hub.join(self.pid, "someshare", True, "g")
        self.assertEqual(self.post(f"/api/collab/{self.pid}/update", b"x", guest.id, self.epoch())[0], 404)
        self.assertEqual(self.post(f"/api/collab/{self.pid}/awareness", b"x", guest.id)[0], 404)

    def test_closed_subscriber_is_404(self):
        sub = self.hub.join(self.pid, None, True, "a")
        self.hub.leave(sub)
        self.assertEqual(self.post(f"/api/collab/{self.pid}/update", b"x", sub.id, self.epoch())[0], 404)

    def test_init_is_granted_to_exactly_one_client(self):
        a = self.hub.join(self.pid, None, True, "a")
        b = self.hub.join(self.pid, None, True, "b")
        st, _, body = self.raw("POST", f"/api/collab/{self.pid}/init", headers={"X-Collab-Client": a.id})
        self.assertEqual((st, json.loads(body)), (200, {"granted": True}))
        st, _, body = self.raw("POST", f"/api/collab/{self.pid}/init", headers={"X-Collab-Client": b.id})
        self.assertEqual(json.loads(body), {"granted": False})

    def test_init_body_is_read_so_the_keep_alive_connection_stays_usable(self):
        # /init takes no body, but a client may send one ({} as JSON): it must be consumed, or the next request on
        # the same connection is parsed from its leftovers
        a = self.hub.join(self.pid, None, True, "a")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", f"/api/collab/{self.pid}/init", body=b"{}",
                         headers={"X-Collab-Client": a.id, "Content-Type": "application/json"})
            r = conn.getresponse()
            self.assertEqual((r.status, json.loads(r.read())), (200, {"granted": True}))
            conn.request("POST", f"/api/collab/{self.pid}/awareness", body=b"\x00",
                         headers={"X-Collab-Client": a.id, "Content-Type": "application/octet-stream"})
            r = conn.getresponse()
            self.assertEqual(r.status, 204)
            r.read()
            conn.request("POST", f"/api/collab/{self.pid}/init", body=b"x" * (5 * 1024),
                         headers={"X-Collab-Client": a.id, "Content-Type": "application/json"})
            r = conn.getresponse()
            self.assertEqual(r.status, 413)
            r.read()
            conn.request("POST", f"/api/collab/{self.pid}/awareness", body=b"\x00",
                         headers={"X-Collab-Client": a.id, "Content-Type": "application/octet-stream"})
            r = conn.getresponse()
            self.assertEqual(r.status, 204)
        finally:
            conn.close()

    def test_compact_replaces_the_log_prefix(self):
        sub = self.hub.join(self.pid, None, True, "a")
        self.post(f"/api/collab/{self.pid}/update", b"one", sub.id, self.epoch())
        self.post(f"/api/collab/{self.pid}/update", b"two", sub.id, self.epoch())
        st, _, _ = self.post(f"/api/collab/{self.pid}/compact?upto=2", b"STATE", sub.id, self.epoch())
        self.assertEqual(st, 204)
        self.assertEqual(self.store.collab_since(self.pid, 0), [(2, b"STATE")])
        st, _, _ = self.post(f"/api/collab/{self.pid}/compact?upto=9", b"X", sub.id, self.epoch())
        self.assertEqual(st, 400)

    def test_stream_on_database_or_trashed_page_is_404(self):
        db = self.store.create({"title": "D", "kind": "database"})["id"]
        self.assertEqual(self.raw("GET", f"/api/collab/{db}")[0], 404)
        self.store.trash(self.pid)
        self.assertEqual(self.raw("GET", f"/api/collab/{self.pid}")[0], 404)

    def test_first_owner_stream_stores_a_version_on_join(self):
        self.stream().until("hello")
        self.assertEqual(len(self.store.versions(self.pid)), 1)

    def test_heartbeat_comment_when_idle(self):
        with mock.patch("carnet.server.SSE_PING", 0.2):
            s = self.stream()
            s.until("hello")
            deadline = time.time() + 3
            while s.pings == 0 and time.time() < deadline:
                time.sleep(0.05)
        self.assertGreaterEqual(s.pings, 1)

    def test_leaves_the_hub_when_the_client_disconnects(self):
        s = self.stream()
        cid = s.until("hello")["client"]
        self.assertIsNotNone(self.hub.get(cid))
        s.close()
        poker = self.hub.join(self.pid, None, False, "p")
        deadline = time.time() + 5
        while self.hub.get(cid) is not None and time.time() < deadline:
            self.post(f"/api/collab/{self.pid}/awareness", b"ping", poker.id)
            time.sleep(0.1)
        self.assertIsNone(self.hub.get(cid))

    # ------------------------------------------------------------------ outside writes and saves
    def test_outside_write_resets_every_stream_and_bumps_epoch(self):
        a = self.hub.join(self.pid, None, True, "a")
        r = self.hub.join(self.pid, None, False, "r")
        before = self.epoch()
        st, _, _ = self.raw("POST", f"/api/pages/{self.pid}",
                            body={"content": [{"type": "paragraph", "content": []}]})
        self.assertEqual(st, 200)
        self.assertEqual(self.epoch(), before + 1)
        for sub in (a, r):
            resets = [p for k, p in drain(sub) if k == "reset"]
            self.assertEqual(resets, [{"epoch": before + 1, "reason": "changed"}])

    def test_collab_save_with_current_epoch_keeps_streams_and_ignores_old_rev(self):
        a = self.hub.join(self.pid, None, True, "a")
        drain(a)
        rev = self.store.page(self.pid)["rev"]
        st, _, _ = self.raw("POST", f"/api/pages/{self.pid}", headers={"X-Carnet-Collab": str(self.epoch())},
                            body={"content": [{"type": "paragraph", "content": []}], "rev": rev - 1})
        self.assertEqual(st, 200)
        self.assertEqual([k for k, _ in drain(a) if k == "reset"], [])

    def test_collab_save_with_stale_epoch_is_409_and_not_applied(self):
        """An outside write moves the epoch; a saver still holding the old epoch must not overwrite it."""
        a = self.hub.join(self.pid, None, True, "a")
        drain(a)
        old_epoch = self.epoch()
        st, _, _ = self.raw("POST", f"/api/pages/{self.pid}", body={"content": [{"type": "paragraph", "content": [
            {"type": "text", "text": "outside"}]}]})
        self.assertEqual(st, 200)
        self.assertEqual(self.epoch(), old_epoch + 1)
        newer = self.store.page(self.pid)["content"]
        st, _, body = self.raw("POST", f"/api/pages/{self.pid}", headers={"X-Carnet-Collab": str(old_epoch)},
                               body={"content": [{"type": "paragraph", "content": []}]})
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(body), {"error": "stale", "epoch": old_epoch + 1})
        self.assertEqual(self.store.page(self.pid)["content"], newer)

    def test_collab_save_with_future_epoch_is_409_and_not_applied(self):
        newer = self.store.page(self.pid)["content"]
        st, _, body = self.raw("POST", f"/api/pages/{self.pid}", headers={"X-Carnet-Collab": str(self.epoch() + 7)},
                               body={"content": [{"type": "paragraph", "content": []}]})
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(body), {"error": "stale", "epoch": self.epoch()})
        self.assertEqual(self.store.page(self.pid)["content"], newer)

    def test_save_that_goes_stale_while_waiting_for_the_page_lock_gets_409(self):
        """The outside write's epoch bump happens inside its critical section; the waiting save must get 409
        and apply nothing (the epoch is checked under the lock)."""
        epoch0 = self.epoch()
        old = self.store.page(self.pid)["content"]
        result = {}
        new = [{"type": "paragraph", "content": []}, {"type": "paragraph", "content": []}]

        def save():
            result["r"] = self.raw("POST", f"/api/pages/{self.pid}", headers={"X-Carnet-Collab": str(epoch0)},
                                   body={"content": new})

        with self.app.page_lock(self.pid):
            t = threading.Thread(target=save, daemon=True)
            t.start()
            self.hub.reset(self.pid, "changed")           # the outside write's bump, inside its critical section
        t.join(10)
        self.assertFalse(t.is_alive())
        st, _, body = result["r"]
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(body), {"error": "stale", "epoch": epoch0 + 1})
        self.assertEqual(self.store.page(self.pid)["content"], old)

    def test_collab_save_is_sanitised(self):
        self.hub.join(self.pid, None, True, "a")
        st, _, _ = self.raw("POST", f"/api/pages/{self.pid}", headers={"X-Carnet-Collab": str(self.epoch())},
                            body={"content": ["not a block"]})
        self.assertEqual(st, 400)

    def test_collab_save_snapshots_the_previous_state_first_time(self):
        old = self.store.page(self.pid)["content"]
        self.assertEqual(self.store.versions(self.pid), [])
        st, _, _ = self.raw("POST", f"/api/pages/{self.pid}", headers={"X-Carnet-Collab": str(self.epoch())},
                            body={"content": [{"type": "paragraph", "content": []}, {"type": "paragraph", "content": []}]})
        self.assertEqual(st, 200)
        versions = self.store.versions(self.pid)
        self.assertEqual(len(versions), 1)
        self.assertEqual(self.store.version(versions[0]["id"])["content"], old)

    def test_collab_save_that_blanks_the_page_keeps_the_text_even_inside_the_history_window(self):
        """A live save of an empty document over text (the client wipe) is snapshotted even when a version was just
        taken: the window would otherwise skip it and the text would be gone for good."""
        text = [{"type": "paragraph", "content": [{"type": "text", "text": "keep me", "styles": {}}]}]
        self.store.update(self.pid, {"content": text})
        self.store._snapshot(self.store._row(self.pid))            # a version just now: the window is open
        before = len(self.store.versions(self.pid))
        self.hub.join(self.pid, None, True, "a")
        st, _, _ = self.raw("POST", f"/api/pages/{self.pid}", headers={"X-Carnet-Collab": str(self.epoch())},
                            body={"content": [{"type": "paragraph", "content": []}]})
        self.assertEqual(st, 200)
        versions = self.store.versions(self.pid)
        self.assertEqual(len(versions), before + 1)
        self.assertIn(text, [self.store.version(v["id"])["content"] for v in versions])

    def test_version_restore_resets_the_page(self):
        sub = self.hub.join(self.pid, None, True, "a")
        self.store.update(self.pid, {"content": [{"type": "paragraph", "content": []}]})
        vid = self.store.versions(self.pid)[0]["id"]
        drain(sub)
        st, _, _ = self.raw("POST", f"/api/versions/{vid}/restore")
        self.assertEqual(st, 200)
        self.assertEqual([k for k, _ in drain(sub) if k == "reset"], ["reset"])


if __name__ == "__main__":
    unittest.main()
