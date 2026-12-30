"""Gemini 2.5 Flash LLM judge with strict code-level guardrails."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable

from pydantic import ValidationError

from app.config import get_settings
from app.enrich import SignalResult, retry_with_backoff
from app.schemas import EvidenceItem, JudgeResult, JudgeVerdict

DEFAULT_MODEL = "gemini-2.5-flash"
CONFIDENCE_CAP_UNDER_TWO_SIGNALS = 0.4
NO_SIGNALS_CONFIDENCE = 0.1

_SOURCE_ALIASES = {
    "website": "website",
    "google_news": "news",
    "news": "news",
    "wikipedia": "wikipedia",
}

_RETRYABLE_ERROR_RE = re.compile(
    r"(429|resource_exhausted|rate[ _-]?limit|quota|500|502|503|504|"
    r"unavailable|deadline|timeout|timed out|connection|internal)",
    re.IGNORECASE,
)

SYSTEM_PROMPT = """You are a rigorous company-intelligence analyst evaluating sales/product fit.

Definition of "fit":
a good fit is a B2B or operations-heavy business that plausibly benefits from AI automation \
and shows signs of activity or growth (hiring, funding or recent news).

Strict rules:
- Use ONLY the provided signals. Do NOT invent facts, metrics, or external knowledge.
- Explicitly note in your evidence or follow_up_question when evidence is missing or weak.
- Explain your reasoning through the evidence items, not a generic summary.
- Every evidence item MUST cite the exact signal source it came from: website, news, or wikipedia.
- Only cite signal sources that appear under SUCCEEDED SIGNALS below.
- Lower confidence whenever evidence is sparse, indirect, ambiguous, or missing.
- Respond strictly in the requested JSON schema."""


def normalize_signal_source(raw_source: str) -> str | None:
    """Map collector source names (e.g. google_news) to judge source names (news)."""
    return _SOURCE_ALIASES.get(raw_source.strip().lower())


def _is_retryable_error(exc: Exception) -> bool:
    if isinstance(exc, (json.JSONDecodeError, ValidationError, ValueError)):
        return True
    status_code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if status_code in {429, 500, 502, 503, 504}:
        return True
    return bool(_RETRYABLE_ERROR_RE.search(str(exc)))


def _partition_signals(
    signals: list[SignalResult],
) -> tuple[dict[str, str], list[str]]:
    succeeded: dict[str, str] = {}
    failed: list[str] = []
    for sig in signals:
        mapped = normalize_signal_source(str(sig.get("source", "")))
        if mapped is None:
            continue
        if sig.get("status") == "ok" and str(sig.get("text", "")).strip():
            succeeded[mapped] = str(sig["text"]).strip()
        else:
            err = str(sig.get("error") or "unavailable").strip()
            failed.append(f"{mapped}: {err}")
    return succeeded, failed


def _build_prompt(
    company_name: str,
    domain: str,
    succeeded: dict[str, str],
    failed: list[str],
) -> str:
    lines = [
        f"Company: {company_name}",
        f"Domain: {domain}",
        "",
        "SUCCEEDED SIGNALS:",
    ]
    for source, text in succeeded.items():
        lines.append(f"\n[{source}]\n{text}")

    lines.append("\nMISSING / FAILED SIGNALS:")
    if failed:
        for entry in failed:
            lines.append(f"- {entry}")
    else:
        lines.append("- None")

    return "\n".join(lines)


def _call_gemini(
    prompt: str,
    *,
    api_key: str,
    model: str,
) -> str:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=JudgeVerdict,
            temperature=0.1,
        ),
    )
    text = getattr(response, "text", None)
    if not text or not str(text).strip():
        raise ValueError("Empty response from Gemini model")
    return str(text)


def _parse_and_enforce(
    raw_json: str,
    valid_sources: set[str],
    signals_succeeded: int,
) -> JudgeVerdict:
    parsed_data = json.loads(raw_json)
    verdict = JudgeVerdict.model_validate(parsed_data)

    filtered_evidence: list[EvidenceItem] = [
        item for item in verdict.evidence if item.source in valid_sources
    ]

    confidence = max(0.0, min(1.0, float(verdict.confidence)))
    if signals_succeeded < 2:
        confidence = min(confidence, CONFIDENCE_CAP_UNDER_TWO_SIGNALS)

    return JudgeVerdict(
        fit=verdict.fit,
        confidence=round(confidence, 4),
        evidence=filtered_evidence,
        follow_up_question=verdict.follow_up_question.strip(),
    )


def judge_company(
    company_name: str,
    domain: str,
    signals: list[SignalResult],
    *,
    model: str = DEFAULT_MODEL,
    api_key: str | None = None,
    retries: int = 2,
    backoff_seconds: float = 1.0,
    generate_fn: Callable[[str], str] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> JudgeResult:
    """Evaluate company fit using Gemini 2.5 Flash with strict code guardrails.

    Never raises. Returns a structured JudgeResult with status 'ok' or 'failed'.
    """
    started = time.monotonic()

    def _elapsed_ms() -> int:
        return int((time.monotonic() - started) * 1000)

    succeeded, failed = _partition_signals(signals)
    count = len(succeeded)

    # Guardrail: 0 succeeded signals -> shortcut without calling the model.
    if count == 0:
        verdict = JudgeVerdict(
            fit="maybe",
            confidence=NO_SIGNALS_CONFIDENCE,
            evidence=[],
            follow_up_question=(
                f"No enrichment signals succeeded for {company_name} ({domain}). "
                "Could you provide a working website URL, company overview, or recent news?"
            ),
        )
        return JudgeResult(
            status="ok",
            verdict=verdict,
            signals_succeeded=0,
            error=None,
            duration_ms=_elapsed_ms(),
        )

    prompt = _build_prompt(company_name, domain, succeeded, failed)

    if generate_fn is not None:
        caller = generate_fn
    else:
        key = api_key
        if key is None:
            key = get_settings(require_db=False, require_sheet=False).gemini_api_key
        if not key:
            return JudgeResult(
                status="failed",
                verdict=None,
                signals_succeeded=count,
                error="Missing required environment variable: GEMINI_API_KEY",
                duration_ms=_elapsed_ms(),
            )
        caller = lambda p: _call_gemini(p, api_key=key, model=model)  # noqa: E731

    valid_sources = set(succeeded.keys())

    def _attempt() -> JudgeVerdict:
        raw_text = caller(prompt)
        return _parse_and_enforce(raw_text, valid_sources, count)

    try:
        verdict = retry_with_backoff(
            _attempt,
            retries=retries,
            backoff_seconds=backoff_seconds,
            sleep_fn=sleep_fn,
            should_retry=_is_retryable_error,
        )
        return JudgeResult(
            status="ok",
            verdict=verdict,
            signals_succeeded=count,
            error=None,
            duration_ms=_elapsed_ms(),
        )
    except Exception as exc:
        return JudgeResult(
            status="failed",
            verdict=None,
            signals_succeeded=count,
            error=f"{type(exc).__name__}: {exc}",
            duration_ms=_elapsed_ms(),
        )
