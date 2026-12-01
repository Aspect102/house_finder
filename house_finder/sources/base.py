"""Base class and shared HTTP/browser helpers for source adapters."""

from __future__ import annotations

import abc
import logging
import random
import time
import urllib.robotparser
from collections.abc import Callable
from urllib.parse import urljoin, urlparse

import httpx

from ..config import get_settings
from ..schemas import RawListing, SearchQuery

log = logging.getLogger(__name__)


class SourceError(RuntimeError):
    """Raised when a source cannot be fetched or parsed."""


class SourceBlocked(SourceError):
    """Raised when a source serves an anti-bot challenge instead of results.

    This is expected from datacenter IPs and is treated as a benign skip (not a
    sync failure). Configure ``HF_PROXY_URL`` with a residential proxy to get
    real results.
    """


class BaseSource(abc.ABC):
    """A pluggable housing source.

    Subclasses set ``name`` and ``base_url`` and implement :meth:`fetch`.
    """

    name: str = "base"
    base_url: str = ""
    #: Whether this source generally needs a headless browser.
    needs_browser: bool = False
    #: Whether a "complete" fetch can be trusted for delisting. Set to False
    #: for browser-rendered sources whose card counts vary between loads.
    delist_reliable: bool = True

    def __init__(self) -> None:
        self.settings = get_settings()
        self._last_request = 0.0
        #: Login outcome for gated sources: None = n/a, True/False = last try.
        self.login_ok: bool | None = None
        #: Set by ``fetch`` to True only when a source paged to its natural
        #: end. The sync uses it to delist listings that were not returned
        #: (a truncated fetch must never be treated as "these are all").
        self.fetch_complete = False
        # robots.txt parsers keyed by scheme://host. ``None`` means the file
        # was unavailable, in which case we fail open (a missing/redirected
        # robots.txt is not a prohibition).
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    # ---- public API -------------------------------------------------
    @abc.abstractmethod
    def fetch(self, query: SearchQuery) -> list[RawListing]:
        """Return raw listings for the given query. Must not raise for
        individual bad listings — skip them instead."""

    def search_url(self, query: SearchQuery) -> str:
        """Human-facing search URL (used for 'open on site' links)."""
        return self.base_url

    # ---- HTTP helpers ----------------------------------------------
    def _throttle(self) -> None:
        """Space requests out per source, with a little random jitter.

        The fixed part keeps us polite; the jitter stops the traffic looking
        perfectly periodic, which is easier for a rate limiter to spot.
        """
        delay = self.settings.request_delay_seconds
        jitter = getattr(self.settings, "request_jitter_seconds", 0.0) or 0.0
        if jitter > 0:
            delay += random.uniform(0.0, jitter)
        elapsed = time.monotonic() - self._last_request
        if elapsed < delay:
            time.sleep(delay - elapsed)
        self._last_request = time.monotonic()

    # ---- result-cap helpers (a cap of 0 means "fetch everything") ----
    @staticmethod
    def _result_cap(query: SearchQuery) -> int:
        try:
            return max(0, int(query.max_results or 0))
        except (TypeError, ValueError):
            return 0

    def _at_cap(self, count: int, query: SearchQuery) -> bool:
        cap = self._result_cap(query)
        return cap > 0 and count >= cap

    def _apply_cap(self, items: list[RawListing], query: SearchQuery) -> list[RawListing]:
        cap = self._result_cap(query)
        return items[:cap] if cap > 0 else items

    # ---- rate-limit aware requests ----------------------------------
    def _retry_wait(self, resp: httpx.Response) -> float:
        base = getattr(self.settings, "retry_backoff_seconds", 8.0) or 8.0
        raw = (resp.headers.get("Retry-After") or "").strip()
        if raw:
            try:
                return min(max(float(raw), 0.0), 120.0)
            except ValueError:
                pass
        return base

    def _send(self, url: str, request: Callable[[], httpx.Response]) -> httpx.Response:
        """Run a request with throttling and polite backoff.

        Retries ``429``/``503`` (honouring ``Retry-After`` when present) so a
        rate-limited page is retried rather than aborting the whole source.
        """
        if not self._robots_allows(url):
            raise SourceError(f"robots.txt disallows fetching {url}")
        retries = max(0, int(getattr(self.settings, "max_retries", 0) or 0))
        attempt = 0
        while True:
            self._throttle()
            try:
                resp = request()
            except httpx.HTTPError as exc:
                raise SourceError(f"HTTP error for {url}: {exc}") from exc
            if resp.status_code in (429, 503) and attempt < retries:
                wait = self._retry_wait(resp)
                log.warning(
                    "rate limited (HTTP %s) by %s; backing off %.1fs (%d/%d)",
                    resp.status_code, url, wait, attempt + 1, retries,
                )
                time.sleep(wait)
                attempt += 1
                continue
            try:
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                raise SourceError(f"HTTP error for {url}: {exc}") from exc
            return resp

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.settings.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-GB,en;q=0.9",
        }

    def _proxy(self) -> dict[str, str]:
        """httpx proxy kwarg, when HF_PROXY_URL is set."""
        url = (self.settings.proxy_url or "").strip()
        return {"proxy": url} if url else {}

    def _robots_allows(self, url: str) -> bool:
        if not self.settings.respect_robots:
            return True
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self._robots:
            rp: urllib.robotparser.RobotFileParser | None
            try:
                # urllib's RobotFileParser.read() has no timeout and treats
                # redirects/5xx inconsistently. Fetch with httpx instead and
                # parse the text; an unavailable file means "allow".
                resp = httpx.get(
                    f"{origin}/robots.txt",
                    headers={"User-Agent": self.settings.user_agent},
                    timeout=min(15, self.settings.request_timeout),
                    follow_redirects=True,
                )
                if resp.status_code >= 400 or not resp.text.strip():
                    rp = None
                else:
                    rp = urllib.robotparser.RobotFileParser()
                    rp.set_url(f"{origin}/robots.txt")
                    rp.parse(resp.text.splitlines())
            except Exception:  # pragma: no cover - network issues
                log.debug("robots.txt unavailable for %s; allowing", origin)
                rp = None
            self._robots[origin] = rp
        rp = self._robots[origin]
        if rp is None:
            return True
        return rp.can_fetch(self.settings.user_agent, url)

    def _http_get(self, url: str, *, params: dict | None = None) -> httpx.Response:
        return self._send(
            url,
            lambda: httpx.get(
                url,
                params=params,
                headers=self._headers(),
                timeout=self.settings.request_timeout,
                follow_redirects=True,
                **self._proxy(),
            ),
        )

    def get_text(self, url: str, *, params: dict | None = None) -> str:
        """GET a URL and return text, honouring robots + throttling."""
        return self._http_get(url, params=params).text

    def get_json(self, url: str, *, params: dict | None = None) -> object:
        resp = self._http_get(url, params=params)
        try:
            return resp.json()
        except ValueError as exc:
            raise SourceError(f"HTTP/JSON error for {url}: {exc}") from exc

    def get_html_with_browser(
        self,
        url: str,
        *,
        wait_selector: str | None = None,
        settle_deadline_ms: int | None = None,
    ) -> str:
        """Render a JS-heavy page and return its HTML.

        Used for sites that block plain HTTP clients (notably Zoopla). After
        the first result card appears we scroll to the bottom repeatedly until
        the number of ``wait_selector`` matches stops growing, so lazily-loaded
        cards have all rendered before we snapshot the DOM. That makes the
        result deterministic instead of "whatever happened to load in time".
        """
        if not self.settings.use_playwright_fallback:
            raise SourceError("Playwright fallback disabled")
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:  # pragma: no cover
            raise SourceError(
                "Playwright not installed (pip install playwright && playwright install chromium)"
            ) from exc

        self._throttle()
        timeout_ms = self.settings.request_timeout * 1000
        settle_ms = max(250, self.settings.browser_settle_ms)
        if settle_deadline_ms is None:
            settle_deadline_ms = max(6000, settle_ms * 3)
        launch_kwargs: dict = {"headless": True}
        if self.settings.proxy_url:
            launch_kwargs["proxy"] = {"server": self.settings.proxy_url}
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_kwargs)
            try:
                page = browser.new_page(
                    user_agent=self.settings.user_agent,
                    locale="en-GB",
                    viewport={"width": 1440, "height": 1200},
                )
                page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
                if wait_selector:
                    try:
                        page.wait_for_selector(wait_selector, timeout=min(15000, timeout_ms))
                    except Exception:
                        log.debug("wait_selector %s not found on %s", wait_selector, url)
                # Let in-flight XHRs for the first batch finish.
                try:
                    page.wait_for_load_state("networkidle", timeout=min(5000, timeout_ms))
                except Exception:  # pragma: no cover - busy pages never idle
                    pass
                self._settle_lazy_content(page, wait_selector, settle_ms, settle_deadline_ms)
                return page.content()
            finally:
                browser.close()

    @staticmethod
    def _settle_lazy_content(
        page, wait_selector: str | None, settle_ms: int, deadline_ms: int
    ) -> None:
        """Scroll to the bottom until the matched element count stabilises.

        Bounded by ``deadline_ms`` and exits early once nothing new appears,
        so an empty page does not cost the full wait.
        """
        deadline = time.monotonic() + deadline_ms / 1000.0
        last = -1
        stable = 0
        empty = 0
        while time.monotonic() < deadline:
            try:
                count = (
                    page.eval_on_selector_all(wait_selector, "els => els.length")
                    if wait_selector
                    else 0
                )
            except Exception:  # pragma: no cover - navigation races
                count = last
            if count == 0:
                empty += 1
                if empty >= 3:
                    break
            else:
                empty = 0
            if count > 0 and count == last:
                stable += 1
                if stable >= 2:
                    break
            else:
                stable = 0
            last = count
            # Scroll the document to the bottom (window wheel events can be
            # lost to a scroll container) to trigger the next lazy batch.
            try:
                page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
            except Exception:  # pragma: no cover
                pass
            try:
                page.mouse.wheel(0, 8000)
            except Exception:  # pragma: no cover - browser quirks
                pass
            page.wait_for_timeout(min(settle_ms, 1200))
        try:
            page.wait_for_timeout(min(settle_ms, 1200))
        except Exception:  # pragma: no cover
            pass

    def absolute(self, url: str) -> str:
        return urljoin(self.base_url, url)
