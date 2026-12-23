"""Per-platform proxy embed health caching, circuit breakers, and probe orchestration."""

from __future__ import annotations

import asyncio
import collections
import logging
import time
import urllib.parse
from dataclasses import dataclass

logger = logging.getLogger("fixupxer_bot")


class ProbeKind:
    """Structured classification of a single proxy embed probe outcome."""

    VERIFIED_VIDEO = "verified_video"
    IMAGE_ONLY = "image_only"
    INVALID_VIDEO = "invalid_video"
    ORIGIN_REDIRECT = "origin_redirect"
    NOT_FOUND = "not_found"
    NO_OG = "no_og"
    HARD_FAIL = "hard_fail"
    SKIPPED = "skipped"


# Embedding quality ranks (higher is better; <= 0 is not a usable proxy embed).
EMBED_RANK_VERIFIED_VIDEO = 3
EMBED_RANK_IMAGE_ONLY = 2
EMBED_RANK_IMAGE_DEGRADED = 1
EMBED_RANK_ORIGIN_REDIRECT = 0
EMBED_RANK_UNKNOWN = -1


@dataclass(frozen=True)
class ProbeResult:
    """Structured outcome of an embed probe for quality ranking and circuit health."""

    kind: str
    reason: str = ""
    media_url: str | None = None
    final_url: str | None = None
    degraded_marker: bool = False
    served_by_proxy: bool = False

    @property
    def passed(self) -> bool:
        """Backward-compatible boolean for legacy 3-tuple probe() callers."""
        return self.kind in (
            ProbeKind.VERIFIED_VIDEO,
            ProbeKind.IMAGE_ONLY,
            ProbeKind.ORIGIN_REDIRECT,
        )

    @property
    def is_usable_embed(self) -> bool:
        """True when the proxy itself served a valid video or clean image embed."""
        return (
            self.kind in (ProbeKind.VERIFIED_VIDEO, ProbeKind.IMAGE_ONLY)
            and self.served_by_proxy
        )

    @property
    def embed_rank(self) -> int:
        if self.kind == ProbeKind.VERIFIED_VIDEO and self.served_by_proxy:
            return EMBED_RANK_VERIFIED_VIDEO
        if self.kind == ProbeKind.IMAGE_ONLY and self.served_by_proxy:
            return EMBED_RANK_IMAGE_DEGRADED if self.degraded_marker else EMBED_RANK_IMAGE_ONLY
        if self.kind == ProbeKind.ORIGIN_REDIRECT:
            return EMBED_RANK_ORIGIN_REDIRECT
        return EMBED_RANK_UNKNOWN

    def as_legacy_tuple(self) -> tuple[bool, str | None, str | None]:
        return self.passed, self.media_url, self.final_url


class ProxyHealthChecker:
    """Embed-health state for one platform's proxy roster.

    Bundles the probe result cache (TTL), per-proxy two-threshold circuit
    breakers (distinct-path user burst + consecutive background canary failures),
    a 1h ok/degraded/fail event log, and thundering-herd dedup.
    """

    def __init__(self, name: str, ttl_seconds: int, *, runtime) -> None:
        self._name = name
        self._rt = runtime
        if runtime._cachetools is not None:
            self._url_health = runtime._cachetools.TTLCache(maxsize=2000, ttl=ttl_seconds)
            self._probe_results = runtime._cachetools.TTLCache(maxsize=2000, ttl=ttl_seconds)
        else:
            self._url_health = {}
            self._probe_results = {}
        self._neg_expires = runtime._FallbackTTLDict(
            maxsize=2000, ttl=runtime._NEGATIVE_CACHE_TTL_SECONDS,
        )
        self._circuit: dict[str, dict] = {}
        self._inflight: dict[tuple[str, str], asyncio.Event] = {}
        self._events: dict[str, collections.deque] = {}
        self._synthetic_fail_seq: int = 0

    # ---- circuit breaker ----

    def circuit_get(self, proxy: str) -> dict:
        return self._circuit.setdefault(
            proxy,
            {
                "state": "closed",
                "opened_ts": 0.0,
                "fails": [],
                "fail_paths": {},
                "bg_consecutive_fails": 0,
                "probe_in_flight": False,
                "last_transition_ts": 0.0,
                "last_fail_start_ts": 0.0,
                "last_ok_start_ts": 0.0,
                "last_bg_fail_start_ts": 0.0,
                "last_bg_ok_start_ts": 0.0,
            },
        )

    def circuit_record_fail(
        self,
        proxy: str,
        *,
        start_ts: float | None = None,
        is_half_open: bool = False,
        path_key: str | None = None,
    ) -> None:
        """Record an infrastructure proxy failure; immediately re-open on half-open failure.

        User-traffic failures are deduplicated by ``path_key`` inside the 60s window
        so repeated shares of one failing URL cannot open a healthy proxy's breaker.
        """
        rt = self._rt
        now = rt._monotonic()
        eff_start = now if start_ts is None else start_ts
        c = self.circuit_get(proxy)
        if c["state"] == "half_open" and not is_half_open and start_ts is not None:
            return
        if start_ts is not None and start_ts < max(c["last_transition_ts"], c["last_ok_start_ts"]):
            return
        if is_half_open:
            if c["state"] != "half_open":
                return
            if start_ts is not None and c["last_transition_ts"] != start_ts:
                return
        if is_half_open or c["state"] == "half_open":
            c["state"] = "open"
            c["opened_ts"] = now
            c["fails"] = []
            c["fail_paths"] = {}
            c["probe_in_flight"] = False
            c["last_transition_ts"] = now
            c["last_fail_start_ts"] = max(c["last_fail_start_ts"], eff_start)
            logger.warning(
                "%s proxy %s circuit RE-OPENED (half-open probe failed)",
                self._name, proxy,
            )
            return

        fail_paths: dict[str, float] = {
            k: ts for k, ts in c.get("fail_paths", {}).items()
            if now - ts <= rt._IG_CIRCUIT_FAIL_WINDOW
        }
        if path_key is None:
            self._synthetic_fail_seq += 1
            dedup_key = f"__direct_{self._synthetic_fail_seq}"
        else:
            dedup_key = path_key
        fail_paths[dedup_key] = now
        c["fail_paths"] = fail_paths
        c["fails"] = sorted(fail_paths.values())
        c["last_fail_start_ts"] = max(c["last_fail_start_ts"], eff_start)
        if len(c["fails"]) >= rt._IG_CIRCUIT_FAIL_THRESHOLD and c["state"] != "open":
            c["state"] = "open"
            c["opened_ts"] = now
            c["fails"] = []
            c["fail_paths"] = {}
            c["probe_in_flight"] = False
            c["last_transition_ts"] = now
            logger.warning(
                "%s proxy %s circuit OPEN (>=%d distinct-path fails in %ds)",
                self._name, proxy, rt._IG_CIRCUIT_FAIL_THRESHOLD, rt._IG_CIRCUIT_FAIL_WINDOW,
            )

    def circuit_record_ok(
        self,
        proxy: str,
        *,
        start_ts: float | None = None,
        is_half_open: bool = False,
        source: str = "user",
    ) -> None:
        now = self._rt._monotonic()
        eff_start = now if start_ts is None else start_ts
        c = self.circuit_get(proxy)
        state = c["state"]
        if state == "open":
            return
        if is_half_open and c["state"] != "half_open":
            return
        if state == "half_open":
            if not is_half_open and start_ts is not None:
                return
            if start_ts is not None and start_ts < c["last_transition_ts"]:
                return
            logger.info("%s proxy %s circuit CLOSED (recovered)", self._name, proxy)
            c["last_transition_ts"] = now
            c["state"] = "closed"
            c["opened_ts"] = 0.0
            c["fails"] = []
            c["fail_paths"] = {}
            c["bg_consecutive_fails"] = 0
            c["probe_in_flight"] = False
            c["last_ok_start_ts"] = max(c["last_ok_start_ts"], eff_start)
            c["last_fail_start_ts"] = 0.0
            c["last_bg_ok_start_ts"] = max(c.get("last_bg_ok_start_ts", 0.0), eff_start)
            c["last_bg_fail_start_ts"] = 0.0
            return

        if source == "canary":
            if start_ts is not None:
                if start_ts < c["last_transition_ts"]:
                    return
                bg_fail_ts = c.get("last_bg_fail_start_ts", 0.0)
                if bg_fail_ts > 0.0 and start_ts <= bg_fail_ts:
                    return
            c["bg_consecutive_fails"] = 0
            c["last_bg_ok_start_ts"] = max(c.get("last_bg_ok_start_ts", 0.0), eff_start)
            c["last_bg_fail_start_ts"] = 0.0
            return

        if start_ts is not None:
            if start_ts < c["last_transition_ts"]:
                return
            if c["last_fail_start_ts"] > 0.0 and start_ts <= c["last_fail_start_ts"]:
                return
        c["state"] = "closed"
        c["opened_ts"] = 0.0
        c["fails"] = []
        c["fail_paths"] = {}
        c["probe_in_flight"] = False
        c["last_ok_start_ts"] = max(c["last_ok_start_ts"], eff_start)
        c["last_fail_start_ts"] = 0.0

    def circuit_record_bg_fail(
        self, proxy: str, *, start_ts: float | None = None, is_half_open: bool = False,
    ) -> None:
        """Record a conclusive background canary failure (opens after 3 consecutive)."""
        rt = self._rt
        now = rt._monotonic()
        eff_start = now if start_ts is None else start_ts
        c = self.circuit_get(proxy)
        if c["state"] == "half_open" and not is_half_open and start_ts is not None:
            return
        if start_ts is not None and start_ts < max(
            c["last_transition_ts"], c.get("last_bg_ok_start_ts", 0.0),
        ):
            return
        if is_half_open:
            if c["state"] != "half_open":
                return
            if start_ts is not None and c["last_transition_ts"] != start_ts:
                return
        if is_half_open or c["state"] == "half_open":
            c["state"] = "open"
            c["opened_ts"] = now
            c["fails"] = []
            c["fail_paths"] = {}
            c["bg_consecutive_fails"] = 0
            c["probe_in_flight"] = False
            c["last_transition_ts"] = now
            c["last_bg_fail_start_ts"] = max(c.get("last_bg_fail_start_ts", 0.0), eff_start)
            logger.warning(
                "%s proxy %s circuit RE-OPENED (half-open background probe failed)",
                self._name, proxy,
            )
            return
        if c["state"] == "open":
            return
        c["bg_consecutive_fails"] = int(c.get("bg_consecutive_fails", 0)) + 1
        c["last_bg_fail_start_ts"] = max(c.get("last_bg_fail_start_ts", 0.0), eff_start)
        threshold = getattr(rt, "_IG_BG_CIRCUIT_FAIL_THRESHOLD", 3)
        if c["bg_consecutive_fails"] >= threshold:
            c["state"] = "open"
            c["opened_ts"] = now
            c["fails"] = []
            c["fail_paths"] = {}
            c["bg_consecutive_fails"] = 0
            c["probe_in_flight"] = False
            c["last_transition_ts"] = now
            logger.warning(
                "%s proxy %s circuit OPEN (%d consecutive background probe failures)",
                self._name, proxy, threshold,
            )

    def circuit_should_skip(self, proxy: str) -> bool:
        """Read-only check whether the proxy is ineligible right now."""
        rt = self._rt
        c = self.circuit_get(proxy)
        state = c["state"]
        if state == "closed":
            return False
        if state == "half_open":
            return bool(c["probe_in_flight"])
        if c["probe_in_flight"]:
            return True
        return rt._monotonic() - c["opened_ts"] < rt._IG_CIRCUIT_OPEN_SECONDS

    def _try_begin_probe(self, proxy: str) -> tuple[bool, bool, float]:
        """Acquire probe eligibility and exclusive half-open ownership if due."""
        rt = self._rt
        now = rt._monotonic()
        c = self.circuit_get(proxy)
        state = c["state"]
        if state == "closed":
            return True, False, now
        if state == "open":
            if now - c["opened_ts"] >= rt._IG_CIRCUIT_OPEN_SECONDS and not c["probe_in_flight"]:
                c["state"] = "half_open"
                c["probe_in_flight"] = True
                c["last_transition_ts"] = now
                return True, True, now
            return False, False, now
        if not c["probe_in_flight"]:
            c["probe_in_flight"] = True
            c["last_transition_ts"] = now
            return True, True, now
        return False, False, now

    # ---- event log ----

    def record_event(self, proxy: str, evt: str) -> None:
        now = time.time()
        dq = self._events.setdefault(proxy, collections.deque(maxlen=2000))
        dq.append((now, evt))
        while dq and now - dq[0][0] > 3600:
            dq.popleft()

    def event_counts_detailed_1h(self, proxy: str) -> tuple[int, int, int]:
        """Return (ok, degraded, fail) counts over the past hour."""
        now = time.time()
        dq = self._events.get(proxy)
        if not dq:
            return 0, 0, 0
        ok = degraded = fail = 0
        for ts, evt in dq:
            if now - ts > 3600:
                continue
            if evt == "ok":
                ok += 1
            elif evt == "degraded":
                degraded += 1
            else:
                fail += 1
        return ok, degraded, fail

    def event_counts_1h(self, proxy: str) -> tuple[int, int]:
        """Backward-compatible (ok, fail) counts over the past hour."""
        ok, _degraded, fail = self.event_counts_detailed_1h(proxy)
        return ok, fail

    # ---- probe cache ----

    def _cache_get(self, cache_key: tuple[str, str]) -> dict | None:
        if self._rt._cachetools is None:
            return None
        entry = self._url_health.get(cache_key)
        if entry is None:
            self._neg_expires.pop(cache_key, None)
            self._probe_results.pop(cache_key, None)
            return None
        stored = self._probe_results.get(cache_key)
        is_positive = stored.is_usable_embed if stored is not None else bool(entry.get("passed"))
        if not is_positive and cache_key not in self._neg_expires:
            self._url_health.pop(cache_key, None)
            self._probe_results.pop(cache_key, None)
            return None
        return entry

    def _cache_get_result(self, cache_key: tuple[str, str]) -> ProbeResult | None:
        entry = self._cache_get(cache_key)
        if entry is None:
            return None
        stored = self._probe_results.get(cache_key)
        if stored is not None:
            return stored
        # Legacy test populated _url_health directly via _cache_set().
        if entry.get("passed"):
            return ProbeResult(
                kind=ProbeKind.IMAGE_ONLY,
                reason="legacy_cache",
                media_url=entry.get("og_url"),
                final_url=entry.get("final_url"),
                served_by_proxy=True,
            )
        return ProbeResult(
            kind=ProbeKind.HARD_FAIL,
            reason="legacy_cache",
            media_url=None,
            final_url=entry.get("final_url"),
        )

    def _cache_set(
        self,
        cache_key: tuple[str, str],
        passed: bool,
        og_url: str | None,
        final_url: str | None,
        *,
        result: ProbeResult | None = None,
    ) -> None:
        if self._rt._cachetools is None:
            return
        self._url_health[cache_key] = {
            "passed": passed,
            "og_url": og_url,
            "final_url": final_url,
        }
        if result is not None:
            self._probe_results[cache_key] = result
        else:
            self._probe_results.pop(cache_key, None)
        is_positive = (
            result.is_usable_embed if result is not None else passed
        )
        if is_positive:
            self._neg_expires.pop(cache_key, None)
        else:
            self._neg_expires[cache_key] = True

    # ---- probe ----

    async def probe(
        self, proxy: str, path: str, host: str | None = None, *, bypass_cache: bool = False,
    ) -> tuple[bool, str | None, str | None]:
        """Legacy 3-tuple probe interface returning (passed, og_url, final_url)."""
        res = await self.probe_detailed(proxy, path, host=host, bypass_cache=bypass_cache)
        return res.as_legacy_tuple()

    async def probe_detailed(
        self,
        proxy: str,
        path: str,
        host: str | None = None,
        *,
        bypass_cache: bool = False,
        timeout: float | None = None,
    ) -> ProbeResult:
        """Probe a proxy for embed availability and media quality at ``path``."""
        res, _half_open, _start_ts = await self._probe_core(
            proxy, path, host=host, bypass_cache=bypass_cache, is_canary=False, timeout=timeout,
        )
        return res

    async def probe_canary(
        self,
        proxy: str,
        path: str,
        host: str | None = None,
        *,
        timeout: float | None = None,
    ) -> tuple[ProbeResult, bool, float]:
        """Run an uncached background canary probe without mutating circuit immediately."""
        return await self._probe_core(
            proxy, path, host=host, bypass_cache=True, is_canary=True, timeout=timeout,
        )

    def _revert_owned_half_open(self, proxy: str, start_ts: float) -> None:
        """Revert half_open -> open without bumping cooldown iff this probe still owns it."""
        c = self.circuit_get(proxy)
        if c["state"] == "half_open" and c["last_transition_ts"] == start_ts:
            c["state"] = "open"
            c["probe_in_flight"] = False

    def release_canary_probes(
        self, results: dict[str, tuple[ProbeResult, bool, float]],
    ) -> None:
        """Guarantee any unfinished canary half_open ownership is released cleanly."""
        for proxy, (_res, is_half_open, start_ts) in results.items():
            if is_half_open:
                self._revert_owned_half_open(proxy, start_ts)

    def record_canary_cycle(
        self,
        results: dict[str, tuple[ProbeResult, bool, float]],
        *,
        video_canary: bool = False,
    ) -> bool:
        """Apply one complete background canary cycle atomically.

        Returns True when the cycle was conclusive (at least one proxy served
        a usable embed), or False when inconclusive (no proxy succeeded, e.g.
        deleted canary or local network outage — no proxy is punished).
        """
        conclusive = any(
            res.is_usable_embed for res, _ho, _ts in results.values()
        )
        if not conclusive:
            self.release_canary_probes(results)
            return False

        for proxy, (res, is_half_open, start_ts) in results.items():
            if res.kind == ProbeKind.SKIPPED:
                continue
            if res.kind == ProbeKind.VERIFIED_VIDEO and res.served_by_proxy:
                self.circuit_record_ok(
                    proxy, start_ts=start_ts, is_half_open=is_half_open, source="canary",
                )
                self.record_event(proxy, "ok")
            elif res.kind == ProbeKind.IMAGE_ONLY and res.served_by_proxy:
                if video_canary:
                    self.circuit_record_ok(
                        proxy, start_ts=start_ts, is_half_open=is_half_open, source="canary",
                    )
                    self.record_event(proxy, "degraded")
                else:
                    self.circuit_record_ok(
                        proxy, start_ts=start_ts, is_half_open=is_half_open, source="canary",
                    )
                    self.record_event(proxy, "ok")
            elif res.kind in (ProbeKind.ORIGIN_REDIRECT, ProbeKind.INVALID_VIDEO):
                if is_half_open:
                    self.circuit_record_bg_fail(proxy, start_ts=start_ts, is_half_open=True)
                else:
                    self.circuit_record_ok(
                        proxy, start_ts=start_ts, is_half_open=False, source="canary",
                    )
                self.record_event(proxy, "degraded")
            elif res.kind == ProbeKind.NOT_FOUND:
                if is_half_open:
                    self._revert_owned_half_open(proxy, start_ts)
                else:
                    self.circuit_record_ok(
                        proxy, start_ts=start_ts, is_half_open=False, source="canary",
                    )
            else:
                # HARD_FAIL or NO_OG on a canary that another proxy DID serve.
                self.circuit_record_bg_fail(proxy, start_ts=start_ts, is_half_open=is_half_open)
                self.record_event(proxy, "fail")
            if is_half_open:
                c = self.circuit_get(proxy)
                if c["state"] == "half_open" and c["last_transition_ts"] == start_ts:
                    c["probe_in_flight"] = False
        return True

    async def _probe_core(
        self,
        proxy: str,
        path: str,
        *,
        host: str | None,
        bypass_cache: bool,
        is_canary: bool,
        timeout: float | None,
    ) -> tuple[ProbeResult, bool, float]:
        rt = self._rt
        host = host or proxy
        cache_key = (host, path)
        circuit_state = self.circuit_get(proxy)["state"]
        needs_recovery_probe = circuit_state in ("open", "half_open")

        if not bypass_cache and not needs_recovery_probe:
            cached = self._cache_get_result(cache_key)
            if cached is not None:
                return cached, False, rt._monotonic()

        if not needs_recovery_probe and not is_canary:
            inflight = self._inflight.get(cache_key)
            if inflight is not None:
                await inflight.wait()
                cached = self._cache_get_result(cache_key)
                if cached is not None:
                    return cached, False, rt._monotonic()
                return ProbeResult(ProbeKind.HARD_FAIL, "inflight_cancelled"), False, rt._monotonic()

        allowed, is_half_open_owner, start_ts = self._try_begin_probe(proxy)
        if not allowed:
            return ProbeResult(ProbeKind.SKIPPED, "circuit_open"), False, start_ts

        event = asyncio.Event()
        registered_inflight = False
        if not is_canary and cache_key not in self._inflight:
            self._inflight[cache_key] = event
            registered_inflight = True
        eff_timeout = rt._IG_PROBE_TOTAL_TIMEOUT if timeout is None else timeout
        completed_normally = False
        try:
            try:
                result = await asyncio.wait_for(
                    self._probe_uncached(proxy, path, host),
                    timeout=eff_timeout,
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - any transport/timeout failure
                result = ProbeResult(ProbeKind.HARD_FAIL, type(e).__name__)
                rt._log_evt(
                    f"{self._name}_probe_error", proxy=proxy, error_type=type(e).__name__,
                )

            if not is_canary:
                self._record_user_outcome(
                    proxy, path, result, start_ts=start_ts, is_half_open=is_half_open_owner,
                )
                self._cache_set(
                    cache_key, result.passed, result.media_url, result.final_url, result=result,
                )
            elif result.kind != ProbeKind.SKIPPED:
                self._cache_set(
                    cache_key, result.passed, result.media_url, result.final_url, result=result,
                )
            completed_normally = True
            return result, is_half_open_owner, start_ts
        finally:
            if is_half_open_owner and (not is_canary or not completed_normally):
                c = self.circuit_get(proxy)
                if c["last_transition_ts"] == start_ts:
                    c["probe_in_flight"] = False
            event.set()
            if registered_inflight and self._inflight.get(cache_key) is event:
                self._inflight.pop(cache_key, None)

    def _record_user_outcome(
        self,
        proxy: str,
        path: str,
        result: ProbeResult,
        *,
        start_ts: float,
        is_half_open: bool,
    ) -> None:
        rt = self._rt
        video_expected = rt._is_video_expected_path(self._name, path)
        if result.kind == ProbeKind.VERIFIED_VIDEO and result.served_by_proxy:
            self.circuit_record_ok(
                proxy, start_ts=start_ts, is_half_open=is_half_open, source="user",
            )
            self.record_event(proxy, "ok")
        elif result.kind == ProbeKind.IMAGE_ONLY and result.served_by_proxy:
            if video_expected or result.degraded_marker:
                if is_half_open:
                    self.circuit_record_ok(
                        proxy, start_ts=start_ts, is_half_open=True, source="user",
                    )
                self.record_event(proxy, "degraded")
            else:
                self.circuit_record_ok(
                    proxy, start_ts=start_ts, is_half_open=is_half_open, source="user",
                )
                self.record_event(proxy, "ok")
        elif result.kind in (ProbeKind.ORIGIN_REDIRECT, ProbeKind.INVALID_VIDEO):
            if is_half_open:
                self._revert_owned_half_open(proxy, start_ts)
            self.record_event(proxy, "degraded")
        elif result.kind == ProbeKind.NOT_FOUND:
            if is_half_open:
                self._revert_owned_half_open(proxy, start_ts)
        elif result.kind == ProbeKind.NO_OG:
            if is_half_open:
                self._revert_owned_half_open(proxy, start_ts)
            self.record_event(proxy, "fail")
        elif result.kind == ProbeKind.HARD_FAIL:
            dedup_path = urllib.parse.urlsplit(path or "/").path or "/"
            self.circuit_record_fail(
                proxy, start_ts=start_ts, is_half_open=is_half_open, path_key=dedup_path,
            )
            self.record_event(proxy, "fail")

    async def _probe_uncached(
        self, proxy: str, path: str, host: str,
    ) -> ProbeResult:
        """Run the complete HTTP chain within ``probe``'s shared time budget."""
        rt = self._rt
        url = f"https://{host}{path}"
        client = await rt._get_probe_http_client()
        if client is None:
            return ProbeResult(ProbeKind.HARD_FAIL, "no_http_client")

        async with rt._probe_stream_with_meta(
            client, url, headers={"Accept-Encoding": "identity"},
        ) as (response, redirected):
            final_url = str(response.url)
            status = response.status_code
            if status in (404, 410):
                return ProbeResult(ProbeKind.NOT_FOUND, f"http_{status}", final_url=final_url)
            if status not in (200, 206):
                return ProbeResult(ProbeKind.HARD_FAIL, f"http_{status}", final_url=final_url)

            ct = response.headers.get("content-type", "").lower()
            if ct.startswith(("image/", "video/")):
                if not rt._is_valid_media_destination(self._name, proxy, final_url):
                    rt._log_evt(f"{self._name}_probe_rejected_dest", proxy=proxy)
                    return ProbeResult(
                        ProbeKind.HARD_FAIL, "rejected_media_dest", final_url=final_url,
                    )
                kind = ProbeKind.VERIFIED_VIDEO if ct.startswith("video/") else ProbeKind.IMAGE_ONLY
                return ProbeResult(
                    kind=kind,
                    reason="direct_video" if kind == ProbeKind.VERIFIED_VIDEO else "direct_image",
                    media_url=final_url,
                    final_url=final_url,
                    served_by_proxy=True,
                )

            ce = response.headers.get("content-encoding", "identity").lower()
            if ce not in ("", "identity"):
                return ProbeResult(ProbeKind.HARD_FAIL, f"content_encoding_{ce}", final_url=final_url)

            body = bytearray()
            max_bytes = rt._IG_MAX_BYTES
            async for chunk in response.aiter_raw(chunk_size=4096):
                body.extend(chunk[:max_bytes - len(body)])
                if len(body) >= max_bytes:
                    break
            page = body.decode("utf-8", errors="replace")

            if not rt._is_valid_html_destination(
                self._name, proxy, host, path, final_url, redirected=redirected,
            ):
                rt._log_evt(f"{self._name}_probe_rejected_dest", proxy=proxy)
                return ProbeResult(ProbeKind.HARD_FAIL, "rejected_dest", final_url=final_url)

            og_url = rt._has_og_media(page)
            video_url = rt._og_video_url(page)

            served_by_proxy = rt._is_allowed_proxy_host(
                self._name, proxy, rt._url_hostname(final_url),
            )
            if not served_by_proxy:
                return ProbeResult(
                    kind=ProbeKind.ORIGIN_REDIRECT,
                    reason="origin_redirect",
                    media_url=og_url,
                    final_url=final_url,
                    served_by_proxy=False,
                )

            if og_url is None and video_url is None:
                return ProbeResult(ProbeKind.NO_OG, "no_og_media", final_url=final_url)

            if video_url is not None:
                resolved = urllib.parse.urljoin(final_url, video_url)
                if await rt._media_is_video(
                    client, resolved, platform_name=self._name, proxy=proxy,
                ):
                    return ProbeResult(
                        kind=ProbeKind.VERIFIED_VIDEO,
                        reason="og_video",
                        media_url=video_url,
                        final_url=final_url,
                        served_by_proxy=True,
                    )
                rt._log_evt(f"{self._name}_probe_bad_video", proxy=proxy)
                return ProbeResult(
                    kind=ProbeKind.INVALID_VIDEO,
                    reason="bad_video",
                    media_url=None,
                    final_url=final_url,
                    served_by_proxy=True,
                )

            degraded = rt._has_degraded_video_marker(page)
            return ProbeResult(
                kind=ProbeKind.IMAGE_ONLY,
                reason="degraded_video_blocked" if degraded else "og_image",
                media_url=og_url,
                final_url=final_url,
                degraded_marker=degraded,
                served_by_proxy=True,
            )
