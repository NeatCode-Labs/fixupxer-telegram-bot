"""Tests for BOT-02: redirect fallback locking, resource identity and TikTok prefixes."""
import asyncio

import httpx
import pytest

import fixupxer_bot as bot


def _run(coro):
    return asyncio.run(coro)


def _html_stream(content: str = "https://cdn.example/img.jpg") -> httpx.ByteStream:
    return httpx.ByteStream(f'<meta property="og:image" content="{content}">'.encode())


# ---- HTML destination & resource identity checks (proxy + origin) -----------

def test_phishing_redirect_is_rejected_and_does_not_open_positive_health(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "proxy.example":
            return httpx.Response(302, headers={"Location": "https://evil.example/adware"})
        return httpx.Response(200, headers={"Content-Type": "text/html"}, stream=_html_stream())

    async def _go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            return await bot._IG_HEALTH.probe("proxy.example", "/reel/ABC/")

    passed, og, _ = _run(_go())
    assert passed is False
    assert og is None
    assert bot._IG_HEALTH.event_counts_1h("proxy.example") == (0, 1)


def test_login_wall_redirect_on_origin_is_rejected(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "proxy.example":
            return httpx.Response(
                302, headers={"Location": "https://www.instagram.com/accounts/login/?next=%2Freel%2FABC%2F"},
            )
        return httpx.Response(200, headers={"Content-Type": "text/html"}, stream=_html_stream())

    async def _go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            return await bot._IG_HEALTH.probe("proxy.example", "/reel/ABC/")

    passed, _, _ = _run(_go())
    assert passed is False
    assert bot._IG_HEALTH.event_counts_1h("proxy.example") == (0, 1)


def test_same_proxy_redirect_to_different_reel_is_rejected(monkeypatch) -> None:
    """R2-02: served_by_proxy alone must not accept a redirect from Reel ABC to Reel XYZ."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/reel/ABC/":
            return httpx.Response(302, headers={"Location": "/reel/XYZ/"})
        return httpx.Response(200, headers={"Content-Type": "text/html"}, stream=_html_stream())

    async def _go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            return await bot._IG_HEALTH.probe("proxy.example", "/reel/ABC/")

    passed, _, _ = _run(_go())
    assert passed is False
    assert bot._IG_HEALTH.event_counts_1h("proxy.example") == (0, 1)


def test_origin_redirect_to_profile_instead_of_reel_is_rejected(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "proxy.example":
            return httpx.Response(302, headers={"Location": "https://www.instagram.com/alice/"})
        return httpx.Response(200, headers={"Content-Type": "text/html"}, stream=_html_stream())

    async def _go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            return await bot._IG_HEALTH.probe("proxy.example", "/reel/ABC/")

    passed, _, _ = _run(_go())
    assert passed is False
    assert bot._IG_HEALTH.event_counts_1h("proxy.example") == (0, 1)


def test_instagram_username_prefixed_permalink_identity_matches_and_share_prefix_works(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/alice/reel/ABC/":
            return httpx.Response(302, headers={"Location": "https://www.instagram.com/reel/ABC/"})
        if request.url.path == "/share/reel/tok123/":
            return httpx.Response(302, headers={"Location": "https://proxy.example/reel/REAL99/"})
        return httpx.Response(200, headers={"Content-Type": "text/html"}, stream=_html_stream())

    async def _go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            r1 = await bot._IG_HEALTH.probe("proxy.example", "/alice/reel/ABC/")
            r2 = await bot._IG_HEALTH.probe("proxy.example", "/share/reel/tok123/")
            return r1, r2

    r1, r2 = _run(_go())
    assert r1[0] is True
    assert r2[0] is True


def test_negative_cache_expires_quickly_without_600s_lockout(monkeypatch) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(302, headers={"Location": "https://evil.example/phish"})
        return httpx.Response(200, headers={"Content-Type": "text/html"}, stream=_html_stream())

    now = [1000.0]
    monkeypatch.setattr(bot.time, "monotonic", lambda: now[0])

    async def _go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            monkeypatch.setattr(bot, "_probe_http_client", client)
            p1, _, _ = await bot._IG_HEALTH.probe("proxy.example", "/reel/ABC/")
            now[0] += bot._NEGATIVE_CACHE_TTL_SECONDS + 1.0
            p2, _, _ = await bot._IG_HEALTH.probe("proxy.example", "/reel/ABC/")
            return p1, p2

    p1, p2 = _run(_go())
    assert p1 is False
    assert p2 is True
    assert calls == 3  # 1st probe (redirect + evil), 2nd probe after negative TTL (200 ok)


# ---- Fallback returns (clean_original, None) so clean URLs are skipped ------

def test_ig_fallback_skips_already_clean_url_and_cleans_dirty_without_duplicate(monkeypatch) -> None:
    async def fake_probe(proxy, path):
        # Simulate origin redirect with injected tracking params on final_url.
        return True, "og", f"https://www.instagram.com{path}?igsh=injected"

    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_ig_probe", fake_probe)

    # Already clean input: fallback must NOT delete original / repost identical link.
    clean_res = _run(bot.convert_supported_url("https://www.instagram.com/reel/ABC/"))
    assert clean_res == (None, None, None)

    # Dirty input: cleaned original published with clean_url=None (2-link layout, no injected tracking).
    dirty_res = _run(bot.convert_supported_url("https://www.instagram.com/reel/ABC/?igsh=spam"))
    assert dirty_res == (bot.PLATFORM_INSTAGRAM, "https://www.instagram.com/reel/ABC/", None)


def test_ig_fallback_rejects_third_party_final_url_even_when_probe_mocked(monkeypatch) -> None:
    async def fake_probe(proxy, path):
        return True, "og", "https://adware.evil/landing"

    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_ig_probe", fake_probe)

    platform, fixed, clean = _run(
        bot.convert_supported_url("https://www.instagram.com/reel/ABC/?igsh=spam")
    )
    assert platform == bot.PLATFORM_INSTAGRAM
    assert fixed is None
    assert clean == "https://www.instagram.com/reel/ABC/"


# ---- TikTok prefix allowlist (probe + retry) --------------------------------

def test_tiktok_unknown_subdomain_never_probes_and_has_no_retry_targets(monkeypatch) -> None:
    probed = []

    async def spy_probe(proxy, path, host=None):
        probed.append((proxy, path, host))
        return True, "og", f"https://{host}{path}"

    monkeypatch.setattr(bot, "TIKTOK_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "_tt_probe", spy_probe)

    # Dirty unknown subdomain: tracking cleaned only, zero outbound probes.
    res = _run(bot.convert_supported_url("https://evil.tiktok.com/@u/video/123?utm_source=x"))
    assert res == (bot.PLATFORM_TIKTOK, "https://evil.tiktok.com/@u/video/123", None)
    assert probed == []

    # Already-clean unknown subdomain: skipped silently.
    assert _run(bot.convert_supported_url("https://evil.tiktok.com/@u/video/123")) == (None, None, None)
    assert probed == []

    # Retry targets must enforce the same allowlist on both tiktok.com and proxy hosts.
    assert bot._retry_proxy_targets(bot.PLATFORM_TIKTOK, "https://evil.tiktok.com/@u/video/123") == ()
    assert bot._retry_proxy_targets(bot.PLATFORM_TIKTOK, "https://evil.tnktok.com/@u/video/123") == ()


@pytest.mark.parametrize("url,expected_prefix", [
    ("https://vm.tiktok.com/ZMabc/", "vm."),
    ("https://vt.tiktok.com/ZTabc/", "vt."),
    ("https://vm.tnktok.com/ZMabc/", "vm."),
    ("https://www.tiktok.com/@u/video/123", "www."),
    ("https://m.tiktok.com/@u/video/123", "m."),
    ("https://tiktok.com/@u/video/123", ""),
])
def test_tiktok_allowed_prefixes_preserved_in_retry_targets(url: str, expected_prefix: str) -> None:
    targets = bot._retry_proxy_targets(bot.PLATFORM_TIKTOK, url)
    assert targets == tuple(expected_prefix + p for p in bot.TIKTOK_PROXY_ORDER)
