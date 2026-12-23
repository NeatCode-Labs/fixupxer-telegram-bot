"""BOT-04 concurrency fairness, idempotency, retry race, breaker, and SQLite tests."""
from __future__ import annotations

import asyncio
import gc
import sqlite3
import warnings
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram.error import BadRequest, Forbidden, NetworkError

import fixupxer_bot as bot
from tests.test_bot_processing import _delete_update, _incoming, _run, _x_url
from tests.test_bot_retry import _callback, _prepare_x_retry, _token_from_sent

# ---- 1. Per-chat fairness, FIFO, bounded cap, shutdown & update_id dedup ----


def test_per_chat_fairness_chat_b_finishes_before_blocked_chat_a_and_a_keeps_fifo():
    async def run():
        processor = bot._PerChatFairUpdateProcessor(
            max_active_updates=16, max_queued_updates=64, max_per_chat_queue=32,
        )
        await processor.initialize()

        a_first_started = asyncio.Event()
        release_a_first = asyncio.Event()
        b_done = asyncio.Event()
        a_order: list[int] = []

        async def handle_a(idx: int):
            if idx == 0:
                a_first_started.set()
                await release_a_first.wait()
            a_order.append(idx)

        async def handle_b():
            b_done.set()

        def mk_update(update_id: int, chat_id: int):
            return SimpleNamespace(
                update_id=update_id,
                effective_chat=SimpleNamespace(id=chat_id),
            )

        # Enqueue 20 updates (> max_active_updates=16) for chat A.
        a_tasks = [
            asyncio.create_task(
                processor.process_update(mk_update(100 + i, -100), handle_a(i))
            )
            for i in range(20)
        ]
        await asyncio.wait_for(a_first_started.wait(), timeout=2.0)
        # Let all remaining chat-A tasks queue behind A[0].
        await asyncio.sleep(0.02)

        # Chat B arrives AFTER 20 chat-A messages and must finish BEFORE A[0] releases.
        b_task = asyncio.create_task(
            processor.process_update(mk_update(999, -200), handle_b())
        )
        await asyncio.wait_for(b_done.wait(), timeout=2.0)
        await asyncio.wait_for(b_task, timeout=2.0)
        assert not release_a_first.is_set()
        assert a_order == []

        release_a_first.set()
        await asyncio.wait_for(asyncio.gather(*a_tasks), timeout=2.0)
        assert a_order == list(range(20))
        assert processor._chat_queues == {}
        await processor.shutdown()

    _run(run())


def test_update_id_dedup_prevents_duplicate_execution_without_coroutine_warnings():
    async def run():
        processor = bot._PerChatFairUpdateProcessor()
        await processor.initialize()
        ran = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler():
            nonlocal ran
            ran += 1
            started.set()
            await release.wait()

        upd = SimpleNamespace(update_id=42, effective_chat=SimpleNamespace(id=-10))
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            first = asyncio.create_task(processor.process_update(upd, handler()))
            await asyncio.wait_for(started.wait(), timeout=1.0)
            # Concurrent duplicate
            await processor.process_update(upd, handler())
            release.set()
            await first
            # Subsequent duplicate
            await processor.process_update(upd, handler())
            gc.collect()

        assert ran == 1
        assert not any("was never awaited" in str(w.message) for w in caught)

        # Updates without update_id (synthetic test updates) are NOT deduplicated.
        no_id_count = 0

        async def synthetic():
            nonlocal no_id_count
            no_id_count += 1

        no_id_upd = SimpleNamespace(effective_chat=SimpleNamespace(id=-10))
        await processor.process_update(no_id_upd, synthetic())
        await processor.process_update(no_id_upd, synthetic())
        assert no_id_count == 2
        await processor.shutdown()

    _run(run())


def test_per_chat_queue_cap_and_shutdown_close_unstarted_coroutines_cleanly():
    async def run():
        processor = bot._PerChatFairUpdateProcessor(max_per_chat_queue=2)
        await processor.initialize()
        started = asyncio.Event()
        release = asyncio.Event()
        ran: list[int] = []

        async def slow(i: int):
            if i == 0:
                started.set()
                await release.wait()
            ran.append(i)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            t0 = asyncio.create_task(
                processor.process_update(
                    SimpleNamespace(update_id=1, effective_chat=SimpleNamespace(id=-5)),
                    slow(0),
                )
            )
            await asyncio.wait_for(started.wait(), timeout=1.0)
            t1 = asyncio.create_task(
                processor.process_update(
                    SimpleNamespace(update_id=2, effective_chat=SimpleNamespace(id=-5)),
                    slow(1),
                )
            )
            await asyncio.sleep(0.01)
            # 3rd item exceeds max_per_chat_queue=2 and is dropped immediately.
            await processor.process_update(
                SimpleNamespace(update_id=3, effective_chat=SimpleNamespace(id=-5)),
                slow(2),
            )
            # Shutdown while t1 is queued wakes t1 and closes its coroutine cleanly.
            await processor.shutdown()
            await asyncio.wait_for(t1, timeout=1.0)
            release.set()
            await asyncio.wait_for(t0, timeout=1.0)
            gc.collect()

        assert ran == [0]
        assert not any("was never awaited" in str(w.message) for w in caught)

    _run(run())


# ---- 2. Per-chat _send_repost lock ----


def test_send_repost_serializes_concurrent_sends_per_chat_with_weak_locks():
    async def run():
        chat = SimpleNamespace(id=-777, type="supergroup")
        active = 0
        max_active = 0

        async def send_message(**kwargs):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.02)
            active -= 1
            return SimpleNamespace(message_id=1)

        fake_bot = SimpleNamespace(send_message=send_message)
        await asyncio.gather(
            bot._send_repost(fake_bot, chat, "m1", None),
            bot._send_repost(fake_bot, chat, "m2", None),
            bot._send_repost(fake_bot, chat, "m3", None),
        )
        assert max_active == 1
        gc.collect()
        assert -777 not in bot._chat_send_locks

    _run(run())


# ---- 3. Retry pre-registration, concurrent admin clicks, TTL & /delete ----


def test_retry_token_preregistered_before_send_allows_immediate_click_and_cleans_on_forbidden(monkeypatch):
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    update, context = _incoming(_x_url(1))
    context.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=505))
    send_started = asyncio.Event()
    release_send = asyncio.Event()
    captured_token = []

    async def slow_send(**kwargs):
        captured_token.append(_token_from_sent(kwargs))
        send_started.set()
        await release_send.wait()
        return SimpleNamespace(message_id=505)

    context.bot.send_message = AsyncMock(side_effect=slow_send)

    async def run():
        task = asyncio.create_task(bot.process_message(update, context))
        await asyncio.wait_for(send_started.wait(), timeout=1.0)
        token = captured_token[0]
        # Token is already registered before _send_repost returns!
        assert token in bot._retry_states
        assert bot._retry_states[token].bot_message_id is None
        # Immediate click binds bot_message_id and edits successfully.
        cb_update, query = _callback(update, token, message_id=505)
        await bot.retry_callback(cb_update, context)
        assert context.bot.edit_message_text.await_count == 1
        assert query.answer.await_args.args[0] == "Reposted with another proxy."
        release_send.set()
        await task
        assert bot._retry_states[token].bot_message_id == 505

    _run(run())

    # Forbidden cleans up pre-registered token; NetworkError keeps it boundable.
    bot._retry_states.clear()
    u2, c2 = _incoming(_x_url(2))
    c2.bot.send_message = AsyncMock(side_effect=Forbidden("blocked"))
    _run(bot.process_message(u2, c2))
    assert len(bot._retry_states) == 0

    u3, c3 = _incoming(_x_url(3))
    c3.bot.send_message = AsyncMock(side_effect=NetworkError("timed out"))
    _run(bot.process_message(u3, c3))
    assert len(bot._retry_states) == 1


def test_concurrent_admin_clicks_after_get_chat_member_execute_only_one_edit(monkeypatch):
    # Scenario A: slow edit with zero throttle — second admin must observe in_flight=True.
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    update, context, _, token, _, _ = _prepare_x_retry()
    both_entered = asyncio.Event()
    release_auth = asyncio.Event()
    release_edit = asyncio.Event()
    auth_calls = 0

    async def barrier_get_chat_member(chat_id, user_id):
        nonlocal auth_calls
        auth_calls += 1
        if auth_calls == 2:
            both_entered.set()
        await release_auth.wait()
        return SimpleNamespace(status="administrator")

    async def slow_edit(**kwargs):
        await release_edit.wait()
        return SimpleNamespace(message_id=101)

    context.bot.get_chat_member = AsyncMock(side_effect=barrier_get_chat_member)
    context.bot.edit_message_text = AsyncMock(side_effect=slow_edit)

    admin1_upd, admin1_q = _callback(update, token, user_id=201)
    admin2_upd, admin2_q = _callback(update, token, user_id=202)

    async def run():
        t1 = asyncio.create_task(bot.retry_callback(admin1_upd, context))
        t2 = asyncio.create_task(bot.retry_callback(admin2_upd, context))
        await asyncio.wait_for(both_entered.wait(), timeout=1.0)
        release_auth.set()
        await asyncio.sleep(0.01)
        release_edit.set()
        await asyncio.gather(t1, t2)

    _run(run())
    assert context.bot.edit_message_text.await_count == 1
    answers = {admin1_q.answer.await_args.args[0], admin2_q.answer.await_args.args[0]}
    assert "Reposted with another proxy." in answers
    assert "A proxy retry is already in progress." in answers

    # Scenario B: fast edit with default 1s throttle — second admin arriving
    # right after get_chat_member must hit the post-auth throttle re-check.
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 1.0)
    bot._retry_states.clear()
    u2, c2, _, tok2, _, _ = _prepare_x_retry()
    both2 = asyncio.Event()
    rel_a1 = asyncio.Event()
    rel_a2 = asyncio.Event()
    cnt2 = 0

    async def barrier2(chat_id, user_id):
        nonlocal cnt2
        cnt2 += 1
        if cnt2 == 2:
            both2.set()
        if user_id == 301:
            await rel_a1.wait()
        else:
            await rel_a2.wait()
        return SimpleNamespace(status="administrator")

    c2.bot.get_chat_member = AsyncMock(side_effect=barrier2)
    c2.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=101))
    a1, q1 = _callback(u2, tok2, user_id=301)
    a2, q2 = _callback(u2, tok2, user_id=302)

    async def run2():
        t1 = asyncio.create_task(bot.retry_callback(a1, c2))
        t2 = asyncio.create_task(bot.retry_callback(a2, c2))
        await asyncio.wait_for(both2.wait(), timeout=1.0)
        rel_a1.set()
        await t1
        rel_a2.set()
        await t2

    _run(run2())
    assert c2.bot.edit_message_text.await_count == 1
    answers2 = {q1.answer.await_args.args[0], q2.answer.await_args.args[0]}
    assert "Reposted with another proxy." in answers2
    assert "Please wait before trying another proxy." in answers2


def test_retry_last_click_at_recorded_after_edit_and_unauth_flood_is_bounded(monkeypatch):
    update, context, _, token, cb_upd, _ = _prepare_x_retry()
    clock = [100.0]
    monkeypatch.setattr(bot, "_monotonic", lambda: clock[0])
    # Ensure initial click passes throttle (last_click_at starts at 0.0).

    async def slow_edit(**kwargs):
        clock[0] += 5.0
        return SimpleNamespace(message_id=101)

    context.bot.edit_message_text = AsyncMock(side_effect=slow_edit)
    _run(bot.retry_callback(cb_upd, context))
    assert bot._retry_states[token].last_click_at == 105.0

    # Unauthorized burst stops calling get_chat_member after 3 failed attempts.
    clock[0] += 10.0
    context.bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
    for _ in range(6):
        u_cb, _ = _callback(update, token, user_id=999)
        _run(bot.retry_callback(u_cb, context))
    assert context.bot.get_chat_member.await_count == bot._RETRY_UNAUTH_MAX_ATTEMPTS


def test_fallback_ttl_dict_and_sqlite_delete_token_enforce_24h_ttl(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(bot, "_monotonic", lambda: clock[0])
    d = bot._FallbackTTLDict(maxsize=2, ttl=86400)
    d[(-1, 1)] = 10
    d[(-1, 2)] = 20
    assert d[(-1, 1)] == 10
    d[(-1, 3)] = 30
    assert (-1, 2) not in d  # LRU evicted (1 was accessed more recently)
    clock[0] += 86401
    assert d.get((-1, 1)) is None
    assert len(d) == 0

    # SQLite lookup ignores expired tokens (> 24h old).
    monkeypatch.setattr(bot, "STATS_DISABLED", False)
    bot.init_db()
    conn = bot._db_connect()
    try:
        conn.execute(
            "INSERT INTO delete_tokens (bot_message_id, chat_id, user_id, ts) "
            "VALUES (10, -100, 42, strftime('%s','now') - 90000)"
        )
        conn.execute(
            "INSERT INTO delete_tokens (bot_message_id, chat_id, user_id, ts) "
            "VALUES (11, -100, 42, strftime('%s','now') - 10)"
        )
        conn.commit()
    finally:
        conn.close()
    assert bot._delete_token_lookup_sync(-100, 10) is None
    assert bot._delete_token_lookup_sync(-100, 11) == 42


def test_concurrent_delete_message_not_found_does_not_claim_missing_admin_rights():
    bot._remember_poster(-100, 101, 10)
    update, context = _delete_update()
    context.bot.delete_message.side_effect = BadRequest("Message to delete not found")

    _run(bot.delete_command(update, context))

    assert (-100, 101) not in bot.user_message_map
    update.message.reply_text.assert_not_awaited()
    update.message.delete.assert_awaited_once()


# ---- 4. Circuit breaker: monotonic, half_open ownership, cache bypass, 404 ----


def test_circuit_breaker_half_open_exclusive_ownership_cache_bypass_and_reopen(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(bot, "_monotonic", lambda: clock[0])
    health = bot._IG_HEALTH
    proxy = "proxy.example"

    # Populate a stale positive cache entry BEFORE tripping the breaker.
    health._cache_set((proxy, "/p/ABC/"), True, "https://cdn/img.jpg", f"https://{proxy}/p/ABC/")

    for _ in range(bot._IG_CIRCUIT_FAIL_THRESHOLD):
        health.circuit_record_fail(proxy)
    assert health.circuit_get(proxy)["state"] == "open"
    assert health.circuit_should_skip(proxy) is True

    # While open during cooldown, cache is bypassed and NO network call happens.
    calls = []
    started = asyncio.Event()
    release = asyncio.Event()
    status_to_return = [500]

    async def handler(request):
        calls.append(str(request.url))
        started.set()
        await release.wait()
        if status_to_return[0] == 200:
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                stream=httpx.ByteStream(b'<meta property="og:image" content="https://cdn/ok.jpg">'),
            )
        return httpx.Response(status_to_return[0])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            # Cooldown still active -> rejected without hitting cache or network.
            assert await health.probe(proxy, "/p/ABC/") == (False, None, None)
            assert calls == []

            # Advance past cooldown: circuit_should_skip is read-only (stays open).
            clock[0] += bot._IG_CIRCUIT_OPEN_SECONDS + 1
            assert health.circuit_should_skip(proxy) is False
            assert health.circuit_get(proxy)["state"] == "open"

            # Two concurrent callers: exactly ONE acquires exclusive half_open probe
            # (bypassing stale cache!), second immediately returns False.
            t1 = asyncio.create_task(health.probe(proxy, "/p/ABC/"))
            await asyncio.wait_for(started.wait(), timeout=1.0)
            assert health.circuit_get(proxy)["state"] == "half_open"
            assert health.circuit_get(proxy)["probe_in_flight"] is True
            res2 = await health.probe(proxy, "/p/ABC/")
            assert res2 == (False, None, None)
            assert len(calls) == 1

            # 1st failure in half_open immediately re-opens the breaker.
            release.set()
            res1 = await t1
            assert res1[0] is False
            assert health.circuit_get(proxy)["state"] == "open"
            assert health.circuit_get(proxy)["probe_in_flight"] is False

            # Advance past cooldown again and recover cleanly.
            clock[0] += bot._IG_CIRCUIT_OPEN_SECONDS + 1
            status_to_return[0] = 200
            started.clear()
            res3 = await health.probe(proxy, "/p/ABC/")
            assert res3[0] is True
            assert health.circuit_get(proxy)["state"] == "closed"

    _run(run())


def test_half_open_cancellation_releases_lock_and_stale_result_cannot_close_breaker(monkeypatch):
    clock = [2000.0]
    monkeypatch.setattr(bot, "_monotonic", lambda: clock[0])
    health = bot._IG_HEALTH
    proxy = "proxy.example"

    # Trip breaker and elapse cooldown.
    for _ in range(bot._IG_CIRCUIT_FAIL_THRESHOLD):
        health.circuit_record_fail(proxy)
    clock[0] += bot._IG_CIRCUIT_OPEN_SECONDS + 1

    started = asyncio.Event()

    async def hang_handler(request):
        started.set()
        await asyncio.sleep(60)
        return httpx.Response(200)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(hang_handler)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            task = asyncio.create_task(health.probe(proxy, "/p/Cancel/"))
            await asyncio.wait_for(started.wait(), timeout=1.0)
            assert health.circuit_get(proxy)["probe_in_flight"] is True
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # Ownership MUST be released in finally.
            assert health.circuit_get(proxy)["probe_in_flight"] is False

    _run(run())

    # Stale start_ts older than last_transition_ts must not close an open breaker.
    old_start = clock[0] - 500
    health.circuit_record_fail(proxy, is_half_open=True)
    assert health.circuit_get(proxy)["state"] == "open"
    health.circuit_record_ok(proxy, start_ts=old_start)
    assert health.circuit_get(proxy)["state"] == "open"


def test_all_breakers_open_fails_closed_without_storming_and_404_does_not_trip_breaker(monkeypatch):
    clock = [3000.0]
    monkeypatch.setattr(bot, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "TIKTOK_VERIFY_EMBED", True)

    for p in bot.IG_PROXY_ORDER:
        for _ in range(bot._IG_CIRCUIT_FAIL_THRESHOLD):
            bot._IG_HEALTH.circuit_record_fail(p)
    for p in bot.TIKTOK_PROXY_ORDER:
        for _ in range(bot._IG_CIRCUIT_FAIL_THRESHOLD):
            bot._TT_HEALTH.circuit_record_fail(p)

    ig_probe = AsyncMock(side_effect=AssertionError("must not storm open IG breakers"))
    tt_probe = AsyncMock(side_effect=AssertionError("must not storm open TikTok breakers"))
    monkeypatch.setattr(bot, "_ig_probe", ig_probe)
    monkeypatch.setattr(bot, "_tt_probe", tt_probe)

    assert _run(bot.convert_supported_url("https://www.instagram.com/p/ABC/")) == (
        bot.PLATFORM_INSTAGRAM, None, "https://www.instagram.com/p/ABC/",
    )
    assert _run(bot.convert_supported_url("https://www.tiktok.com/@u/video/123")) == (
        bot.PLATFORM_TIKTOK, None, "https://www.tiktok.com/@u/video/123",
    )

    # 404/410 on missing user content must NOT trip a healthy proxy's breaker.
    bot._IG_HEALTH._circuit.clear()
    bot._IG_HEALTH._events.clear()
    bot._IG_HEALTH._url_health.clear()

    async def run_404():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(404))
        ) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            for i in range(6):
                passed, _, _ = await bot._IG_HEALTH.probe("toinstagram.com", f"/p/missing{i}/")
                assert passed is False
        assert bot._IG_HEALTH.circuit_get("toinstagram.com")["state"] == "closed"
        assert bot._IG_HEALTH.circuit_get("toinstagram.com")["fails"] == []
        assert bot._IG_HEALTH.event_counts_1h("toinstagram.com") == (0, 0)

    _run(run_404())


def test_ig_proxy_override_snapshot_prevents_mid_probe_mismatch(monkeypatch, caplog):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_ig_proxy_override", bot.IG_PROXY_ORDER[0])

    async def flip_override_probe(proxy, path):
        # Simulate admin running /setproxy auto while probe is in flight.
        bot._ig_proxy_override = None
        return False, None, None

    monkeypatch.setattr(bot, "_ig_probe", flip_override_probe)
    caplog.set_level("INFO", logger=bot.__name__)
    _run(bot.convert_supported_url("https://www.instagram.com/p/Snap/"))
    assert f'"override": "{bot.IG_PROXY_ORDER[0]}"' in caplog.text


# ---- 5. SQLite WAL, schema version, indexes, and concurrent writers ----


def test_sqlite_schema_version_indexes_wal_and_concurrent_writers(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "STATS_DISABLED", False)
    db_file = tmp_path / "concurrent.sqlite3"
    monkeypatch.setenv("FIXUPXER_DB_PATH", str(db_file))
    bot.init_db()

    conn = bot._db_connect()
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 15000
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        indexes = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_conversions_chat_id" in indexes
        assert "idx_conversions_user_id" in indexes
        assert "idx_delete_tokens_ts" in indexes
    finally:
        conn.close()

    async def write_burst():
        user = SimpleNamespace(id=1, username="u", first_name="U", last_name="L")
        chat = SimpleNamespace(id=-10, title="G", type="supergroup")
        await bot.track_user(user)
        await bot.track_chat(chat)
        tasks = []
        for i in range(20):
            tasks.append(bot.track_conversion(1, -10, "a", "b"))
            tasks.append(bot._save_delete_token(1000 + i, -10, 1))
        await asyncio.gather(*tasks)

    _run(write_burst())
    data = bot._stats_query_sync()
    assert data["total_conversions"] == 20
    assert bot._delete_token_lookup_sync(-10, 1019) == 1
    bot._wal_checkpoint_sync()
    assert sqlite3.connect(db_file).execute("SELECT COUNT(*) FROM delete_tokens").fetchone()[0] == 20


# ---- 6. Round 2 regressions: serial config rollback, breaker ordering, dedup & FIFO retry ----


def test_max_active_updates_config_wiring_and_invalid_values(monkeypatch):
    # Invalid values fail fast BEFORE init_db().
    init_called = []
    monkeypatch.setattr(bot, "init_db", lambda: init_called.append(True))
    for bad in ("0", "-1", "17", "abc", "1\n", " 1 "):
        init_called.clear()
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCdef")
        monkeypatch.setenv("FIXUPXER_MODE", "polling")
        monkeypatch.setenv("FIXUPXER_MAX_ACTIVE_UPDATES", bad)
        with pytest.raises(SystemExit):
            bot.main()
        assert init_called == []

    # Valid value 1 is passed to _PerChatFairUpdateProcessor by main().
    captured = {}

    class _FakeBuilder:
        def token(self, v):
            return self

        def concurrent_updates(self, proc):
            captured["processor"] = proc
            return self

        def connection_pool_size(self, v):
            return self

        def get_updates_connection_pool_size(self, v):
            return self

        def post_shutdown(self, cb):
            return self

        def build(self):
            return SimpleNamespace(
                job_queue=None,
                add_error_handler=lambda *a, **kw: None,
                add_handler=lambda *a, **kw: None,
                run_polling=lambda: None,
                run_webhook=lambda **kw: None,
            )

    monkeypatch.setattr(bot, "init_db", lambda: None)
    monkeypatch.setattr(bot, "Application", SimpleNamespace(builder=lambda: _FakeBuilder()))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCdef")
    monkeypatch.setenv("FIXUPXER_MODE", "polling")
    monkeypatch.setenv("FIXUPXER_MAX_ACTIVE_UPDATES", "1")
    bot.main()
    assert isinstance(captured["processor"], bot._PerChatFairUpdateProcessor)
    assert captured["processor"]._max_active_updates == 1


def test_max_active_updates_one_enforces_serial_processing_across_chats():
    async def run():
        processor = bot._PerChatFairUpdateProcessor(max_active_updates=1)
        await processor.initialize()
        active = 0
        max_active = 0

        async def work():
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.02)
            active -= 1

        await asyncio.gather(
            processor.process_update(
                SimpleNamespace(update_id=1, effective_chat=SimpleNamespace(id=-10)), work(),
            ),
            processor.process_update(
                SimpleNamespace(update_id=2, effective_chat=SimpleNamespace(id=-20)), work(),
            ),
            processor.process_update(
                SimpleNamespace(update_id=3, effective_chat=SimpleNamespace(id=-30)), work(),
            ),
        )
        assert max_active == 1
        await processor.shutdown()

    _run(run())


def test_circuit_breaker_reverse_order_parallel_probes_preserve_newer_below_threshold_fail(monkeypatch):
    clock = [5000.0]
    monkeypatch.setattr(bot, "_monotonic", lambda: clock[0])
    health = bot._IG_HEALTH
    proxy = "proxy.example"

    # Probe A starts at t=5000, Probe B starts at t=5005 and fails at t=5010 (below threshold).
    t_a_start = clock[0]
    clock[0] = 5005.0
    t_b_start = clock[0]
    clock[0] = 5010.0
    health.circuit_record_fail(proxy, start_ts=t_b_start)
    assert len(health.circuit_get(proxy)["fails"]) == 1

    # Stale Probe A finishes with OK at t=5015: must NOT wipe Probe B's newer failure!
    clock[0] = 5015.0
    health.circuit_record_ok(proxy, start_ts=t_a_start)
    assert len(health.circuit_get(proxy)["fails"]) == 1

    # Fresh Probe C started at t=5020 succeeds -> clears failures cleanly.
    clock[0] = 5020.0
    health.circuit_record_ok(proxy, start_ts=5020.0)
    assert health.circuit_get(proxy)["fails"] == []


def test_circuit_breaker_counts_overlapping_parallel_503_failures_and_opens(monkeypatch):
    clock = [6000.0]
    monkeypatch.setattr(bot, "_monotonic", lambda: clock[0])
    health = bot._IG_HEALTH
    proxy = "proxy.example"

    # 5 overlapping HTTP 503 probes all start at t=6000 and finish at t=6001..6005.
    all_started = asyncio.Event()
    release = asyncio.Event()
    entered = 0

    async def failing_handler(request):
        nonlocal entered
        entered += 1
        if entered == 5:
            all_started.set()
        await release.wait()
        clock[0] += 1.0
        return httpx.Response(503)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            tasks = [
                asyncio.create_task(health.probe(proxy, f"/p/overlap{i}/"))
                for i in range(5)
            ]
            await asyncio.wait_for(all_started.wait(), timeout=1.0)
            release.set()
            results = await asyncio.gather(*tasks)
            assert all(passed is False for passed, _, _ in results)

    _run(run())
    assert health.event_counts_1h(proxy) == (0, 5)
    assert health.circuit_get(proxy)["state"] == "open"


def test_same_tick_stale_ok_cannot_close_open_breaker_and_half_open_recovers(monkeypatch):
    clock = [5996.0]
    monkeypatch.setattr(bot, "_monotonic", lambda: clock[0])
    health = bot._IG_HEALTH
    proxy = "proxy.example"

    # 4 prior failures at t=5996..5999
    for i in range(4):
        clock[0] = 5996.0 + i
        health.circuit_record_fail(proxy, start_ts=clock[0])
    assert health.circuit_get(proxy)["state"] == "closed"

    # At t=6000 (identical tick resolution, e.g. Windows GetTickCount64):
    # probes A and B start together; B finishes with 5th 503 and opens breaker.
    clock[0] = 6000.0
    a_started = asyncio.Event()
    b_done = asyncio.Event()
    ok_html = (
        '<html><head>'
        '<meta property="og:title" content="Post"/>'
        '<meta property="og:image" content="https://cdn.example/img.jpg"/>'
        '</head></html>'
    )

    async def handler(request):
        if "/p/probeA/" in str(request.url):
            a_started.set()
            await b_done.wait()
            clock[0] = 6001.0
            return httpx.Response(
                200,
                stream=httpx.ByteStream(ok_html.encode("utf-8")),
                headers={"content-type": "text/html"},
            )
        if "/p/probeB/" in str(request.url):
            await a_started.wait()
            return httpx.Response(503)
        return httpx.Response(
            200,
            stream=httpx.ByteStream(ok_html.encode("utf-8")),
            headers={"content-type": "text/html"},
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            task_a = asyncio.create_task(health.probe(proxy, "/p/probeA/"))
            await asyncio.wait_for(a_started.wait(), timeout=1.0)
            res_b = await health.probe(proxy, "/p/probeB/")
            assert res_b[0] is False
            assert health.circuit_get(proxy)["state"] == "open"
            b_done.set()
            res_a = await task_a
            # Probe A succeeded on the wire and reached circuit_record_ok, yet
            # must NOT close the open breaker.
            assert res_a[0] is True
            assert health.circuit_get(proxy)["state"] == "open"
            assert health.circuit_should_skip(proxy) is True

            # Still skipped right before cooldown expires.
            clock[0] = 6000.0 + bot._IG_CIRCUIT_OPEN_SECONDS - 1.0
            assert health.circuit_should_skip(proxy) is True

            # After cooldown expires, a valid half-open probe recovers to closed.
            clock[0] = 6000.0 + bot._IG_CIRCUIT_OPEN_SECONDS + 1.0
            assert health.circuit_should_skip(proxy) is False
            res_c = await health.probe(proxy, "/p/probeC/")
            assert res_c[0] is True
            assert health.circuit_get(proxy)["state"] == "closed"
            assert health.circuit_should_skip(proxy) is False

    _run(run())


def test_active_update_id_never_evicted_and_dropped_queue_overflow_allows_redelivery():
    async def run():
        processor = bot._PerChatFairUpdateProcessor(
            max_active_updates=4, max_per_chat_queue=1, dedup_maxsize=2,
        )
        await processor.initialize()
        a_started = asyncio.Event()
        release_a = asyncio.Event()
        runs: list[int] = []

        async def slow_first():
            runs.append(1)
            a_started.set()
            await release_a.wait()

        async def quick(uid: int):
            runs.append(uid)

        # Start slow update_id=1 on chat -1.
        t1 = asyncio.create_task(
            processor.process_update(
                SimpleNamespace(update_id=1, effective_chat=SimpleNamespace(id=-1)),
                slow_first(),
            )
        )
        await asyncio.wait_for(a_started.wait(), timeout=1.0)

        # Complete 3 other updates on other chats (> dedup_maxsize=2) while update 1 is still active.
        for uid in (10, 11, 12):
            await processor.process_update(
                SimpleNamespace(update_id=uid, effective_chat=SimpleNamespace(id=-uid)),
                quick(uid),
            )

        # Duplicate redelivery of still-active update_id=1 MUST be rejected!
        await processor.process_update(
            SimpleNamespace(update_id=1, effective_chat=SimpleNamespace(id=-1)),
            quick(999),
        )
        assert 999 not in runs

        # While chat -1 queue is full (max_per_chat_queue=1), update_id=50 is dropped.
        await processor.process_update(
            SimpleNamespace(update_id=50, effective_chat=SimpleNamespace(id=-1)),
            quick(50),
        )
        assert 50 not in runs

        # Drain chat -1, then redeliver update_id=50 — MUST execute now!
        release_a.set()
        await asyncio.wait_for(t1, timeout=1.0)
        await processor.process_update(
            SimpleNamespace(update_id=50, effective_chat=SimpleNamespace(id=-1)),
            quick(50),
        )
        assert 50 in runs
        await processor.shutdown()

    _run(run())


def test_fifo_concurrent_retry_callbacks_with_slow_query_answer_produce_one_edit(monkeypatch):
    clock = [7000.0]
    monkeypatch.setattr(bot, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 1.0)

    update, context, _, token, cb1, q1 = _prepare_x_retry()
    cb2, q2 = _callback(update, token)
    cb1.update_id = 5001
    cb2.update_id = 5002
    cb1.effective_chat = update.effective_chat
    cb2.effective_chat = update.effective_chat

    async def slow_answer(text):
        # First query.answer() takes longer than _RETRY_MIN_INTERVAL_SECONDS!
        clock[0] += 2.0
        await asyncio.sleep(0)

    q1.answer = AsyncMock(side_effect=slow_answer)
    context.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=101))

    async def run():
        processor = bot._PerChatFairUpdateProcessor()
        await processor.initialize()
        await asyncio.gather(
            processor.process_update(cb1, bot.retry_callback(cb1, context)),
            processor.process_update(cb2, bot.retry_callback(cb2, context)),
        )
        await processor.shutdown()

    _run(run())
    assert context.bot.edit_message_text.await_count == 1
    assert q1.answer.await_args.args[0] == "Reposted with another proxy."
    assert q2.answer.await_args.args[0] == "Please wait before trying another proxy."

