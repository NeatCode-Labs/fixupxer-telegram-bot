"""Path-scoped canonical cleanup tests for first-party X/Twitter posts."""
from __future__ import annotations

import pytest

from cleaners import deep_clean
from cleaners.impl.twitter import TwitterCleaner


@pytest.mark.parametrize("host", [
    "x.com", "www.x.com", "mobile.x.com", "m.x.com",
    "twitter.com", "www.twitter.com", "mobile.twitter.com", "m.twitter.com",
])
@pytest.mark.parametrize("path", [
    "/alice_1/status/123",
    "/alice_1/status/123/",
    "/i/web/status/123",
    "/alice_1/status/123/photo/2",
    "/alice_1/status/123/photo/2/",
    "/alice_1/status/123/video/1",
    "/i/web/status/123/photo/2",
    "/i/web/status/123/video/1",
])
def test_complete_first_party_post_paths_drop_rotating_query_and_fragment(host: str, path: str) -> None:
    base = f"https://{host}{path}"
    dirty = f"{base}?a=opaque&s=19&future_random_key=value&enc%6Fded=other#share"
    assert TwitterCleaner.clean(dirty) == base
    assert TwitterCleaner.clean(base) == base
    assert deep_clean(dirty) == base


def test_complete_first_party_post_path_retains_existing_functional_allowlist() -> None:
    base = "https://x.com/alice/status/123/photo/2"
    functional = (
        "lang=hr&theme=dark&display=compact&tz=Europe%2FZagreb"
        "&include_profile_interstitial_type=1&include_blocking=1&include_blocked_by=1"
        "&include_followed_by=1&include_want_retweets=1&include_mute_edge=1&include_can_dm=1"
    )
    dirty = f"{base}?a=opaque&{functional}&s=19#share-state"
    assert TwitterCleaner.clean(dirty) == f"{base}?{functional}"


@pytest.mark.parametrize("path", [
    "/search",
    "/intent/tweet",
    "/home",
    "/alice",
    "/alice/status",
    "/alice/status/0",
    "/alice/status/0123",
    "/alice/status/not-an-id",
    "/alice/status/%31%32%33",
    "/alice/status/123/likes",
    "/alice/status/123/embed",
    "/alice/status/123/photo/0",
    "/alice/status/123/video/not-an-index",
    "/alice/status/123/../456",
    "/alice/../status/123",
    "/alice%2Fbob/status/123",
    "/alice.with.dot/status/123",
    "/sixteen_charname/status/123",
    "/i/web/status/123/extra",
    "/alice/STATUS/123",
])
def test_special_incomplete_and_ambiguous_paths_keep_unknown_parameters(path: str) -> None:
    url = f"https://x.com{path}?future=keep&s=19#state"
    assert TwitterCleaner.clean(url) == f"https://x.com{path}?future=keep#state"


def test_x_search_query_stays_functional_on_selective_fallback() -> None:
    url = "https://x.com/search?q=kotlin&future=keep&s=19#state"
    expected = "https://x.com/search?q=kotlin&future=keep#state"
    assert TwitterCleaner.clean(url) == expected
    assert deep_clean(url) == expected


@pytest.mark.parametrize("origin", [
    "https://fixupx.com",
    "https://xcancel.com",
    "https://farside.link/nitter",
    "https://other.x.com",
    "https://x.com.example.org",
    "https://notx.com",
    "https://example.org",
    "https://user@x.com",
    "https://x.com:8443",
    "https://x.com:",
    "https://x.com.",
    "ftp://x.com",
])
def test_proxies_lookalikes_and_unexpected_authorities_keep_unknown_options(origin: str) -> None:
    url = f"{origin}/alice/status/123?future=keep&s=19#state"
    assert TwitterCleaner.clean(url) == f"{origin}/alice/status/123?future=keep#state"


def test_fxtwitter_and_vxtwitter_posts_canonicalize_with_fragment_and_horizon_parity() -> None:
    assert TwitterCleaner.clean(
        "https://fxtwitter.com/alice/status/123?horizon=1&lang=en&s=19&opaque=drop#media"
    ) == "https://fxtwitter.com/alice/status/123?horizon=1&lang=en#media"
    assert TwitterCleaner.clean(
        "https://vxtwitter.com/alice/status/123?horizon=1&lang=en&s=19&opaque=drop#media"
    ) == "https://vxtwitter.com/alice/status/123?lang=en#media"
    # Numeric default ports with leading zeros match Android TwitterCleaner.kt parity.
    assert TwitterCleaner.clean(
        "https://fxtwitter.com:0443/alice/status/123?horizon=1&opaque=drop#media"
    ) == "https://fxtwitter.com:0443/alice/status/123?horizon=1#media"
    assert TwitterCleaner.clean(
        "https://vxtwitter.com:0443/alice/status/123?lang=en&opaque=drop#media"
    ) == "https://vxtwitter.com:0443/alice/status/123?lang=en#media"
    assert TwitterCleaner.clean(
        "https://x.com:0443/alice/status/123?lang=en&opaque=drop"
    ) == "https://x.com:0443/alice/status/123?lang=en"
    # Special routes on fxtwitter/vxtwitter still use selective cleanup.
    assert TwitterCleaner.clean(
        "https://fxtwitter.com/search?q=kotlin&future=keep&s=19#state"
    ) == "https://fxtwitter.com/search?q=kotlin&future=keep#state"


@pytest.mark.parametrize("url", [
    "https://xcancel.com/alice/status/123?future=keep&s=19#state",
    "https://farside.link/nitter/alice/status/123?future=keep&s=19#state",
    "https://x.com.example.org/alice/status/123?future=keep&s=19#state",
    "https://notx.com/alice/status/123?future=keep&s=19#state",
    "https://example.org/alice/status/123?future=keep&s=19#state",
])
def test_unrecognized_hosts_do_not_receive_twitter_specific_cleanup(url: str) -> None:
    assert deep_clean(url) == url


@pytest.mark.parametrize("url", [
    "https://x.com/alice/status/123?future=%ZZ",
    "https://x.com/alice/status/123#bad%ZZ",
])
def test_malformed_encoded_permalinks_fall_back_without_canonicalizing(url: str) -> None:
    assert TwitterCleaner.clean(url) == url


def test_non_default_port_and_user_information_are_not_canonicalized() -> None:
    for url in (
        "https://x.com:444/alice/status/123?future=keep#state",
        "https://user@x.com/alice/status/123?future=keep#state",
    ):
        assert TwitterCleaner.clean(url) == url


def test_default_ports_are_accepted_for_first_party_permalinks() -> None:
    for origin in ("http://x.com", "http://x.com:80", "https://x.com:443"):
        base = f"{origin}/alice/status/123"
        assert TwitterCleaner.clean(f"{base}?future=share#state") == base
