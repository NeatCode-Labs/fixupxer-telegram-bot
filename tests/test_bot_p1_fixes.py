"""Tests for BOT-06 P1 fixes: background probe cache bypass, og:video html.unescape,
DM-only /stats, /delete warning cleanup, and idempotent IG_CACHE_BUST."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import fixupxer_bot as bot


def _run(coro):
    return asyncio.run(coro)


def _ok_html(extra_meta: str = "") -> bytes:
    return (
        '<html><head>'
        '<meta property="og:title" content="Post"/>'
        '<meta property="og:image" content="https://cdn.example/img.jpg"/>'
        f"{extra_meta}"
        "</head></html>"
    ).encode()


# ---- _background_probe cache bypass + in-flight dedup ------------------------

def test_background_probe_bypasses_stale_cache_but_deduplicates_inflight(monkeypatch):
    proxy = bot.IG_PROXY_ORDER[0]
    path = bot._IG_BG_PROBE_PATH
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            stream=httpx.ByteStream(_ok_html()),
            headers={"content-type": "text/html"},
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
            monkeypatch.setattr(bot, "TIKTOK_VERIFY_EMBED", False)
            monkeypatch.setattr(bot, "IG_PROXY_ORDER", (proxy,))

            # Warm cache with a regular probe
            passed, _, _ = await bot._ig_probe(proxy, path)
            assert passed is True
            assert calls == 1

            # Second regular probe hits cache (no extra network call)
            passed2, _, _ = await bot._ig_probe(proxy, path)
            assert passed2 is True
            assert calls == 1

            # _background_probe bypasses cache and performs a fresh probe
            await bot._background_probe(SimpleNamespace())
            assert calls == 2

    _run(run())


def test_bypass_cache_still_joins_active_inflight_probe(monkeypatch):
    proxy = bot.IG_PROXY_ORDER[0]
    path = bot._IG_BG_PROBE_PATH
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return httpx.Response(
            200,
            stream=httpx.ByteStream(_ok_html()),
            headers={"content-type": "text/html"},
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            first = asyncio.create_task(bot._IG_HEALTH.probe(proxy, path))
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            second = asyncio.create_task(
                bot._IG_HEALTH.probe(proxy, path, bypass_cache=True)
            )
            await asyncio.sleep(0)
            release.set()
            r1, r2 = await asyncio.gather(first, second)
            assert r1[0] is True and r2[0] is True
            assert calls == 1

    _run(run())


# ---- _og_video_url html.unescape + www. consistency --------------------------

def test_og_video_url_unescapes_html_entities_once():
    html = (
        '<meta property="og:video" '
        'content="https://cdn.example/v.mp4?a=1&amp;b=2&amp;amp;c=3"/>'
    )
    assert bot._og_video_url(html) == "https://cdn.example/v.mp4?a=1&b=2&amp;c=3"


def test_probe_unescapes_og_video_and_validates_on_www_proxy_host(monkeypatch):
    proxy = bot.IG_PROXY_ORDER[0]
    seen_urls: list[str] = []

    async def handler(request):
        url = str(request.url)
        seen_urls.append(url)
        if url == f"https://{proxy}/reel/ENT1/":
            return httpx.Response(
                302,
                headers={"location": f"https://www.{proxy}/reel/ENT1/"},
            )
        if url == f"https://www.{proxy}/reel/ENT1/":
            page = _ok_html(
                '<meta property="og:video" content="/vid.mp4?token=1&amp;sig=2"/>'
            )
            return httpx.Response(
                200,
                stream=httpx.ByteStream(page),
                headers={"content-type": "text/html"},
            )
        if url == f"https://www.{proxy}/vid.mp4?token=1&sig=2":
            return httpx.Response(
                200,
                stream=httpx.ByteStream(b"0000"),
                headers={"content-type": "video/mp4"},
            )
        return httpx.Response(404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            passed, _, final_url = await bot._IG_HEALTH.probe(proxy, "/reel/ENT1/")
            assert passed is True
            assert final_url == f"https://www.{proxy}/reel/ENT1/"

    _run(run())
    assert f"https://www.{proxy}/vid.mp4?token=1&sig=2" in seen_urls


# ---- /stats DM-only & zero DB query on rejection -----------------------------

@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
def test_stats_command_rejected_in_groups_without_db_query(monkeypatch, chat_type):
    monkeypatch.setattr(bot, "BOT_ADMINS", [42])
    monkeypatch.setattr(bot, "STATS_DISABLED", False)
    db_called = []
    monkeypatch.setattr(bot, "_stats_query_sync", lambda: db_called.append(True))

    chat = SimpleNamespace(id=-1001, type=chat_type)
    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=42),
        chat=chat,
        reply_text=AsyncMock(),
    )
    update = SimpleNamespace(message=msg, effective_chat=chat)
    _run(bot.stats_command(update, SimpleNamespace()))

    assert db_called == []
    msg.reply_text.assert_not_awaited()


def test_stats_command_non_admin_in_dm_does_not_query_db(monkeypatch):
    monkeypatch.setattr(bot, "BOT_ADMINS", [99])
    monkeypatch.setattr(bot, "STATS_DISABLED", False)
    db_called = []
    monkeypatch.setattr(bot, "_stats_query_sync", lambda: db_called.append(True))

    chat = SimpleNamespace(id=42, type="private")
    msg = SimpleNamespace(
        from_user=SimpleNamespace(id=42),
        chat=chat,
        reply_text=AsyncMock(),
    )
    update = SimpleNamespace(message=msg, effective_chat=chat)
    _run(bot.stats_command(update, SimpleNamespace()))

    assert db_called == []
    msg.reply_text.assert_awaited_once()
    assert "not authorized" in msg.reply_text.await_args.args[0].lower()


# ---- /delete schedules delayed delete for warning message too ----------------

def test_delete_command_unauthorized_schedules_cleanup_for_command_and_warning(monkeypatch):
    chat = SimpleNamespace(id=-500, type="supergroup")
    warn_msg = SimpleNamespace(message_id=999)
    replied = SimpleNamespace(message_id=50, from_user=SimpleNamespace(id=1))
    msg = SimpleNamespace(
        message_id=77,
        from_user=SimpleNamespace(id=200),
        reply_to_message=replied,
        reply_text=AsyncMock(return_value=warn_msg),
    )
    bot_mock = SimpleNamespace(
        id=1,
        get_chat_member=AsyncMock(return_value=SimpleNamespace(status="member")),
        delete_message=AsyncMock(),
    )
    job_queue = MagicMock()
    update = SimpleNamespace(message=msg, effective_chat=chat)
    context = SimpleNamespace(bot=bot_mock, job_queue=job_queue)

    bot.user_message_map[(-500, 50)] = 100
    _run(bot.delete_command(update, context))

    bot_mock.delete_message.assert_not_awaited()
    scheduled_data = [call.kwargs["data"] for call in job_queue.run_once.call_args_list]
    assert (-500, 77) in scheduled_data
    assert (-500, 999) in scheduled_data


# ---- IG_CACHE_BUST single param before # & no-op on already-clean proxy ------

def test_ig_cache_bust_single_param_before_fragment_and_noop_on_clean_proxy(monkeypatch):
    proxy = bot.IG_PROXY_ORDER[0]
    monkeypatch.setattr(bot, "IG_CACHE_BUST", True)
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", False)
    monkeypatch.setattr(bot.time, "time", lambda: 3600 * 500)

    # Rewritten URL gets a single fixupxer_v before #fragment (no duplicate)
    rewritten = bot._instagram_url_with_proxy(
        f"https://{proxy}/reel/ABC/?img_index=1&fixupxer_v=111#part",
        proxy,
    )
    assert rewritten == f"https://{proxy}/reel/ABC/?img_index=1&fixupxer_v=500#part"
    assert rewritten.count("fixupxer_v=") == 1

    # Percent-encoded fixupxer%5Fv key must also be deduplicated (single fixupxer_v in parse_qsl)
    import urllib.parse
    rewritten_encoded = bot._instagram_url_with_proxy(
        f"https://www.{proxy}/reel/ABC/?fixupxer%5Fv=111#part",
        proxy,
    )
    assert rewritten_encoded == f"https://{proxy}/reel/ABC/?fixupxer_v=500#part"
    qsl_keys = [k.lower() for k, _ in urllib.parse.parse_qsl(urllib.parse.urlparse(rewritten_encoded).query)]
    assert qsl_keys == ["fixupxer_v"]

    # Already-clean canonical proxy URL must NOT be rewritten solely for cache busting
    clean_proxy_url = f"https://{proxy}/reel/ABC/"
    fixed, clean = _run(bot._convert_instagram_async(clean_proxy_url))
    assert fixed == clean_proxy_url
    assert clean is None

    # Already-clean proxy URL with existing fixupxer_v also stays untouched
    clean_busted_url = f"https://{proxy}/reel/ABC/?fixupxer_v=499"
    fixed2, clean2 = _run(bot._convert_instagram_async(clean_busted_url))
    assert fixed2 == clean_busted_url
    assert clean2 is None
