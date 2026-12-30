from datetime import timedelta

import httpx
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import create_db_engine, create_session_factory, init_db, upsert_company
from app.main import (
    DispatchConfigError,
    DispatchRequestError,
    create_app,
    dispatch_github_workflow,
)
from app.models import Company, Run, Verdict, utcnow


def _make_session_factory():
    engine = create_db_engine("sqlite:///:memory:")
    init_db(engine)
    return create_session_factory(engine)


def test_health_endpoint() -> None:
    sf = _make_session_factory()
    app = create_app(session_factory=sf)
    with TestClient(app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "run_in_progress": False}


def test_run_requires_valid_bearer_token(monkeypatch) -> None:
    monkeypatch.setenv("TRIGGER_TOKEN", "test-secret-token")
    sf = _make_session_factory()
    app = create_app(session_factory=sf)

    with TestClient(app) as client:
        assert client.post("/run").status_code == 401
        assert (
            client.post("/run", headers={"Authorization": "Bearer wrong"}).status_code
            == 401
        )
        assert (
            client.post("/run", headers={"Authorization": "Basic abc"}).status_code
            == 401
        )


def test_run_queues_row_and_dispatches_github_workflow(monkeypatch) -> None:
    monkeypatch.setenv("TRIGGER_TOKEN", "test-secret-token")
    sf = _make_session_factory()
    dispatched: list[tuple[str, int | None]] = []

    def fake_dispatch(*, run_id: str, max_companies: int | None = None) -> None:
        dispatched.append((run_id, max_companies))

    app = create_app(session_factory=sf, dispatch_fn=fake_dispatch)

    with TestClient(app) as client:
        resp = client.post(
            "/run",
            headers={"Authorization": "Bearer test-secret-token"},
        )
        assert resp.status_code == 202
        data = resp.json()
        assert data["status"] == "queued"
        run_id = data["run_id"]
        assert dispatched == [(run_id, None)]

        status_resp = client.get(f"/runs/{run_id}")
        assert status_resp.status_code == 200
        assert status_resp.json()["status"] == "queued"

        # A second trigger while the queued run is active (< 30m) returns 409.
        conflict = client.post(
            "/run",
            headers={"Authorization": "Bearer test-secret-token"},
        )
        assert conflict.status_code == 409

        assert client.get("/runs/does-not-exist").status_code == 404


def test_dispatch_failure_marks_run_failed_and_returns_clear_error(monkeypatch) -> None:
    monkeypatch.setenv("TRIGGER_TOKEN", "test-secret-token")
    sf = _make_session_factory()

    def failing_dispatch(*, run_id: str, max_companies: int | None = None) -> None:
        raise DispatchRequestError("GitHub workflow dispatch returned HTTP 403: Bad credentials")

    app = create_app(session_factory=sf, dispatch_fn=failing_dispatch)
    with TestClient(app) as client:
        resp = client.post(
            "/run",
            headers={"Authorization": "Bearer test-secret-token"},
        )
    assert resp.status_code == 502
    assert "403" in resp.json()["detail"]

    with sf() as session:
        runs = session.query(Run).all()
        assert len(runs) == 1
        assert runs[0].status == "failed"
        assert "403" in (runs[0].error or "")


def test_missing_dispatch_config_returns_503(monkeypatch) -> None:
    monkeypatch.setenv("TRIGGER_TOKEN", "test-secret-token")
    sf = _make_session_factory()

    def unconfigured_dispatch(*, run_id: str, max_companies: int | None = None) -> None:
        raise DispatchConfigError("Missing required environment variable(s): GH_DISPATCH_TOKEN")

    app = create_app(session_factory=sf, dispatch_fn=unconfigured_dispatch)
    with TestClient(app) as client:
        resp = client.post(
            "/run",
            headers={"Authorization": "Bearer test-secret-token"},
        )
    assert resp.status_code == 503
    assert "GH_DISPATCH_TOKEN" in resp.json()["detail"]


def test_dispatch_github_workflow_http_payload() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = request.content.decode("utf-8")
        return httpx.Response(204)

    settings = Settings(
        database_url="",
        sheet_id="",
        google_service_account_file=None,
        google_service_account_json=None,
        gemini_api_key=None,
        trigger_token=None,
        gh_dispatch_token="gh-pat-test",
        gh_repo="acme/company-intel-agent",
        gh_workflow_file="schedule.yml",
        gh_ref="main",
    )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        dispatch_github_workflow("run-xyz", max_companies=5, settings=settings, client=client)

    assert (
        seen["url"]
        == "https://api.github.com/repos/acme/company-intel-agent/actions/workflows/schedule.yml/dispatches"
    )
    assert seen["auth"] == "Bearer gh-pat-test"
    assert '"run_id":"run-xyz"' in str(seen["body"]) or '"run_id": "run-xyz"' in str(seen["body"])
    assert '"max_companies":"5"' in str(seen["body"]) or '"max_companies": "5"' in str(seen["body"])


def test_results_returns_verdicts_newest_first_without_secrets(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "super-secret-gemini-key")
    monkeypatch.setenv("TRIGGER_TOKEN", "super-secret-trigger-token")
    sf = _make_session_factory()

    with sf() as session:
        c1 = upsert_company(session, name="Alpha", website="https://alpha.io")
        c2 = upsert_company(session, name="Beta", website="https://beta.io")
        session.add(
            Verdict(
                run_id="r1",
                company_id=c1.id,
                fit="no",
                confidence=0.7,
                evidence=[{"claim": "Consumer blog", "source": "website"}],
                follow_up_question="Any B2B plans?",
                signals_succeeded=2,
            )
        )
        session.flush()
        session.add(
            Verdict(
                run_id="r2",
                company_id=c2.id,
                fit="yes",
                confidence=0.9,
                evidence=[{"claim": "B2B automation", "source": "website"}],
                follow_up_question="Who owns ops?",
                signals_succeeded=3,
            )
        )
        session.commit()

    app = create_app(session_factory=sf)
    with TestClient(app) as client:
        resp = client.get("/results")

    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == 2
    assert body["results"][0]["company"] == "Beta"
    assert body["results"][1]["company"] == "Alpha"
    raw = resp.text
    assert "super-secret-gemini-key" not in raw
    assert "super-secret-trigger-token" not in raw


def test_dashboard_escapes_html_and_includes_links_and_button(monkeypatch) -> None:
    monkeypatch.setenv("SHEET_ID", "test-sheet-123")
    sf = _make_session_factory()
    with sf() as session:
        c = Company(
            name="<script>alert('xss')</script>",
            website="javascript:alert(1)",
            normalized_domain="xss.example.com",
        )
        session.add(c)
        session.flush()
        session.add(
            Verdict(
                run_id="r-xss",
                company_id=c.id,
                fit="maybe",
                confidence=0.35,
                evidence=[{"claim": "<img src=x onerror=alert(1)>", "source": "website"}],
                follow_up_question="<b>Who?</b>",
                signals_succeeded=1,
            )
        )
        session.commit()

    app = create_app(session_factory=sf)
    with TestClient(app) as client:
        resp = client.get("/")

    assert resp.status_code == 200
    body = resp.text
    assert "<script>alert('xss')</script>" not in body
    assert "&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;" in body
    assert "<img src=x onerror=alert(1)>" not in body
    assert "&lt;img src=x onerror=alert(1)&gt;" in body
    assert "javascript:alert(1)" not in body
    assert "docs.google.com/spreadsheets/d/test-sheet-123" in body
    assert 'href="/docs"' in body
    assert "Run now" in body


def test_run_now_rate_limit_max_companies_and_active_conflict() -> None:
    sf = _make_session_factory()
    now = {"t": 1000.0}
    dispatched: list[tuple[str, int | None]] = []

    def fake_dispatch(*, run_id: str, max_companies: int | None = None) -> None:
        dispatched.append((run_id, max_companies))

    app = create_app(
        session_factory=sf,
        dispatch_fn=fake_dispatch,
        run_now_cooldown_s=300,
        clock=lambda: now["t"],
    )

    with TestClient(app) as client:
        # Active recent run in DB -> 409, does NOT consume cooldown.
        with sf() as session:
            session.add(Run(id="active-gha-run", status="running", started_at=utcnow()))
            session.commit()

        busy = client.post("/run-now")
        assert busy.status_code == 409

        # Finish that run so /run-now can proceed.
        with sf() as session:
            r = session.get(Run, "active-gha-run")
            assert r is not None
            r.status = "completed"
            session.commit()

        first = client.post("/run-now")
        assert first.status_code == 202
        assert first.json()["status"] == "queued"
        assert first.json()["max_companies"] == 5
        assert dispatched[-1][1] == 5

        # Calling again within 5 minutes returns 429 with Retry-After.
        now["t"] += 60.0
        limited = client.post("/run-now")
        assert limited.status_code == 429
        assert "Retry-After" in limited.headers

        # Complete the first run and advance past cooldown.
        with sf() as session:
            r = session.get(Run, first.json()["run_id"])
            assert r is not None
            r.status = "completed"
            session.commit()

        now["t"] += 241.0
        second = client.post("/run-now")
        assert second.status_code == 202
        assert [cap for _, cap in dispatched] == [5, 5]


def test_startup_keeps_recent_gha_run_and_expires_old_runs() -> None:
    sf = _make_session_factory()
    with sf() as session:
        session.add(
            Run(
                id="active-recent-run",
                status="running",
                started_at=utcnow() - timedelta(minutes=5),
            )
        )
        session.add(
            Run(
                id="old-stale-run",
                status="running",
                started_at=utcnow() - timedelta(minutes=45),
            )
        )
        session.add(
            Run(
                id="old-queued-run",
                status="queued",
                started_at=utcnow() - timedelta(minutes=35),
            )
        )
        session.commit()

    app = create_app(session_factory=sf, stale_run_minutes=30)
    with TestClient(app) as client:
        recent = client.get("/runs/active-recent-run")
        old_run = client.get("/runs/old-stale-run")
        old_queued = client.get("/runs/old-queued-run")

    assert recent.status_code == 200
    assert recent.json()["status"] == "running"
    assert old_run.json()["status"] == "failed"
    assert "30 minutes" in (old_run.json()["error"] or "")
    assert old_queued.json()["status"] == "failed"


def test_latest_verdict_per_company_keeps_history() -> None:
    sf = _make_session_factory()
    base = utcnow() - timedelta(hours=3)
    with sf() as session:
        c1 = upsert_company(session, name="Acme", website="https://acme.io")
        c2 = upsert_company(session, name="Beta", website="https://beta.io")
        session.add_all(
            [
                Verdict(
                    run_id="r1",
                    company_id=c1.id,
                    fit="no",
                    confidence=0.2,
                    evidence=[{"claim": "Old claim 1", "source": "website"}],
                    follow_up_question="Q1?",
                    signals_succeeded=1,
                    created_at=base,
                ),
                Verdict(
                    run_id="r2",
                    company_id=c1.id,
                    fit="maybe",
                    confidence=0.5,
                    evidence=[{"claim": "Old claim 2", "source": "website"}],
                    follow_up_question="Q2?",
                    signals_succeeded=2,
                    created_at=base + timedelta(hours=1),
                ),
                Verdict(
                    run_id="r3",
                    company_id=c2.id,
                    fit="maybe",
                    confidence=0.6,
                    evidence=[{"claim": "Beta claim", "source": "news"}],
                    follow_up_question="Beta Q?",
                    signals_succeeded=2,
                    created_at=base + timedelta(hours=2),
                ),
                Verdict(
                    run_id="r4",
                    company_id=c1.id,
                    fit="yes",
                    confidence=0.92,
                    evidence=[{"claim": "Newest Acme claim", "source": "website"}],
                    follow_up_question="Newest Q?",
                    signals_succeeded=3,
                    created_at=base + timedelta(hours=3),
                ),
            ]
        )
        session.commit()

    app = create_app(session_factory=sf)
    with TestClient(app) as client:
        api_resp = client.get("/results")
        dash_resp = client.get("/")

    assert api_resp.status_code == 200
    body = api_resp.json()
    assert body["count"] == 2
    assert [r["company"] for r in body["results"]] == ["Acme", "Beta"]
    assert body["results"][0]["run_id"] == "r4"
    assert body["results"][0]["fit"] == "yes"
    assert body["results"][0]["confidence"] == 0.92

    assert dash_resp.status_code == 200
    assert dash_resp.text.count("<div class='muted'>acme.io</div>") == 1
    assert dash_resp.text.count("<div class='muted'>beta.io</div>") == 1
    assert "Newest Acme claim" in dash_resp.text
    assert "Old claim 1" not in dash_resp.text
    assert "Old claim 2" not in dash_resp.text

    # Older verdicts remain preserved in the database as history.
    with sf() as session:
        assert session.query(Verdict).filter(Verdict.company_id == c1.id).count() == 3
