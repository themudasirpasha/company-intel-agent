"""Independent company enrichment signal collectors."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any, Literal, TypedDict, TypeVar

SignalStatus = Literal["ok", "failed"]
T = TypeVar("T")


class SignalResult(TypedDict):
    """Structured output returned by every enrichment collector."""

    source: str
    status: SignalStatus
    text: str
    data: Any
    error: str | None
    duration_ms: int


def make_ok_result(
    source: str,
    *,
    text: str,
    data: Any = None,
    duration_ms: int = 0,
) -> SignalResult:
    """Build a successful SignalResult."""
    return {
        "source": source,
        "status": "ok",
        "text": text,
        "data": data,
        "error": None,
        "duration_ms": duration_ms,
    }


def make_failed_result(
    source: str,
    error: str,
    *,
    data: Any = None,
    duration_ms: int = 0,
) -> SignalResult:
    """Build a failed SignalResult."""
    return {
        "source": source,
        "status": "failed",
        "text": "",
        "data": data,
        "error": error,
        "duration_ms": duration_ms,
    }


def retry_with_backoff(
    fn: Callable[[], T],
    *,
    retries: int = 2,
    backoff_seconds: float = 0.5,
    sleep_fn: Callable[[float], None] = time.sleep,
    should_retry: Callable[[Exception], bool] | None = None,
) -> T:
    """Run ``fn`` with bounded retries and exponential backoff."""
    attempt = 0
    while True:
        try:
            return fn()
        except Exception as exc:
            can_retry = attempt < retries and (should_retry(exc) if should_retry else True)
            if not can_retry:
                raise
            delay = backoff_seconds * (2**attempt)
            if delay > 0:
                sleep_fn(delay)
            attempt += 1


def collect_all_signals(
    company_name: str,
    domain: str,
    *,
    browser: Any = None,
) -> list[SignalResult]:
    """Run all three independent signal collectors; one failure never stops others."""
    from app.enrich.news import fetch_google_news
    from app.enrich.website import fetch_website
    from app.enrich.wikipedia import fetch_wikipedia_summary

    collectors: list[tuple[str, Callable[[], SignalResult]]] = [
        ("website", lambda: fetch_website(domain, browser=browser)),
        ("google_news", lambda: fetch_google_news(company_name, domain=domain)),
        ("wikipedia", lambda: fetch_wikipedia_summary(company_name, domain=domain)),
    ]

    results: list[SignalResult] = []
    for source, collector in collectors:
        try:
            results.append(collector())
        except Exception as exc:  # Defensive guard; collectors themselves never raise.
            results.append(make_failed_result(source, f"{type(exc).__name__}: {exc}"))
    return results


__all__ = [
    "SignalResult",
    "SignalStatus",
    "collect_all_signals",
    "make_failed_result",
    "make_ok_result",
    "retry_with_backoff",
]
