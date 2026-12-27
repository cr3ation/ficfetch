"""Single shared HTTP client for all AO3 traffic.

Every request in the app funnels through AO3Client.get(), which holds one
asyncio.Lock across the whole request+retry cycle. That lock IS the global
rate limiter: searches and downloads serialize and stay polite no matter how
many browser tabs are open.
"""
import asyncio
import math
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from .config import Settings
from .events import EventBus
from .logsetup import describe_error

# The longest wait taken while holding the lock. AO3 asking for more than this
# is remembered instead (see _blocked_until), and callers told right away.
MAX_LOCKED_WAIT = 120


class AO3Error(Exception):
    pass


class AO3UnavailableError(AO3Error):
    """AO3 itself isn't answering (network, 5xx, 429) — as opposed to an answer
    about one particular work. `retry_after`: seconds AO3 asked us to stay away."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class RestrictedWorkError(Exception):
    pass


def _cloudflare_hint(status: int) -> str:
    """AO3 sits behind Cloudflare: 52x means Cloudflare couldn't get an answer from AO3."""
    if 520 <= status <= 527:
        return " (Cloudflare couldn't reach AO3 — AO3 is likely overloaded)"
    return ""


def _minutes(seconds: float) -> str:
    return f"{math.ceil(seconds / 60)} min" if seconds > 90 else f"{math.ceil(seconds)} s"


class AO3Client:
    def __init__(self, settings: Settings, bus: EventBus) -> None:
        self._settings = settings
        self._bus = bus
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        self._blocked_until = 0.0  # monotonic; from a 429's Retry-After
        self._client = httpx.AsyncClient(
            headers={
                "User-Agent": settings.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
            cookies={"view_adult": "true"},
            follow_redirects=True,
            timeout=settings.request_timeout,
        )

    async def get(
        self,
        url: str,
        *,
        params: dict | None = None,
        follow_redirects: bool = True,
        retries: int | None = None,
    ) -> httpx.Response:
        """GET through the global rate limiter. `retries` overrides MAX_RETRIES
        for one call — 0 for best-effort lookups that must never wait on AO3."""
        s = self._settings
        max_retries = s.max_retries if retries is None else retries
        async with self._lock:
            await self._respect_block(may_wait=max_retries > 0)
            for attempt in range(max_retries + 1):
                gap = random.uniform(s.min_delay, s.max_delay)
                wait = self._last_request + gap - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)

                try:
                    resp = await self._send(url, params, follow_redirects)
                except httpx.HTTPError as exc:
                    if attempt >= max_retries:
                        raise AO3UnavailableError(
                            f"Network error after {attempt + 1} attempt(s): {describe_error(exc)}"
                        ) from exc
                    delay = min(10 * (2**attempt), MAX_LOCKED_WAIT)
                    self._bus.log("warning", f"Network error ({describe_error(exc)}), retrying in {int(delay)}s...")
                    await asyncio.sleep(delay)
                    continue

                if resp.status_code == 429:
                    asked = self._retry_after_seconds(resp)
                    if asked:
                        self._blocked_until = time.monotonic() + asked
                    # Give up rather than sleep on the last attempt, or when AO3
                    # asks for a long wait: the lock would stall all AO3 traffic.
                    if attempt >= max_retries or (asked or 0) > MAX_LOCKED_WAIT:
                        wait_text = f"; it asks us to wait {_minutes(asked)}" if asked else ""
                        raise AO3UnavailableError(
                            f"AO3 rate limit (429) after {attempt + 1} attempt(s){wait_text}", asked
                        )
                    delay = asked
                    if delay is None:
                        delay = min(s.backoff_base * (2**attempt), s.backoff_cap, MAX_LOCKED_WAIT)
                    delay += random.uniform(0, 5)
                    self._bus.log(
                        "warning",
                        f"AO3 rate limit (429). Waiting {int(delay)}s before retry "
                        f"(attempt {attempt + 1}/{max_retries})...",
                    )
                    await asyncio.sleep(delay)
                    continue

                if resp.status_code >= 500:
                    if attempt >= max_retries:
                        raise AO3UnavailableError(
                            f"AO3 server error {resp.status_code}{_cloudflare_hint(resp.status_code)}"
                        )
                    delay = min(10 * (2**attempt), MAX_LOCKED_WAIT)
                    self._bus.log(
                        "warning",
                        f"AO3 server error {resp.status_code}{_cloudflare_hint(resp.status_code)}, "
                        f"retrying in {int(delay)}s...",
                    )
                    await asyncio.sleep(delay)
                    continue

                # 2xx/3xx/4xx (incl. 404, which callers need to report a missing tag or user)
                return resp

            raise AO3Error(f"Gave up after {max_retries} retries: {url}")

    async def _send(self, url: str, params: dict | None, follow_redirects: bool) -> httpx.Response:
        try:
            return await self._client.get(url, params=params, follow_redirects=follow_redirects)
        finally:
            # Also when it failed or was cancelled: AO3 has seen the request, so
            # the next one must still keep its distance.
            self._last_request = time.monotonic()

    async def _respect_block(self, *, may_wait: bool) -> None:
        """Hold off while a Retry-After is in force: sit out a short remainder,
        otherwise fail at once so the caller can say why or come back later."""
        remaining = self._blocked_until - time.monotonic()
        if remaining <= 0:
            return
        if not may_wait or remaining > MAX_LOCKED_WAIT:
            raise AO3UnavailableError(
                f"AO3 has asked us to slow down; no requests for another {_minutes(remaining)}", remaining
            )
        self._bus.log("warning", f"AO3 has asked us to slow down. Waiting {int(remaining)}s...")
        await asyncio.sleep(remaining)

    def _retry_after_seconds(self, resp: httpx.Response) -> float | None:
        raw = resp.headers.get("Retry-After")
        if not raw:
            return None
        try:
            seconds = float(raw)
        except ValueError:
            try:
                seconds = (parsedate_to_datetime(raw) - datetime.now(timezone.utc)).total_seconds()
            except Exception:
                return None
        return max(0.0, min(seconds, self._settings.retry_after_cap))

    async def close(self) -> None:
        await self._client.aclose()
