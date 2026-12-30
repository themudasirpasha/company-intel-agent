"""Google News RSS enrichment collector via plain HTTP (httpx)."""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any
from urllib.parse import quote_plus

import httpx

from app.domain import normalize_domain
from app.enrich import SignalResult, make_failed_result, make_ok_result, retry_with_backoff

SOURCE = "google_news"
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_MAX_ITEMS = 5
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def _is_retryable(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_STATUS_CODES
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


def _normalize_optional_domain(domain: str | None) -> str | None:
    if not domain:
        return None
    try:
        return normalize_domain(domain)
    except ValueError:
        return None


def _build_query(company_name: str, norm_domain: str | None) -> str:
    if norm_domain:
        return f'"{company_name}" "{norm_domain}"'
    return f'"{company_name} company"'


def _headline_mentions_company(title: str, company_name: str) -> bool:
    pattern = re.compile(rf"(?<!\w){re.escape(company_name)}(?!\w)", re.IGNORECASE)
    return bool(pattern.search(title))


def _parse_rss_items(
    xml_text: str,
    *,
    company_name: str,
    max_items: int,
) -> list[dict[str, str]]:
    root = ET.fromstring(xml_text)
    items: list[dict[str, str]] = []
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        if not title or not _headline_mentions_company(title, company_name):
            continue
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        source_el = item.find("source")
        publisher = (source_el.text or "").strip() if source_el is not None else ""
        items.append(
            {
                "title": title,
                "published": pub_date,
                "link": link,
                "source": publisher,
            }
        )
        if len(items) >= max_items:
            break
    return items


def _format_headlines(items: list[dict[str, str]]) -> str:
    lines: list[str] = []
    for item in items:
        date_part = f" ({item['published']})" if item["published"] else ""
        link_part = f" - {item['link']}" if item["link"] else ""
        lines.append(f"- {item['title']}{date_part}{link_part}")
    return "\n".join(lines)


def fetch_google_news(
    company_name: str,
    *,
    domain: str | None = None,
    max_items: int = DEFAULT_MAX_ITEMS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    retries: int = 2,
    backoff_seconds: float = 0.5,
    client: httpx.Client | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> SignalResult:
    """Fetch top relevant Google News RSS headlines for a company."""
    started = time.monotonic()

    def _elapsed_ms() -> int:
        return int((time.monotonic() - started) * 1000)

    name = company_name.strip()
    if not name:
        return make_failed_result(SOURCE, "Company name is empty", duration_ms=_elapsed_ms())

    norm_domain = _normalize_optional_domain(domain)
    query = _build_query(name, norm_domain)
    encoded = quote_plus(query)
    url = f"https://news.google.com/rss/search?q={encoded}&hl=en-US&gl=US&ceid=US:en"

    def _request() -> list[dict[str, str]]:
        if client is not None:
            response = client.get(url, timeout=timeout_s)
            response.raise_for_status()
            return _parse_rss_items(response.text, company_name=name, max_items=max_items)
        with httpx.Client(follow_redirects=True, timeout=timeout_s) as owned:
            response = owned.get(url)
            response.raise_for_status()
            return _parse_rss_items(response.text, company_name=name, max_items=max_items)

    try:
        items: list[dict[str, Any]] = retry_with_backoff(
            _request,
            retries=retries,
            backoff_seconds=backoff_seconds,
            sleep_fn=sleep_fn,
            should_retry=_is_retryable,
        )
        if not items:
            return make_failed_result(
                SOURCE,
                "no relevant headlines",
                data={"query": query, "items": []},
                duration_ms=_elapsed_ms(),
            )
        return make_ok_result(
            SOURCE,
            text=_format_headlines(items),
            data={"query": query, "items": items},
            duration_ms=_elapsed_ms(),
        )
    except Exception as exc:
        return make_failed_result(
            SOURCE,
            f"{type(exc).__name__}: {exc}",
            data={"query": query, "items": []},
            duration_ms=_elapsed_ms(),
        )
