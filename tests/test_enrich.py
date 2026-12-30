from urllib.parse import parse_qs, urlparse

import httpx

from app.enrich import collect_all_signals
from app.enrich.news import fetch_google_news
from app.enrich.website import (
    LOW_MEMORY_CHROMIUM_ARGS,
    _block_heavy_resources,
    _clean_text,
    _collect_pages_within_budget,
    _load_page_text,
    _looks_blocked,
    fetch_website,
    get_default_nav_timeout_ms,
    get_default_total_budget_s,
)
from app.enrich.wikipedia import fetch_wikipedia_summary

SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Google News</title>
    <item>
      <title>Unrelated market wrap - Finance Daily</title>
      <link>https://news.example.com/unrelated</link>
      <pubDate>Sun, 09 Nov 2025 10:00:00 GMT</pubDate>
      <source url="https://finance.example.com">Finance Daily</source>
    </item>
    <item>
      <title>Acme Corp raises Series B - TechCrunch</title>
      <link>https://news.example.com/acme-series-b</link>
      <pubDate>Mon, 10 Nov 2025 12:00:00 GMT</pubDate>
      <source url="https://techcrunch.com">TechCrunch</source>
    </item>
    <item>
      <title>Acme Corp expands logistics team - Reuters</title>
      <link>https://news.example.com/acme-hiring</link>
      <pubDate>Tue, 11 Nov 2025 09:00:00 GMT</pubDate>
      <source url="https://reuters.com">Reuters</source>
    </item>
  </channel>
</rss>
"""


def test_google_news_builds_domain_query_and_filters_relevant_headlines() -> None:
    seen_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert "news.google.com/rss/search" in str(request.url)
        qs = parse_qs(urlparse(str(request.url)).query)
        seen_queries.append(qs["q"][0])
        return httpx.Response(200, text=SAMPLE_RSS)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = fetch_google_news(
            "Acme Corp",
            domain="https://www.acme.com/about",
            max_items=1,
            client=client,
        )

    assert seen_queries == ['"Acme Corp" "acme.com"']
    assert result["source"] == "google_news"
    assert result["status"] == "ok"
    assert result["error"] is None
    items = result["data"]["items"]
    assert len(items) == 1
    assert items[0]["title"] == "Acme Corp raises Series B - TechCrunch"
    assert items[0]["published"] == "Mon, 10 Nov 2025 12:00:00 GMT"
    assert items[0]["link"] == "https://news.example.com/acme-series-b"
    assert "Series B" in result["text"]


def test_google_news_uses_company_query_when_no_domain() -> None:
    seen_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        qs = parse_qs(urlparse(str(request.url)).query)
        seen_queries.append(qs["q"][0])
        return httpx.Response(200, text=SAMPLE_RSS)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = fetch_google_news("Acme Corp", client=client)

    assert seen_queries == ['"Acme Corp company"']
    assert result["status"] == "ok"


def test_google_news_word_match_rejects_partial_and_unrelated_headlines() -> None:
    rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item><title>Xbox sales surge in holiday quarter</title></item>
      <item><title>Inbox productivity tips for teams</title></item>
    </channel></rss>
    """

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=rss)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = fetch_google_news("Box", domain="box.com", client=client)

    assert result["status"] == "failed"
    assert result["error"] == "no relevant headlines"


def test_google_news_retries_on_503_then_succeeds() -> None:
    attempts = {"count": 0}
    sleeps: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(503, text="Service unavailable")
        return httpx.Response(200, text=SAMPLE_RSS)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = fetch_google_news(
            "Acme Corp",
            client=client,
            retries=2,
            backoff_seconds=0.1,
            sleep_fn=sleeps.append,
        )

    assert result["status"] == "ok"
    assert attempts["count"] == 2
    assert sleeps == [0.1]


def test_google_news_bad_xml_returns_failed_without_raising() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<rss><broken>")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = fetch_google_news("Acme Corp", client=client, retries=0)

    assert result["source"] == "google_news"
    assert result["status"] == "failed"
    assert result["error"] is not None


def test_wikipedia_summary_ok() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "en.wikipedia.org/api/rest_v1/page/summary/Acme_Corp" in str(request.url)
        return httpx.Response(
            200,
            json={
                "type": "standard",
                "title": "Acme Corp",
                "description": "American logistics company",
                "extract": "Acme Corp provides B2B freight automation.",
                "content_urls": {
                    "desktop": {"page": "https://en.wikipedia.org/wiki/Acme_Corp"}
                },
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = fetch_wikipedia_summary("Acme Corp", client=client)

    assert result["source"] == "wikipedia"
    assert result["status"] == "ok"
    assert result["error"] is None
    assert "B2B freight automation" in result["text"]
    assert result["data"]["url"] == "https://en.wikipedia.org/wiki/Acme_Corp"


def test_wikipedia_404_does_not_retry_and_falls_back_to_domain_search() -> None:
    summary_attempts = {"initial": 0}
    search_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        path = urlparse(url).path
        if path.endswith("/page/summary/Stripe"):
            summary_attempts["initial"] += 1
            return httpx.Response(404, json={"title": "Not found"})
        if "/w/api.php" in url:
            qs = parse_qs(urlparse(url).query)
            q = qs["srsearch"][0]
            search_queries.append(q)
            if q == "Stripe company":
                return httpx.Response(
                    200,
                    json={"query": {"search": [{"title": "Striped bass"}]}},
                )
            if q == "Stripe stripe.com":
                return httpx.Response(
                    200,
                    json={"query": {"search": [{"title": "Stripe, Inc."}]}},
                )
        if "/page/summary/Striped_bass" in url:
            return httpx.Response(
                200,
                json={
                    "type": "standard",
                    "title": "Striped bass",
                    "extract": "A fish found along the Atlantic coast.",
                },
            )
        if "/page/summary/Stripe%2C_Inc." in url:
            return httpx.Response(
                200,
                json={
                    "type": "standard",
                    "title": "Stripe, Inc.",
                    "description": "Financial services company",
                    "extract": "Stripe, Inc. operates payment infrastructure at stripe.com.",
                    "content_urls": {
                        "desktop": {"page": "https://en.wikipedia.org/wiki/Stripe,_Inc."}
                    },
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = fetch_wikipedia_summary(
            "Stripe",
            domain="https://www.stripe.com",
            client=client,
            retries=3,
            sleep_fn=lambda _s: None,
        )

    assert summary_attempts["initial"] == 1
    assert search_queries == ["Stripe company", "Stripe stripe.com"]
    assert result["status"] == "ok"
    assert result["data"]["title"] == "Stripe, Inc."
    assert result["data"]["fallback_query"] == "Stripe stripe.com"


def test_wikipedia_disambiguation_falls_back_to_search() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if urlparse(url).path.replace("/api/rest_v1", "") == "/page/summary/Acme":
            return httpx.Response(
                200,
                json={"type": "disambiguation", "title": "Acme", "extract": "Acme may refer to..."},
            )
        if "/w/api.php" in url:
            return httpx.Response(
                200,
                json={"query": {"search": [{"title": "Acme Corporation"}]}},
            )
        if "/page/summary/Acme_Corporation" in url:
            return httpx.Response(
                200,
                json={
                    "type": "standard",
                    "title": "Acme Corporation",
                    "extract": "Acme Corporation is a B2B manufacturing company.",
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = fetch_wikipedia_summary("Acme", domain="acme.com", client=client)

    assert result["status"] == "ok"
    assert result["data"]["title"] == "Acme Corporation"
    assert result["data"]["fallback_query"] == "Acme company"


def test_wikipedia_disambiguation_without_relevant_fallback_returns_failed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/page/summary/Acme" in url:
            return httpx.Response(
                200,
                json={"type": "disambiguation", "title": "Acme", "extract": "Acme may refer to..."},
            )
        if "/w/api.php" in url:
            return httpx.Response(
                200,
                json={"query": {"search": [{"title": "Unrelated Topic"}]}},
            )
        if "/page/summary/Unrelated_Topic" in url:
            return httpx.Response(
                200,
                json={
                    "type": "standard",
                    "title": "Unrelated Topic",
                    "extract": "Something completely different.",
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = fetch_wikipedia_summary("Acme", client=client)

    assert result["status"] == "failed"
    assert "disambiguation" in (result["error"] or "").lower()


def test_wikipedia_retries_on_transient_500() -> None:
    attempts = {"count": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(500)
        return httpx.Response(
            200,
            json={
                "type": "standard",
                "title": "Acme Corp",
                "extract": "Acme Corp is a B2B software vendor.",
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = fetch_wikipedia_summary(
            "Acme Corp",
            client=client,
            retries=2,
            sleep_fn=lambda _s: None,
        )

    assert result["status"] == "ok"
    assert attempts["count"] == 2


def test_website_bad_url_returns_failed_without_raising() -> None:
    result = fetch_website("not a valid url")
    assert result["source"] == "website"
    assert result["status"] == "failed"
    assert result["error"] is not None


def test_website_respects_total_time_budget_and_keeps_homepage() -> None:
    now = {"t": 0.0}
    visited: list[tuple[str, int]] = []

    def fake_clock() -> float:
        return now["t"]

    def fake_load(url: str, timeout_ms: int):
        visited.append((url, timeout_ms))
        # Simulate slow homepage consuming 14s of a 15s total budget.
        now["t"] += 14.0
        return (
            "Acme builds B2B workflow automation software for operations teams.",
            None,
            [{"href": "/about", "text": "About"}, {"href": "/careers", "text": "Careers"}],
        )

    payload = _collect_pages_within_budget(
        "acme.com",
        load_page=fake_load,
        timeout_ms=7_000,
        total_budget_s=15.0,
        max_total_chars=8_000,
        clock=fake_clock,
    )

    assert len(visited) == 1
    assert visited[0] == ("https://acme.com", 7_000)
    assert payload["data"]["budget_exhausted"] is True
    assert len(payload["data"]["pages"]) == 1
    assert "workflow automation" in payload["text"]


def test_website_scraper_success_and_retries() -> None:
    attempts = {"count": 0}

    def fake_scraper(domain: str, **_kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise TimeoutError("Timed out")
        return {
            "text": f"[HOMEPAGE] (https://{domain})\nWe automate freight billing.",
            "data": {"domain": domain, "pages": [{"label": "homepage"}]},
        }

    result = fetch_website(
        "https://www.acme.com/pricing",
        scraper_fn=fake_scraper,
        retries=1,
        sleep_fn=lambda _s: None,
    )

    assert result["source"] == "website"
    assert result["status"] == "ok"
    assert attempts["count"] == 2
    assert "automate freight billing" in result["text"]


def test_website_captcha_does_not_retry() -> None:
    attempts = {"count": 0}

    def blocked_scraper(_domain: str, **_kwargs):
        attempts["count"] += 1
        raise RuntimeError("Blocked by challenge/CAPTCHA or access gate")

    result = fetch_website(
        "acme.com",
        scraper_fn=blocked_scraper,
        retries=2,
        sleep_fn=lambda _s: None,
    )

    assert result["status"] == "failed"
    assert attempts["count"] == 1


def test_website_helpers_cap_length_and_detect_captcha() -> None:
    assert _clean_text("hello   world  " * 20, max_chars=25).endswith("...")
    assert len(_clean_text("a" * 100, max_chars=20)) == 23
    assert _looks_blocked("Just a moment...", "Checking your browser") is True
    assert _looks_blocked("Acme Corp", "B2B supply chain automation platform") is False


def test_website_blocks_private_resolved_ip_and_heavy_resources() -> None:
    assert "--disable-dev-shm-usage" in LOW_MEMORY_CHROMIUM_ARGS

    def private_resolver(_host: str, _port):
        return [(2, 1, 6, "", ("127.0.0.1", 0))]

    scraper_called = {"flag": False}

    def fake_scraper(_domain: str, **_kwargs):
        scraper_called["flag"] = True
        return {"text": "should not run", "data": {}}

    result = fetch_website(
        "https://sneaky.example.com",
        scraper_fn=fake_scraper,
        resolver_fn=private_resolver,
    )
    assert result["status"] == "failed"
    assert "non-public" in (result["error"] or "").lower()
    assert scraper_called["flag"] is False

    class FakeRequest:
        def __init__(self, rtype: str) -> None:
            self.resource_type = rtype

    class FakeRoute:
        def __init__(self, rtype: str) -> None:
            self.request = FakeRequest(rtype)
            self.action: str | None = None

        def abort(self) -> None:
            self.action = "abort"

        def continue_(self) -> None:
            self.action = "continue"

    for blocked in ("image", "media", "font", "stylesheet"):
        route = FakeRoute(blocked)
        _block_heavy_resources(route)
        assert route.action == "abort"

    doc_route = FakeRoute("document")
    _block_heavy_resources(doc_route)
    assert doc_route.action == "continue"


def test_website_env_timeout_defaults_and_overrides(monkeypatch) -> None:
    monkeypatch.delenv("WEBSITE_NAV_TIMEOUT_S", raising=False)
    monkeypatch.delenv("WEBSITE_BUDGET_S", raising=False)
    assert get_default_nav_timeout_ms() == 60_000
    assert get_default_total_budget_s() == 90.0

    monkeypatch.setenv("WEBSITE_NAV_TIMEOUT_S", "45")
    monkeypatch.setenv("WEBSITE_BUDGET_S", "75")
    assert get_default_nav_timeout_ms() == 45_000
    assert get_default_total_budget_s() == 75.0


def test_website_wait_until_commit_keeps_text_on_timeout() -> None:
    seen_goto: dict[str, object] = {}

    class SlowFakePage:
        url = "https://acme.example.com/"

        def goto(self, url: str, *, wait_until: str, timeout: int):
            seen_goto["url"] = url
            seen_goto["wait_until"] = wait_until
            seen_goto["timeout"] = timeout
            raise TimeoutError("Page.goto: Timeout 60000ms exceeded")

        def title(self) -> str:
            return "Acme Logistics"

        def evaluate(self, script: str):
            if "querySelectorAll('a[href]')" in script:
                return [{"href": "/about", "text": "About"}]
            return "Acme automates B2B freight and warehouse operations at scale."

    def public_resolver(_host: str, _port):
        return [(2, 1, 6, "", ("93.184.216.34", 0))]

    text, skip_reason, links = _load_page_text(
        SlowFakePage(),
        "https://acme.example.com",
        timeout_ms=60_000,
        max_page_chars=3_500,
        resolver_fn=public_resolver,
    )

    assert seen_goto == {
        "url": "https://acme.example.com",
        "wait_until": "commit",
        "timeout": 60_000,
    }
    assert skip_reason is None
    assert text is not None and "automates B2B freight" in text
    assert links == [{"href": "/about", "text": "About"}]


def test_one_failure_does_not_stop_other_collectors(monkeypatch) -> None:
    def boom_website(_domain: str):
        raise RuntimeError("Simulated Playwright crash")

    def ok_news(_name: str, *, domain: str | None = None):
        assert domain == "not-a-real-url"
        return {
            "source": "google_news",
            "status": "ok",
            "text": "- Acme raises funding",
            "data": {"items": [{"title": "Acme raises funding"}]},
            "error": None,
            "duration_ms": 5,
        }

    def ok_wiki(_name: str, *, domain: str | None = None):
        assert domain == "not-a-real-url"
        return {
            "source": "wikipedia",
            "status": "ok",
            "text": "Acme is a B2B company.",
            "data": {"title": "Acme"},
            "error": None,
            "duration_ms": 4,
        }

    monkeypatch.setattr("app.enrich.website.fetch_website", boom_website)
    monkeypatch.setattr("app.enrich.news.fetch_google_news", ok_news)
    monkeypatch.setattr("app.enrich.wikipedia.fetch_wikipedia_summary", ok_wiki)

    results = collect_all_signals("Acme", "not-a-real-url")
    by_source = {r["source"]: r for r in results}

    assert by_source["website"]["status"] == "failed"
    assert by_source["google_news"]["status"] == "ok"
    assert by_source["wikipedia"]["status"] == "ok"
