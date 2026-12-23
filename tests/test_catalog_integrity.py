"""Integrity and parity tests for the shared declarative rules catalog."""
from __future__ import annotations

from pathlib import Path

import pytest

import fixupxer_bot
from bot_runtime import config as bot_config
from cleaners import catalog as rules_catalog
from cleaners import deep_clean
from cleaners.impl.general import _COMMON_TRACKING, _PREFIXES, _STRIP_FRAGMENT_PREFIXES
from cleaners.impl.misc import ALL_MISC
from cleaners.registry import _DOMAIN_HINTS


def test_catalog_schema_and_runtime_wiring():
    raw = rules_catalog.load_catalog()
    assert raw["schemaVersion"] == 1
    assert raw["license"] == "MIT"

    # General tracking parity
    assert _COMMON_TRACKING == rules_catalog.GENERAL_TRACKING_PARAMS
    assert _PREFIXES == rules_catalog.GENERAL_TRACKING_PREFIXES
    assert _STRIP_FRAGMENT_PREFIXES == rules_catalog.GENERAL_STRIP_FRAGMENT_PREFIXES

    # Every catalog rule is registered in ALL_MISC and in CleanerRegistry domain hints
    misc_ids = [c.id for c in ALL_MISC]
    expected_ids = [r.id for r in rules_catalog.ALL_PARAMETER_RULES]
    assert misc_ids == expected_ids
    assert len(misc_ids) == len(set(misc_ids))
    for rule in rules_catalog.ALL_PARAMETER_RULES:
        assert rule.id in _DOMAIN_HINTS
        assert set(rule.remove_keys).isdisjoint(rule.preserve_keys)

    # Frontend roster wiring parity
    assert bot_config._RETIRED_PROXY_DOMAINS == rules_catalog.RETIRED_UNSAFE_FRONTENDS
    assert bot_config._TIKTOK_PROXY_DOMAINS == rules_catalog.TIKTOK_PROXY_DOMAINS
    assert bot_config._TIKTOK_LEGACY_PROXIES == rules_catalog.TIKTOK_LEGACY_PROXIES
    assert fixupxer_bot._DEFAULT_IG_PROXIES == rules_catalog.INSTAGRAM_DEFAULT_PROXIES
    assert fixupxer_bot._HISTORICAL_IG_HOSTS == rules_catalog.INSTAGRAM_HISTORICAL_HOSTS


@pytest.mark.parametrize(
    "raw_url, expected",
    [
        # The Guardian: exact host only, case-insensitive cmp, preserves INTCMP
        (
            "https://www.theguardian.com/world/2026/story?CMP=share_btn_url&INTCMP=keep",
            "https://www.theguardian.com/world/2026/story?INTCMP=keep",
        ),
        (
            "https://jobs.theguardian.com/job/123?cmp=keep_on_subdomain",
            "https://jobs.theguardian.com/job/123?cmp=keep_on_subdomain",
        ),
        # The New York Times: exact host only, strips smid, preserves smtyp
        (
            "https://www.nytimes.com/2026/article.html?smid=url-share&smtyp=cur",
            "https://www.nytimes.com/2026/article.html?smtyp=cur",
        ),
        (
            "https://cooking.nytimes.com/recipes/1?smid=keep_on_subdomain",
            "https://cooking.nytimes.com/recipes/1?smid=keep_on_subdomain",
        ),
        # Wikipedia: strips wprov on subdomains, preserves AT&T path
        (
            "https://en.wikipedia.org/wiki/FixupXer?wprov=sfti1&oldid=42",
            "https://en.wikipedia.org/wiki/FixupXer?oldid=42",
        ),
        # Threads: strips igshid and xmt on threads.net and threads.com
        (
            "https://www.threads.com/@user/post/ABC?xmt=AQG&igshid=xyz&keep=1",
            "https://www.threads.com/@user/post/ABC?keep=1",
        ),
        # Google Store: strips hl and selections
        (
            "https://store.google.com/product/pixel?hl=en-US&selections=abc&sku=1",
            "https://store.google.com/product/pixel?sku=1",
        ),
        # Bilibili: strips vd_source/seid/share_source/copy_link, preserves from/p
        (
            "https://www.bilibili.com/video/BV1xx?vd_source=abc&seid=1&p=2&from=search",
            "https://www.bilibili.com/video/BV1xx?p=2&from=search",
        ),
    ],
)
def test_synced_android_catalog_rules_work_in_bot(raw_url: str, expected: str):
    assert deep_clean(raw_url) == expected


def test_catalog_matches_android_sibling_when_present():
    sibling = Path(__file__).resolve().parents[2] / "FixupXer_app" / "catalog" / "rules-catalog.json"
    if not sibling.is_file():
        pytest.skip("Sibling FixupXer_app repo not present in standalone clone")
    assert rules_catalog.CATALOG_PATH.read_bytes() == sibling.read_bytes()
