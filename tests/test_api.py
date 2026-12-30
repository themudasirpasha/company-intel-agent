from fastapi.testclient import TestClient

from app.db import create_db_engine, create_session_factory, init_db, upsert_company
from app.main import create_app
from app.models import Run, Verdict, utcnow
from app.pipeline import release_run_lock, try_acquire_run_lock


def _make_session_factory():
    engine = create_db_engine("sqlite:///:memory:")
    init_db(engine)
    return create_session_factory(engine)


def test_health_endpoint() -> None:
    sf = _make_session_factory()
    app = create_app(session_factory=sf, enable_scheduler=False)
    with TestClient(app) as client:
        resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_run_requires_valid_bearer_token(monkeypatch) -> None:
    monkeypatch.setenv("TRIGGER_TOKEN", "test-secret-token")
    sf = _make_session_factory()
    app = create_app(session_factory=sf, enable_scheduler=False)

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


def test_run_starts_background_task_and_tracks_status(monkeypatch) -> None:
    monkeypatch.setenv("TRIGGER_TOKEN", "test-secret-token")
    sf = _make_session_factory()

    def fake_runner(run_id: str, session_factory) -> None:
        with session_factory() as session:
            run = session.get(Run, run_id)
            assert run is not None
            run.status = "completed"
            run.finished_at = utcnow()
            run.processed = 2
            run.succeeded = 2
            run.failed = 0
            session.commit()

    app = create_app(
        session_factory=sf,
        runner_fn=fake_runner,
        enable_scheduler=False,
    )

    with TestClient(app) as client:
        resp = client.post(
            "/run",
            headers={"Authorization": "Bearer test-secret-token"},
        )
        assert resp.status_code == 202
        data = resp.json()
        assert data["status"] == "running"
        run_id = data["run_id"]

        # TestClient executes BackgroundTasks before returning.
        status_resp = client.get(f"/runs/{run_id}")
        assert status_resp.status_code == 200
        run_data = status_resp.json()
        assert run_data["status"] == "completed"
        assert run_data["processed"] == 2
        assert run_data["succeeded"] == 2

        assert client.get("/runs/does-not-exist").status_code == 404


def test_overlapping_run_returns_409(monkeypatch) -> None:
    monkeypatch.setenv("TRIGGER_TOKEN", "test-secret-token")
    sf = _make_session_factory()
    app = create_app(session_factory=sf, enable_scheduler=False)

    assert try_acquire_run_lock() is True
    try:
        with TestClient(app) as client:
            resp = client.post(
                "/run",
                headers={"Authorization": "Bearer test-secret-token"},
            )
            assert resp.status_code == 409
    finally:
        release_run_lock()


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

    app = create_app(session_factory=sf, enable_scheduler=False)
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
    from app.models import Company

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

    app = create_app(session_factory=sf, enable_scheduler=False)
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


def test_run_now_rate_limit_max_companies_and_lock() -> None:
    sf = _make_session_factory()
    now = {"t": 1000.0}
    seen_caps: list[int | None] = []

    def fake_runner(run_id: str, session_factory, *, max_companies: int | None = None) -> None:
        seen_caps.append(max_companies)
        with session_factory() as session:
            run = session.get(Run, run_id)
            if run is not None:
                run.status = "completed"
                run.finished_at = utcnow()
                session.commit()

    app = create_app(
        session_factory=sf,
        runner_fn=fake_runner,
        enable_scheduler=False,
        run_now_cooldown_s=300,
        clock=lambda: now["t"],
    )

    with TestClient(app) as client:
        # While lock is held, returns 409 and does NOT consume cooldown.
        assert try_acquire_run_lock() is True
        try:
            busy = client.post("/run-now")
            assert busy.status_code == 409
        finally:
            release_run_lock()

        first = client.post("/run-now")
        assert first.status_code == 202
        assert first.json()["max_companies"] == 5
        assert seen_caps == [5]

        # Calling again within 5 minutes returns 429 with Retry-After.
        now["t"] += 60.0
        limited = client.post("/run-now")
        assert limited.status_code == 429
        assert "Retry-After" in limited.headers

        # After 5 minutes, allowed again.
        now["t"] += 241.0
        second = client.post("/run-now")
        assert second.status_code == 202
        assert seen_caps == [5, 5]


def test_startup_recovers_stale_running_runs() -> None:
    sf = _make_session_factory()
    with sf() as session:
        session.add(Run(id="old-crash-run", status="running"))
        session.commit()

    app = create_app(session_factory=sf, enable_scheduler=False)
    with TestClient(app) as client:
        resp = client.get("/runs/old-crash-run")

    assert resp.status_code == 200
    assert resp.json()["status"] == "failed"
    assert "restart" in (resp.json()["error"] or "").lower()
