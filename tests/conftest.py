"""Offline tests always use a temporary database and never load deployment secrets."""
import asyncio
import os
import socket
import sys
from pathlib import Path
from unittest.mock import patch

import anyio
import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["FIXUPXER_IG_VERIFY_EMBED"] = "0"
os.environ["FIXUPXER_TIKTOK_VERIFY_EMBED"] = "0"
os.environ["FIXUPXER_DISABLE_STATS"] = "1"
os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST_TOKEN_NOT_REAL"
os.environ["FIXUPXER_ADMINS"] = ""
os.environ.pop("FIXUPXER_IG_PROXY_ORDER", None)
os.environ.pop("FIXUPXER_TIKTOK_PROXY_ORDER", None)

with patch("dotenv.load_dotenv", return_value=False):
    import fixupxer_bot as bot

REAL_ASYNC_HTTP_HANDLE = httpx.AsyncHTTPTransport.handle_async_request


@pytest.fixture
def real_async_http_handle():
    return REAL_ASYNC_HTTP_HANDLE


@pytest.fixture(autouse=True)
def isolate_bot(monkeypatch, tmp_path):
    monkeypatch.setenv("FIXUPXER_DB_PATH", str(tmp_path / "test.sqlite3"))
    monkeypatch.setattr(bot, "STATS_DISABLED", True)
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", False)
    monkeypatch.setattr(bot, "TIKTOK_VERIFY_EMBED", False)
    monkeypatch.setattr(bot, "_ig_proxy_override", None)
    monkeypatch.setattr(bot, "_probe_http_client", None)
    monkeypatch.setattr(bot, "_SEND_INTERVAL_GROUP", 0)
    monkeypatch.setattr(bot, "_SEND_INTERVAL_PRIVATE", 0)
    bot.user_message_map.clear()
    bot._retry_states.clear()
    bot._selected_embed_ranks.clear()
    bot._retry_unauth_attempts.clear()
    bot._last_repost_at.clear()
    bot._chat_send_locks.clear()
    bot._CLEAN_CACHE.clear()
    bot._IG_BG_CANARY_STATE.update({
        "cycle": 0, "video_idx": 0, "video_inconclusive": 0,
        "photo_idx": 0, "photo_inconclusive": 0,
    })
    bot._TT_BG_CANARY_STATE.update({"idx": 0, "inconclusive": 0})
    bot.cleaner_engine.DEFAULT_REGISTRY.configure_proxy_domains(
        instagram=bot.IG_PROXY_ORDER, tiktok=bot.TIKTOK_PROXY_ORDER,
    )
    for health in (bot._IG_HEALTH, bot._TT_HEALTH):
        health._url_health.clear()
        health._probe_results.clear()
        health._neg_expires.clear()
        health._circuit.clear()
        health._events.clear()
        health._inflight.clear()

    async def no_async_network(*args, **kwargs):
        raise AssertionError("Tests must use a mocked HTTP transport")

    def no_network(*args, **kwargs):
        raise AssertionError("Tests must use a mocked HTTP transport")

    def no_dns(*args, **kwargs):
        raise AssertionError("Tests must not perform real DNS lookups")

    async def no_tcp(*args, **kwargs):
        raise AssertionError("Tests must not open real TCP connections")

    def no_create_connection(*args, **kwargs):
        raise AssertionError("Tests must not open real TCP connections")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_async_network)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    monkeypatch.setattr(socket, "create_connection", no_create_connection)
    monkeypatch.setattr(anyio, "connect_tcp", no_tcp)
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", no_tcp)
