import asyncio
import json

import httpx
import pytest
import respx
from httpx import Response

from yas.config import get_settings
from yas.crawl.fetcher import DefaultFetcher, FetchError


async def _mk_fetcher():
    _ = get_settings  # typecheck — settings import exercised
    return DefaultFetcher()


class _Page:
    def __init__(self, url):
        self.url = url


class _Site:
    def __init__(self, id, needs_browser=False, crawl_hints=None):
        self.id = id
        self.needs_browser = needs_browser
        self.crawl_hints = crawl_hints or {}


@pytest.mark.asyncio
@respx.mock
async def test_fetch_happy_path():
    respx.get("https://example.com/p").mock(
        return_value=Response(200, html="<html><body>ok</body></html>")
    )
    fetcher = await _mk_fetcher()
    try:
        result = await fetcher.fetch(_Page("https://example.com/p"), _Site(id=1))
        assert result.status_code == 200
        assert "ok" in result.html
        assert result.used_browser is False
    finally:
        await fetcher.aclose()


@pytest.fixture
def _fast_backoffs(monkeypatch):
    """Shrink fetcher backoffs so the retry tests don't burn ~15s of real sleep."""
    from yas.crawl import fetcher as fetcher_mod

    monkeypatch.setattr(fetcher_mod, "_BACKOFFS_S", (0.0, 0.0, 0.0))


@pytest.mark.asyncio
@respx.mock
async def test_fetch_retries_on_429_then_succeeds(_fast_backoffs):
    route = respx.get("https://example.com/p").mock(
        side_effect=[
            Response(429),
            Response(200, html="<html>ok</html>"),
        ]
    )
    fetcher = await _mk_fetcher()
    try:
        result = await fetcher.fetch(_Page("https://example.com/p"), _Site(id=1))
        assert result.status_code == 200
        assert route.call_count == 2
    finally:
        await fetcher.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_fetch_gives_up_after_exhausting_retries(_fast_backoffs):
    respx.get("https://example.com/p").mock(return_value=Response(503))
    fetcher = await _mk_fetcher()
    try:
        with pytest.raises(FetchError):
            await fetcher.fetch(_Page("https://example.com/p"), _Site(id=1))
    finally:
        await fetcher.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_fetch_does_not_retry_on_4xx_other_than_429():
    route = respx.get("https://example.com/p").mock(return_value=Response(404))
    fetcher = await _mk_fetcher()
    try:
        with pytest.raises(FetchError):
            await fetcher.fetch(_Page("https://example.com/p"), _Site(id=1))
        assert route.call_count == 1
    finally:
        await fetcher.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_fetch_enforces_per_site_concurrency_of_1():
    """Two concurrent fetches against the same site_id must execute serially."""
    order: list[str] = []

    async def handler(request):
        order.append("start")
        await asyncio.sleep(0.05)
        order.append("end")
        return Response(200, html="<p/>")

    respx.get("https://example.com/a").mock(side_effect=handler)
    respx.get("https://example.com/b").mock(side_effect=handler)
    fetcher = await _mk_fetcher()
    try:
        await asyncio.gather(
            fetcher.fetch(_Page("https://example.com/a"), _Site(id=1)),
            fetcher.fetch(_Page("https://example.com/b"), _Site(id=1)),
        )
    finally:
        await fetcher.aclose()

    # With a per-site lock, we never see start-start-end-end. Asserting the
    # full list also catches a fetch that never reached the handler.
    assert order == ["start", "end", "start", "end"]


# --- remote browser (Browserless /content REST API) --------------------------

_TOKEN = "kept"
_ENDPOINT = f"https://browser.example/content?token={_TOKEN}&timeout=90000"
_RENDERED = {"X-Response-Code": "200", "X-Response-URL": "https://example.com/final"}


def _endpoint_for(browserless_url=None, token=_TOKEN):
    from yas.config import Settings
    from yas.crawl.fetcher import browserless_endpoint

    kwargs = {} if browserless_url is None else {"browserless_url": browserless_url}
    return browserless_endpoint(Settings(anthropic_api_key="x", browserless_token=token, **kwargs))


def test_browserless_endpoint_none_without_token():
    assert _endpoint_for(token=None) is None
    assert _endpoint_for(token="") is None


def test_browserless_endpoint_default_is_the_cloud_content_api():
    assert _endpoint_for() == (
        f"https://production-sfo.browserless.io/content?token={_TOKEN}&timeout=90000"
    )


def test_browserless_endpoint_targets_content_api():
    assert _endpoint_for("https://browser.example/") == _ENDPOINT


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        # The old default and a self-hosted ws:// URL keep working unchanged.
        ("wss://browser.example", _ENDPOINT),
        ("ws://localhost:3000/", f"http://localhost:3000/content?token={_TOKEN}&timeout=90000"),
    ],
)
def test_browserless_endpoint_maps_websocket_scheme(configured, expected):
    assert _endpoint_for(configured) == expected


def test_browserless_endpoint_keeps_path_and_query_params():
    # A browser path such as /chromium prefixes the route; launch flags stay,
    # and a stale token is replaced rather than duplicated.
    assert _endpoint_for("wss://browser.example/chromium?stealth=true&token=stale") == (
        f"https://browser.example/chromium/content?stealth=true&token={_TOKEN}&timeout=90000"
    )


async def test_browser_fetch_without_endpoint_fails_cleanly():
    fetcher = DefaultFetcher()
    try:
        with pytest.raises(FetchError) as ei:
            await fetcher.fetch(_Page("https://example.com/p"), _Site(id=1, needs_browser=True))
        assert "YAS_BROWSERLESS_TOKEN" in ei.value.cause
    finally:
        await fetcher.aclose()


async def _browser_fetch(fetcher, url="https://example.com/p", site_id=1):
    return await fetcher.fetch(_Page(url), _Site(id=site_id, needs_browser=True))


@respx.mock
async def test_browser_fetch_posts_page_to_content_api():
    from yas.crawl.fetcher import _USER_AGENT

    route = respx.post(_ENDPOINT).mock(
        return_value=Response(200, html="<html>rendered</html>", headers=_RENDERED)
    )
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT)
    try:
        result = await _browser_fetch(fetcher)
    finally:
        await fetcher.aclose()

    assert result.used_browser is True
    assert result.html == "<html>rendered</html>"
    assert result.status_code == 200
    assert result.url == "https://example.com/final"
    assert json.loads(route.calls.last.request.content) == {
        "url": "https://example.com/p",
        "userAgent": {"userAgent": _USER_AGENT},
        "gotoOptions": {"waitUntil": "networkidle0", "timeout": 30000},
    }


@respx.mock
async def test_browser_fetch_without_site_headers_falls_back_to_request():
    respx.post(_ENDPOINT).mock(return_value=Response(200, html="<p/>"))
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT)
    try:
        result = await _browser_fetch(fetcher)
    finally:
        await fetcher.aclose()
    assert result.status_code == 200
    assert result.url == "https://example.com/p"


@respx.mock
async def test_browser_fetch_site_error_carries_site_status():
    # Browserless answers 200; the *site's* status rides in X-Response-Code.
    route = respx.post(_ENDPOINT).mock(
        return_value=Response(200, html="gone", headers={"X-Response-Code": "404"})
    )
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT)
    try:
        with pytest.raises(FetchError) as ei:
            await _browser_fetch(fetcher)
    finally:
        await fetcher.aclose()
    assert ei.value.status == 404
    assert ei.value.cause == "browser http 404"
    assert route.call_count == 1


@respx.mock
async def test_browser_fetch_retries_transient_refusal(_fast_backoffs):
    route = respx.post(_ENDPOINT).mock(
        side_effect=[Response(429), Response(503), Response(200, html="ok", headers=_RENDERED)]
    )
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT)
    try:
        result = await _browser_fetch(fetcher)
    finally:
        await fetcher.aclose()
    assert result.used_browser is True
    assert route.call_count == 3


@respx.mock
async def test_browser_fetch_gives_up_on_persistent_refusal(_fast_backoffs):
    route = respx.post(_ENDPOINT).mock(return_value=Response(429))
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT)
    try:
        with pytest.raises(FetchError) as ei:
            await _browser_fetch(fetcher)
    finally:
        await fetcher.aclose()
    # A Browserless refusal is not the site's status: back off, don't record 429.
    assert ei.value.status is None
    assert "429" in ei.value.cause
    assert route.call_count == 4


@respx.mock
async def test_browser_fetch_does_not_retry_rejected_token(_fast_backoffs):
    route = respx.post(_ENDPOINT).mock(
        return_value=Response(401, text=f"Unauthorized for {_ENDPOINT}")
    )
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT)
    try:
        with pytest.raises(FetchError) as ei:
            await _browser_fetch(fetcher)
    finally:
        await fetcher.aclose()
    assert route.call_count == 1
    assert ei.value.status is None
    assert "401" in ei.value.cause
    assert _TOKEN not in str(ei.value)


@respx.mock
async def test_browser_session_error_becomes_redacted_fetch_error():
    # e.g. a navigation timeout inside the remote browser, quoting the endpoint.
    respx.post(_ENDPOINT).mock(
        return_value=Response(400, text=f"TimeoutError: Navigation timeout ({_ENDPOINT})")
    )
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT)
    try:
        with pytest.raises(FetchError) as ei:
            await _browser_fetch(fetcher)
    finally:
        await fetcher.aclose()
    assert ei.value.status is None
    assert ei.value.cause.startswith("browser: 400 TimeoutError")
    assert _TOKEN not in str(ei.value)
    assert "token=***" in ei.value.cause


@respx.mock
async def test_browser_transport_error_redacts_token_and_drops_cause(_fast_backoffs):
    respx.post(_ENDPOINT).mock(side_effect=httpx.ConnectError(f"refused: {_ENDPOINT}"))
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT)
    try:
        with pytest.raises(FetchError) as ei:
            await _browser_fetch(fetcher)
    finally:
        await fetcher.aclose()
    assert _TOKEN not in str(ei.value)
    assert "token=***" in ei.value.cause
    # The chained cause would carry the raw URL into tracebacks and GlitchTip.
    assert ei.value.__cause__ is None
    assert ei.value.__suppress_context__ is True


@pytest.mark.parametrize("cap", [1, 2])
@respx.mock
async def test_browser_sessions_capped_across_sites(cap):
    state = {"active": 0, "peak": 0}

    async def handler(_request):
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        await asyncio.sleep(0.02)
        state["active"] -= 1
        return Response(200, html="<p/>", headers=_RENDERED)

    route = respx.post(_ENDPOINT).mock(side_effect=handler)
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT, browser_max_concurrency=cap)
    try:
        # Different sites, so the per-site locks don't serialize them.
        await asyncio.gather(*(_browser_fetch(fetcher, site_id=i) for i in range(4)))
    finally:
        await fetcher.aclose()
    assert state["peak"] == cap
    assert route.call_count == 4


@respx.mock
async def test_browser_fetch_with_malformed_site_status_header_is_taken_as_ok():
    respx.post(_ENDPOINT).mock(
        return_value=Response(200, html="<p/>", headers={"X-Response-Code": "n/a"})
    )
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT)
    try:
        result = await _browser_fetch(fetcher)
    finally:
        await fetcher.aclose()
    assert result.status_code == 200


def test_browserless_endpoint_does_not_double_the_content_route():
    assert _endpoint_for("https://browser.example/content") == _ENDPOINT
    assert _endpoint_for("https://browser.example/chromium/content/") == (
        f"https://browser.example/chromium/content?token={_TOKEN}&timeout=90000"
    )


@respx.mock
async def test_browser_error_body_is_redacted_before_truncation():
    # The token straddles the 300-character cut: truncating first would leave a
    # partial token that neither the exact replace nor the token= regex matches.
    prefix = '{"error":"invalid key","key":"'
    body = prefix + "x" * (298 - len(prefix)) + _TOKEN + '"}'
    assert body[:300].endswith("x" + _TOKEN[:2])  # truncating first leaves "...xke"
    respx.post(_ENDPOINT).mock(return_value=Response(401, text=body))
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT)
    try:
        with pytest.raises(FetchError) as ei:
            await _browser_fetch(fetcher)
    finally:
        await fetcher.aclose()
    assert "x" + _TOKEN[:2] not in ei.value.cause


@respx.mock
async def test_browser_post_does_not_follow_redirects():
    # httpx would re-issue a redirected POST as a body-less GET.
    route = respx.post(_ENDPOINT).mock(
        return_value=Response(301, headers={"Location": "https://elsewhere.example/content"})
    )
    other = respx.get(url__startswith="https://elsewhere.example").mock(return_value=Response(200))
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT)
    try:
        with pytest.raises(FetchError) as ei:
            await _browser_fetch(fetcher)
    finally:
        await fetcher.aclose()
    assert route.call_count == 1
    assert other.call_count == 0
    assert ei.value.status is None
    assert "YAS_BROWSERLESS_URL" in ei.value.cause


@respx.mock
async def test_browser_read_timeout_is_not_retried(_fast_backoffs):
    # The request reached Browserless, which may have rendered (and billed) it.
    route = respx.post(_ENDPOINT).mock(side_effect=httpx.ReadTimeout("slow"))
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT)
    try:
        with pytest.raises(FetchError) as ei:
            await _browser_fetch(fetcher)
    finally:
        await fetcher.aclose()
    assert route.call_count == 1
    assert ei.value.status is None


@respx.mock
async def test_browser_connect_timeout_is_retried(_fast_backoffs):
    route = respx.post(_ENDPOINT).mock(
        side_effect=[httpx.ConnectTimeout("slow"), Response(200, html="ok", headers=_RENDERED)]
    )
    fetcher = DefaultFetcher(browser_endpoint=_ENDPOINT)
    try:
        result = await _browser_fetch(fetcher)
    finally:
        await fetcher.aclose()
    assert result.used_browser is True
    assert route.call_count == 2
