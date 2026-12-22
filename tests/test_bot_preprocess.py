"""BOT-05 conservative preprocess regressions for `&` in paths without `?`."""
from __future__ import annotations

import asyncio

import pytest

import cleaners as cleaner_engine
import fixupxer_bot as bot
from cleaners.base import CleanerUtils


@pytest.mark.parametrize("url", [
    "https://en.wikipedia.org/wiki/AT&T",
    "https://example.com/catalog/a&b=c",
    "https://example.com/H&M/shirt",
    "https://example.com/R&D/page&x=1",
    "https://example.com/R&D/page&utm_source=1",
    "https://example.com/page%26utm_source=1",
    "https://example.com/image.jpg&itok=abc123",
    "https://example.com/page#frag&utm_source=1",
    "https://example.com/a&utm_source=x#tab?view=1",
    "https://example.com/page&utm_source=foo/bar",
    "https://example.com/page&flagonly&utm_source=1",
])
def test_legitimate_ampersand_paths_are_untouched(url):
    assert CleanerUtils.preprocess(url) == url
    assert cleaner_engine.deep_clean(url) == url
    # Must not trigger a bot repost when nothing changed.
    assert asyncio.run(bot.convert_supported_url(url)) == (None, None, None)


@pytest.mark.parametrize("url,expected", [
    (
        "https://example.com&utm_source=test&utm_campaign=promo",
        "https://example.com",
    ),
    (
        "https://example.com/page&important=keep&utm_source=remove",
        "https://example.com/page?important=keep",
    ),
    (
        "https://example.com/article&fbclid=12345#section",
        "https://example.com/article#section",
    ),
    (
        "https://www.instagram.com/p/ABC/&igsh=track123",
        "https://www.instagram.com/p/ABC/",
    ),
])
def test_malformed_tracking_ampersand_without_question_mark_is_fixed(url, expected):
    assert cleaner_engine.deep_clean(url) == expected
