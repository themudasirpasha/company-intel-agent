# Company Intelligence Agent

Companies go in through a Google Sheet, a grounded AI verdict comes out, and the pipeline runs on its own.

## Try it

| What | Link |
|---|---|
| Live app | https://company-intel-agent-13q0.onrender.com |
| API docs | https://company-intel-agent-13q0.onrender.com/docs |
| Google Sheet (edit access) | https://docs.google.com/spreadsheets/d/1ARFUmwwu7a_xNcXkIJNJWRCnVmxLaEfklqIxeqOOboc/edit?usp=sharing |
| Repository | https://github.com/themudasirpasha/company-intel-agent |

1. Add a row in the Sheet with `Company` and `Website`. Leave the other columns empty.
2. Wait for the scheduled run, or press **Run now** on the live app.
3. The verdict appears in the Sheet and on the dashboard. To process a finished row again, set `Status` to `Rerun`.

The app is on a free tier. The first load can take about a minute; if you see *Bad Gateway*, wait and refresh.

## What I built

| Task requirement | How it is met |
|---|---|
| 1. Source | Every run re-reads `Sheet1`, so new rows are picked up without a restart |
| 2. Enrich | Three signals: company website with **Playwright** (real browser), Google News RSS, Wikipedia |
| 3. Persist | Neon Postgres stores companies, raw signals, verdicts, runs and error logs |
| 4. Judge | Gemini 2.5 Flash returns fit, confidence, evidence with sources and a follow-up question |
| 5. Sync back | Verdict is written to the Sheet through a Google service account |
| 6. Run itself | GitHub Actions cron, plus `POST /run`, **Run now** and `GET /results` |
| 7. Ship | Docker container deployed on Render |
| 8. GitHub | `ci.yml` lints and tests every push; `schedule.yml` starts the pipeline without clicks |

## Fit definition

> A good fit is a B2B or operations-heavy business that plausibly benefits from AI automation and shows signs of activity or growth (hiring, funding or recent news).

Grounding rules enforced in code, not only in the prompt:

- Evidence must cite a signal that actually succeeded, otherwise it is dropped.
- With fewer than 2 successful signals, confidence is capped at `0.4`.
- With no successful signals, the verdict is `maybe` at `0.1`, the model is not called, and a follow-up asks for more information.

## Architecture

```mermaid
flowchart LR
    U["User / evaluator"] --> API["FastAPI on Render<br/>dashboard + API"]
    U --> Sheet["Google Sheet"]
    API -->|workflow_dispatch| GHA["GitHub Actions<br/>cron + on demand"]
    API <--> DB[("Neon Postgres")]
    GHA --> Pipe["Pipeline"]
    Pipe <--> Sheet
    Pipe --> S1["Playwright website"]
    Pipe --> S2["Google News RSS"]
    Pipe --> S3["Wikipedia"]
    S1 & S2 & S3 --> Judge["Gemini 2.5 Flash<br/>+ code guardrails"]
    Pipe --> DB
    Judge --> DB
    Judge --> Sheet
```

**Why the pipeline runs in GitHub Actions:** Chromium exceeded the 512 MB memory limit of Render's free service and the instance restarted. Render now serves only the dashboard and API, and never launches a browser. GitHub runners have enough memory and are free for public repositories.

## Tools and why

| Tool | Why |
|---|---|
| Python | One language for scraping, API and AI |
| FastAPI + Uvicorn | Small, fast API with automatic `/docs` |
| Playwright (Chromium) | Reads JavaScript-rendered pages, which plain HTTP cannot |
| httpx | Simple HTTP client for News and Wikipedia |
| Gemini 2.5 Flash (`google-genai`) | Free tier and structured JSON output |
| Pydantic | Validates the model output |
| Neon Postgres + SQLAlchemy | Free real database shared by Render and GitHub Actions |
| gspread + service account | Authenticated Sheet access |
| Docker | Same container locally and in deployment |
| Render | Free live URL with no card |
| GitHub Actions | Free CI, scheduler and pipeline runner |
| pytest + ruff | Tests and lint |
| UptimeRobot | Pings the app so the free service sleeps less |
| Antigravity | AI coding assistant used to build the project |

## Failure and duplicate handling

- One row per company: websites are normalised to a domain with a unique key and upserts.
- Rows already `Done` are skipped. `Failed`, `Retry`, `Rerun` and interrupted `Processing` rows are picked up.
- Each collector and each company is isolated with `try/except`, timeouts and retries, so one bad site does not stop the run.
- Gemini rate limits are retried with backoff, then the row is marked `Retry`.
- Runs cannot overlap: a workflow concurrency group, and `409` from the API while a run is active.
- Since anyone can edit the Sheet, URLs pointing to localhost or private IPs are rejected.
- Only public pages are read. Logins and CAPTCHAs are never bypassed.

## API

| Method | Path | Auth | Description |
|---|---|---|---|
| GET | `/` | Public | Dashboard |
| GET | `/health` | Public | Liveness check |
| POST | `/run` | Bearer token | Queue a run |
| POST | `/run-now` | Public, 1 per 5 min | Demo run, up to 5 companies |
| GET | `/runs/{id}` | Public | Run status and counts |
| GET | `/results` | Public | Verdicts as JSON |

## Setup

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
```

1. Enable the Google Sheets API, create a service account, and share your Sheet with its email as Editor.
2. Sheet tab `Sheet1`, row 1: `Company, Website, Status, Fit, Confidence, Evidence, Follow-up, Updated At`.
3. Copy `.env.example` to `.env`. Never commit `.env` or `secrets/`.

| Variable | Local | Render | GitHub secret |
|---|---|---|---|
| `GEMINI_API_KEY` | yes | | yes |
| `DATABASE_URL` | yes | yes | yes |
| `SHEET_ID` | yes | yes | yes |
| `GOOGLE_SERVICE_ACCOUNT_FILE` | yes | | |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | | | yes |
| `TRIGGER_TOKEN` | yes | yes | |
| `GH_DISPATCH_TOKEN` (Actions: read and write) | | yes | |
| `GH_REPO` (`owner/repo`) | | yes | |

Run and test:

```powershell
python run_once.py
uvicorn app.main:app --port 7860
ruff check .
pytest
```

Deploy: create a Render **Web Service** with the Docker runtime, add the Render variables above, and add the GitHub secrets under *Settings → Secrets and variables → Actions*.

## Limits

- The schedule is set for minutes 7, 22, 37 and 52 of each hour. GitHub runs cron on a best-effort basis, so runs can be late or skipped. Use **Run now** for an immediate result.
- A dispatched run needs some time to set up Python and Chromium before processing starts.
- Free tiers have rate limits, and the Render service sleeps when idle.
- Source checks confirm that a cited signal succeeded, not that every sentence of the claim is correct.
- The Sheet is publicly editable for this demo.

## What I would change next

- A dedicated scheduler or task queue for on-time runs.
- Check each evidence claim against the source text, and use a scoring rubric for fit.
- Cache Chromium and news or Wikipedia results to make runs faster.
- Add monitoring and alerts, and database migrations with Alembic.
