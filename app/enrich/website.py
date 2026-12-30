"""Website enrichment collector using real Playwright browser automation.

Public pages only. Never attempts to log in or solve CAPTCHAs.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any
from urllib.parse import urljoin

from app.domain import assert_public_host, normalize_domain
from app.enrich import SignalResult, make_failed_result, make_ok_result, retry_with_backoff

SOURCE = "website"
DEFAULT_TIMEOUT_MS = 7_000
DEFAULT_TOTAL_BUDGET_S = 15.0
MIN_SUBPAGE_BUDGET_S = 1.5
DEFAULT_MAX_PAGE_CHARS = 3_500
DEFAULT_MAX_TOTAL_CHARS = 8_000
DEFAULT_ABOUT_PATHS = ("/about", "/about-us")
DEFAULT_CAREERS_PATHS = ("/careers", "/jobs")
LOW_MEMORY_CHROMIUM_ARGS = (
    "--disable-dev-shm-usage",
    "--no-sandbox",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
)
BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
USER_AGENT = (
    "Mozilla/5.0 (compatible; CompanyIntelAgent/1.0; +https://example.com/bot)"
)

_BLOCK_PATTERNS = re.compile(
    r"(verify you are human|captcha|attention required!?\s*\|\s*cloudflare|"
    r"just a moment\.\.\.|checking your browser|access denied)",
    re.IGNORECASE,
)

_EXTRACT_VISIBLE_TEXT_JS = """
() => {
  const removeSelectors = [
    'script', 'style', 'noscript', 'svg', 'iframe', 'template',
    'nav', 'header', 'footer', 'aside', 'form',
    '[role="navigation"]', '[role="banner"]', '[role="contentinfo"]',
    '[aria-hidden="true"]', '.cookie-banner', '#cookie-banner',
    '.cookie-consent', '#onetrust-consent-sdk'
  ];
  const clone = document.body ? document.body.cloneNode(true) : null;
  if (!clone) return '';
  for (const sel of removeSelectors) {
    clone.querySelectorAll(sel).forEach(el => el.remove());
  }
  return (clone.innerText || clone.textContent || '').replace(/\\s+/g, ' ').trim();
}
"""

_DISCOVER_LINKS_JS = """
() => {
  const anchors = Array.from(document.querySelectorAll('a[href]'));
  return anchors.map(a => ({
    href: a.getAttribute('href') || '',
    text: (a.innerText || a.textContent || '').trim().toLowerCase()
  })).slice(0, 200);
}
"""


def _clean_text(raw: str, max_chars: int) -> str:
    collapsed = re.sub(r"\s+", " ", raw).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[:max_chars].rstrip() + "..."


def _looks_blocked(title: str, text: str) -> bool:
    sample = f"{title}\n{text[:600]}"
    return bool(_BLOCK_PATTERNS.search(sample))


def _remaining_timeout_ms(
    deadline: float,
    per_page_timeout_ms: int,
    clock: Callable[[], float],
) -> int:
    remaining_ms = int((deadline - clock()) * 1000)
    return max(0, min(per_page_timeout_ms, remaining_ms))


def _discover_candidate_urls(
    base_url: str,
    links: list[dict[str, str]],
) -> tuple[list[str], list[str]]:
    about_urls: list[str] = []
    careers_urls: list[str] = []
    seen: set[str] = {base_url.rstrip("/")}

    base_host = normalize_domain(base_url)

    def _add(target: list[str], href: str) -> None:
        full = urljoin(base_url, href).split("#", 1)[0].split("?", 1)[0].rstrip("/")
        if not full.startswith(("http://", "https://")) or full in seen:
            return
        try:
            if normalize_domain(full) != base_host:
                return
        except ValueError:
            return
        seen.add(full)
        target.append(full)

    for link in links:
        href = link.get("href", "")
        label = link.get("text", "")
        lowered = href.lower()
        if any(k in lowered or k in label for k in ("about", "company", "who-we-are")):
            _add(about_urls, href)
        elif any(k in lowered or k in label for k in ("career", "jobs", "join-us", "hiring")):
            _add(careers_urls, href)

    for path in DEFAULT_ABOUT_PATHS:
        _add(about_urls, path)
    for path in DEFAULT_CAREERS_PATHS:
        _add(careers_urls, path)

    return about_urls[:2], careers_urls[:2]


def _block_heavy_resources(route: Any) -> None:
    """Abort images, media, and fonts to keep Chromium memory low."""
    try:
        if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
            route.abort()
            return
    except Exception:
        pass
    with suppress(Exception):
        route.continue_()


def _load_page_text(
    page: Any,
    url: str,
    *,
    timeout_ms: int,
    max_page_chars: int,
    resolver_fn: Callable[..., list[Any]] | None = None,
) -> tuple[str | None, str | None, list[dict[str, str]]]:
    """Visit a public URL and return (text, skip_reason, links)."""
    response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    if response is not None:
        final_url = getattr(response, "url", "")
        if final_url:
            assert_public_host(final_url, resolver=resolver_fn)
        if response.status >= 400:
            return None, f"HTTP {response.status}", []

    try:
        title = page.title() or ""
    except Exception:
        title = ""

    raw_text = str(page.evaluate(_EXTRACT_VISIBLE_TEXT_JS) or "")
    if _looks_blocked(title, raw_text):
        return None, "Blocked by challenge/CAPTCHA or access gate", []

    cleaned = _clean_text(raw_text, max_page_chars)
    if len(cleaned) < 20:
        return None, "Insufficient visible text", []

    try:
        links = page.evaluate(_DISCOVER_LINKS_JS) or []
    except Exception:
        links = []
    if not isinstance(links, list):
        links = []
    return cleaned, None, links


def _collect_pages_within_budget(
    domain: str,
    *,
    load_page: Callable[[str, int], tuple[str | None, str | None, list[dict[str, str]]]],
    timeout_ms: int,
    total_budget_s: float,
    max_total_chars: int,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Load homepage first, then about/careers pages only while time budget remains."""
    deadline = clock() + total_budget_s
    base_url = f"https://{domain}"
    pages_collected: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []

    home_timeout = _remaining_timeout_ms(deadline, timeout_ms, clock)
    if home_timeout <= 0:
        raise TimeoutError("Website time budget exhausted before homepage load")

    home_text, skip_reason, links = load_page(base_url, home_timeout)
    if home_text is None:
        raise RuntimeError(skip_reason or "Failed to load homepage")

    pages_collected.append({"label": "homepage", "url": base_url, "text": home_text})

    about_candidates, careers_candidates = _discover_candidate_urls(base_url, links)
    budget_exhausted = False

    for label, candidates in (("about", about_candidates), ("careers", careers_candidates)):
        if budget_exhausted:
            break
        for candidate_url in candidates:
            remaining_s = deadline - clock()
            if remaining_s < MIN_SUBPAGE_BUDGET_S:
                skipped.append({"url": candidate_url, "reason": "budget exhausted"})
                budget_exhausted = True
                break

            page_timeout = _remaining_timeout_ms(deadline, timeout_ms, clock)
            try:
                text, reason, _ = load_page(candidate_url, page_timeout)
            except Exception as exc:
                skipped.append({"url": candidate_url, "reason": type(exc).__name__})
                continue

            if text is None:
                skipped.append({"url": candidate_url, "reason": reason or "skipped"})
                continue

            pages_collected.append({"label": label, "url": candidate_url, "text": text})
            break  # One solid page per category is sufficient.

    sections = [
        f"[{item['label'].upper()}] ({item['url']})\n{item['text']}"
        for item in pages_collected
    ]
    combined = "\n\n".join(sections)
    if len(combined) > max_total_chars:
        combined = combined[:max_total_chars].rstrip() + "..."

    return {
        "text": combined,
        "data": {
            "domain": domain,
            "pages": pages_collected,
            "skipped": skipped,
            "budget_exhausted": budget_exhausted,
        },
    }


def _scrape_with_browser(
    browser: Any,
    domain: str,
    *,
    timeout_ms: int,
    total_budget_s: float,
    max_page_chars: int,
    max_total_chars: int,
    resolver_fn: Callable[..., list[Any]] | None = None,
) -> dict[str, Any]:
    context = browser.new_context(
        user_agent=USER_AGENT,
        ignore_https_errors=False,
    )
    page: Any = None
    try:
        page = context.new_page()
        page.set_default_timeout(timeout_ms)
        with suppress(Exception):
            page.route("**/*", _block_heavy_resources)

        def _load(
            url: str,
            page_timeout_ms: int,
        ) -> tuple[str | None, str | None, list[dict[str, str]]]:
            return _load_page_text(
                page,
                url,
                timeout_ms=page_timeout_ms,
                max_page_chars=max_page_chars,
                resolver_fn=resolver_fn,
            )

        return _collect_pages_within_budget(
            domain,
            load_page=_load,
            timeout_ms=timeout_ms,
            total_budget_s=total_budget_s,
            max_total_chars=max_total_chars,
        )
    finally:
        if page is not None:
            with suppress(Exception):
                page.close()
        context.close()


def _scrape_with_playwright(
    domain: str,
    *,
    timeout_ms: int,
    total_budget_s: float,
    max_page_chars: int,
    max_total_chars: int,
    browser: Any = None,
    resolver_fn: Callable[..., list[Any]] | None = None,
) -> dict[str, Any]:
    if browser is not None:
        return _scrape_with_browser(
            browser,
            domain,
            timeout_ms=timeout_ms,
            total_budget_s=total_budget_s,
            max_page_chars=max_page_chars,
            max_total_chars=max_total_chars,
            resolver_fn=resolver_fn,
        )

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        owned_browser = p.chromium.launch(
            headless=True,
            args=list(LOW_MEMORY_CHROMIUM_ARGS),
        )
        try:
            return _scrape_with_browser(
                owned_browser,
                domain,
                timeout_ms=timeout_ms,
                total_budget_s=total_budget_s,
                max_page_chars=max_page_chars,
                max_total_chars=max_total_chars,
                resolver_fn=resolver_fn,
            )
        finally:
            owned_browser.close()


def fetch_website(
    website_or_domain: str,
    *,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    total_budget_s: float = DEFAULT_TOTAL_BUDGET_S,
    retries: int = 1,
    backoff_seconds: float = 0.5,
    max_page_chars: int = DEFAULT_MAX_PAGE_CHARS,
    max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
    browser: Any = None,
    scraper_fn: Callable[..., dict[str, Any]] | None = None,
    resolver_fn: Callable[..., list[Any]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> SignalResult:
    """Render public company pages with Playwright within a total time budget."""
    started = clock()
    deadline = started + total_budget_s

    def _elapsed_ms() -> int:
        return int((clock() - started) * 1000)

    try:
        domain = normalize_domain(website_or_domain)
        if scraper_fn is None or resolver_fn is not None:
            domain = assert_public_host(domain, resolver=resolver_fn)
    except ValueError as exc:
        return make_failed_result(SOURCE, str(exc), duration_ms=_elapsed_ms())

    runner = scraper_fn or _scrape_with_playwright

    def _should_retry(exc: Exception) -> bool:
        msg = str(exc).lower()
        if "captcha" in msg or "blocked" in msg:
            return False
        return (deadline - clock()) >= MIN_SUBPAGE_BUDGET_S

    def _run_once() -> dict[str, Any]:
        remaining_s = max(0.0, deadline - clock())
        if remaining_s <= 0:
            raise TimeoutError("Website time budget exhausted")
        kwargs: dict[str, Any] = {
            "timeout_ms": min(timeout_ms, max(1_000, int(remaining_s * 1000))),
            "total_budget_s": remaining_s,
            "max_page_chars": max_page_chars,
            "max_total_chars": max_total_chars,
        }
        if scraper_fn is None:
            kwargs["resolver_fn"] = resolver_fn
            if browser is not None:
                kwargs["browser"] = browser
        return runner(domain, **kwargs)

    try:
        payload = retry_with_backoff(
            _run_once,
            retries=retries,
            backoff_seconds=backoff_seconds,
            sleep_fn=sleep_fn,
            should_retry=_should_retry,
        )
        return make_ok_result(
            SOURCE,
            text=str(payload["text"]),
            data=payload.get("data"),
            duration_ms=_elapsed_ms(),
        )
    except Exception as exc:
        return make_failed_result(
            SOURCE,
            f"{type(exc).__name__}: {exc}",
            data={"domain": domain},
            duration_ms=_elapsed_ms(),
        )
