"""Fetcher: httpx by default, a remote Browserless Chromium when site.needs_browser=True.

One shared httpx.AsyncClient serves both paths. The image ships no browser and
no browser client: a browser fetch is a single POST to Browserless's REST
`/content` API, which loads the page in a fresh remote Chromium, waits for the
network to go idle, and returns the rendered HTML, with the site's own status
and post-redirect URL in `X-Response-Code` / `X-Response-URL`. Each call is its
own remote session, so nothing outlives the one page. Per-site concurrency of 1
via an asyncio.Lock dict. robots.txt is ignored by default; sites with
crawl_hints['respect_robots'] = True are checked."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

if TYPE_CHECKING:
    from yas.config import Settings

_USER_AGENT = "yas/0.1 (+https://github.com/example/youth-activity-scheduler)"
_TIMEOUT = httpx.Timeout(30.0)
_RETRY_CODES = {429, 502, 503, 504}
_BACKOFFS_S = (1.0, 4.0, 10.0)  # 3 attempts total (initial + 2 retries after the first wait)
# Navigation budget inside the remote browser: load, then networkidle0 (no
# requests in flight for 500 ms, the same idle rule Playwright's `networkidle`
# used), all within this.
_BROWSER_NAV_TIMEOUT_MS = 30_000
# Browserless ends a session after this long whatever it is doing (the
# `timeout` query parameter). Navigation plus browser start-up and the plan's
# queueing fit well inside it, and it stays under every plan's maximum session
# duration (the free tier's is 2 minutes); a value above the plan's maximum is
# rejected rather than clamped.
_BROWSER_SESSION_TIMEOUT_MS = 90_000
# Our side of the same call: wait out the whole remote session, plus slack for
# the response to arrive, so Browserless's own timeout error is what we see.
_BROWSER_HTTP_TIMEOUT = httpx.Timeout(_BROWSER_SESSION_TIMEOUT_MS / 1000 + 15)
# A rejected token fails the same way on every attempt; retrying only delays
# the FetchError that says so.
_NO_RETRY_BROWSER_CODES = {401, 403}
_TOKEN_PARAM_RE = re.compile(r"(token=)[^&\s\"'<>]+")
# Failures where the request never reached Browserless, so a retry cannot run
# (and bill) a second render. A read-side error (ReadTimeout, a dropped
# response) comes after Browserless may already have rendered the page.
_RETRY_BROWSER_TRANSPORT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# Configured endpoints may still be the websocket form a CDP client used; the
# REST API lives on the same host and path over http(s).
_HTTP_SCHEME_FOR = {"wss": "https", "ws": "http"}


def browserless_endpoint(settings: Settings) -> str | None:
    """`/content` URL for the configured Browserless account, or None without a token.

    The token has to ride in the query string: the shared cloud does not take an
    Authorization header. Callers must therefore treat the URL as a secret, and
    the fetcher redacts it from every error it raises.

    `YAS_BROWSERLESS_URL` is the account's base URL. A `wss://`/`ws://` value
    (the CDP-era default) maps to `https://`/`http://`, a browser path such as
    `/chromium` stays as the route prefix (`/chromium/content`), and a URL that
    already names the `/content` route is used as is."""
    if settings.browserless_token is None:
        return None
    token = settings.browserless_token.get_secret_value()
    if not token:
        return None
    parts = urlsplit(settings.browserless_url)
    scheme = _HTTP_SCHEME_FOR.get(parts.scheme, parts.scheme)
    # Keep any parameters already on the URL (a region or stealth flag, say);
    # ours replace same-named ones rather than duplicating them.
    params = [(k, v) for k, v in parse_qsl(parts.query) if k not in {"token", "timeout"}]
    params += [("token", token), ("timeout", str(_BROWSER_SESSION_TIMEOUT_MS))]
    path = parts.path.rstrip("/")
    if not path.endswith("/content"):
        path += "/content"
    return urlunsplit((scheme, parts.netloc, path, urlencode(params), parts.fragment))


def _redact(text: str, endpoint: str) -> str:
    """Strip the Browserless token from an error message.

    Browserless error bodies and transport errors can quote the full endpoint
    URL, and FetchError text is stored as the page's last error and shown in
    the UI."""
    for token in parse_qs(urlsplit(endpoint).query).get("token", []):
        text = text.replace(token, "***")
    return _TOKEN_PARAM_RE.sub(r"\1***", text)


@dataclass(frozen=True)
class FetchResult:
    url: str
    status_code: int
    html: str
    used_browser: bool
    elapsed_ms: int


class FetchError(Exception):
    def __init__(self, status: int | None, url: str, cause: str):
        super().__init__(f"fetch {url} failed: status={status} cause={cause}")
        self.status = status
        self.url = url
        self.cause = cause


class Fetcher(Protocol):
    async def fetch(self, page: Any, site: Any) -> FetchResult: ...
    async def aclose(self) -> None: ...


class DefaultFetcher:
    def __init__(
        self, browser_endpoint: str | None = None, *, browser_max_concurrency: int = 1
    ) -> None:
        self._http = httpx.AsyncClient(
            headers={"User-Agent": _USER_AGENT},
            timeout=_TIMEOUT,
            follow_redirects=True,
        )
        self._site_locks: dict[int, asyncio.Lock] = {}
        self._browser_endpoint = browser_endpoint
        # The scheduler crawls a whole batch at once and per-site locks don't
        # bound sessions across sites, so cap them at the plan's concurrency:
        # a fetch past it would be refused (429) rather than queued.
        self._browser_slots = asyncio.Semaphore(browser_max_concurrency)

    def _lock_for(self, site_id: int) -> asyncio.Lock:
        lock = self._site_locks.get(site_id)
        if lock is None:
            lock = asyncio.Lock()
            self._site_locks[site_id] = lock
        return lock

    async def fetch(self, page: Any, site: Any) -> FetchResult:
        async with self._lock_for(getattr(site, "id", 0)):
            started = time.monotonic()
            if getattr(site, "needs_browser", False):
                html, status, final_url, used_browser = await self._fetch_browser(page.url)
            else:
                html, status, final_url = await self._fetch_http(page.url)
                used_browser = False
            return FetchResult(
                url=final_url,
                status_code=status,
                html=html,
                used_browser=used_browser,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )

    async def _fetch_http(self, url: str) -> tuple[str, int, str]:
        last_err: Exception | None = None
        last_status: int | None = None
        for attempt in range(len(_BACKOFFS_S) + 1):
            try:
                r = await self._http.get(url)
                if r.status_code in _RETRY_CODES:
                    last_status = r.status_code
                    if attempt < len(_BACKOFFS_S):
                        await asyncio.sleep(_BACKOFFS_S[attempt])
                        continue
                    raise FetchError(r.status_code, url, f"exhausted retries on {r.status_code}")
                if r.status_code >= 400:
                    raise FetchError(r.status_code, url, f"http {r.status_code}")
                return r.text, r.status_code, str(r.url)
            except FetchError:
                raise
            except httpx.TransportError as exc:
                last_err = exc
                if attempt < len(_BACKOFFS_S):
                    await asyncio.sleep(_BACKOFFS_S[attempt])
                    continue
                raise FetchError(None, url, f"transport: {exc}") from exc
        # Should be unreachable.
        raise FetchError(last_status, url, f"unexpected fall-through: {last_err}")

    async def _fetch_browser(self, url: str) -> tuple[str, int, str, bool]:
        endpoint = self._browser_endpoint
        if endpoint is None:
            raise FetchError(None, url, "site needs a browser but YAS_BROWSERLESS_TOKEN is not set")
        body = {
            "url": url,
            "userAgent": {"userAgent": _USER_AGENT},
            "gotoOptions": {"waitUntil": "networkidle0", "timeout": _BROWSER_NAV_TIMEOUT_MS},
        }
        async with self._browser_slots:
            r = await self._post_browser(endpoint, url, body)
        # Browserless answered, so it rendered the page; the site's own answer
        # rides in headers. A self-hosted build that omits them (or sends
        # something unparseable) is taken at its word, as a navigation with no
        # response object was before.
        try:
            status = int(r.headers.get("x-response-code") or 200)
        except ValueError:
            status = 200
        if status >= 400:
            raise FetchError(status, url, f"browser http {status}")
        return r.text, status, r.headers.get("x-response-url") or url, True

    async def _post_browser(self, endpoint: str, url: str, body: dict[str, Any]) -> httpx.Response:
        """POST to /content, retrying refusals that cost no render.

        Retried: 429/502/503/504 (plan limit, gateway, capacity) and transport
        errors from before the request was sent. Not retried: a 500 or 4xx (a
        failed render or a bad request repeats, and each attempt spends plan
        units), a read-side transport error (Browserless may already have
        rendered and billed the page), and a 401/403 token rejection.

        Every failure here is Browserless's, not the site's: a plan-limit 429, a
        navigation timeout inside the remote browser, a dropped connection. Like
        httpx's TransportError on the plain path, they back off rather than
        page, so the FetchError carries no status. Messages are redacted and
        unchained (`from None`) because they can quote the endpoint URL."""
        for attempt in range(len(_BACKOFFS_S) + 1):
            last = attempt == len(_BACKOFFS_S)
            try:
                # No redirects: the shared client follows them, and httpx
                # re-issues a 301/302'd POST as a GET without the body.
                r = await self._http.post(
                    endpoint, json=body, timeout=_BROWSER_HTTP_TIMEOUT, follow_redirects=False
                )
            except httpx.TransportError as exc:
                if isinstance(exc, _RETRY_BROWSER_TRANSPORT) and not last:
                    await asyncio.sleep(_BACKOFFS_S[attempt])
                    continue
                message = _redact(f"{type(exc).__name__}: {exc}", endpoint)
                raise FetchError(None, url, f"browser transport: {message}") from None
            if r.is_redirect:
                location = _redact(r.headers.get("location", ""), endpoint)
                raise FetchError(
                    None,
                    url,
                    f"browser: {r.status_code} redirect to {location or '?'}; "
                    "set YAS_BROWSERLESS_URL to the final https:// base URL",
                )
            if r.status_code < 400:
                return r
            if r.status_code in _RETRY_CODES and not last:
                await asyncio.sleep(_BACKOFFS_S[attempt])
                continue
            # Redact before truncating: a cut through the token would leave a
            # fragment that neither the exact replace nor the token= regex finds.
            detail = _redact(r.text.strip(), endpoint)[:300]
            if r.status_code in _NO_RETRY_BROWSER_CODES:
                detail = (
                    f"Browserless rejected the token ({detail})" if detail else "rejected token"
                )
            raise FetchError(None, url, f"browser: {r.status_code} {detail}".rstrip())
        raise AssertionError("unreachable")  # pragma: no cover

    async def aclose(self) -> None:
        await self._http.aclose()
