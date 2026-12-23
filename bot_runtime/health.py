"""Per-platform proxy embed health caching, circuit breakers, and probe orchestration."""

from __future__ import annotations

import asyncio
import collections
import logging
import time
import urllib.parse

logger = logging.getLogger("fixupxer_bot")


class ProxyHealthChecker:
    """Embed-health state for one platform's proxy roster.

    Bundles the probe result cache (TTL), per-proxy circuit breakers, a 1h
    event log and thundering-herd dedup. One instance per platform (IG,
    TikTok) so their health states never interfere.

    All configurable thresholds, clocks and probe hooks are resolved through
    ``runtime`` (the ``fixupxer_bot`` module) so runtime overrides and test
    monkeypatches continue to take effect immediately.
    """

    def __init__(self, name: str, ttl_seconds: int, *, runtime) -> None:
        self._name = name
        self._rt = runtime
        if runtime._cachetools is not None:
            self._url_health = runtime._cachetools.TTLCache(maxsize=2000, ttl=ttl_seconds)
        else:
            self._url_health = {}
        self._neg_expires = runtime._FallbackTTLDict(
            maxsize=2000, ttl=runtime._NEGATIVE_CACHE_TTL_SECONDS,
        )
        self._circuit: dict[str, dict] = {}
        self._inflight: dict[tuple[str, str], asyncio.Event] = {}
        self._events: dict[str, collections.deque] = {}

    # ---- circuit breaker ----

    def circuit_get(self, proxy: str) -> dict:
        return self._circuit.setdefault(
            proxy,
            {
                "state": "closed",
                "opened_ts": 0.0,
                "fails": [],
                "probe_in_flight": False,
                "last_transition_ts": 0.0,
                "last_fail_start_ts": 0.0,
                "last_ok_start_ts": 0.0,
            },
        )

    def circuit_record_fail(
        self, proxy: str, *, start_ts: float | None = None, is_half_open: bool = False,
    ) -> None:
        """Record a proxy failure; immediately re-open on half-open failure."""
        rt = self._rt
        now = rt._monotonic()
        eff_start = now if start_ts is None else start_ts
        c = self.circuit_get(proxy)
        if c["state"] == "half_open" and not is_half_open and start_ts is not None:
            return
        if start_ts is not None and start_ts < max(c["last_transition_ts"], c["last_ok_start_ts"]):
            return
        if is_half_open or c["state"] == "half_open":
            c["state"] = "open"
            c["opened_ts"] = now
            c["fails"] = []
            c["probe_in_flight"] = False
            c["last_transition_ts"] = now
            c["last_fail_start_ts"] = max(c["last_fail_start_ts"], eff_start)
            logger.warning(
                "%s proxy %s circuit RE-OPENED (half-open probe failed)",
                self._name, proxy,
            )
            return
        c["fails"] = [t for t in c["fails"] if now - t <= rt._IG_CIRCUIT_FAIL_WINDOW]
        c["fails"].append(now)
        c["last_fail_start_ts"] = max(c["last_fail_start_ts"], eff_start)
        if len(c["fails"]) >= rt._IG_CIRCUIT_FAIL_THRESHOLD and c["state"] != "open":
            c["state"] = "open"
            c["opened_ts"] = now
            c["fails"] = []
            c["probe_in_flight"] = False
            c["last_transition_ts"] = now
            logger.warning(
                "%s proxy %s circuit OPEN (>=5 fails in 60s)", self._name, proxy,
            )

    def circuit_record_ok(
        self, proxy: str, *, start_ts: float | None = None, is_half_open: bool = False,
    ) -> None:
        now = self._rt._monotonic()
        eff_start = now if start_ts is None else start_ts
        c = self.circuit_get(proxy)
        state = c["state"]
        if state == "open":
            return
        if state == "half_open":
            if not is_half_open and start_ts is not None:
                return
            if start_ts is not None and start_ts < c["last_transition_ts"]:
                return
            logger.info("%s proxy %s circuit CLOSED (recovered)", self._name, proxy)
            c["last_transition_ts"] = now
        else:
            if start_ts is not None:
                if start_ts < c["last_transition_ts"]:
                    return
                if c["last_fail_start_ts"] > 0.0 and start_ts <= c["last_fail_start_ts"]:
                    return
        c["state"] = "closed"
        c["opened_ts"] = 0.0
        c["fails"] = []
        c["probe_in_flight"] = False
        c["last_ok_start_ts"] = max(c["last_ok_start_ts"], eff_start)
        c["last_fail_start_ts"] = 0.0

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

    def event_counts_1h(self, proxy: str) -> tuple[int, int]:
        now = time.time()
        dq = self._events.get(proxy)
        if not dq:
            return 0, 0
        ok = fail = 0
        for ts, evt in dq:
            if now - ts > 3600:
                continue
            if evt == "ok":
                ok += 1
            else:
                fail += 1
        return ok, fail

    # ---- probe cache ----

    def _cache_get(self, cache_key: tuple[str, str]) -> dict | None:
        if self._rt._cachetools is None:
            return None
        entry = self._url_health.get(cache_key)
        if entry is None:
            self._neg_expires.pop(cache_key, None)
            return None
        if not entry.get("passed") and cache_key not in self._neg_expires:
            self._url_health.pop(cache_key, None)
            return None
        return entry

    def _cache_set(
        self,
        cache_key: tuple[str, str],
        passed: bool,
        og_url: str | None,
        final_url: str | None,
    ) -> None:
        if self._rt._cachetools is None:
            return
        self._url_health[cache_key] = {
            "passed": passed,
            "og_url": og_url,
            "final_url": final_url,
        }
        if passed:
            self._neg_expires.pop(cache_key, None)
        else:
            self._neg_expires[cache_key] = True

    # ---- probe ----

    async def probe(
        self, proxy: str, path: str, host: str | None = None, *, bypass_cache: bool = False,
    ) -> tuple[bool, str | None, str | None]:
        """Probe a proxy for embed availability at ``path``."""
        rt = self._rt
        host = host or proxy
        cache_key = (host, path)
        circuit_state = self.circuit_get(proxy)["state"]
        needs_recovery_probe = circuit_state in ("open", "half_open")

        if not bypass_cache and not needs_recovery_probe:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached["passed"], cached.get("og_url"), cached.get("final_url")

        if not needs_recovery_probe:
            inflight = self._inflight.get(cache_key)
            if inflight is not None:
                await inflight.wait()
                cached = self._cache_get(cache_key)
                if cached is not None:
                    return cached["passed"], cached.get("og_url"), cached.get("final_url")
                return False, None, None

        allowed, is_half_open_owner, start_ts = self._try_begin_probe(proxy)
        if not allowed:
            return False, None, None

        event = asyncio.Event()
        if cache_key not in self._inflight:
            self._inflight[cache_key] = event
        try:
            passed = False
            og_url: str | None = None
            final_url: str | None = None
            proxy_failed = True
            try:
                passed, og_url, final_url, proxy_failed = await asyncio.wait_for(
                    self._probe_uncached(proxy, path, host),
                    timeout=rt._IG_PROBE_TOTAL_TIMEOUT,
                )
            except Exception as e:  # noqa: BLE001 - any failure = proxy didn't serve
                proxy_failed = True
                rt._log_evt(
                    f"{self._name}_probe_error", proxy=proxy, error_type=type(e).__name__,
                )

            if passed:
                self.circuit_record_ok(
                    proxy, start_ts=start_ts, is_half_open=is_half_open_owner,
                )
                self.record_event(proxy, "ok")
            elif proxy_failed:
                self.circuit_record_fail(
                    proxy, start_ts=start_ts, is_half_open=is_half_open_owner,
                )
                self.record_event(proxy, "fail")

            self._cache_set(cache_key, passed, og_url, final_url)
            return passed, og_url, final_url
        finally:
            if is_half_open_owner:
                self.circuit_get(proxy)["probe_in_flight"] = False
            event.set()
            if self._inflight.get(cache_key) is event:
                self._inflight.pop(cache_key, None)

    async def _probe_uncached(
        self, proxy: str, path: str, host: str,
    ) -> tuple[bool, str | None, str | None, bool]:
        """Run the complete HTTP chain within ``probe``'s shared time budget."""
        rt = self._rt
        url = f"https://{host}{path}"
        passed = False
        og_url: str | None = None
        final_url: str | None = None
        proxy_failed = True
        client = await rt._get_probe_http_client()
        if client is None:
            return False, None, None, True

        async with rt._probe_stream_with_meta(
            client, url, headers={"Accept-Encoding": "identity"},
        ) as (response, redirected):
            final_url = str(response.url)
            if response.status_code in (404, 410):
                return False, None, final_url, False
            if response.status_code in (200, 206):
                ct = response.headers.get("content-type", "").lower()
                if ct.startswith(("image/", "video/")):
                    og_url = final_url
                    final_url = url
                    passed = True
                    proxy_failed = False
                elif response.headers.get("content-encoding", "identity").lower() in ("", "identity"):
                    body = bytearray()
                    max_bytes = rt._IG_MAX_BYTES
                    async for chunk in response.aiter_raw(chunk_size=4096):
                        body.extend(chunk[:max_bytes - len(body)])
                        if len(body) >= max_bytes:
                            break
                    page = body.decode("utf-8", errors="replace")
                    og_url = rt._has_og_media(page)
                    passed = og_url is not None
                    if passed and not rt._is_valid_html_destination(
                        self._name, proxy, host, path, final_url, redirected=redirected,
                    ):
                        passed = False
                        og_url = None
                        rt._log_evt(f"{self._name}_probe_rejected_dest", proxy=proxy)
                    if passed and rt._is_allowed_proxy_host(
                        self._name, proxy, rt._url_hostname(final_url),
                    ):
                        video_url = rt._og_video_url(page)
                        if video_url is not None:
                            resolved = urllib.parse.urljoin(final_url, video_url)
                            if not await rt._media_is_video(client, resolved):
                                passed = False
                                og_url = None
                                rt._log_evt(f"{self._name}_probe_bad_video", proxy=proxy)
                    proxy_failed = not passed
        return passed, og_url, final_url, proxy_failed
