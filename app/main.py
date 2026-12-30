"""FastAPI service exposing the company intelligence agent pipeline and UI."""

from __future__ import annotations

import hmac
import html
import math
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from typing import Any
from urllib.parse import quote

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Response,
    status,
)
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.db import create_db_engine, create_session_factory, init_db
from app.models import Company, Run, Verdict
from app.pipeline import (
    RunAlreadyInProgressError,
    create_run_record,
    execute_run,
    is_run_in_progress,
    recover_stale_runs,
    release_run_lock,
    run_pipeline,
    try_acquire_run_lock,
)

RUN_NOW_COOLDOWN_SECONDS = 300
RUN_NOW_MAX_COMPANIES = 5


def _verify_bearer_token(
    authorization: str | None = Header(default=None),
) -> None:
    """Validate Authorization: Bearer <TRIGGER_TOKEN> in constant time."""
    expected = get_settings(require_db=False, require_sheet=False).trigger_token
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TRIGGER_TOKEN is not configured",
        )
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header",
        )
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization header format",
        )
    provided = parts[1].strip()
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid bearer token",
        )


def _serialize_run(run: Run) -> dict[str, Any]:
    return {
        "run_id": run.id,
        "status": run.status,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "processed": run.processed,
        "succeeded": run.succeeded,
        "failed": run.failed,
        "error": run.error,
    }


def _safe_http_url(raw: str) -> str | None:
    candidate = raw.strip()
    if candidate.lower().startswith(("http://", "https://")):
        return candidate
    if candidate and ":" not in candidate and " " not in candidate and "." in candidate:
        return f"https://{candidate}"
    return None


def _render_dashboard_html(
    results: list[dict[str, Any]],
    *,
    sheet_id: str | None,
    run_in_progress: bool,
) -> str:
    esc = html.escape
    sheet_link_html = ""
    if sheet_id:
        safe_sheet_url = esc(
            f"https://docs.google.com/spreadsheets/d/{quote(sheet_id, safe='')}",
            quote=True,
        )
        sheet_link_html = (
            f'<a class="btn secondary" href="{safe_sheet_url}" '
            'target="_blank" rel="noopener noreferrer">Open Google Sheet</a>'
        )

    rows_html: list[str] = []
    for item in results:
        company_name = esc(str(item.get("company", "")), quote=True)
        domain = esc(str(item.get("normalized_domain", "")), quote=True)
        raw_site = str(item.get("website", ""))
        safe_url = _safe_http_url(raw_site)
        if safe_url:
            company_cell = (
                f'<a href="{esc(safe_url, quote=True)}" target="_blank" '
                f'rel="noopener noreferrer">{company_name}</a>'
            )
        else:
            company_cell = company_name

        fit_raw = str(item.get("fit", "")).lower()
        fit_class = fit_raw if fit_raw in {"yes", "maybe", "no"} else "maybe"
        fit_label = esc(fit_raw or "n/a", quote=True)
        conf_val = item.get("confidence")
        conf_text = esc(f"{float(conf_val):.2f}" if conf_val is not None else "-", quote=True)

        evidence_items = item.get("evidence") or []
        ev_parts: list[str] = []
        for ev in evidence_items:
            if isinstance(ev, dict):
                src = esc(str(ev.get("source", "")), quote=True)
                claim = esc(str(ev.get("claim", "")), quote=True)
                ev_parts.append(f"<li><strong>[{src}]</strong> {claim}</li>")
        evidence_html = f"<ul>{''.join(ev_parts)}</ul>" if ev_parts else "<em>No evidence</em>"

        follow_up = esc(str(item.get("follow_up_question", "")), quote=True)
        updated = esc(str(item.get("created_at") or ""), quote=True)

        rows_html.append(
            "<tr>"
            f"<td>{company_cell}<div class='muted'>{domain}</div></td>"
            f"<td><span class='badge {fit_class}'>{fit_label}</span></td>"
            f"<td>{conf_text}</td>"
            f"<td class='evidence'>{evidence_html}</td>"
            f"<td>{follow_up}</td>"
            f"<td class='muted'>{updated}</td>"
            "</tr>"
        )

    table_body = (
        "".join(rows_html)
        if rows_html
        else "<tr><td colspan='6' class='empty'>No verdicts yet.</td></tr>"
    )
    status_note = "A run is currently in progress." if run_in_progress else "Idle."

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Company Intelligence Agent</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; margin: 24px; color: #1f2937;
           background: #f9fafb; }}
    header {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
              gap: 12px; margin-bottom: 16px; }}
    h1 {{ margin: 0; font-size: 1.4rem; }}
    .actions {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
    .btn {{ padding: 8px 14px; border-radius: 6px; border: 1px solid #1d4ed8;
            background: #2563eb; color: #fff; text-decoration: none; cursor: pointer;
            font-size: 0.9rem; }}
    .btn.secondary {{ background: #fff; color: #1f2937; border-color: #d1d5db; }}
    .btn:disabled {{ opacity: 0.6; cursor: not-allowed; }}
    #run-status {{ margin: 8px 0 16px; font-size: 0.9rem; color: #374151; }}
    table {{ width: 100%; border-collapse: collapse; background: #fff;
             border: 1px solid #e5e7eb; border-radius: 8px; overflow: hidden; }}
    th, td {{ padding: 10px 12px; text-align: left; border-bottom: 1px solid #e5e7eb;
              vertical-align: top; font-size: 0.9rem; }}
    th {{ background: #f3f4f6; font-weight: 600; }}
    .muted {{ color: #6b7280; font-size: 0.8rem; }}
    .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px;
              font-weight: 600; text-transform: uppercase; font-size: 0.75rem; }}
    .badge.yes {{ background: #dcfce7; color: #166534; }}
    .badge.maybe {{ background: #fef3c7; color: #92400e; }}
    .badge.no {{ background: #fee2e2; color: #991b1b; }}
    .evidence ul {{ margin: 0; padding-left: 16px; }}
    .empty {{ text-align: center; color: #6b7280; padding: 24px; }}
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Company Intelligence Agent</h1>
      <div class="muted">Public demo runs process up to {RUN_NOW_MAX_COMPANIES} companies,
        once per {RUN_NOW_COOLDOWN_SECONDS // 60} minutes.</div>
    </div>
    <div class="actions">
      <button id="run-now-btn" class="btn" type="button">Run now</button>
      {sheet_link_html}
      <a class="btn secondary" href="/docs">API Docs</a>
    </div>
  </header>
  <div id="run-status">{esc(status_note, quote=True)}</div>
  <table>
    <thead>
      <tr>
        <th>Company</th>
        <th>Fit</th>
        <th>Confidence</th>
        <th>Evidence</th>
        <th>Follow-up</th>
        <th>Updated At</th>
      </tr>
    </thead>
    <tbody>
      {table_body}
    </tbody>
  </table>
  <script>
    const btn = document.getElementById('run-now-btn');
    const statusEl = document.getElementById('run-status');
    btn.addEventListener('click', async () => {{
      btn.disabled = true;
      statusEl.textContent = 'Starting run...';
      try {{
        const resp = await fetch('/run-now', {{ method: 'POST' }});
        const data = await resp.json().catch(() => ({{}}));
        if (resp.ok) {{
          statusEl.textContent = 'Run started: ' + (data.run_id || 'ok') +
            ' (max ' + (data.max_companies || {RUN_NOW_MAX_COMPANIES}) +
            ' companies). Refresh shortly for updates.';
        }} else {{
          statusEl.textContent = data.detail || ('Request failed: HTTP ' + resp.status);
        }}
      }} catch (err) {{
        statusEl.textContent = 'Request failed. Please try again.';
      }} finally {{
        btn.disabled = false;
      }}
    }});
  </script>
</body>
</html>"""


def _default_session_factory() -> sessionmaker[Session]:
    engine = create_db_engine()
    init_db(engine)
    return create_session_factory(engine)


def create_app(
    *,
    session_factory: sessionmaker[Session] | None = None,
    runner_fn: Callable[..., Any] | None = None,
    enable_scheduler: bool | None = None,
    run_now_cooldown_s: int = RUN_NOW_COOLDOWN_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    state: dict[str, Any] = {
        "session_factory": session_factory,
        "scheduler": None,
        "last_run_now_at": None,
    }
    cooldown_lock = threading.Lock()

    def get_session_factory() -> sessionmaker[Session]:
        sf = state["session_factory"]
        if sf is None:
            sf = _default_session_factory()
            state["session_factory"] = sf
        return sf

    def _run_in_background(
        run_id: str,
        sf: sessionmaker[Session],
        max_companies: int | None = None,
    ) -> None:
        if runner_fn is not None:
            try:
                if max_companies is None:
                    runner_fn(run_id, sf)
                else:
                    runner_fn(run_id, sf, max_companies=max_companies)
            finally:
                release_run_lock()
            return
        execute_run(
            run_id=run_id,
            session_factory=sf,
            max_companies=max_companies,
            release_lock=True,
        )

    def _fetch_latest_results(limit: int) -> list[dict[str, Any]]:
        sf = get_session_factory()
        with sf() as session:
            stmt = (
                select(Verdict, Company)
                .join(Company, Verdict.company_id == Company.id)
                .order_by(Verdict.created_at.desc(), Verdict.id.desc())
                .limit(limit)
            )
            rows = session.execute(stmt).all()
            return [
                {
                    "verdict_id": verdict.id,
                    "run_id": verdict.run_id,
                    "company_id": company.id,
                    "company": company.name,
                    "website": company.website,
                    "normalized_domain": company.normalized_domain,
                    "fit": verdict.fit,
                    "confidence": verdict.confidence,
                    "evidence": verdict.evidence,
                    "follow_up_question": verdict.follow_up_question,
                    "signals_succeeded": verdict.signals_succeeded,
                    "created_at": verdict.created_at.isoformat()
                    if verdict.created_at
                    else None,
                }
                for verdict, company in rows
            ]

    def _scheduled_job() -> None:
        try:
            run_pipeline(session_factory=get_session_factory())
        except RunAlreadyInProgressError:
            return
        except Exception:
            return

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        settings = get_settings(require_db=False, require_sheet=False)
        if state["session_factory"] is None and settings.database_url:
            with suppress(Exception):
                state["session_factory"] = _default_session_factory()

        if state["session_factory"] is not None:
            with suppress(Exception):
                recover_stale_runs(state["session_factory"])

        scheduler_enabled = (
            enable_scheduler if enable_scheduler is not None else settings.enable_scheduler
        )
        if scheduler_enabled:
            from apscheduler.schedulers.background import BackgroundScheduler

            scheduler = BackgroundScheduler()
            scheduler.add_job(
                _scheduled_job,
                trigger="interval",
                hours=6,
                id="company_intel_pipeline",
                replace_existing=True,
                max_instances=1,
            )
            scheduler.start()
            state["scheduler"] = scheduler

        try:
            yield
        finally:
            scheduler = state["scheduler"]
            if scheduler is not None:
                scheduler.shutdown(wait=False)
                state["scheduler"] = None

    app = FastAPI(title="Company Intelligence Agent", version="0.1.0", lifespan=lifespan)

    @app.get("/", response_class=HTMLResponse)
    def dashboard() -> HTMLResponse:
        settings = get_settings(require_db=False, require_sheet=False)
        try:
            results = _fetch_latest_results(limit=50)
        except Exception:
            results = []
        body = _render_dashboard_html(
            results,
            sheet_id=settings.sheet_id or None,
            run_in_progress=is_run_in_progress(),
        )
        return HTMLResponse(content=body)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "run_in_progress": is_run_in_progress()}

    @app.post(
        "/run",
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(_verify_bearer_token)],
    )
    def trigger_run(background_tasks: BackgroundTasks) -> dict[str, str]:
        if not try_acquire_run_lock():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A pipeline run is already in progress",
            )
        try:
            sf = get_session_factory()
            run_id = create_run_record(sf)
        except Exception:
            release_run_lock()
            raise

        background_tasks.add_task(_run_in_background, run_id, sf, None)
        return {"run_id": run_id, "status": "running"}

    @app.post("/run-now", status_code=status.HTTP_202_ACCEPTED)
    def trigger_run_now(
        background_tasks: BackgroundTasks,
        response: Response,
    ) -> dict[str, Any]:
        """Public trigger limited to once per 5 minutes and at most 5 companies."""
        now = clock()
        with cooldown_lock:
            last = state["last_run_now_at"]
            if last is not None:
                elapsed = now - last
                if elapsed < run_now_cooldown_s:
                    retry_after = max(1, math.ceil(run_now_cooldown_s - elapsed))
                    response.headers["Retry-After"] = str(retry_after)
                    raise HTTPException(
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        detail=f"Rate limited: try again in {retry_after} seconds",
                        headers={"Retry-After": str(retry_after)},
                    )

        if not try_acquire_run_lock():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A pipeline run is already in progress",
            )

        try:
            sf = get_session_factory()
            run_id = create_run_record(sf)
        except Exception:
            release_run_lock()
            raise

        with cooldown_lock:
            state["last_run_now_at"] = now

        background_tasks.add_task(
            _run_in_background, run_id, sf, RUN_NOW_MAX_COMPANIES
        )
        return {
            "run_id": run_id,
            "status": "running",
            "max_companies": RUN_NOW_MAX_COMPANIES,
        }

    @app.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        sf = get_session_factory()
        with sf() as session:
            run = session.get(Run, run_id)
            if run is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Run not found",
                )
            return _serialize_run(run)

    @app.get("/results")
    def get_results(
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        results = _fetch_latest_results(limit=limit)
        return {"count": len(results), "results": results}

    return app


app = create_app()
