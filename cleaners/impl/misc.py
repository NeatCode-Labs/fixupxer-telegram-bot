"""Lightweight cleaners loaded from shared `cleaners/data/rules-catalog.json`.

Unknown and functional parameters are preserved; only documented tracking keys are removed.
"""
from __future__ import annotations

from collections.abc import Sequence

from ..base import CleanerCategory, CleanerUtils, UrlCleaner
from ..catalog import ALL_PARAMETER_RULES, CatalogParameterRule


class _DomainBlocklistCleaner(UrlCleaner):
    """Match by domain set; remove any param in `tracking` unless in `preserve`; keep the rest."""

    def __init__(
        self,
        id: str,
        category: CleanerCategory,
        domains: Sequence[str],
        tracking: Sequence[str],
        preserve: Sequence[str] = (),
        *,
        remove_prefixes: Sequence[str] = (),
        include_subdomains: bool = True,
        ignore_key_case: bool = False,
    ) -> None:
        self.id = id
        self.category = category
        self._domains = tuple(d.lower() for d in domains)
        self._include_subdomains = include_subdomains
        self._ignore_key_case = ignore_key_case
        self._tracking = frozenset(self._norm(k) for k in tracking)
        self._remove_prefixes = tuple(self._norm(p) for p in remove_prefixes)
        self._preserve = frozenset(self._norm(k) for k in preserve)

    def _norm(self, key: str) -> str:
        return key.lower() if self._ignore_key_case else key

    def matches(self, url: str) -> bool:
        if self._include_subdomains:
            return CleanerUtils.host_matches(url, self._domains)
        return CleanerUtils.extract_host(url) in self._domains

    def preserves_query_key(self, url: str, key: str) -> bool:
        return self._norm(key) in self._preserve

    def clean(self, url: str) -> str:
        if not self.matches(url) or "?" not in url:
            return url
        tracking = self._tracking
        prefixes = self._remove_prefixes
        preserve = self._preserve

        def decide(key: str, pair: str) -> str | None:
            norm = self._norm(key)
            if norm in preserve:
                return pair
            if norm in tracking or any(norm.startswith(p) for p in prefixes):
                return None
            return pair

        return CleanerUtils.filter_query(url, decide)


def _from_catalog_rule(rule: CatalogParameterRule) -> _DomainBlocklistCleaner:
    return _DomainBlocklistCleaner(
        id=rule.id,
        category=CleanerCategory[rule.category],
        domains=rule.bot_domains,
        tracking=rule.remove_keys,
        preserve=rule.preserve_keys,
        remove_prefixes=rule.remove_prefixes,
        include_subdomains=rule.include_subdomains,
        ignore_key_case=rule.ignore_key_case,
    )


_CATALOG_CLEANERS: dict[str, _DomainBlocklistCleaner] = {
    rule.id: _from_catalog_rule(rule) for rule in ALL_PARAMETER_RULES
}

GuardianCleaner = _CATALOG_CLEANERS["guardian"]
NYTimesCleaner = _CATALOG_CLEANERS["nytimes"]
WikipediaCleaner = _CATALOG_CLEANERS["wikipedia"]
ThreadsCleaner = _CATALOG_CLEANERS["threads"]
TwitchCleaner = _CATALOG_CLEANERS["twitch"]
SpotifyCleaner = _CATALOG_CLEANERS["spotify"]
PinterestCleaner = _CATALOG_CLEANERS["pinterest"]
SnapchatCleaner = _CATALOG_CLEANERS["snapchat"]
WhatsAppCleaner = _CATALOG_CLEANERS["whatsapp"]
MediumCleaner = _CATALOG_CLEANERS["medium"]
BingCleaner = _CATALOG_CLEANERS["bing"]
DuckDuckGoCleaner = _CATALOG_CLEANERS["duckduckgo"]
GoogleStoreCleaner = _CATALOG_CLEANERS["google_store"]
EbayCleaner = _CATALOG_CLEANERS["ebay"]
NetflixCleaner = _CATALOG_CLEANERS["netflix"]
AliExpressCleaner = _CATALOG_CLEANERS["aliexpress"]
BilibiliCleaner = _CATALOG_CLEANERS["bilibili"]
DiscordCleaner = _CATALOG_CLEANERS["discord"]
TelegramWebCleaner = _CATALOG_CLEANERS["telegram_web"]
GitHubCleaner = _CATALOG_CLEANERS["github"]
StackOverflowCleaner = _CATALOG_CLEANERS["stackoverflow"]
ShopifyCleaner = _CATALOG_CLEANERS["shopify"]

ALL_MISC: tuple[_DomainBlocklistCleaner, ...] = tuple(_CATALOG_CLEANERS.values())
