"""End-to-end company intelligence pipeline with locking and fault isolation."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.domain import assert_public_host, normalize_domain
from app.enrich import SignalResult, collect_all_signals
from app.enrich.website import LOW_MEMORY_CHROMIUM_ARGS
from app.judge import judge_company
from app.models import Run, RunLog, Signal, Verdict, utcnow
from app.schemas import JudgeResult
from app.sheets import (
    SheetRow,
    build_header_map,
    format_evidence,
    open_worksheet,
    read_companies,
    write_status,
    write_verdict,
)

_RUN_LOCK = threading.Lock()
_LOCK_ACQUIRED_AT: float | None = None
DEFAULT_STALE_RUN_MINUTES = 30


class RunAlreadyInProgressError(RuntimeError):
    """Raised when attempting to start a pipeline run while another is active."""


@dataclass(frozen=True)
class RunSummary:
    """Compact summary returned after a pipeline run finishes."""

    run_id: str
    status: str
    processed: int
    succeeded: int
    failed: int
    skipped: int
    error: str | None = None


def try_acquire_run_lock() -> bool:
    """Attempt to acquire the global run lock without blocking."""
    global _LOCK_ACQUIRED_AT
    acquired = _RUN_LOCK.acquire(blocking=False)
    if acquired:
        _LOCK_ACQUIRED_AT = time.monotonic()
    return acquired


def release_run_lock() -> None:
    """Release the global run lock if held."""
    global _LOCK_ACQUIRED_AT
    if _RUN_LOCK.locked():
        _LOCK_ACQUIRED_AT = None
        _RUN_LOCK.release()


def is_run_in_progress() -> bool:
    """Return True if a pipeline run currently holds the global lock."""
    return _RUN_LOCK.locked()


def recover_stale_runs(
    session_factory: sessionmaker[Session],
    *,
    max_age_minutes: int | None = DEFAULT_STALE_RUN_MINUTES,
    reason: str | None = None,
) -> int:
    """Mark stale 'queued'/'running' Run rows as failed.

    Defaults to expiring runs older than DEFAULT_STALE_RUN_MINUTES (30 minutes)
    so runs actively executing in GitHub Actions are never interrupted on Render
    restart.
    """
    cutoff = (
        utcnow() - timedelta(minutes=max_age_minutes)
        if max_age_minutes is not None
        else None
    )
    msg = reason or (
        f"Marked stale after exceeding {max_age_minutes} minutes"
        if max_age_minutes is not None
        else "Interrupted by server restart"
    )
    recovered = 0
    with session_factory() as session:
        stmt = select(Run).where(Run.status.in_(("running", "queued")))
        if cutoff is not None:
            stmt = stmt.where(Run.started_at < cutoff)
        stale_runs = session.scalars(stmt).all()
        now = utcnow()
        for run in stale_runs:
            run.status = "failed"
            run.finished_at = now
            run.error = msg
            _log_event(
                session,
                run_id=run.id,
                stage="recovery",
                level="WARNING",
                message=msg,
            )
            recovered += 1
        if recovered:
            session.commit()
    return recovered


def has_active_run(
    session_factory: sessionmaker[Session],
    *,
    max_age_minutes: int = DEFAULT_STALE_RUN_MINUTES,
) -> bool:
    """Return True if a non-stale 'queued' or 'running' Run exists in the DB."""
    cutoff = utcnow() - timedelta(minutes=max_age_minutes)
    with session_factory() as session:
        active = session.scalar(
            select(Run.id)
            .where(
                Run.status.in_(("queued", "running")),
                Run.started_at >= cutoff,
            )
            .limit(1)
        )
        return active is not None


def should_process_row(row: SheetRow, has_existing_verdict: bool) -> bool:
    """Decide whether a Sheet row should be processed in this run.

    Rows stuck in 'Processing' from an interrupted run are automatically retried.
    """
    status = row.status.strip().lower()
    if status in {"rerun", "failed", "retry", "processing"}:
        return True
    if status == "done" and has_existing_verdict:
        return False
    return not has_existing_verdict


def _is_rate_limit_error(error: str | None) -> bool:
    if not error:
        return False
    lowered = error.lower()
    return "429" in lowered or "resource_exhausted" in lowered or "rate limit" in lowered


def _short_reason(message: str, max_len: int = 220) -> str:
    cleaned = " ".join(message.split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def _log_event(
    session: Session,
    *,
    run_id: str,
    stage: str,
    level: str,
    message: str,
    company_id: int | None = None,
) -> None:
    session.add(
        RunLog(
            run_id=run_id,
            company_id=company_id,
            stage=stage,
            level=level,
            message=message,
        )
    )


def _has_verdict(session: Session, company_id: int) -> bool:
    existing = session.scalar(
        select(Verdict.id).where(Verdict.company_id == company_id).limit(1)
    )
    return existing is not None


def _get_header_map(worksheet: Any) -> dict[str, int] | None:
    try:
        header_row = worksheet.row_values(1)
        if header_row:
            return build_header_map(header_row)
    except Exception:
        return None
    return None


def _safe_write_status(
    worksheet: Any,
    row_number: int,
    status: str,
    *,
    header_map: dict[str, int] | None,
    session: Session,
    run_id: str,
    company_id: int | None,
) -> None:
    try:
        write_status(worksheet, row_number, status, header_map=header_map)
    except Exception as exc:
        _log_event(
            session,
            run_id=run_id,
            company_id=company_id,
            stage="sync.status",
            level="WARNING",
            message=f"Failed to set Sheet status '{status}': {type(exc).__name__}: {exc}",
        )


def _safe_write_verdict(
    worksheet: Any,
    row_number: int,
    *,
    header_map: dict[str, int] | None,
    session: Session,
    run_id: str,
    company_id: int | None,
    status: str,
    fit: str = "",
    confidence: float | None = None,
    evidence: str = "",
    follow_up: str = "",
) -> None:
    try:
        write_verdict(
            worksheet,
            row_number,
            status=status,
            fit=fit,
            confidence=confidence,
            evidence=evidence,
            follow_up=follow_up,
            header_map=header_map,
        )
    except Exception as exc:
        _log_event(
            session,
            run_id=run_id,
            company_id=company_id,
            stage="sync.verdict",
            level="ERROR",
            message=f"Failed to write verdict to Sheet: {type(exc).__name__}: {exc}",
        )


def create_run_record(
    session_factory: sessionmaker[Session],
    *,
    run_id: str | None = None,
    status: str = "running",
) -> str:
    """Create and persist a new Run row with the requested initial status."""
    rid = run_id or uuid.uuid4().hex
    with session_factory() as session:
        session.add(Run(id=rid, status=status, started_at=utcnow()))
        session.commit()
    return rid


def claim_or_create_run_record(
    session_factory: sessionmaker[Session],
    *,
    run_id: str | None = None,
) -> str:
    """Claim an existing queued Run row by ID or create a new 'running' row."""
    rid = (run_id or "").strip() or uuid.uuid4().hex
    with session_factory() as session:
        existing = session.get(Run, rid)
        if existing is None:
            session.add(Run(id=rid, status="running", started_at=utcnow()))
        else:
            existing.status = "running"
            existing.started_at = utcnow()
            existing.finished_at = None
            existing.error = None
        session.commit()
    return rid


def mark_run_failed(
    session_factory: sessionmaker[Session],
    run_id: str,
    error: str,
    *,
    stage: str = "dispatch",
) -> None:
    """Mark a Run row failed and record the reason in run_logs."""
    reason = _short_reason(error)
    with session_factory() as session:
        run_row = session.get(Run, run_id)
        if run_row is not None:
            run_row.status = "failed"
            run_row.finished_at = utcnow()
            run_row.error = reason
        _log_event(
            session,
            run_id=run_id,
            stage=stage,
            level="ERROR",
            message=reason,
        )
        session.commit()


def _open_shared_browser(
    session_factory: sessionmaker[Session],
    run_id: str,
) -> tuple[Any | None, Any | None]:
    """Launch a single Playwright Chromium instance to reuse across the run."""
    try:
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        browser = pw.chromium.launch(
            headless=True,
            args=list(LOW_MEMORY_CHROMIUM_ARGS),
        )
        return pw, browser
    except Exception as exc:
        with session_factory() as session:
            _log_event(
                session,
                run_id=run_id,
                stage="browser.init",
                level="WARNING",
                message=f"Could not launch shared browser: {type(exc).__name__}: {exc}",
            )
            session.commit()
        return None, None


def _close_shared_browser(pw: Any | None, browser: Any | None) -> None:
    with suppress(Exception):
        if browser is not None:
            browser.close()
    with suppress(Exception):
        if pw is not None:
            pw.stop()


def execute_run(
    *,
    run_id: str,
    session_factory: sessionmaker[Session],
    worksheet: Any | None = None,
    collect_fn: Callable[[str, str], list[SignalResult]] | None = None,
    judge_fn: Callable[[str, str, list[SignalResult]], JudgeResult] | None = None,
    max_companies: int | None = None,
    release_lock: bool = True,
) -> RunSummary:
    """Execute an already-locked pipeline run and update the Run row on exit."""
    from app.db import upsert_company

    processed = 0
    succeeded = 0
    failed = 0
    skipped = 0
    run_error: str | None = None
    run_status = "completed"

    pw = None
    browser = None
    judge_runner = judge_fn or judge_company

    try:
        ws = worksheet if worksheet is not None else open_worksheet()
        rows = read_companies(ws)
        header_map = _get_header_map(ws)

        if collect_fn is None:
            pw, browser = _open_shared_browser(session_factory, run_id)

        def _collect(company_name: str, domain: str) -> list[SignalResult]:
            if collect_fn is not None:
                return collect_fn(company_name, domain)
            return collect_all_signals(company_name, domain, browser=browser)

        for row in rows:
            if max_companies is not None and processed >= max_companies:
                skipped += 1
                continue

            company_id: int | None = None
            try:
                # 1) Validate website -> normalized public domain.
                try:
                    domain = normalize_domain(row.website)
                    if collect_fn is None:
                        domain = assert_public_host(domain)
                except ValueError as exc:
                    processed += 1
                    failed += 1
                    reason = _short_reason(f"Invalid or missing website: {exc}")
                    with session_factory() as session:
                        _log_event(
                            session,
                            run_id=run_id,
                            stage="source.validate",
                            level="ERROR",
                            message=f"Row {row.row_number} ({row.company}): {reason}",
                        )
                        _safe_write_verdict(
                            ws,
                            row.row_number,
                            header_map=header_map,
                            session=session,
                            run_id=run_id,
                            company_id=None,
                            status="Failed",
                            evidence=reason,
                        )
                        session.commit()
                    continue

                company_name = row.company.strip() or domain

                # 2) Upsert company (unique by normalized_domain) & check if work is needed.
                with session_factory() as session:
                    company = upsert_company(
                        session,
                        name=company_name,
                        website=row.website.strip(),
                        normalized_domain=domain,
                    )
                    company_id = company.id
                    has_verdict = _has_verdict(session, company_id)
                    session.commit()

                if not should_process_row(row, has_verdict):
                    skipped += 1
                    continue

                processed += 1

                # 3) Mark row as Processing.
                with session_factory() as session:
                    _safe_write_status(
                        ws,
                        row.row_number,
                        "Processing",
                        header_map=header_map,
                        session=session,
                        run_id=run_id,
                        company_id=company_id,
                    )
                    session.commit()

                # 4) Collect the 3 signals & persist raw results.
                signals = _collect(company_name, domain)
                with session_factory() as session:
                    for sig in signals:
                        ok = sig.get("status") == "ok"
                        err = sig.get("error")
                        session.add(
                            Signal(
                                run_id=run_id,
                                company_id=company_id,
                                source=str(sig.get("source", "unknown")),
                                ok=ok,
                                content=str(sig.get("text", "")) if ok else None,
                                error=str(err) if err else None,
                                duration_ms=int(sig.get("duration_ms", 0)),
                            )
                        )
                        if not ok:
                            _log_event(
                                session,
                                run_id=run_id,
                                company_id=company_id,
                                stage=f"enrich.{sig.get('source', 'unknown')}",
                                level="WARNING",
                                message=str(err or "signal failed"),
                            )
                    session.commit()

                # 5) Judge fit & persist verdict or handle failure (including 429).
                judge_result = judge_runner(company_name, domain, signals)
                if judge_result.status != "ok" or judge_result.verdict is None:
                    failed += 1
                    err_msg = judge_result.error or "Judge returned failed status"
                    row_status = "Retry" if _is_rate_limit_error(err_msg) else "Failed"
                    reason = _short_reason(err_msg)
                    with session_factory() as session:
                        _log_event(
                            session,
                            run_id=run_id,
                            company_id=company_id,
                            stage="judge",
                            level="ERROR",
                            message=f"{company_name} ({domain}): {reason}",
                        )
                        _safe_write_verdict(
                            ws,
                            row.row_number,
                            header_map=header_map,
                            session=session,
                            run_id=run_id,
                            company_id=company_id,
                            status=row_status,
                            evidence=reason,
                        )
                        session.commit()
                    continue

                verdict = judge_result.verdict
                evidence_dicts = [item.model_dump() for item in verdict.evidence]
                evidence_text = format_evidence(evidence_dicts)

                with session_factory() as session:
                    session.add(
                        Verdict(
                            run_id=run_id,
                            company_id=company_id,
                            fit=verdict.fit,
                            confidence=verdict.confidence,
                            evidence=evidence_dicts,
                            follow_up_question=verdict.follow_up_question,
                            signals_succeeded=judge_result.signals_succeeded,
                        )
                    )
                    _safe_write_verdict(
                        ws,
                        row.row_number,
                        header_map=header_map,
                        session=session,
                        run_id=run_id,
                        company_id=company_id,
                        status="Done",
                        fit=verdict.fit,
                        confidence=verdict.confidence,
                        evidence=evidence_text,
                        follow_up=verdict.follow_up_question,
                    )
                    session.commit()
                succeeded += 1

            except Exception as exc:
                failed += 1
                reason = _short_reason(f"{type(exc).__name__}: {exc}")
                with session_factory() as session:
                    _log_event(
                        session,
                        run_id=run_id,
                        company_id=company_id,
                        stage="company",
                        level="ERROR",
                        message=f"Row {row.row_number} ({row.company}): {reason}",
                    )
                    _safe_write_verdict(
                        ws,
                        row.row_number,
                        header_map=header_map,
                        session=session,
                        run_id=run_id,
                        company_id=company_id,
                        status="Failed",
                        evidence=reason,
                    )
                    session.commit()

    except Exception as exc:
        run_status = "failed"
        run_error = _short_reason(f"{type(exc).__name__}: {exc}")
        with session_factory() as session:
            _log_event(
                session,
                run_id=run_id,
                stage="run",
                level="ERROR",
                message=run_error,
            )
            session.commit()
    finally:
        _close_shared_browser(pw, browser)
        with session_factory() as session:
            run_row = session.get(Run, run_id)
            if run_row is not None:
                run_row.status = run_status
                run_row.finished_at = utcnow()
                run_row.processed = processed
                run_row.succeeded = succeeded
                run_row.failed = failed
                run_row.error = run_error
                session.commit()
        if release_lock:
            release_run_lock()

    return RunSummary(
        run_id=run_id,
        status=run_status,
        processed=processed,
        succeeded=succeeded,
        failed=failed,
        skipped=skipped,
        error=run_error,
    )


def run_pipeline(
    *,
    session_factory: sessionmaker[Session],
    worksheet: Any | None = None,
    collect_fn: Callable[[str, str], list[SignalResult]] | None = None,
    judge_fn: Callable[[str, str, list[SignalResult]], JudgeResult] | None = None,
    run_id: str | None = None,
    max_companies: int | None = None,
) -> RunSummary:
    """Acquire the global lock, claim/create a Run record, and execute one run."""
    if not try_acquire_run_lock():
        raise RunAlreadyInProgressError("A pipeline run is already in progress")

    active_run_id: str | None = None
    try:
        recover_stale_runs(session_factory, max_age_minutes=DEFAULT_STALE_RUN_MINUTES)
        active_run_id = claim_or_create_run_record(session_factory, run_id=run_id)
        with nullcontext():
            return execute_run(
                run_id=active_run_id,
                session_factory=session_factory,
                worksheet=worksheet,
                collect_fn=collect_fn,
                judge_fn=judge_fn,
                max_companies=max_companies,
                release_lock=True,
            )
    except Exception:
        if active_run_id is None:
            release_run_lock()
        raise
