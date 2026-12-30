# Company Intelligence Agent

Automated company research and qualification pipeline backed by Playwright, Google News RSS, Wikipedia, Gemini 2.5 Flash, Neon Postgres, Google Sheets, FastAPI (Render), and GitHub Actions.

## Overview

The agent reads target companies from a Google Sheet (`Sheet1`), gathers three independent public signals per company, evaluates fit using Gemini 2.5 Flash with strict code-level guardrails, persists every signal, verdict, and error log to Postgres (Neon), and syncs verdicts back into the Sheet.

### Why Execution Runs in GitHub Actions (Not Render)

Render's free tier provides **512 MB RAM and 0.1 CPU**, which ran out of memory when launching Playwright Chromium inside the web service. To stay fast, reliable, and free:
- **Render** runs only the lightweight FastAPI dashboard (`GET /`), read endpoints (`GET /results`, `GET /runs/{id}`, `GET /health`), and GitHub dispatch triggers (`POST /run`, `POST /run-now`). Render **never** launches a browser and has its in-app scheduler disabled.
- **GitHub Actions** (`.github/workflows/schedule.yml`) runs Playwright Chromium and the full pipeline on Ubuntu runners (`7+ GB RAM`, `2+ vCPU`) on a 15-minute cron schedule and whenever dispatched by Render.

## Architecture

```mermaid
flowchart LR
    UI["Browser User"] -->|"GET / & POST /run-now\n(5 min cooldown, max 5)"| API["FastAPI on Render\n(UI + API only, no browser)"]
    Ext["Automation"] -->|"POST /run (Bearer token)"| API
    API -->|"workflow_dispatch\n(run_id, max_companies)"| GHA["GitHub Actions\n(cron 15m + dispatch,\nPlaywright Chromium)"]
    API <-->|"Read verdicts / Queue runs"| DB[("Neon Postgres\n(companies, signals,\nverdicts, runs, run_logs)")]
    GHA -->|"run_once.py"| Pipe["Pipeline"]
    Pipe <-->|"Read rows / Write verdicts"| Sheet["Google Sheet\n(Sheet1)"]
    Pipe --> S1["Playwright Chromium\n(public pages, SSRF guard,\nblocks images/media/fonts/css)"]
    Pipe --> S2["Google News RSS\n(httpx)"]
    Pipe --> S3["Wikipedia REST + Search\n(httpx)"]
    S1 & S2 & S3 --> DB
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
   - `GH_DISPATCH_TOKEN` — GitHub token with `actions: write` permission (used by Render to trigger `workflow_dispatch`)
   - `GH_REPO` — GitHub repository slug (`owner/repo`)
   - `GH_WORKFLOW_FILE` — optional (default `schedule.yml`)
   - `GH_REF` — optional branch/ref (default `main`)
   - `WEBSITE_NAV_TIMEOUT_S` — optional (default `60`)
   - `WEBSITE_BUDGET_S` — optional (default `90`)
3. Verify connectivity and run locally:
   ```powershell
   python check_connections.py
   python run_once.py
   python run_once.py --run-id demo-1 --max-companies 5
   uvicorn app.main:app --port 7860
   ```
4. Run lint and tests:
   ```powershell
   ruff check .
   pytest
   ```

### Render Deployment (Dashboard + API Only)

1. Create a **Web Service** on Render using **Docker** (auto-detects `Dockerfile`).
2. Configure environment variables in Render Dashboard:
   - `DATABASE_URL`
   - `SHEET_ID`
   - `TRIGGER_TOKEN`
   - `GH_DISPATCH_TOKEN` (fine-grained PAT with `Actions: Read and write` on this repo)
   - `GH_REPO` (e.g. `your-user/company-intel-agent`)
   - Optional: `GH_WORKFLOW_FILE=schedule.yml`, `GH_REF=main`

The in-app scheduler is disabled on Render, and Render never launches Chromium.

### GitHub Actions Secrets (Pipeline Runner)

Configure these repository secrets for `.github/workflows/schedule.yml`:
- `GEMINI_API_KEY`
- `DATABASE_URL`
- `SHEET_ID`
- `GOOGLE_SERVICE_ACCOUNT_JSON` (raw JSON contents of the service account key)

`APP_URL` is no longer needed because GitHub Actions runs `run_once.py` directly instead of calling Render.

## Tool Choices

- **GitHub Actions for execution:** Plenty of RAM/CPU for real Playwright Chromium on free tier, built-in `concurrency` group to prevent overlapping runs, and native `cron` + `workflow_dispatch`.
- **Render free tier for dashboard/API:** Lightweight always-accessible URL for `GET /`, `GET /results`, `GET /runs/{id}`, and dispatching GitHub Actions workflows with zero browser memory footprint.
- **Playwright (real browser):** Renders JS-heavy homepages, `/about`, and `/careers` pages with `wait_until="commit"`, blocking images/media/fonts/stylesheets, low-memory flags (`--disable-dev-shm-usage`), and keeping partial text if a slow page times out.
- **Google News RSS & Wikipedia REST + Search API:** Zero-cost independent HTTP signals without paid scraping APIs.
- **Neon Postgres + SQLAlchemy 2.0:** Serverless Postgres shared cleanly between Render and GitHub Actions with `UNIQUE(normalized_domain)` upserts.
- **Gemini 2.5 Flash (`google-genai`):** Fast, free-tier-friendly structured JSON output validated by Pydantic.
- **gspread:** Simple Google Sheets sync so reviewers can add companies or inspect verdicts directly in a spreadsheet.

## Failure & Duplicate Handling

- **No duplicate companies:** Every website is normalized to a canonical domain (`app/domain.py`) and upserted using `INSERT ... ON CONFLICT (normalized_domain) DO UPDATE`.
- **Incremental processing:** Rows already `Done` with an existing verdict are skipped. New rows, `Failed`, `Retry`, `Rerun`, and rows stuck in `Processing` are processed.
- **SSRF protection:** URLs targeting `localhost`, `.local`/`.internal`, or literal/DNS-resolved private, loopback, link-local, multicast, or reserved IPs are rejected before browser navigation. Redirect targets are re-checked.
- **Isolation & retries:** Every collector and every company is wrapped in `try/except` with explicit timeouts (`60s` nav timeout, `90s` website budget per company), retries with exponential backoff, and DB logging in `run_logs`.
- **Gemini rate limits (HTTP 429):** Retried with backoff; if still failing, that row is marked `Retry` and the pipeline continues to the remaining companies.
- **Cross-service locking & stale recovery:** GitHub Actions uses `concurrency: group: company-intel-pipeline` (`cancel-in-progress: false`). The API rejects new triggers with `HTTP 409` if a non-stale `queued` or `running` row exists in Postgres. On Render startup, **only runs older than 30 minutes** are expired — active GitHub Actions runs are never marked stale. Rows stuck in `Processing` are automatically retried.

## Endpoints

| Method | Path | Auth | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/` | Public | HTML dashboard of latest verdicts (all text escaped), Sheet & `/docs` links, and "Run now" button. |
| `GET` | `/health` | Public | Liveness check returning `{"status": "ok", "run_in_progress": bool}`. |
| `POST` | `/run` | `Bearer <TRIGGER_TOKEN>` | Creates a `queued` run row and dispatches GitHub Actions (`202` + `run_id`, `409` if active, `401` if unauthorized, `502`/`503` if dispatch fails). |
| `POST` | `/run-now` | Public (rate-limited) | Demo trigger: creates a `queued` run row and dispatches with `max_companies=5` (max 1 call per 5 minutes, `429` + `Retry-After`, `409` if active). |
| `GET` | `/runs/{id}` | Public | Status (`queued`/`running`/`completed`/`failed`) and counts (`processed`, `succeeded`, `failed`). |
| `GET` | `/results` | Public | Verdicts joined with companies, newest first (`?limit=`, max 500). No secrets exposed. |

## Limits

- GitHub Actions `workflow_dispatch` has a small startup delay (typically 10–40 seconds to boot a runner and install Chromium); `GET /runs/{id}` transitions from `queued` → `running` → `completed`/`failed`.
- GitHub Actions `schedule` cron runs on best-effort timing (every 15 minutes configured) and can be delayed under load.
- Render free tier sleeps when idle (cold starts affect only dashboard/API page loads, not scheduled runs).
- Gemini free tier has per-minute/daily rate limits, so large sheets may take multiple scheduled runs via `Retry` rows.
- Public `POST /run-now` is intentionally capped at once per 5 minutes and 5 companies per run.
- Only public pages are read; sites requiring logins or CAPTCHAs are skipped gracefully.

## What I Would Change Next

- Cache the Playwright Chromium binary in GitHub Actions (or run a custom container image) to cut workflow startup time.
- Add structured JSON logging and lightweight metrics/alerting (e.g., failure rate and Gemini 429 counts).
- Add per-domain caching / TTL for Wikipedia and news signals so reruns avoid redundant HTTP calls.
- Add Alembic migrations instead of `Base.metadata.create_all` as the schema evolves.
