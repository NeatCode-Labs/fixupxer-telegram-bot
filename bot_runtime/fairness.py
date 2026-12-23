"""Per-chat FIFO update scheduler and update_id deduplication."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import time

from telegram.ext import BaseUpdateProcessor

logger = logging.getLogger("fixupxer_bot")


def _close_unawaited_coroutine(coroutine) -> None:
    close_fn = getattr(coroutine, "close", None)
    if callable(close_fn):
        close_fn()


def _extract_update_chat_id(update: object) -> int | None:
    eff = getattr(update, "effective_chat", None)
    cid = getattr(eff, "id", None)
    if isinstance(cid, int) and not isinstance(cid, bool):
        return cid
    msg = getattr(update, "message", None)
    cid = getattr(getattr(msg, "chat", None), "id", None)
    if isinstance(cid, int) and not isinstance(cid, bool):
        return cid
    cb = getattr(update, "callback_query", None)
    cid = getattr(getattr(getattr(cb, "message", None), "chat", None), "id", None)
    if isinstance(cid, int) and not isinstance(cid, bool):
        return cid
    return None


class _PerChatFairUpdateProcessor(BaseUpdateProcessor):
    """Per-chat FIFO scheduler placed BEFORE the inner 16-worker concurrency pool.

    PTB's BaseUpdateProcessor.process_update is @final and acquires its base
    semaphore before calling do_process_update. We configure the base class
    with a larger outer queue capacity (default 1024) and enforce the real
    concurrency limit (16 active updates, configurable via
    FIXUPXER_MAX_ACTIVE_UPDATES) inside do_process_update AFTER each chat's
    FIFO turn is granted — so 16+ slow updates from chat A queue in chat A's
    bounded deque and never starve chat B.

    Also deduplicates repeated Telegram update_ids in memory (LRU/TTL) so
    duplicate webhook redeliveries during a process lifetime do not double-repost.
    Note: update_id deduplication is in-memory and resets on process restart.
    """

    def __init__(
        self,
        *,
        max_active_updates: int = 16,
        max_queued_updates: int = 1024,
        max_per_chat_queue: int = 32,
        dedup_maxsize: int = 10_000,
        dedup_ttl_seconds: float = 3600.0,
    ) -> None:
        super().__init__(max_concurrent_updates=max_queued_updates)
        self._max_active_updates = max_active_updates
        self._max_per_chat_queue = max_per_chat_queue
        self._dedup_maxsize = dedup_maxsize
        self._dedup_ttl_seconds = dedup_ttl_seconds
        self._active_semaphore: asyncio.Semaphore | None = None
        self._chat_queues: dict[int, collections.deque[asyncio.Event]] = {}
        self._active_updates: set[int] = set()
        self._seen_updates: collections.OrderedDict[int, float] = collections.OrderedDict()
        self._shutting_down = False

    def _get_active_semaphore(self) -> asyncio.Semaphore:
        if self._active_semaphore is None:
            self._active_semaphore = asyncio.Semaphore(self._max_active_updates)
        return self._active_semaphore

    @staticmethod
    def _extract_update_id(update: object) -> int | None:
        update_id = getattr(update, "update_id", None)
        if isinstance(update_id, int) and not isinstance(update_id, bool):
            return update_id
        return None

    def _prune_seen_updates(self, now: float) -> None:
        cutoff = now - self._dedup_ttl_seconds
        while self._seen_updates:
            oldest_key, oldest_ts = next(iter(self._seen_updates.items()))
            if oldest_ts <= cutoff:
                self._seen_updates.pop(oldest_key, None)
            else:
                break

    def _is_duplicate_id(self, update_id: int | None) -> bool:
        if update_id is None:
            return False
        self._prune_seen_updates(time.monotonic())
        return update_id in self._active_updates or update_id in self._seen_updates

    def _record_completed_id(self, update_id: int | None) -> None:
        if update_id is None:
            return
        now = time.monotonic()
        self._prune_seen_updates(now)
        self._seen_updates[update_id] = now
        self._seen_updates.move_to_end(update_id)
        while len(self._seen_updates) > self._dedup_maxsize:
            self._seen_updates.popitem(last=False)

    async def initialize(self) -> None:
        self._shutting_down = False
        self._active_semaphore = asyncio.Semaphore(self._max_active_updates)

    async def shutdown(self) -> None:
        self._shutting_down = True
        for queue in list(self._chat_queues.values()):
            for turn in list(queue):
                turn.set()
        self._chat_queues.clear()

    async def do_process_update(self, update: object, coroutine) -> None:
        if self._shutting_down:
            _close_unawaited_coroutine(coroutine)
            return
        update_id = self._extract_update_id(update)
        if self._is_duplicate_id(update_id):
            _close_unawaited_coroutine(coroutine)
            return

        chat_id = _extract_update_chat_id(update)
        if chat_id is None:
            if update_id is not None:
                self._active_updates.add(update_id)
            started = False
            try:
                if self._shutting_down:
                    return
                async with self._get_active_semaphore():
                    if self._shutting_down:
                        return
                    started = True
                    await coroutine
            finally:
                if not started:
                    _close_unawaited_coroutine(coroutine)
                if update_id is not None:
                    self._active_updates.discard(update_id)
                    if started:
                        self._record_completed_id(update_id)
            return

        queue = self._chat_queues.get(chat_id)
        if queue is not None and len(queue) >= self._max_per_chat_queue:
            # Drop BEFORE recording update_id so a later redelivery after the
            # queue drains is not permanently suppressed.
            logger.warning("Per-chat update queue full; dropping update")
            _close_unawaited_coroutine(coroutine)
            return
        if queue is None:
            queue = collections.deque()
            self._chat_queues[chat_id] = queue

        if update_id is not None:
            self._active_updates.add(update_id)

        turn = asyncio.Event()
        queue.append(turn)
        if len(queue) == 1:
            turn.set()

        started = False
        try:
            await turn.wait()
            if self._shutting_down:
                return
            async with self._get_active_semaphore():
                if self._shutting_down:
                    return
                started = True
                await coroutine
        finally:
            if not started:
                _close_unawaited_coroutine(coroutine)
            if update_id is not None:
                self._active_updates.discard(update_id)
                if started:
                    self._record_completed_id(update_id)
            q = self._chat_queues.get(chat_id)
            if q is not None:
                if q and q[0] is turn:
                    q.popleft()
                    if q:
                        q[0].set()
                    else:
                        self._chat_queues.pop(chat_id, None)
                else:
                    with contextlib.suppress(ValueError):
                        q.remove(turn)
                    if not q:
                        self._chat_queues.pop(chat_id, None)
