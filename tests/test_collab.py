import base64
import datetime as dt
import threading
import unittest
from unittest import mock

from carnet import collab
from carnet.collab import CollabHub, Stale
from carnet.store import Store


class CollabStoreSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.pid = self.s.create({"title": "A"})["id"]

    def tearDown(self):
        self.s.close()

    def test_last_snapshot_accessor(self):
        self.assertIsNone(self.s.collab_last_snapshot(self.pid))
        self.s.collab_mark_snapshot(self.pid)
        last = self.s.collab_last_snapshot(self.pid)
        self.assertIsNotNone(last)
        when = dt.datetime.strptime(last, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=dt.timezone.utc)
        self.assertLess(abs((dt.datetime.now(dt.timezone.utc) - when).total_seconds()), 5)


class CollabHubTest(unittest.TestCase):
    def setUp(self):
        self.s = Store(":memory:")
        self.pid = self.s.create({"title": "A"})["id"]
        self.other = self.s.create({"title": "B"})["id"]
        self.hub = CollabHub(self.s)
        self.subs = []

    def tearDown(self):
        self.s.close()

    def join(self, can_write=True, share_id=None, pid=None, name="x"):
        sub = self.hub.join(pid or self.pid, share_id, can_write, name)
        self.subs.append(sub)
        return sub

    def events(self, sub):
        out = []
        while not sub.q.empty():
            out.append(sub.q.get_nowait())
        return out

    def test_failed_join_leaves_no_subscriber_behind(self):
        with mock.patch.object(self.s, "collab_since", side_effect=RuntimeError("disk")):
            with self.assertRaises(RuntimeError):
                self.hub.join(self.pid, None, True, "ghost")
        a = self.join()
        self.assertEqual(self.hub.saver(self.pid), a.id)     # the ghost would have been the saver

    def test_get_finds_only_live_subscribers(self):
        a = self.join()
        self.assertIs(self.hub.get(a.id), a)
        self.assertIsNone(self.hub.get("nope"))
        self.assertIsNone(self.hub.get(""))
        self.hub.leave(a)
        self.assertIsNone(self.hub.get(a.id))

    def test_hello_is_first_event(self):
        a = self.join()
        kind, payload = a.q.get_nowait()
        self.assertEqual(kind, "hello")
        self.assertEqual(payload["client"], a.id)
        self.assertEqual(payload["epoch"], 1)
        self.assertEqual(payload["saver"], a.id)
        self.assertTrue(payload["empty"])
        self.assertEqual(len(a.id), 16)

    def test_update_reaches_others_not_sender(self):
        a, b = self.join(), self.join()
        self.events(a), self.events(b)
        seq = self.hub.post_update(a, b"\x01\x02", 1)
        self.assertEqual(seq, 1)
        self.assertEqual(self.events(a), [])
        self.assertEqual(self.events(b), [("update", {"seq": 1,
                                                       "data": base64.b64encode(b"\x01\x02").decode(),
                                                       "from": a.id})])
        self.assertEqual(self.s.collab_since(self.pid, 0), [(1, b"\x01\x02")])

    def test_hello_reports_non_empty_log(self):
        a = self.join()
        self.hub.post_update(a, b"u", 1)
        b = self.join()
        kind, payload = b.q.get_nowait()
        self.assertEqual(kind, "hello")
        self.assertFalse(payload["empty"])

    def test_read_only_cannot_post_update(self):
        w, r = self.join(), self.join(can_write=False)
        with self.assertRaises(PermissionError):
            self.hub.post_update(r, b"x", 1)
        self.assertEqual(self.s.collab_since(self.pid, 0), [])
        with self.assertRaises(PermissionError):
            self.hub.compact(r, 1, b"x", 1)

    def test_compact_stale_epoch_after_reset_leaves_log_unchanged(self):
        w = self.join()
        self.hub.post_update(w, b"u1", 1)
        self.hub.post_update(w, b"u2", 1)
        self.hub.reset(self.pid, "outside write")
        self.hub.post_update(w, b"fresh", 2)
        with self.assertRaises(Stale):
            self.hub.compact(w, 1, b"old-state", 1)
        self.assertEqual(self.s.collab_since(self.pid, 0), [(1, b"fresh")])

    def test_compact_upto_beyond_max_seq_raises(self):
        w = self.join()
        self.hub.post_update(w, b"u1", 1)
        self.hub.post_update(w, b"u2", 1)
        with self.assertRaises(ValueError):
            self.hub.compact(w, 3, b"state", 1)
        self.assertEqual(self.s.collab_since(self.pid, 0), [(1, b"u1"), (2, b"u2")])

    def test_compact_on_empty_log_raises(self):
        w = self.join()
        with self.assertRaises(ValueError):
            self.hub.compact(w, 1, b"state", 1)

    def test_compact_replaces_prefix(self):
        w = self.join()
        self.hub.post_update(w, b"u1", 1)
        self.hub.post_update(w, b"u2", 1)
        self.hub.post_update(w, b"u3", 1)
        self.hub.compact(w, 2, b"state", 1)
        self.assertEqual(self.s.collab_since(self.pid, 0), [(2, b"state"), (3, b"u3")])

    def test_stale_epoch_raises(self):
        a = self.join()
        with self.assertRaises(Stale):
            self.hub.post_update(a, b"x", 99)
        self.assertEqual(self.s.collab_since(self.pid, 0), [])

    def test_awareness_is_broadcast_not_stored(self):
        a, b, r = self.join(), self.join(), self.join(can_write=False)
        self.events(a), self.events(b), self.events(r)
        self.hub.post_awareness(r, b"cursor")
        self.assertEqual(self.events(r), [])
        self.assertEqual(self.events(a), [("awareness", {"data": base64.b64encode(b"cursor").decode(),
                                                         "from": r.id})])
        self.assertEqual(self.s.collab_since(self.pid, 0), [])

    def test_claim_init_granted_once_across_threads(self):
        subs = [self.join() for _ in range(5)]
        results, barrier = [], threading.Barrier(5)

        def claim(sub):
            barrier.wait()
            results.append(self.hub.claim_init(sub))

        threads = [threading.Thread(target=claim, args=(s,)) for s in subs]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 4)
        winner = subs[results.index(True)]
        self.assertFalse(self.hub.claim_init(winner))

    def test_claim_init_denied_to_read_only_and_after_entries(self):
        r = self.join(can_write=False)
        self.assertFalse(self.hub.claim_init(r))
        w = self.join()
        self.assertTrue(self.hub.claim_init(w))
        self.hub.post_update(w, b"u", 1)
        self.assertFalse(self.hub.claim_init(self.join()))

    def test_claim_init_passes_on_when_granted_sub_leaves(self):
        w1, w2 = self.join(), self.join()
        self.assertTrue(self.hub.claim_init(w1))
        self.assertFalse(self.hub.claim_init(w2))
        self.hub.leave(w1)
        self.assertTrue(self.hub.claim_init(w2))

    def test_claim_init_again_after_reset(self):
        w = self.join()
        self.assertTrue(self.hub.claim_init(w))
        self.hub.reset(self.pid, "test")
        self.assertTrue(self.hub.claim_init(w))

    def test_saver_is_first_writer_and_reelected(self):
        r = self.join(can_write=False)
        a, b = self.join(), self.join()
        self.assertEqual(self.hub.saver(self.pid), a.id)
        self.events(r), self.events(b)
        self.hub.leave(a)
        self.assertEqual(self.hub.saver(self.pid), b.id)
        self.assertIn(("saver", {"client": b.id}), self.events(b))
        self.assertIn(("saver", {"client": b.id}), self.events(r))
        self.hub.leave(b)
        self.assertIsNone(self.hub.saver(self.pid))

    def test_saver_not_reelected_when_reader_leaves(self):
        a, r = self.join(), self.join(can_write=False)
        self.events(a)
        self.hub.leave(r)
        self.assertEqual(self.hub.saver(self.pid), a.id)
        self.assertEqual(self.events(a), [])

    def test_leave_closes_sub(self):
        a = self.join()
        self.hub.leave(a)
        self.assertTrue(a.closed.is_set())
        self.hub.leave(a)  # idempotent

    def test_reset_clears_log_and_notifies_all(self):
        a, b = self.join(), self.join()
        self.hub.post_update(a, b"u1", 1)
        self.events(a), self.events(b)
        epoch = self.hub.reset(self.pid, "outside write")
        self.assertEqual(epoch, 2)
        self.assertEqual(self.s.collab_since(self.pid, 0), [])
        self.assertIn(("reset", {"epoch": 2, "reason": "outside write"}), self.events(a))
        self.assertIn(("reset", {"epoch": 2, "reason": "outside write"}), self.events(b))
        self.hub.post_update(a, b"u2", 2)
        self.assertEqual(self.s.collab_since(self.pid, 0), [(1, b"u2")])

    def test_close_where_closes_only_matching(self):
        x1 = self.join(share_id="x")
        x2 = self.join(share_id="x", pid=self.other)
        y = self.join(share_id="y")
        n = self.hub.close_where(lambda s: s.share_id == "x", "revoked")
        self.assertEqual(n, 2)
        self.assertTrue(x1.closed.is_set())
        self.assertTrue(x2.closed.is_set())
        self.assertFalse(y.closed.is_set())
        self.assertIn(("closed", {"reason": "revoked"}), self.events(x1))

    def test_closed_sub_cannot_post(self):
        a, b = self.join(), self.join()
        self.hub.close_where(lambda s: s is a, "revoked")
        with self.assertRaises(PermissionError):
            self.hub.post_update(a, b"x", 1)
        self.assertEqual(self.s.collab_since(self.pid, 0), [])

    def test_slow_consumer_is_closed(self):
        a = self.join()
        b = self.join(can_write=False)
        for _ in range(collab.MAX_QUEUE + 1):
            self.hub.post_awareness(a, b"x")
        self.assertTrue(b.closed.is_set())
        self.assertIn(("closed", {"reason": "slow"}), list(b.q.queue))
        self.assertFalse(a.closed.is_set())

    def test_maybe_snapshot_first_then_throttled(self):
        self.assertTrue(self.hub.maybe_snapshot(self.pid))
        self.assertFalse(self.hub.maybe_snapshot(self.pid))

    def test_maybe_snapshot_after_interval_or_other_day(self):
        self.s.collab_mark_snapshot(self.pid)
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=collab.COLLAB_SNAPSHOT_EVERY + 1))
        self.s.x("UPDATE collab_meta SET last_snapshot_at=? WHERE page_id=?",
                 (old.strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z", self.pid))
        self.assertTrue(self.hub.maybe_snapshot(self.pid))
        yesterday = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1))
        self.s.x("UPDATE collab_meta SET last_snapshot_at=? WHERE page_id=?",
                 (yesterday.strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z", self.pid))
        self.assertTrue(self.hub.maybe_snapshot(self.pid))

    def test_first_writer_join_needs_snapshot_once(self):
        a = self.join()
        self.assertTrue(a.needs_snapshot)
        b = self.join()
        self.assertFalse(b.needs_snapshot)
        self.assertFalse(self.join(can_write=False).needs_snapshot)

    def test_concurrent_joins_are_consistent(self):
        n = 20
        barrier = threading.Barrier(n)
        out, lock = [], threading.Lock()

        def join_one(i):
            barrier.wait()
            sub = self.hub.join(self.pid, None, i % 2 == 0, f"u{i}")
            with lock:
                out.append(sub)

        threads = [threading.Thread(target=join_one, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.subs.extend(out)
        self.assertEqual(len({s.id for s in out}), n)
        writers = [s for s in out if s.can_write]
        self.assertIn(self.hub.saver(self.pid), {w.id for w in writers})
        for s in out:
            self.assertEqual(s.q.get_nowait()[0], "hello")
        self.assertEqual(sum(s.needs_snapshot for s in out), 1)
        self.assertTrue(next(s for s in out if s.needs_snapshot).can_write)

    def test_concurrent_posts_get_unique_seqs(self):
        a, b = self.join(), self.join()
        seqs, lock = [], threading.Lock()

        def post(i):
            s = self.hub.post_update(a, bytes([i]), 1)
            with lock:
                seqs.append(s)

        threads = [threading.Thread(target=post, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(seqs), list(range(1, 17)))
        got = [e[1]["seq"] for e in self.events(b) if e[0] == "update"]
        self.assertEqual(got, list(range(1, 17)))


if __name__ == "__main__":
    unittest.main()
