# Company Intelligence Agent

Automated company research and qualification pipeline backed by Playwright, Google News RSS, Wikipedia, Gemini 2.5 Flash, Neon Postgres, Google Sheets, and FastAPI — deployed on Render (free Docker web service, 512 MB RAM).

## Overview

The agent reads target companies from a Google Sheet (`Sheet1`), gathers three independent public signals per company, evaluates fit using Gemini 2.5 Flash with strict code-level guardrails, persists every signal, verdict, and error log to Postgres (Neon), and syncs verdicts back into the Sheet. A lightweight FastAPI service exposes a read-only dashboard (`GET /`), a rate-limited public demo trigger (`POST /run-now`), and a bearer-protected automation endpoint (`POST /run`).

## Architecture

```mermaid
flowchart LR
    GHA["GitHub Actions\n(cron every 15m)"] -->|"POST /run (Bearer token)"| API["FastAPI on Render\n(1 worker, 512 MB RAM)"]
    UI["Browser User"] -->|"GET / & POST /run-now\n(5 min cooldown, max 5)"| API
    API --> Pipe["Pipeline\n(Global lock + recovery)"]
    Pipe <-->|"Read rows / Write verdicts"| Sheet["Google Sheet\n(Sheet1)"]
    Pipe --> S1["Playwright Chromium\n(public pages, SSRF guard,\nblocks images/media/fonts)"]
    Pipe --> S2["Google News RSS\n(httpx)"]
    Pipe --> S3["Wikipedia REST + Search\n(httpx)"]
    S1 & S2 & S3 --> DB[("Neon Postgres\n(companies, signals,\nverdicts, runs, run_logs)")]
    S1 & S2 & S3 --> Judge["Gemini 2.5 Flash\n(structured JSON +\ncode guardrails)"]
    Judge --> DB
    Judge --> Sheet
```

## Fit Definition

> A good fit is a B2B or operations-heavy business that plausibly benefits from AI automation and shows signs of activity or growth (hiring, funding or recent news).

Evidence must come **only** from collected signals. If a cited source did not actually succeed, that evidence item is dropped in code. If fewer than 2 signals succeeded, confidence is capped at `0.4`. If 0 signals succeeded, the agent returns `fit="maybe"`, `confidence=0.1`, and a follow-up question requesting more information without calling Gemini.

## Setup

### Local Development

1. Create and activate a virtual environment:
   ```powershell
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   python -m playwright install chromium
   ```
2. Copy `.env.example` to `.env` and fill in your values (never commit `.env` or `secrets/`):
   - `GEMINI_API_KEY` — Google AI Studio key for `gemini-2.5-flash`
   - `DATABASE_URL` — Neon Postgres connection string
   - `SHEET_ID` — Google Sheet ID (`Sheet1` row 1 headers: `Company`, `Website`, `Status`, `Fit`, `Confidence`, `Evidence`, `Follow-up`, `Updated At`)
   - `GOOGLE_SERVICE_ACCOUNT_FILE` — path to local service account JSON file (e.g. `secrets/sa.json`)
   - `TRIGGER_TOKEN` — secret bearer token protecting `POST /run`
   - `ENABLE_SCHEDULER` — optional (`true`/`false`, default `false`) for in-process 6-hour APScheduler
3. Verify connectivity and run locally:
   ```powershell
   python check_connections.py
   python run_once.py
   uvicorn app.main:app --port 7860
   ```
4. Run lint and tests:
   ```powershell
   ruff check .
   pytest
   ```

### Render Deployment (Free Web Service, Docker)

1. Create a **Web Service** on Render using **Docker** (auto-detects `Dockerfile`).
2. Configure environment variables in Render Dashboard:
   - `GEMINI_API_KEY`
   - `DATABASE_URL`
   - `SHEET_ID`
   - `GOOGLE_SERVICE_ACCOUNT_JSON` (raw JSON contents of the service account key; preferred over mounting a file in deployment)
   - `TRIGGER_TOKEN`
   - `ENABLE_SCHEDULER=false` (recommended when using GitHub Actions cron)
3. Configure GitHub repository secrets for `.github/workflows/schedule.yml`:
   - `APP_URL` — deployed Render URL (e.g. `https://your-service.onrender.com`)
   - `TRIGGER_TOKEN` — matching bearer token

The container uses `mcr.microsoft.com/playwright/python:v1.66.1-noble` (matching `playwright==1.66.1`), runs as a non-root user (`appuser`), and starts `uvicorn` with `--workers 1` on `${PORT:-7860}`.

## Tool Choices

- **Why Render (instead of Hugging Face Spaces):** Render supports standard Docker web services with straightforward env-var secret injection (`GOOGLE_SERVICE_ACCOUNT_JSON`), dynamic `$PORT` binding, predictable HTTP endpoints for external cron waking/polling, and a free tier suited for low-volume webhook-driven runs.
- **Playwright (real browser):** Renders JS-heavy company homepages, `/about`, and `/careers` pages while enforcing strict low-memory flags (`--disable-dev-shm-usage`, single Chromium instance, one page at a time, blocking images/media/fonts, closing contexts after each company).
- **Google News RSS & Wikipedia REST + Search API:** Zero-cost independent HTTP signals that validate activity/growth and background without paid scraping APIs.
- **Neon Postgres + SQLAlchemy 2.0:** Serverless Postgres with `UNIQUE(normalized_domain)` upserts and structured tables for `companies`, `signals`, `verdicts`, `runs`, and `run_logs`.
- **Gemini 2.5 Flash (`google-genai`):** Fast, free-tier-friendly structured JSON output validated by Pydantic.
- **gspread:** Simple Google Sheets sync so reviewers can add companies or inspect verdicts directly in a spreadsheet.

## Failure & Duplicate Handling

- **No duplicate companies:** Every website is normalized to a canonical domain (`app/domain.py`) and upserted using `INSERT ... ON CONFLICT (normalized_domain) DO UPDATE`.
- **Incremental processing:** Rows already `Done` with an existing verdict are skipped. New rows, `Failed`, `Retry`, `Rerun`, and rows stuck in `Processing` are processed.
- **SSRF protection:** URLs targeting `localhost`, `.local`/`.internal`, or literal/DNS-resolved private, loopback, link-local, multicast, or reserved IPs are rejected before browser navigation. Redirect targets are re-checked.
- **Isolation & retries:** Every collector and every company is wrapped in `try/except` with explicit timeouts (15s total budget per website, 7s per page), retries with exponential backoff, and DB logging in `run_logs`.
- **Gemini rate limits (HTTP 429):** Retried with backoff; if still failing, that row is marked `Retry` and the pipeline continues to the remaining companies.
- **Restart recovery & locking:** A global in-process lock prevents overlapping runs (`HTTP 409`). On startup, any DB `runs` rows left in `running` state from a crash/restart are marked `failed` (`Interrupted by server restart`), and Sheet rows stuck in `Processing` are retried automatically.

## Endpoints

| Method | Path | Auth | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/` | Public | HTML dashboard of latest verdicts (all text escaped), Sheet & `/docs` links, and "Run now" button. |
| `GET` | `/health` | Public | Liveness check returning `{"status": "ok", "run_in_progress": bool}`. |
| `POST` | `/run` | `Bearer <TRIGGER_TOKEN>` | Starts a full run in the background (`202` + `run_id`, `409` if running, `401` if unauthorized). |
| `POST` | `/run-now` | Public (rate-limited) | Demo trigger: max 1 call per 5 minutes (`429` + `Retry-After`), max 5 companies per run, `409` if running. |
| `GET` | `/runs/{id}` | Public | Status and counts (`processed`, `succeeded`, `failed`) for a run. |
| `GET` | `/results` | Public | Verdicts joined with companies, newest first (`?limit=`, max 500). No secrets exposed. |

## Limits

- Render free tier has **512 MB RAM** and sleeps when idle (cold starts can take 30–60s; `schedule.yml` wakes `/health` with retries).
- Gemini free tier has per-minute/daily rate limits, so large sheets may take multiple scheduled runs via `Retry` rows.
- GitHub Actions `schedule` cron runs on best-effort timing (every 15 minutes configured) and can be delayed under load.
- Public `POST /run-now` is intentionally capped at once per 5 minutes and 5 companies per run.
- Only public pages are read; sites requiring logins or CAPTCHAs are skipped gracefully.

## What I Would Change Next

- Move from an in-process lock and background thread to a durable queue/worker (e.g., Postgres advisory locks + dedicated worker) to support horizontal scaling.
- Add structured JSON logging and lightweight metrics/alerting (e.g., failure rate and Gemini 429 counts).
- Add per-domain caching / TTL for Wikipedia and news signals so reruns avoid redundant HTTP calls.
- Add Playwright route-level DNS pinning / custom resolver hook for complete DNS-rebinding resistance in high-security deployments.
- Add Alembic migrations instead of `Base.metadata.create_all` as the schema evolves.
