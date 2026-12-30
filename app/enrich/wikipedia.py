"""Wikipedia REST summary enrichment collector via plain HTTP (httpx)."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx

from app.domain import normalize_domain
from app.enrich import SignalResult, make_failed_result, make_ok_result, retry_with_backoff

SOURCE = "wikipedia"
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_SEARCH_LIMIT = 5
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
USER_AGENT = "CompanyIntelAgent/1.0 (https://example.com/company-intel-agent)"
SEARCH_API_URL = "https://en.wikipedia.org/w/api.php"
SUMMARY_BASE_URL = "https://en.wikipedia.org/api/rest_v1/page/summary"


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


def _mentions_company(text: str, company_name: str, norm_domain: str | None) -> bool:
    """Return True if text mentions the company name (word match) or domain."""
    if not text:
        return False
    name_pattern = re.compile(rf"(?<!\w){re.escape(company_name)}(?!\w)", re.IGNORECASE)
    if name_pattern.search(text):
        return True
    return bool(norm_domain and norm_domain.lower() in text.lower())


def _http_get(
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
    timeout_s: float,
    client: httpx.Client | None,
    allow_404: bool = False,
) -> httpx.Response:
    if client is not None:
        response = client.get(url, headers=headers, params=params, timeout=timeout_s)
    else:
        with httpx.Client(follow_redirects=True, timeout=timeout_s) as owned:
            response = owned.get(url, headers=headers, params=params)
    if allow_404 and response.status_code == 404:
        return response
    response.raise_for_status()
    return response


def _format_summary_result(
    payload: dict[str, Any],
    fallback_title: str,
    *,
    duration_ms: int,
    fallback_query: str | None = None,
) -> SignalResult:
    resolved_title = str(payload.get("title", fallback_title)).strip()
    description = str(payload.get("description", "")).strip()
    extract = str(payload.get("extract", "")).strip()
    page_url = (
        payload.get("content_urls", {}).get("desktop", {}).get("page", "")
        if isinstance(payload.get("content_urls"), dict)
        else ""
    )

    parts = [resolved_title]
    if description:
        parts.append(f"({description})")
    text = f"{' '.join(parts)}: {extract}"

    data: dict[str, Any] = {
        "title": resolved_title,
        "description": description,
        "extract": extract,
        "url": page_url,
    }
    if fallback_query is not None:
        data["fallback_query"] = fallback_query

    return make_ok_result(SOURCE, text=text, data=data, duration_ms=duration_ms)


def _fetch_summary_payload(
    title: str,
    *,
    headers: dict[str, str],
    timeout_s: float,
    retries: int,
    backoff_seconds: float,
    client: httpx.Client | None,
    sleep_fn: Callable[[float], None],
) -> tuple[int, dict[str, Any]]:
    slug = quote(title.replace(" ", "_"), safe="")
    url = f"{SUMMARY_BASE_URL}/{slug}"
    response = retry_with_backoff(
        lambda: _http_get(
            url,
            headers=headers,
            timeout_s=timeout_s,
            client=client,
            allow_404=True,
        ),
        retries=retries,
        backoff_seconds=backoff_seconds,
        sleep_fn=sleep_fn,
        should_retry=_is_retryable,
    )
    if response.status_code == 404:
        return 404, {}
    data = response.json()
    return response.status_code, data if isinstance(data, dict) else {}


def _search_wikipedia(
    query: str,
    *,
    headers: dict[str, str],
    timeout_s: float,
    retries: int,
    backoff_seconds: float,
    client: httpx.Client | None,
    sleep_fn: Callable[[float], None],
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "action": "query",
        "list": "search",
        "format": "json",
        "srlimit": DEFAULT_SEARCH_LIMIT,
        "srsearch": query,
    }
    response = retry_with_backoff(
        lambda: _http_get(
            SEARCH_API_URL,
            headers=headers,
            params=params,
            timeout_s=timeout_s,
            client=client,
        ),
        retries=retries,
        backoff_seconds=backoff_seconds,
        sleep_fn=sleep_fn,
        should_retry=_is_retryable,
    )
    payload = response.json()
    results = payload.get("query", {}).get("search", []) if isinstance(payload, dict) else []
    return [item for item in results if isinstance(item, dict) and item.get("title")]


def fetch_wikipedia_summary(
    company_name: str,
    *,
    domain: str | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    retries: int = 2,
    backoff_seconds: float = 0.5,
    client: httpx.Client | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> SignalResult:
    """Fetch a company's summary from Wikipedia REST v1 with search API fallback."""
    started = time.monotonic()

    def _elapsed_ms() -> int:
        return int((time.monotonic() - started) * 1000)

    title = company_name.strip()
    if not title:
        return make_failed_result(SOURCE, "Company name is empty", duration_ms=_elapsed_ms())

    norm_domain = _normalize_optional_domain(domain)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}

    try:
        status_code, payload = _fetch_summary_payload(
            title,
            headers=headers,
            timeout_s=timeout_s,
            retries=retries,
            backoff_seconds=backoff_seconds,
            client=client,
            sleep_fn=sleep_fn,
        )

        page_type = str(payload.get("type", "")).lower()
        extract = str(payload.get("extract", "")).strip()

        if status_code == 200 and page_type != "disambiguation" and extract:
            return _format_summary_result(payload, title, duration_ms=_elapsed_ms())

        # Direct summary was 404, disambiguation, or empty: fall back to search API.
        queries = [f"{title} company"]
        if norm_domain:
            queries.append(f"{title} {norm_domain}")

        attempted_titles: set[str] = {title.lower()}
        for search_query in queries:
            candidates = _search_wikipedia(
                search_query,
                headers=headers,
                timeout_s=timeout_s,
                retries=retries,
                backoff_seconds=backoff_seconds,
                client=client,
                sleep_fn=sleep_fn,
            )
            for candidate in candidates:
                cand_title = str(candidate["title"]).strip()
                if not cand_title or cand_title.lower() in attempted_titles:
                    continue
                attempted_titles.add(cand_title.lower())

                cand_status, cand_payload = _fetch_summary_payload(
                    cand_title,
                    headers=headers,
                    timeout_s=timeout_s,
                    retries=retries,
                    backoff_seconds=backoff_seconds,
                    client=client,
                    sleep_fn=sleep_fn,
                )
                if cand_status != 200:
                    continue
                cand_type = str(cand_payload.get("type", "")).lower()
                cand_extract = str(cand_payload.get("extract", "")).strip()
                if cand_type == "disambiguation" or not cand_extract:
                    continue

                if _mentions_company(cand_extract, title, norm_domain):
                    return _format_summary_result(
                        cand_payload,
                        cand_title,
                        duration_ms=_elapsed_ms(),
                        fallback_query=search_query,
                    )

        reason = (
            "Wikipedia returned a disambiguation page and no relevant fallback was found"
            if page_type == "disambiguation"
            else "No relevant Wikipedia page found"
        )
        return make_failed_result(
            SOURCE,
            reason,
            data={"query": title, "domain": norm_domain},
            duration_ms=_elapsed_ms(),
        )
    except Exception as exc:
        return make_failed_result(
            SOURCE,
            f"{type(exc).__name__}: {exc}",
            data={"query": title, "domain": norm_domain},
            duration_ms=_elapsed_ms(),
        )
