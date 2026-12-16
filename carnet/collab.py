"""In-memory relay for live co-editing.

Fans out opaque Yjs bytes between the subscribers of one page, elects the saver, grants the
one-time init of an empty log and handles resets. The server never parses the bytes; page content
logic (building the snapshot, sanitising, versions) lives in the HTTP layer.

Everything that touches the registry runs under one lock. Per-subscriber queues are unbounded, so a
subscriber that falls behind is closed with reason "slow" once its queue holds more than MAX_QUEUE
items, instead of growing without limit.
"""
from __future__ import annotations

import base64
import datetime as dt
import queue
import secrets
import threading
from typing import Callable

COLLAB_SNAPSHOT_EVERY = 600  # seconds between history versions during a live session
MAX_QUEUE = 1000


class Stale(Exception):
    """The caller's epoch is not the page's current epoch."""


class Sub:
    """One open stream on a page. Events are (kind, payload) tuples in ``q``."""

    def __init__(self, page_id: str, share_id: str | None, can_write: bool, name: str):
        self.id = secrets.token_hex(8)
        self.page_id = page_id
        self.share_id = share_id
        self.can_write = can_write
        self.name = name
        self.q: queue.Queue[tuple[str, dict]] = queue.Queue()
        self.closed = threading.Event()
        self.needs_snapshot = False


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class CollabHub:
    def __init__(self, store):
        self.store = store
        self._lock = threading.Lock()
        self._subs: dict[str, list[Sub]] = {}  # page_id -> live subs, in join order
        self._grants: dict[str, tuple[int, Sub]] = {}  # page_id -> (epoch, sub granted the init)

    # ------------------------------------------------------------------ internals (lock held)
    def _saver_locked(self, pid: str) -> str | None:
        for s in self._subs.get(pid, []):
            if s.can_write:
                return s.id
        return None

    def _broadcast_locked(self, pid: str, kind: str, payload: dict, exclude: Sub | None = None) -> None:
        for s in list(self._subs.get(pid, [])):
            if s is exclude or s.closed.is_set():
                continue
            s.q.put((kind, payload))
            if s.q.qsize() > MAX_QUEUE:
                self._close_locked(s, "slow")

    def _close_locked(self, sub: Sub, reason: str) -> None:
        if sub.closed.is_set():
            return
        pid = sub.page_id
        before = self._saver_locked(pid)
        subs = self._subs.get(pid, [])
        if sub in subs:
            subs.remove(sub)
        if not subs:
            self._subs.pop(pid, None)
        grant = self._grants.get(pid)
        if grant and grant[1] is sub:
            del self._grants[pid]
        sub.q.put(("closed", {"reason": reason}))
        sub.closed.set()
        after = self._saver_locked(pid)
        if after != before:
            self._broadcast_locked(pid, "saver", {"client": after})

    def _check_writer_locked(self, sub: Sub) -> None:
        if sub.closed.is_set() or not sub.can_write:
            raise PermissionError("read-only or closed stream")

    def _maybe_snapshot_locked(self, pid: str) -> bool:
        last = self.store.collab_last_snapshot(pid)
        now = dt.datetime.now(dt.timezone.utc)
        if last is not None:
            when = dt.datetime.strptime(last, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=dt.timezone.utc)
            if when.date() == now.date() and (now - when).total_seconds() < COLLAB_SNAPSHOT_EVERY:
                return False
        self.store.collab_mark_snapshot(pid)
        return True

    # ------------------------------------------------------------------ public API
    def join(self, page_id: str, share_id: str | None, can_write: bool, name: str) -> Sub:
        sub = Sub(page_id, share_id, can_write, name)
        with self._lock:
            before = self._saver_locked(page_id)
            if can_write and before is None:
                sub.needs_snapshot = self._maybe_snapshot_locked(page_id)
            epoch = self.store.collab_epoch(page_id)           # store reads first: a failure leaves nothing registered
            empty = not self.store.collab_since(page_id, 0)
            self._subs.setdefault(page_id, []).append(sub)
            after = self._saver_locked(page_id)
            sub.q.put(("hello", {"client": sub.id, "epoch": epoch, "saver": after, "empty": empty}))
            if after != before:
                self._broadcast_locked(page_id, "saver", {"client": after}, exclude=sub)
        return sub

    def leave(self, sub: Sub) -> None:
        with self._lock:
            self._close_locked(sub, "left")

    def post_update(self, sub: Sub, data: bytes, epoch: int) -> int:
        with self._lock:
            self._check_writer_locked(sub)
            if epoch != self.store.collab_epoch(sub.page_id):
                raise Stale()
            seq = self.store.collab_append(sub.page_id, data)
            self._broadcast_locked(sub.page_id, "update",
                                   {"seq": seq, "data": _b64(data), "from": sub.id}, exclude=sub)
            return seq

    def post_awareness(self, sub: Sub, data: bytes) -> None:
        with self._lock:
            if sub.closed.is_set():
                raise PermissionError("closed stream")
            self._broadcast_locked(sub.page_id, "awareness", {"data": _b64(data), "from": sub.id}, exclude=sub)

    def claim_init(self, sub: Sub) -> bool:
        with self._lock:
            if sub.closed.is_set() or not sub.can_write:
                return False
            pid = sub.page_id
            epoch = self.store.collab_epoch(pid)
            grant = self._grants.get(pid)
            if grant and grant[0] == epoch:
                return False
            if self.store.collab_since(pid, 0):
                return False
            self._grants[pid] = (epoch, sub)
            return True

    def compact(self, sub: Sub, upto: int, state: bytes, epoch: int) -> None:
        with self._lock:
            self._check_writer_locked(sub)
            pid = sub.page_id
            if epoch != self.store.collab_epoch(pid):
                raise Stale()
            entries = self.store.collab_since(pid, 0)
            top = entries[-1][0] if entries else 0
            if not 1 <= upto <= top:
                raise ValueError(f"upto {upto} outside 1..{top}")
            self.store.collab_compact(pid, upto, state)

    def reset(self, page_id: str, reason: str) -> int:
        with self._lock:
            epoch = self.store.collab_reset(page_id)
            self._grants.pop(page_id, None)
            self._broadcast_locked(page_id, "reset", {"epoch": epoch, "reason": reason})
            return epoch

    def close_where(self, pred: Callable[[Sub], bool], reason: str) -> int:
        with self._lock:
            targets = [s for subs in list(self._subs.values()) for s in subs if pred(s)]
            for s in targets:
                self._close_locked(s, reason)
            return len(targets)

    def get(self, client_id: str) -> Sub | None:
        """The live subscriber with this id (None once it left or was closed)."""
        with self._lock:
            for subs in self._subs.values():
                for s in subs:
                    if s.id == client_id:
                        return s
            return None

    def saver(self, page_id: str) -> str | None:
        with self._lock:
            return self._saver_locked(page_id)

    def maybe_snapshot(self, page_id: str) -> bool:
        with self._lock:
            return self._maybe_snapshot_locked(page_id)
