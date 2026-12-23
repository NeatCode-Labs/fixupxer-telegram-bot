"""Loader for the shared declarative FixupXer rules catalog (`cleaners/data/rules-catalog.json`).

Canonical source lives in `FixupXer_app/catalog/rules-catalog.json` (MIT-licensed)
and is synchronized here via `FixupXer_app/scripts/Sync-RulesCatalog.ps1`.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

CATALOG_PATH = Path(__file__).resolve().parent / "data" / "rules-catalog.json"


@dataclass(frozen=True)
class CatalogParameterRule:
    id: str
    display_name: str
    category: str
    domains: tuple[str, ...]
    bot_extra_domains: tuple[str, ...]
    remove_keys: tuple[str, ...]
    remove_prefixes: tuple[str, ...]
    preserve_keys: tuple[str, ...]
    include_subdomains: bool
    ignore_key_case: bool

    @property
    def bot_domains(self) -> tuple[str, ...]:
        """Combined Android + bot-specific domains in deterministic order."""
        return tuple(dict.fromkeys((*self.domains, *self.bot_extra_domains)))


def _parse_rules(raw_rules: list[dict[str, Any]]) -> tuple[CatalogParameterRule, ...]:
    parsed: list[CatalogParameterRule] = []
    for item in raw_rules:
        parsed.append(
            CatalogParameterRule(
                id=str(item["id"]),
                display_name=str(item["displayName"]),
                category=str(item["category"]),
                domains=tuple(str(d) for d in item["domains"]),
                bot_extra_domains=tuple(str(d) for d in item.get("botExtraDomains", ())),
                remove_keys=tuple(str(k) for k in item["removeKeys"]),
                remove_prefixes=tuple(str(p) for p in item.get("removePrefixes", ())),
                preserve_keys=tuple(str(k) for k in item.get("preserveKeys", ())),
                include_subdomains=bool(item.get("includeSubdomains", True)),
                ignore_key_case=bool(item.get("ignoreKeyCase", False)),
            )
        )
    return tuple(parsed)


def load_catalog(path: Path = CATALOG_PATH) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schemaVersion") != 1:
        raise ValueError(f"Unsupported rules-catalog.json schemaVersion: {data.get('schemaVersion')}")
    return data


_RAW_CATALOG: dict[str, Any] = load_catalog()
_GENERAL = _RAW_CATALOG["generalTracking"]

GENERAL_TRACKING_PARAMS: frozenset[str] = frozenset(str(k) for k in _GENERAL["params"])
GENERAL_TRACKING_PREFIXES: tuple[str, ...] = tuple(str(p) for p in _GENERAL["prefixes"])
GENERAL_STRIP_FRAGMENT_PREFIXES: tuple[str, ...] = tuple(
    str(p) for p in _GENERAL["stripFragmentPrefixes"]
)

PLATFORM_PARAMETER_RULES: tuple[CatalogParameterRule, ...] = _parse_rules(
    _RAW_CATALOG["platformParameterRules"]
)
BOT_ONLY_PARAMETER_RULES: tuple[CatalogParameterRule, ...] = _parse_rules(
    _RAW_CATALOG["botOnlyParameterRules"]
)
ALL_PARAMETER_RULES: tuple[CatalogParameterRule, ...] = (
    PLATFORM_PARAMETER_RULES + BOT_ONLY_PARAMETER_RULES
)

_FRONTENDS = _RAW_CATALOG["frontends"]
RETIRED_UNSAFE_FRONTENDS: tuple[str, ...] = tuple(str(d) for d in _FRONTENDS["retiredUnsafe"])
X_EMBED_DEFAULT: str = str(_FRONTENDS["x"]["embedDefault"])
X_LEGACY_EMBED_DOMAINS: tuple[str, ...] = tuple(str(d) for d in _FRONTENDS["x"]["legacyEmbed"])
INSTAGRAM_PRIMARY_PROXIES: tuple[str, ...] = tuple(
    str(d) for d in _FRONTENDS["instagram"]["embedPrimary"]
)
INSTAGRAM_BACKUP_PROXIES: tuple[str, ...] = tuple(
    str(d) for d in _FRONTENDS["instagram"]["embedBackup"]
)
INSTAGRAM_DEFAULT_PROXIES: tuple[str, ...] = INSTAGRAM_PRIMARY_PROXIES + INSTAGRAM_BACKUP_PROXIES
INSTAGRAM_LEGACY_PROXIES: tuple[str, ...] = tuple(
    str(d) for d in _FRONTENDS["instagram"]["legacy"]
)
INSTAGRAM_HISTORICAL_HOSTS: tuple[str, ...] = (
    INSTAGRAM_LEGACY_PROXIES
    + tuple(str(d) for d in _FRONTENDS["instagram"].get("botHistorical", ()))
)
TIKTOK_PRIMARY_PROXIES: tuple[str, ...] = tuple(
    str(d) for d in _FRONTENDS["tiktok"]["embedPrimary"]
)
TIKTOK_BACKUP_PROXIES: tuple[str, ...] = tuple(
    str(d) for d in _FRONTENDS["tiktok"]["embedBackup"]
)
TIKTOK_PROXY_DOMAINS: tuple[str, ...] = TIKTOK_PRIMARY_PROXIES + TIKTOK_BACKUP_PROXIES
TIKTOK_LEGACY_PROXIES: tuple[str, ...] = tuple(str(d) for d in _FRONTENDS["tiktok"]["legacy"])
