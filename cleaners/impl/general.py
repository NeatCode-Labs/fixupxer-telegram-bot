"""General fallback cleaner — loaded from shared `cleaners/data/rules-catalog.json`.

Removes universal tracking parameters, tracking prefixes, and `#Echobox=` fragments
while preserving unknown parameters and domain-specific functional exceptions.
"""
from __future__ import annotations

from collections.abc import Callable

from ..base import CleanerCategory, CleanerUtils, UrlCleaner
from ..catalog import (
    GENERAL_STRIP_FRAGMENT_PREFIXES,
    GENERAL_TRACKING_PARAMS,
    GENERAL_TRACKING_PREFIXES,
)

_COMMON_TRACKING = GENERAL_TRACKING_PARAMS
_PREFIXES = GENERAL_TRACKING_PREFIXES
_STRIP_FRAGMENT_PREFIXES = GENERAL_STRIP_FRAGMENT_PREFIXES


class _GeneralCleaner(UrlCleaner):
    id = "general"
    category = CleanerCategory.GENERAL

    def matches(self, url: str) -> bool:
        return True  # opt-in everywhere; runs last per priority

    def clean(self, url: str) -> str:
        return self.clean_with_preserved(url, lambda key: False)

    def clean_with_preserved(self, url: str, preserve: Callable[[str], bool]) -> str:
        def decide(key: str, pair: str) -> str | None:
            if preserve(key):
                return pair
            lc = key.lower()
            if lc in _COMMON_TRACKING or any(lc.startswith(p) for p in _PREFIXES):
                return None
            return pair

        # Always run filter_query so it can fix `&-without-?` malformations.
        cleaned = CleanerUtils.filter_query(url, decide)
        # Strip `#Echobox=...` fragment suffix (Android GeneralTrackingCleaner parity).
        before_frag, marker, frag = cleaned.partition("#")
        if marker and any(frag.startswith(p) for p in _STRIP_FRAGMENT_PREFIXES):
            return before_frag
        return cleaned


GeneralTrackingCleaner = _GeneralCleaner()
