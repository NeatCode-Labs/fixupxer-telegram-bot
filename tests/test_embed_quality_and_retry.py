"""Regression tests for Phase A embed quality ranking, smart retry, and circuit breakers."""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram.error import RetryAfter

import fixupxer_bot as bot
from bot_runtime.config import _parse_canary_paths
from bot_runtime.health import (
    EMBED_RANK_IMAGE_DEGRADED,
    EMBED_RANK_IMAGE_ONLY,
    EMBED_RANK_VERIFIED_VIDEO,
    ProbeKind,
    ProbeResult,
)
from bot_runtime.network import (
    _has_degraded_video_marker,
    _is_valid_media_destination,
    _is_video_expected_path,
    _og_video_url,
)
from tests.test_bot_processing import _incoming, _run
from tests.test_bot_retry import _callback, _token_from_sent


class _BytesStream(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self):
        if self._data:
            yield self._data


def _html_response(text: str, *, status: int = 200, headers: dict | None = None) -> httpx.Response:
    hdrs = {"content-type": "text/html"}
    if headers:
        hdrs.update(headers)
    return httpx.Response(status, headers=hdrs, stream=_BytesStream(text.encode("utf-8")))


def _make_mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _dhpvb_handler(
    *,
    fx_available: bool = True,
    adam_available: bool = True,
    requested_hosts: list[str] | None = None,
):
    """Exact reproduction of the live DhPvB9aITJV 3-proxy behavior."""
    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        path = request.url.path
        if requested_hosts is not None and not path.startswith(("/videos/", "/video/")):
            requested_hosts.append(host)

        if host == "toinstagram.com":
            if path.startswith("/videos/"):
                return httpx.Response(206, headers={"content-type": "image/jpeg"}, stream=_BytesStream(b"jpg"))
            return _html_response(
                '<meta property="og:video" content="/videos/DhPvB9aITJV/1">'
                '<meta property="og:image" content="https://scontent.cdninstagram.com/t.jpg">'
            )
        if host == "fxinstagram.com":
            if not fx_available:
                return _html_response("bad gateway", status=502)
            if path.startswith("/video/"):
                return httpx.Response(206, headers={"content-type": "video/mp4"}, stream=_BytesStream(b"mp4"))
            return _html_response(
                '<meta property="og:video" content="https://fxinstagram.com/video/DhPvB9aITJV.mp4">'
            )
        if host == "adamlikes.men":
            if not adam_available:
                return _html_response("bad gateway", status=502)
            return _html_response(
                '<meta property="og:description" content="[Video blocked by Instagram]">'
                '<meta property="og:image" content="https://scontent.cdninstagram.com/p.jpg">'
            )
        return _html_response("unknown", status=502)

    return handler


# ---------------------------------------------------------------------------
# 1. DhPvB9aITJV media ranking & never selecting INVALID_VIDEO
# ---------------------------------------------------------------------------


def test_reel_skips_invalid_video_and_selects_verified_video(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "fxinstagram.com", "adamlikes.men"])
    requested: list[str] = []

    async def run():
        async with _make_mock_client(_dhpvb_handler(requested_hosts=requested)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            return await bot.convert_supported_url(
                "https://www.instagram.com/reel/DhPvB9aITJV/?evlk=cmF3OHNkYnI0bDc5"
            )

    platform, fixed, clean = _run(run())
    assert platform == bot.PLATFORM_INSTAGRAM
    assert fixed == "https://fxinstagram.com/reel/DhPvB9aITJV/"
    assert clean == "https://www.instagram.com/reel/DhPvB9aITJV/"
    # Stopped immediately on verified_video without probing adamlikes.men.
    assert requested == ["toinstagram.com", "fxinstagram.com"]


def test_reel_falls_back_to_image_only_never_invalid_video(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "adamlikes.men"])

    async def run():
        async with _make_mock_client(_dhpvb_handler(fx_available=False)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            return await bot.convert_supported_url(
                "https://www.instagram.com/reel/DhPvB9aITJV/?evlk=cmF3OHNkYnI0bDc5"
            )

    platform, fixed, clean = _run(run())
    assert platform == bot.PLATFORM_INSTAGRAM
    assert fixed == "https://adamlikes.men/reel/DhPvB9aITJV/"
    assert clean == "https://www.instagram.com/reel/DhPvB9aITJV/"


def test_reel_falls_back_to_clean_original_when_only_invalid_video_and_hard_fail(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "fxinstagram.com", "adamlikes.men"])

    async def run():
        async with _make_mock_client(
            _dhpvb_handler(fx_available=False, adam_available=False)
        ) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            return await bot.convert_supported_url(
                "https://www.instagram.com/reel/DhPvB9aITJV/?evlk=cmF3OHNkYnI0bDc5"
            )

    platform, fixed, clean = _run(run())
    assert platform == bot.PLATFORM_INSTAGRAM
    assert fixed == "https://www.instagram.com/reel/DhPvB9aITJV/"
    assert clean is None


# ---------------------------------------------------------------------------
# 2. Photo /p/ fast-path & [Video blocked by Instagram] marker scoping
# ---------------------------------------------------------------------------


def test_photo_post_accepts_first_clean_image_only_in_one_probe(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "fxinstagram.com"])
    probed: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        probed.append(request.url.host)
        return _html_response(
            '<meta property="og:image" content="https://scontent.cdninstagram.com/photo.jpg">'
        )

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            return await bot.convert_supported_url("https://www.instagram.com/p/DXKIQo0CPjX/?igsh=1")

    platform, fixed, clean = _run(run())
    assert platform == bot.PLATFORM_INSTAGRAM
    assert fixed == "https://toinstagram.com/p/DXKIQo0CPjX/"
    assert clean == "https://www.instagram.com/p/DXKIQo0CPjX/"
    assert probed == ["toinstagram.com"]


def test_p_post_with_degraded_marker_continues_search_for_video(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["adamlikes.men", "fxinstagram.com"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "adamlikes.men":
            return _html_response(
                '<meta name="twitter:description" content="Clip [Video blocked by Instagram]">'
                '<meta property="og:image" content="https://scontent.cdninstagram.com/thumb.jpg">'
            )
        if request.url.path.startswith("/video/"):
            return httpx.Response(206, headers={"content-type": "video/mp4"}, stream=_BytesStream(b"mp4"))
        return _html_response(
            '<meta property="og:video" content="https://fxinstagram.com/video/P123.mp4">'
        )

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            return await bot.convert_supported_url("https://www.instagram.com/p/P123/?igsh=1")

    _platform, fixed, _clean = _run(run())
    assert fixed == "https://fxinstagram.com/p/P123/"
    # Degraded marker must NOT add circuit fails to adamlikes.men.
    assert bot._IG_HEALTH.circuit_get("adamlikes.men")["fails"] == []
    assert bot._IG_HEALTH.event_counts_detailed_1h("adamlikes.men") == (0, 1, 0)


def test_degraded_marker_ignored_outside_og_and_twitter_description():
    body_only = (
        '<meta property="og:description" content="Regular caption">'
        '<body>[Video blocked by Instagram]</body>'
    )
    assert _has_degraded_video_marker(body_only) is False
    og_desc = '<meta content="Prefix [Video blocked by Instagram]" property="og:description">'
    assert _has_degraded_video_marker(og_desc) is True


# ---------------------------------------------------------------------------
# 3. Smart Try another proxy (non-regression, upgrade, concurrency, budget)
# ---------------------------------------------------------------------------


def test_smart_retry_refuses_downgrade_from_verified_video(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "fxinstagram.com", "adamlikes.men"])

    async def run():
        async with _make_mock_client(_dhpvb_handler()) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            update, context = _incoming(
                "https://www.instagram.com/reel/DhPvB9aITJV/?evlk=cmF3OHNkYnI0bDc5"
            )
            await bot.process_message(update, context)
            sent = context.bot.send_message.await_args.kwargs
            assert sent["link_preview_options"].url == "https://fxinstagram.com/reel/DhPvB9aITJV/"
            assert sent["link_preview_options"].prefer_large_media is True

            token = _token_from_sent(sent)
            assert bot._retry_states[token].embed_rank == EMBED_RANK_VERIFIED_VIDEO
            context.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=101))
            cb_update, query = _callback(update, token)
            await bot.retry_callback(cb_update, context)

            assert context.bot.edit_message_text.await_count == 0
            query.answer.assert_awaited_once_with(
                "No other working proxy is available right now."
            )

    _run(run())


def test_smart_retry_switches_between_two_verified_video_proxies(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "fxinstagram.com", "adamlikes.men"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/video"):
            return httpx.Response(206, headers={"content-type": "video/mp4"}, stream=_BytesStream(b"mp4"))
        return _html_response('<meta property="og:video" content="/video/DdZXEJWILU-.mp4">')

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            update, context = _incoming("https://www.instagram.com/reel/DdZXEJWILU-/")
            await bot.process_message(update, context)
            sent = context.bot.send_message.await_args.kwargs
            assert sent["link_preview_options"].url == "https://toinstagram.com/reel/DdZXEJWILU-/"

            token = _token_from_sent(sent)
            context.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=101))
            cb_update, query = _callback(update, token)
            await bot.retry_callback(cb_update, context)

            edited = context.bot.edit_message_text.await_args.kwargs
            assert edited["link_preview_options"].url == "https://fxinstagram.com/reel/DdZXEJWILU-/"
            assert edited["link_preview_options"].prefer_large_media is True
            query.answer.assert_awaited_once_with("Reposted with another proxy.")

    _run(run())


def test_smart_retry_upgrades_image_only_to_verified_video(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["adamlikes.men", "fxinstagram.com"])

    fx_recovered = {"ready": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "adamlikes.men":
            return _html_response(
                '<meta property="og:description" content="[Video blocked by Instagram]">'
                '<meta property="og:image" content="https://scontent.cdninstagram.com/a.jpg">'
            )
        if not fx_recovered["ready"]:
            return _html_response("down", status=502)
        if request.url.path.startswith("/video/"):
            return httpx.Response(206, headers={"content-type": "video/mp4"}, stream=_BytesStream(b"mp4"))
        return _html_response('<meta property="og:video" content="/video/UPGRADE.mp4">')

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            update, context = _incoming("https://www.instagram.com/reel/UPGRADE/")
            await bot.process_message(update, context)
            sent = context.bot.send_message.await_args.kwargs
            assert sent["link_preview_options"].url == "https://adamlikes.men/reel/UPGRADE/"

            token = _token_from_sent(sent)
            assert bot._retry_states[token].embed_rank == EMBED_RANK_IMAGE_DEGRADED

            # Clear negative cache on fxinstagram.com and simulate recovery.
            bot._IG_HEALTH._url_health.clear()
            bot._IG_HEALTH._probe_results.clear()
            fx_recovered["ready"] = True

            context.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=101))
            cb_update, query = _callback(update, token)
            await bot.retry_callback(cb_update, context)

            edited = context.bot.edit_message_text.await_args.kwargs
            assert edited["link_preview_options"].url == "https://fxinstagram.com/reel/UPGRADE/"
            assert bot._retry_states[token].embed_rank == EMBED_RANK_VERIFIED_VIDEO
            query.answer.assert_awaited_once_with("Reposted with another proxy.")

    _run(run())


def test_smart_retry_refuses_downgrade_from_clean_image_to_degraded_image(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "adamlikes.men"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "toinstagram.com":
            return _html_response(
                '<meta property="og:image" content="https://scontent.cdninstagram.com/ok.jpg">'
            )
        return _html_response(
            '<meta property="og:description" content="[Video blocked by Instagram]">'
            '<meta property="og:image" content="https://scontent.cdninstagram.com/deg.jpg">'
        )

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            update, context = _incoming("https://www.instagram.com/p/CLEANIMG/")
            await bot.process_message(update, context)
            sent = context.bot.send_message.await_args.kwargs
            token = _token_from_sent(sent)
            assert bot._retry_states[token].embed_rank == EMBED_RANK_IMAGE_ONLY

            context.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=101))
            cb_update, query = _callback(update, token)
            await bot.retry_callback(cb_update, context)

            assert context.bot.edit_message_text.await_count == 0
            query.answer.assert_awaited_once_with(
                "No other working proxy is available right now."
            )

    _run(run())


def test_smart_retry_tiktok_normalizes_bare_proxy_for_circuit_and_probes_prefixed_host(monkeypatch):
    monkeypatch.setattr(bot, "TIKTOK_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(bot, "TIKTOK_PROXY_ORDER", ["tnktok.com", "tfxktok.com", "kktiktok.com"])

    # Open circuit for bare tfxktok.com (must be skipped even for vm.tfxktok.com).
    tfx_c = bot._TT_HEALTH.circuit_get("tfxktok.com")
    tfx_c["state"] = "open"
    tfx_c["opened_ts"] = bot._monotonic()

    probed_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        probed_hosts.append(request.url.host)
        if request.url.host == "vm.tnktok.com":
            return _html_response(
                '<meta property="og:image" content="https://p16.tiktokcdn.com/thumb.jpg">'
            )
        if request.url.host == "vm.kktiktok.com":
            return httpx.Response(
                302,
                headers={"location": "https://v16m.tiktokcdn-us.com/clip.mp4"},
            )
        if request.url.host == "v16m.tiktokcdn-us.com":
            return httpx.Response(200, headers={"content-type": "video/mp4"}, stream=_BytesStream(b"mp4"))
        raise AssertionError(f"Unexpected host probed: {request.url.host}")

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            update, context = _incoming("https://vm.tiktok.com/ZMabc123/")
            await bot.process_message(update, context)
            sent = context.bot.send_message.await_args.kwargs
            assert sent["link_preview_options"].url == "https://vm.tnktok.com/ZMabc123/"

            token = _token_from_sent(sent)
            context.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=101))
            cb_update, query = _callback(update, token)
            await bot.retry_callback(cb_update, context)

            edited = context.bot.edit_message_text.await_args.kwargs
            assert edited["link_preview_options"].url == "https://vm.kktiktok.com/ZMabc123/"
            assert "vm.tfxktok.com" not in probed_hosts
            assert "vm.kktiktok.com" in probed_hosts
            query.answer.assert_awaited_once_with("Reposted with another proxy.")

    _run(run())


def test_smart_retry_sets_in_flight_before_probe_and_aborts_if_deleted_mid_probe(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "fxinstagram.com"])

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_probe(proxy: str, path: str):
        if proxy == "toinstagram.com":
            return ProbeResult(ProbeKind.IMAGE_ONLY, "og_image", "https://img", f"https://{proxy}{path}", served_by_proxy=True)
        entered.set()
        await release.wait()
        return ProbeResult(ProbeKind.VERIFIED_VIDEO, "og_video", "https://vid", f"https://{proxy}{path}", served_by_proxy=True)

    monkeypatch.setattr(bot, "_ig_probe", slow_probe)

    async def run():
        update, context = _incoming("https://www.instagram.com/p/RACE1/")
        await bot.process_message(update, context)
        sent = context.bot.send_message.await_args.kwargs
        token = _token_from_sent(sent)
        context.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=101))

        cb1, q1 = _callback(update, token)
        cb2, q2 = _callback(update, token)

        t1 = asyncio.create_task(bot.retry_callback(cb1, context))
        await entered.wait()
        # Concurrent click must observe in_flight=True BEFORE probe finishes.
        await bot.retry_callback(cb2, context)
        q2.answer.assert_awaited_once_with("A proxy retry is already in progress.")

        # Simulate /delete clearing retry state while probe is still awaiting.
        bot._clear_retry_states_for_message(update.effective_chat.id, 101)
        release.set()
        await t1

        assert context.bot.edit_message_text.await_count == 0
        q1.answer.assert_awaited_once_with("This retry button has expired or the bot restarted.")

    _run(run())


def test_smart_retry_semaphore_caps_concurrency_and_respects_budget(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(bot, "_RETRY_PROBE_MAX_CONCURRENCY", 2)
    monkeypatch.setattr(bot, "_RETRY_PROBE_BUDGET", 0.2)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "fxinstagram.com"])

    active = 0
    max_active = 0
    started_two = asyncio.Event()
    release = asyncio.Event()

    async def tracked_probe(proxy: str, path: str):
        nonlocal active, max_active
        if proxy == "toinstagram.com":
            return ProbeResult(ProbeKind.IMAGE_ONLY, "og_image", "https://img", f"https://{proxy}{path}", served_by_proxy=True)
        active += 1
        max_active = max(max_active, active)
        if active == 2:
            started_two.set()
        try:
            await release.wait()
            return ProbeResult(ProbeKind.VERIFIED_VIDEO, "og_video", "https://vid", f"https://{proxy}{path}", served_by_proxy=True)
        finally:
            active -= 1

    monkeypatch.setattr(bot, "_ig_probe", tracked_probe)

    async def run():
        tasks = []
        queries = []
        contexts = []
        for idx in range(4):
            update, context = _incoming(f"https://www.instagram.com/p/SEM{idx}/")
            context.bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=200 + idx))
            await bot.process_message(update, context)
            sent = context.bot.send_message.await_args.kwargs
            token = _token_from_sent(sent)
            context.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=200 + idx))
            cb_update, query = _callback(update, token, message_id=200 + idx)
            queries.append(query)
            contexts.append(context)
            tasks.append(asyncio.create_task(bot.retry_callback(cb_update, context)))
        await asyncio.wait_for(started_two.wait(), timeout=1.0)
        # Hold semaphore past the 0.2s budget so waiters time out cleanly.
        await asyncio.sleep(0.28)
        release.set()
        await asyncio.gather(*tasks)
        assert max_active == 2
        assert all(q.answer.await_count == 1 for q in queries)
        answers = [q.answer.await_args.args[0] for q in queries]
        assert answers.count("No other working proxy is available right now.") >= 2
        assert sum(c.bot.edit_message_text.await_count for c in contexts) == 0

    _run(run())


# ---------------------------------------------------------------------------
# 4. Two-threshold circuit breaker, canary cycles & /setproxy status ok/deg/fail
# ---------------------------------------------------------------------------


def test_user_circuit_breaker_deduplicates_same_path_but_opens_on_distinct_paths(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(bot, "_monotonic", lambda: clock["t"])

    # 10 hard fails on the SAME path must NOT open the circuit.
    for _ in range(10):
        bot._IG_HEALTH.circuit_record_fail("toinstagram.com", path_key="/reel/SAME/")
    assert bot._IG_HEALTH.circuit_get("toinstagram.com")["state"] == "closed"
    assert len(bot._IG_HEALTH.circuit_get("toinstagram.com")["fails"]) == 1

    # 4 more distinct paths within 60s -> total 5 distinct paths -> opens circuit.
    for i in range(4):
        clock["t"] += 2.0
        bot._IG_HEALTH.circuit_record_fail("toinstagram.com", path_key=f"/reel/DIST{i}/")
    assert bot._IG_HEALTH.circuit_get("toinstagram.com")["state"] == "open"


def test_background_canary_opens_dead_proxy_after_3_cycles_across_120s_intervals(monkeypatch):
    clock = {"t": 2000.0}
    monkeypatch.setattr(bot, "_monotonic", lambda: clock["t"])
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "TIKTOK_VERIFY_EMBED", False)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "dead.example"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "toinstagram.com":
            if request.url.path.startswith("/video"):
                return httpx.Response(206, headers={"content-type": "video/mp4"}, stream=_BytesStream(b"mp4"))
            return _html_response(
                '<meta property="og:video" content="/video/ok.mp4">'
                '<meta property="og:image" content="https://scontent.cdninstagram.com/ok.jpg">'
            )
        return _html_response("dead", status=503)

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            ctx = SimpleNamespace()
            for cycle_idx in range(3):
                await bot._background_probe(ctx)
                clock["t"] += 120.0
                if cycle_idx < 2:
                    assert bot._IG_HEALTH.circuit_get("dead.example")["state"] == "closed"
            assert bot._IG_HEALTH.circuit_get("dead.example")["state"] == "open"
            assert bot._IG_HEALTH.circuit_get("toinstagram.com")["state"] == "closed"

    _run(run())


def test_inconclusive_canary_cycle_never_opens_circuit_and_rotates_after_3_stale(monkeypatch, caplog):
    clock = {"t": 3000.0}
    monkeypatch.setattr(bot, "_monotonic", lambda: clock["t"])
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "TIKTOK_VERIFY_EMBED", False)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "fxinstagram.com"])
    monkeypatch.setattr(bot, "_IG_BG_VIDEO_PATHS", ("/reel/DELETED1/", "/reel/LIVE2/"))
    monkeypatch.setattr(bot, "_IG_BG_PHOTO_PATHS", ("/p/PHOTO1/",))

    seen_video_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/reel/"):
            seen_video_paths.append(request.url.path)
            return _html_response("not found", status=404)
        return _html_response(
            '<meta property="og:image" content="https://scontent.cdninstagram.com/p.jpg">'
        )

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            ctx = SimpleNamespace()
            with caplog.at_level(logging.INFO):
                # 6 alternating cycles = 3 video cycles + 3 photo cycles; then 1 more video cycle.
                for _ in range(7):
                    await bot._background_probe(ctx)
                    clock["t"] += 120.0

    _run(run())
    assert bot._IG_HEALTH.circuit_get("toinstagram.com")["state"] == "closed"
    assert bot._IG_HEALTH.circuit_get("fxinstagram.com")["state"] == "closed"
    assert "/reel/DELETED1/" in seen_video_paths
    assert "/reel/LIVE2/" in seen_video_paths
    assert any("canary_stale" in rec.message for rec in caplog.records)


def test_origin_redirect_never_marks_ok_and_shows_in_setproxy_status(monkeypatch):
    monkeypatch.setattr(bot, "BOT_ADMINS", [42])
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "adamlikes.men"])
    monkeypatch.setattr(bot, "TIKTOK_PROXY_ORDER", ["tnktok.com", "tfxktok.com"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "adamlikes.men":
            return httpx.Response(
                302, headers={"location": "https://www.instagram.com/p/DXKIQo0CPjX/"},
            )
        return _html_response(
            '<meta property="og:image" content="https://scontent.cdninstagram.com/origin.jpg">'
        )

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            res = await bot._IG_HEALTH.probe_detailed("adamlikes.men", "/p/DXKIQo0CPjX/")
            assert res.kind == ProbeKind.ORIGIN_REDIRECT
            assert res.served_by_proxy is False
            assert bot._IG_HEALTH.event_counts_detailed_1h("adamlikes.men") == (0, 1, 0)
            assert bot._IG_HEALTH.circuit_get("adamlikes.men")["last_ok_start_ts"] == 0.0

        reply = AsyncMock()
        update = SimpleNamespace(
            message=SimpleNamespace(from_user=SimpleNamespace(id=42), reply_text=reply),
            effective_chat=SimpleNamespace(type="private"),
        )
        ctx = SimpleNamespace(args=["status"])
        await bot.setproxy_command(update, ctx)
        text = reply.await_args.args[0]
        assert "Last 1h ok/deg/fail" in text
        assert "0/1/0" in text

    _run(run())


# ---------------------------------------------------------------------------
# 5. Direct-media CDN allowlist (health.py:304 closure)
# ---------------------------------------------------------------------------


def test_direct_media_cdn_allowlist_accepts_known_cdn_and_rejects_untrusted_host(monkeypatch):
    assert _is_valid_media_destination(
        "tiktok", "kktiktok.com", "https://v16m.tiktokcdn-us.com/a/b.mp4",
    ) is True
    assert _is_valid_media_destination(
        "ig", "toinstagram.com", "https://scontent-vie1-1.cdninstagram.com/p.jpg",
    ) is True
    assert _is_valid_media_destination(
        "ig", "toinstagram.com", "https://evil.adware.example/banner.jpg",
    ) is False

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "kktiktok.com":
            return httpx.Response(
                302, headers={"location": "https://v16m.tiktokcdn-us.com/clip.mp4"},
            )
        if request.url.host == "v16m.tiktokcdn-us.com":
            return httpx.Response(200, headers={"content-type": "video/mp4"}, content=b"v")
        if request.url.host == "badproxy.example":
            return httpx.Response(
                302, headers={"location": "https://evil.adware.example/banner.jpg"},
            )
        if request.url.host == "evil.adware.example":
            return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"j")
        if request.url.host == "imgreel.example":
            return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"j")
        return httpx.Response(404)

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            tt_res = await bot._TT_HEALTH.probe_detailed(
                "kktiktok.com", "/@cwknix/video/7529264180000509202",
            )
            assert tt_res.kind == ProbeKind.VERIFIED_VIDEO
            assert tt_res.served_by_proxy is True
            assert tt_res.media_url == "https://v16m.tiktokcdn-us.com/clip.mp4"

            bad_res = await bot._IG_HEALTH.probe_detailed("badproxy.example", "/reel/X1/")
            assert bad_res.kind == ProbeKind.HARD_FAIL
            assert bad_res.reason == "rejected_media_dest"

            img_reel = await bot._IG_HEALTH.probe_detailed("imgreel.example", "/reel/X1/")
            assert img_reel.kind == ProbeKind.IMAGE_ONLY
            assert img_reel.served_by_proxy is True

    _run(run())


# ---------------------------------------------------------------------------
# 6. Carousel ?img_index=N probe + cache separation & /share/reel/<token>
# ---------------------------------------------------------------------------


def test_carousel_img_index_propagates_to_probe_and_cache_key(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com"])
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return _html_response(
            '<meta property="og:image" content="https://scontent.cdninstagram.com/slide.jpg">'
        )

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            await bot.convert_supported_url("https://www.instagram.com/p/CARO1/?img_index=1&igsh=a")
            await bot.convert_supported_url("https://www.instagram.com/p/CARO1/?img_index=2&igsh=b")

    _run(run())
    assert requested_urls == [
        "https://toinstagram.com/p/CARO1/?img_index=1",
        "https://toinstagram.com/p/CARO1/?img_index=2",
    ]


def test_share_reel_path_is_video_expected():
    assert _is_video_expected_path("ig", "/share/reel/tok123/") is True
    assert _is_video_expected_path("ig", "/alice/reel/DhPvB9aITJV/") is True
    assert _is_video_expected_path("ig", "/p/DXKIQo0CPjX/") is False
    assert _is_video_expected_path("tiktok", "/@cwknix/video/7529264180000509202") is True
    assert _is_video_expected_path("tiktok", "/@cwknix/photo/7529264180000509202") is False


# ---------------------------------------------------------------------------
# 7. Removed default proxy historical recognition (instagram7.com & tiktokez.com)
# ---------------------------------------------------------------------------


def test_removed_default_proxies_convert_to_active_proxies(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", False)
    monkeypatch.setattr(bot, "TIKTOK_VERIFY_EMBED", False)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "fxinstagram.com", "adamlikes.men"])
    monkeypatch.setattr(bot, "TIKTOK_PROXY_ORDER", ["tnktok.com", "kktiktok.com", "tfxktok.com"])

    ig_plat, ig_fixed, ig_clean = _run(
        bot.convert_supported_url("https://instagram7.com/reel/DhPvB9aITJV/?utm_source=x")
    )
    assert ig_plat == bot.PLATFORM_INSTAGRAM
    assert ig_fixed == "https://toinstagram.com/reel/DhPvB9aITJV/"
    assert ig_clean == "https://www.instagram.com/reel/DhPvB9aITJV/"

    tt_plat, tt_fixed, tt_clean = _run(
        bot.convert_supported_url("https://tiktokez.com/@cwknix/video/7529264180000509202?utm_source=x")
    )
    assert tt_plat == bot.PLATFORM_TIKTOK
    assert tt_fixed == "https://tnktok.com/@cwknix/video/7529264180000509202"
    assert tt_clean == "https://tiktok.com/@cwknix/video/7529264180000509202"


# ---------------------------------------------------------------------------
# 8. LinkPreviewOptions.prefer_large_media scoping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expect_large"),
    [
        ("https://x.com/alice/status/123?s=20", True),
        ("https://www.instagram.com/p/DXKIQo0CPjX/?igsh=1", True),
        ("https://www.tiktok.com/@cwknix/video/7529264180000509202?is_from_webapp=1", True),
        ("https://www.facebook.com/watch/?v=123&fbclid=abc", False),
        ("https://example.com/news?utm_source=test", False),
    ],
)
def test_prefer_large_media_only_set_for_social_embed_platforms(url, expect_large):
    update, context = _incoming(url)
    _run(bot.process_message(update, context))
    sent = context.bot.send_message.await_args.kwargs
    opts = sent["link_preview_options"]
    assert opts.is_disabled is False
    assert bool(opts.prefer_large_media) is expect_large


# ---------------------------------------------------------------------------
# 9. Outer total budget cancellation does NOT poison candidate circuit/cache
# ---------------------------------------------------------------------------


def test_total_budget_cancellation_is_neutral_for_circuit_and_cache(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["slow1.example", "innocent2.example"])
    monkeypatch.setattr(bot, "_IG_CANDIDATE_PROBE_TIMEOUT", 2.0)
    monkeypatch.setattr(bot, "_CONVERSION_PROBE_BUDGET", 0.35)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "slow1.example":
            await asyncio.sleep(0.12)
            return _html_response(
                '<meta property="og:image" content="https://scontent.cdninstagram.com/s1.jpg">'
            )
        # innocent2 needs 0.6s (well inside 2.0s candidate SLA), but only ~0.23s remains in budget.
        await asyncio.sleep(0.6)
        return _html_response("ok")

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            return await bot.convert_supported_url("https://www.instagram.com/reel/BUDGET1/")

    _platform, fixed, _clean = _run(run())
    # Returns best degraded candidate found before budget expired.
    assert fixed == "https://slow1.example/reel/BUDGET1/"
    # innocent2 was cut short by outer total budget, NOT its own SLA -> 0 fails & no negative cache!
    assert bot._IG_HEALTH.circuit_get("innocent2.example")["fails"] == []
    assert bot._IG_HEALTH._cache_get(("innocent2.example", "/reel/BUDGET1/")) is None


def test_parse_canary_paths_rejects_malformed_or_host_injecting_entries():
    defaults = ("/reel/DdZXEJWILU-/",)
    assert _parse_canary_paths(
        "evil.com/x, //evil.com/x, /bad path, /reel/Good1/, /reel/Good1/",
        defaults,
    ) == ("/reel/Good1/",)
    assert _parse_canary_paths("evil.com/x, //bad", defaults) == defaults


# ---------------------------------------------------------------------------
# 10. Consensus review Round 1 regression locks (Astra #1-#10 + Opus #1-#8)
# ---------------------------------------------------------------------------


def test_canary_half_open_holds_ownership_until_cycle_finishes(monkeypatch):
    clock = {"t": 5000.0}
    monkeypatch.setattr(bot, "_monotonic", lambda: clock["t"])
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "TIKTOK_VERIFY_EMBED", False)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["p1.example", "p2.example"])

    # Open p1.example and expire its cooldown so canary acquires half_open.
    c1 = bot._IG_HEALTH.circuit_get("p1.example")
    c1["state"] = "open"
    c1["opened_ts"] = clock["t"] - bot._IG_CIRCUIT_OPEN_SECONDS - 5.0

    p2_started = asyncio.Event()
    release_p2 = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "p1.example":
            return _html_response(
                '<meta property="og:image" content="https://scontent.cdninstagram.com/ok.jpg">'
            )
        p2_started.set()
        await release_p2.wait()
        return _html_response(
            '<meta property="og:image" content="https://scontent.cdninstagram.com/ok2.jpg">'
        )

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            cycle_task = asyncio.create_task(bot._background_probe(SimpleNamespace()))
            await asyncio.wait_for(p2_started.wait(), timeout=1.0)
            # While p2 is still being probed, p1 must STILL hold exclusive half_open ownership!
            assert bot._IG_HEALTH.circuit_get("p1.example")["state"] == "half_open"
            assert bot._IG_HEALTH.circuit_get("p1.example")["probe_in_flight"] is True
            # Concurrent user probe MUST see SKIPPED, NOT hijack half_open.
            user_res = await bot._IG_HEALTH.probe_detailed("p1.example", "/p/OTHER/")
            assert user_res.kind == ProbeKind.SKIPPED
            release_p2.set()
            await cycle_task
            assert bot._IG_HEALTH.circuit_get("p1.example")["state"] == "closed"
            assert bot._IG_HEALTH.circuit_get("p1.example")["probe_in_flight"] is False

    _run(run())


def test_user_and_canary_circuit_thresholds_are_strictly_independent(monkeypatch):
    clock = {"t": 6000.0}
    monkeypatch.setattr(bot, "_monotonic", lambda: clock["t"])
    health = bot._IG_HEALTH

    # Scenario A: 2 canary fails + user OK must NOT wipe bg_consecutive_fails; 3rd opens!
    health.circuit_record_bg_fail("p1.example", start_ts=clock["t"])
    clock["t"] += 120.0
    health.circuit_record_bg_fail("p1.example", start_ts=clock["t"])
    clock["t"] += 5.0
    health.circuit_record_ok("p1.example", start_ts=clock["t"], source="user")
    assert health.circuit_get("p1.example")["bg_consecutive_fails"] == 2
    clock["t"] += 115.0
    health.circuit_record_bg_fail("p1.example", start_ts=clock["t"])
    assert health.circuit_get("p1.example")["state"] == "open"

    # Scenario B: 4 user distinct-path fails + canary OK must NOT wipe user fails; 5th opens!
    for i in range(4):
        clock["t"] += 2.0
        health.circuit_record_fail("p2.example", start_ts=clock["t"], path_key=f"/reel/U{i}/")
    clock["t"] += 2.0
    health.circuit_record_ok("p2.example", start_ts=clock["t"], source="canary")
    assert len(health.circuit_get("p2.example")["fails"]) == 4
    clock["t"] += 2.0
    health.circuit_record_fail("p2.example", start_ts=clock["t"], path_key="/reel/U4/")
    assert health.circuit_get("p2.example")["state"] == "open"


@pytest.mark.parametrize("kind", [ProbeKind.INVALID_VIDEO, ProbeKind.ORIGIN_REDIRECT, ProbeKind.NO_OG])
def test_user_half_open_neutral_outcomes_do_not_reopen_300s_cooldown(monkeypatch, kind):
    clock = {"t": 7000.0}
    monkeypatch.setattr(bot, "_monotonic", lambda: clock["t"])
    health = bot._IG_HEALTH
    c = health.circuit_get("p.example")
    orig_opened = clock["t"] - bot._IG_CIRCUIT_OPEN_SECONDS - 10.0
    c["state"] = "open"
    c["opened_ts"] = orig_opened

    allowed, is_ho, start_ts = health._try_begin_probe("p.example")
    assert allowed is True and is_ho is True
    health._record_user_outcome(
        "p.example", "/reel/NEUTRAL/", ProbeResult(kind, "test"),
        start_ts=start_ts, is_half_open=True,
    )
    assert c["state"] == "open"
    # Cooldown MUST NOT have been reset to clock["t"]!
    assert c["opened_ts"] == orig_opened
    assert health.circuit_should_skip("p.example") is False


def test_img_index_slides_of_same_post_deduplicate_to_one_circuit_fail(monkeypatch):
    clock = {"t": 8000.0}
    monkeypatch.setattr(bot, "_monotonic", lambda: clock["t"])
    for slide in range(1, 7):
        bot._IG_HEALTH._record_user_outcome(
            "toinstagram.com",
            f"/p/SAMEPOST/?img_index={slide}",
            ProbeResult(ProbeKind.HARD_FAIL, "http_502"),
            start_ts=clock["t"],
            is_half_open=False,
        )
    assert bot._IG_HEALTH.circuit_get("toinstagram.com")["state"] == "closed"
    assert len(bot._IG_HEALTH.circuit_get("toinstagram.com")["fails"]) == 1


def test_no_og_html_still_validates_destination_and_preserves_origin_redirect(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "evilproxy.example":
            return httpx.Response(302, headers={"location": "https://embedez.com/ads"})
        if request.url.host == "embedez.com":
            return _html_response("<html><body>no og tags</body></html>")
        if request.url.host == "originproxy.example":
            return httpx.Response(
                302, headers={"location": "https://www.instagram.com/reel/NOOG1/"},
            )
        if request.url.host == "www.instagram.com":
            return _html_response("<html><body>minimal js shell without og</body></html>")
        return _html_response("404", status=404)

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            evil = await bot._IG_HEALTH.probe_detailed("evilproxy.example", "/reel/NOOG1/")
            origin = await bot._IG_HEALTH.probe_detailed("originproxy.example", "/reel/NOOG1/")
            return evil, origin

    evil, origin = _run(run())
    assert evil.kind == ProbeKind.HARD_FAIL
    assert evil.reason == "rejected_dest"
    assert origin.kind == ProbeKind.ORIGIN_REDIRECT
    assert origin.served_by_proxy is False


def test_origin_redirect_cache_expires_after_negative_ttl_60s(monkeypatch):
    clock = {"t": 9000.0}
    monkeypatch.setattr(bot, "_monotonic", lambda: clock["t"])
    bot._IG_HEALTH._cache_set(
        ("adamlikes.men", "/p/OR1/"),
        True,
        "https://img",
        "https://www.instagram.com/p/OR1/",
        result=ProbeResult(
            ProbeKind.ORIGIN_REDIRECT, "origin_redirect",
            "https://img", "https://www.instagram.com/p/OR1/", served_by_proxy=False,
        ),
    )
    assert bot._IG_HEALTH._cache_get_result(("adamlikes.men", "/p/OR1/")) is not None
    clock["t"] += bot._NEGATIVE_CACHE_TTL_SECONDS + 1.0
    assert bot._IG_HEALTH._cache_get_result(("adamlikes.men", "/p/OR1/")) is None


def test_meta_parser_handles_spaces_around_equals_and_apostrophes():
    spaced = '<meta property = "og:video" content = "https://fxinstagram.com/video/1.mp4">'
    assert _og_video_url(spaced) == "https://fxinstagram.com/video/1.mp4"
    apostrophe = (
        '<meta property="og:description" '
        'content="Don\'t miss this — [Video blocked by Instagram]">'
    )
    assert _has_degraded_video_marker(apostrophe) is True


def test_fresher_cache_rank_overrides_older_selected_embed_rank(monkeypatch):
    clock = {"t": 10000.0}
    monkeypatch.setattr(bot, "_monotonic", lambda: clock["t"])
    url = "https://fxinstagram.com/reel/RANK1/"
    bot._remember_selected_embed_rank(bot.PLATFORM_INSTAGRAM, url, EMBED_RANK_IMAGE_ONLY)
    bot._IG_HEALTH._cache_set(
        ("fxinstagram.com", "/reel/RANK1/"),
        True,
        "https://fxinstagram.com/video/RANK1.mp4",
        url,
        result=ProbeResult(
            ProbeKind.VERIFIED_VIDEO, "og_video",
            "https://fxinstagram.com/video/RANK1.mp4", url, served_by_proxy=True,
        ),
    )
    assert bot._initial_embed_rank_for_url(bot.PLATFORM_INSTAGRAM, url) == EMBED_RANK_VERIFIED_VIDEO


def test_retry_after_origin_fallback_restores_clean_url_link(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "fxinstagram.com"])

    recovered = {"fx": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "toinstagram.com":
            return httpx.Response(
                302, headers={"location": "https://www.instagram.com/reel/RECOV1/"},
            )
        if request.url.host == "www.instagram.com":
            return _html_response("<html>origin</html>")
        if request.url.host == "fxinstagram.com":
            if not recovered["fx"]:
                return _html_response("down", status=502)
            if request.url.path.startswith("/video/"):
                return httpx.Response(206, headers={"content-type": "video/mp4"}, stream=_BytesStream(b"mp4"))
            return _html_response('<meta property="og:video" content="/video/RECOV1.mp4">')
        return _html_response("404", status=404)

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            update, context = _incoming("https://instagram7.com/reel/RECOV1/?utm_source=old")
            await bot.process_message(update, context)
            sent = context.bot.send_message.await_args.kwargs
            assert sent["link_preview_options"].url == "https://www.instagram.com/reel/RECOV1/"
            token = _token_from_sent(sent)

            bot._IG_HEALTH._url_health.clear()
            bot._IG_HEALTH._probe_results.clear()
            recovered["fx"] = True

            context.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=101))
            cb_update, query = _callback(update, token)
            await bot.retry_callback(cb_update, context)

            edited = context.bot.edit_message_text.await_args.kwargs
            assert edited["link_preview_options"].url == "https://fxinstagram.com/reel/RECOV1/"
            assert "](https://www.instagram.com/reel/RECOV1/)" in edited["text"]
            assert "Clean URL" in edited["text"]
            query.answer.assert_awaited_once_with("Reposted with another proxy.")

    _run(run())


def test_retry_budget_rejects_retry_after_exceeding_remaining_deadline(monkeypatch):
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    update, context = _incoming("https://x.com/alice/status/99?s=20")
    _run(bot.process_message(update, context))
    sent = context.bot.send_message.await_args.kwargs
    token = _token_from_sent(sent)

    sleep = AsyncMock()
    monkeypatch.setattr(bot.asyncio, "sleep", sleep)
    # RetryAfter(5) -> sleep_s=5.1s > 5.0s retry budget -> must NOT sleep!
    context.bot.edit_message_text = AsyncMock(side_effect=RetryAfter(5))
    cb_update, query = _callback(update, token)
    _run(bot.retry_callback(cb_update, context))

    sleep.assert_not_awaited()
    query.answer.assert_awaited_once_with(
        "Telegram is rate-limiting this retry; try again shortly."
    )


def test_all_skipped_canary_cycle_does_not_mark_canary_stale(monkeypatch, caplog):
    clock = {"t": 11000.0}
    monkeypatch.setattr(bot, "_monotonic", lambda: clock["t"])
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "TIKTOK_VERIFY_EMBED", False)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["p1.example", "p2.example"])

    for p in ("p1.example", "p2.example"):
        c = bot._IG_HEALTH.circuit_get(p)
        c["state"] = "open"
        c["opened_ts"] = clock["t"]

    async def run():
        with caplog.at_level(logging.INFO):
            for _ in range(4):
                await bot._background_probe(SimpleNamespace())

    _run(run())
    assert bot._IG_BG_CANARY_STATE["video_inconclusive"] == 0
    assert bot._IG_BG_CANARY_STATE["photo_inconclusive"] == 0
    assert not any("canary_stale" in rec.message for rec in caplog.records)


def test_og_video_on_untrusted_public_host_is_rejected_as_invalid_video(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "proxy.example":
            return _html_response(
                '<meta property="og:video" content="https://evil.adware.example/ad.mp4">'
            )
        return httpx.Response(206, headers={"content-type": "video/mp4"}, stream=_BytesStream(b"mp4"))

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            return await bot._IG_HEALTH.probe_detailed("proxy.example", "/reel/AD1/")

    res = _run(run())
    assert res.kind == ProbeKind.INVALID_VIDEO
    assert res.reason == "bad_video"


def test_half_open_outer_budget_cancellation_releases_lock_cleanly(monkeypatch):
    clock = {"t": 12000.0}
    monkeypatch.setattr(bot, "_monotonic", lambda: clock["t"])
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["recovering.example"])
    monkeypatch.setattr(bot, "_IG_CANDIDATE_PROBE_TIMEOUT", 2.0)
    monkeypatch.setattr(bot, "_CONVERSION_PROBE_BUDGET", 0.15)

    c = bot._IG_HEALTH.circuit_get("recovering.example")
    c["state"] = "open"
    c["opened_ts"] = clock["t"] - bot._IG_CIRCUIT_OPEN_SECONDS - 10.0

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.5)
        return _html_response('<meta property="og:image" content="https://scontent.cdninstagram.com/x.jpg">')

    async def run():
        async with _make_mock_client(slow_handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            return await bot.convert_supported_url("https://www.instagram.com/p/HO1/")

    _run(run())
    assert bot._IG_HEALTH.circuit_get("recovering.example")["probe_in_flight"] is False
    assert bot._IG_HEALTH.circuit_should_skip("recovering.example") is False


def test_meta_parser_handles_adversarial_unquoted_and_unclosed_meta_in_linear_time():
    import time as _time

    payload1 = (
        '<meta name="description" content='
        + ("A" * 60000)
        + '><meta property="og:image" content="https://cdn.example/ok.jpg">'
    )
    payload2 = ("<meta " * 8000) + '<meta property="og:video" content="https://cdn.example/v.mp4">'
    # CVE-2025-6069 class: unclosed tags/comments with NO trailing '>' at all.
    unclosed_a = "<a" * 32768
    unclosed_comment = "<!--" * 16384
    unclosed_meta = "<meta " * 10922
    marked_section = '<meta property="og:image" content="https://cdn.example/ok2.jpg"><![foo['
    broken_charref = '&# <meta property="og:video" content="https://cdn.example/v2.mp4?a=1&amp;b=2&amp;amp;c=3"/>'

    t0 = _time.perf_counter()
    assert bot._has_og_media(payload1) == "https://cdn.example/ok.jpg"
    assert bot._og_video_url(payload2) == "https://cdn.example/v.mp4"
    assert bot._has_og_media(unclosed_a) is None
    assert bot._has_og_media(unclosed_comment) is None
    assert bot._has_og_media(unclosed_meta) is None
    assert bot._has_og_media(marked_section) == "https://cdn.example/ok2.jpg"
    assert bot._og_video_url(broken_charref) == "https://cdn.example/v2.mp4?a=1&b=2&amp;c=3"
    assert (_time.perf_counter() - t0) < 0.5


def test_www_configured_ig_proxy_shares_single_canonical_cache_key(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["www.alpha.example", "beta.example"])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "alpha.example":
            if request.url.path.startswith("/video/"):
                return httpx.Response(206, headers={"content-type": "video/mp4"}, stream=_BytesStream(b"mp4"))
            return _html_response('<meta property="og:video" content="/video/W1.mp4">')
        return _html_response(
            '<meta property="og:image" content="https://scontent.cdninstagram.com/b.jpg">'
        )

    async def run():
        # Seed stale image_only under bare alpha.example before fresh video conversion.
        bot._IG_HEALTH._cache_set(
            ("alpha.example", "/reel/W1/"),
            True,
            "https://img",
            "https://alpha.example/reel/W1/",
            result=ProbeResult(
                ProbeKind.IMAGE_ONLY, "og_image",
                "https://img", "https://alpha.example/reel/W1/", served_by_proxy=True,
            ),
        )
        # Expire/clear then convert fresh -> must cache VERIFIED_VIDEO under canonical alpha.example.
        bot._IG_HEALTH._url_health.clear()
        bot._IG_HEALTH._probe_results.clear()
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            update, context = _incoming("https://www.instagram.com/reel/W1/")
            await bot.process_message(update, context)
            sent = context.bot.send_message.await_args.kwargs
            token = _token_from_sent(sent)
            assert bot._retry_states[token].embed_rank == EMBED_RANK_VERIFIED_VIDEO
            # Retry must NOT downgrade to beta.example (image_only)!
            context.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=101))
            cb_update, query = _callback(update, token)
            await bot.retry_callback(cb_update, context)
            assert context.bot.edit_message_text.await_count == 0
            query.answer.assert_awaited_once_with(
                "No other working proxy is available right now."
            )

    _run(run())


def test_retry_answer_callback_respects_overall_click_budget(monkeypatch):
    import time as _time

    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(bot, "_RETRY_PROBE_BUDGET", 0.25)
    update, context = _incoming("https://x.com/alice/status/777?s=20")
    _run(bot.process_message(update, context))
    sent = context.bot.send_message.await_args.kwargs
    token = _token_from_sent(sent)

    async def slow_edit(**kwargs):
        await asyncio.sleep(0.15)
        return SimpleNamespace(message_id=101)

    async def slow_answer(text):
        await asyncio.sleep(1.0)

    context.bot.edit_message_text = AsyncMock(side_effect=slow_edit)
    cb_update, query = _callback(update, token)
    query.answer = AsyncMock(side_effect=slow_answer)

    t0 = _time.perf_counter()
    _run(bot.retry_callback(cb_update, context))
    elapsed = _time.perf_counter() - t0
    assert elapsed < 0.45


def test_leading_zero_img_index_is_probed_accurately_on_retry(monkeypatch):
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_RETRY_MIN_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["toinstagram.com", "fxinstagram.com"])
    probed_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        probed_urls.append(str(request.url))
        if request.url.query == b"img_index=002":
            return _html_response("not found", status=404)
        return _html_response(
            '<meta property="og:image" content="https://scontent.cdninstagram.com/base.jpg">'
        )

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            update, context = _incoming(
                "https://toinstagram.com/p/LZ1/?img_index=002&igsh=bad"
            )
            await bot.process_message(update, context)
            sent = context.bot.send_message.await_args.kwargs
            token = _token_from_sent(sent)
            context.bot.edit_message_text = AsyncMock(return_value=SimpleNamespace(message_id=101))
            cb_update, query = _callback(update, token)
            await bot.retry_callback(cb_update, context)
            # Must have probed ?img_index=002 (getting 404), NOT base path (200)!
            assert "https://fxinstagram.com/p/LZ1/?img_index=002" in probed_urls
            assert context.bot.edit_message_text.await_count == 0
            query.answer.assert_awaited_once_with(
                "No other working proxy is available right now."
            )

    _run(run())


def test_www_configured_ig_canary_uses_canonical_host_and_does_not_split_cache(monkeypatch):
    clock = {"t": 13000.0}
    monkeypatch.setattr(bot, "_monotonic", lambda: clock["t"])
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "TIKTOK_VERIFY_EMBED", False)
    monkeypatch.setattr(bot, "IG_PROXY_ORDER", ["www.alpha.example", "beta.example"])
    monkeypatch.setattr(bot, "_IG_BG_VIDEO_PATHS", ("/reel/CAN1/",))
    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        if request.url.host == "www.alpha.example":
            return _html_response("wrong host", status=503)
        if request.url.path.startswith("/video/"):
            return httpx.Response(206, headers={"content-type": "video/mp4"}, stream=_BytesStream(b"mp4"))
        return _html_response('<meta property="og:video" content="/video/CAN1.mp4">')

    async def run():
        async with _make_mock_client(handler) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            for _ in range(3):
                await bot._background_probe(SimpleNamespace())
                clock["t"] += 120.0

    _run(run())
    assert "www.alpha.example" not in seen_hosts
    assert "alpha.example" in seen_hosts
    assert bot._IG_HEALTH.circuit_get("www.alpha.example")["state"] == "closed"
    assert ("www.alpha.example", "/reel/CAN1/") not in bot._IG_HEALTH._probe_results


def test_retry_early_exit_answer_is_also_bounded_by_click_budget(monkeypatch):
    import time as _time

    monkeypatch.setattr(bot, "_RETRY_PROBE_BUDGET", 0.2)
    update, context = _incoming("https://x.com/alice/status/888?s=20")
    _run(bot.process_message(update, context))
    sent = context.bot.send_message.await_args.kwargs
    token = _token_from_sent(sent)
    # Mark immediate recent click so retry hits the early throttle return.
    bot._retry_states[token].last_click_at = bot._monotonic()

    async def hang_answer(text):
        await asyncio.sleep(2.0)

    cb_update, query = _callback(update, token)
    query.answer = AsyncMock(side_effect=hang_answer)

    t0 = _time.perf_counter()
    _run(bot.retry_callback(cb_update, context))
    assert (_time.perf_counter() - t0) < 0.45
