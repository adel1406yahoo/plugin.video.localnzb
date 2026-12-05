# -*- coding: utf-8 -*-
"""Seek-aware priority worker pool for Usenet segment fetching.

Features:
- PriorityQueue ordering: demand reads (priority=0) always jump ahead of
  lookahead prefetches (priority=1..N) and background warmup tasks (priority=50+).
- Seek-epoch cancellation: when Kodi seeks to a new position, bumping the epoch
  causes queued unstarted prefetches from old epochs to be skipped immediately
  without touching NNTP connections.
- Safe promotion: if a demand read arrives for a key already queued as a lower-
  priority prefetch, its task is re-scheduled at priority=0 sharing the exact
  same Future so no duplicate NNTP fetch occurs.
"""

from concurrent.futures import Future
import itertools
import queue
import threading


class _TaskSlot:
    __slots__ = ("key", "fn", "future", "epoch", "is_prefetch", "lock", "started", "done")

    def __init__(self, key, fn, future, epoch: int, is_prefetch: bool):
        self.key = key
        self.fn = fn
        self.future = future
        self.epoch = epoch
        self.is_prefetch = is_prefetch
        self.lock = threading.Lock()
        self.started = False
        self.done = False


class PriorityFetchPool:
    """Bounded worker pool with priority dispatch and seek-epoch prefetch skipping."""

    def __init__(self, max_workers: int = 16):
        self.max_workers = max(2, int(max_workers))
        self._queue = queue.PriorityQueue()
        self._seq = itertools.count()
        self._lock = threading.Lock()
        self._epoch = 0
        self._closed = False
        self._slots = {}  # key -> _TaskSlot (only while pending/running)
        self._workers = []
        for i in range(self.max_workers):
            t = threading.Thread(
                target=self._worker_loop,
                name="LocalNZB-Fetch-{}".format(i),
                daemon=True,
            )
            t.start()
            self._workers.append(t)

    @property
    def epoch(self) -> int:
        return self._epoch

    def bump_epoch(self) -> int:
        """Advance seek epoch and drop unstarted stale prefetches from active slots."""
        with self._lock:
            self._epoch += 1
            new_epoch = self._epoch
            stale_keys = []
            for k, slot in self._slots.items():
                if slot.is_prefetch and not slot.started and slot.epoch < new_epoch:
                    stale_keys.append(k)
            for k in stale_keys:
                slot = self._slots.pop(k, None)
                if slot is not None:
                    with slot.lock:
                        if not slot.started and not slot.done:
                            slot.done = True
                            slot.future.cancel()
            return new_epoch

    def submit(self, key, fn, priority: int = 0, is_prefetch: bool = False, epoch: int = None) -> Future:
        """Submit or promote a keyed fetch task. Returns a Future."""
        with self._lock:
            if self._closed:
                f = Future()
                f.set_exception(RuntimeError("Fetch pool closed"))
                return f

            cur_epoch = self._epoch if epoch is None else epoch
            existing = self._slots.get(key)
            if existing is not None:
                # If an existing prefetch is now needed on demand, promote it!
                if not is_prefetch and existing.is_prefetch:
                    existing.is_prefetch = False
                    existing.epoch = cur_epoch
                    if not existing.started:
                        self._queue.put((priority, next(self._seq), existing))
                return existing.future

            fut = Future()
            slot = _TaskSlot(key=key, fn=fn, future=fut, epoch=cur_epoch, is_prefetch=is_prefetch)
            self._slots[key] = slot
            self._queue.put((priority, next(self._seq), slot))
            return fut

    def _worker_loop(self):
        while True:
            item = self._queue.get()
            if item is None:
                return
            _, _, slot = item
            if slot is None:
                return

            with slot.lock:
                if slot.started or slot.done:
                    continue
                if self._closed:
                    slot.done = True
                    slot.future.cancel()
                    continue
                # Skip stale prefetches from older seek epochs without touching NNTP
                if slot.is_prefetch and slot.epoch < self._epoch:
                    slot.done = True
                    with self._lock:
                        if self._slots.get(slot.key) is slot:
                            self._slots.pop(slot.key, None)
                    slot.future.cancel()
                    continue
                slot.started = True

            try:
                res = slot.fn()
            except Exception as exc:
                if not slot.future.done():
                    slot.future.set_exception(exc)
            else:
                if not slot.future.done():
                    slot.future.set_result(res)
            finally:
                with slot.lock:
                    slot.done = True
                with self._lock:
                    if self._slots.get(slot.key) is slot:
                        self._slots.pop(slot.key, None)

    def shutdown(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for slot in list(self._slots.values()):
                with slot.lock:
                    if not slot.started and not slot.done:
                        slot.done = True
                        slot.future.cancel()
            self._slots.clear()
        for _ in self._workers:
            self._queue.put((-1, next(self._seq), None))
