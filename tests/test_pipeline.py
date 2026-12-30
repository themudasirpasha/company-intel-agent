from sqlalchemy import func, select

from app.db import create_db_engine, create_session_factory, init_db
from app.models import Company, Run, RunLog, Signal, Verdict
from app.pipeline import (
    RunAlreadyInProgressError,
    recover_stale_runs,
    release_run_lock,
    run_pipeline,
    try_acquire_run_lock,
)
from app.schemas import EvidenceItem, JudgeResult, JudgeVerdict
from app.sheets import EXPECTED_HEADERS


class FakeWorksheet:
    """In-memory stand-in for a gspread Worksheet."""

    def __init__(self, rows: list[list[str]]) -> None:
        self.rows = [list(EXPECTED_HEADERS), *[list(r) for r in rows]]
        self.updates: list[list[dict]] = []

    def get_all_values(self) -> list[list[str]]:
        return [list(r) for r in self.rows]

    def row_values(self, row_number: int) -> list[str]:
        return list(self.rows[row_number - 1])

    def batch_update(self, payload: list[dict]) -> None:
        self.updates.append(payload)
        for item in payload:
            cell = item["range"]
            value = item["values"][0][0]
            col_letter = "".join(ch for ch in cell if ch.isalpha())
            row_num = int("".join(ch for ch in cell if ch.isdigit()))
            col_idx = ord(col_letter) - ord("A")
            while len(self.rows[row_num - 1]) <= col_idx:
                self.rows[row_num - 1].append("")
            self.rows[row_num - 1][col_idx] = value


def _make_session_factory():
    engine = create_db_engine("sqlite:///:memory:")
    init_db(engine)
    return create_session_factory(engine)


def _ok_signals(_name: str, _domain: str):
    return [
        {
            "source": "website",
            "status": "ok",
            "text": "B2B logistics platform.",
            "data": None,
            "error": None,
            "duration_ms": 10,
        },
        {
            "source": "google_news",
            "status": "ok",
            "text": "- Hiring operations engineers",
            "data": None,
            "error": None,
            "duration_ms": 12,
        },
        {
            "source": "wikipedia",
            "status": "failed",
            "text": "",
            "data": None,
            "error": "404",
            "duration_ms": 8,
        },
    ]


def _ok_judge(_name: str, _domain: str, _signals):
    return JudgeResult(
        status="ok",
        verdict=JudgeVerdict(
            fit="yes",
            confidence=0.82,
            evidence=[
                EvidenceItem(claim="B2B logistics platform.", source="website"),
                EvidenceItem(claim="Hiring operations engineers.", source="news"),
            ],
            follow_up_question="What ops volume do they handle monthly?",
        ),
        signals_succeeded=2,
        duration_ms=20,
    )


def test_new_row_becomes_verdict_and_updates_sheet() -> None:
    sf = _make_session_factory()
    ws = FakeWorksheet([["Acme", "https://www.acme.com", "", "", "", "", "", ""]])

    summary = run_pipeline(
        session_factory=sf,
        worksheet=ws,
        collect_fn=_ok_signals,
        judge_fn=_ok_judge,
    )

    assert summary.status == "completed"
    assert summary.processed == 1
    assert summary.succeeded == 1
    assert summary.failed == 0
    assert summary.skipped == 0

    # Sheet should have been marked Processing then Done with verdict columns.
    statuses = [
        item["values"][0][0]
        for batch in ws.updates
        for item in batch
        if item["range"] == "C2"
    ]
    assert statuses == ["Processing", "Done"]
    assert ws.rows[1][2] == "Done"
    assert ws.rows[1][3] == "yes"
    assert ws.rows[1][4] == "0.82"
    assert "[website]" in ws.rows[1][5]
    assert "What ops volume" in ws.rows[1][6]
    assert ws.rows[1][7] != ""

    with sf() as session:
        assert session.scalar(select(func.count()).select_from(Company)) == 1
        assert session.scalar(select(func.count()).select_from(Signal)) == 3
        assert session.scalar(select(func.count()).select_from(Verdict)) == 1
        run_row = session.get(Run, summary.run_id)
        assert run_row is not None
        assert run_row.processed == 1
        assert run_row.succeeded == 1
        assert run_row.failed == 0
        assert run_row.finished_at is not None


def test_rerun_skips_done_rows_and_creates_no_duplicate_companies() -> None:
    sf = _make_session_factory()
    ws = FakeWorksheet(
        [
            ["Acme", "https://www.acme.com/home", "", "", "", "", "", ""],
            ["Acme Duplicate", "http://acme.com/about", "", "", "", "", "", ""],
        ]
    )

    first = run_pipeline(
        session_factory=sf,
        worksheet=ws,
        collect_fn=_ok_signals,
        judge_fn=_ok_judge,
    )
    assert first.processed == 1
    assert first.skipped == 1

    # Second run with both rows Done -> nothing reprocessed, still 1 company row.
    second = run_pipeline(
        session_factory=sf,
        worksheet=ws,
        collect_fn=_ok_signals,
        judge_fn=_ok_judge,
    )
    assert second.processed == 0
    assert second.skipped == 2

    # Explicitly mark first row as Rerun -> reprocessed without duplicate company.
    ws.rows[1][2] = "Rerun"
    third = run_pipeline(
        session_factory=sf,
        worksheet=ws,
        collect_fn=_ok_signals,
        judge_fn=_ok_judge,
    )
    assert third.processed == 1
    assert third.succeeded == 1
    assert third.skipped == 1

    with sf() as session:
        assert session.scalar(select(func.count()).select_from(Company)) == 1
        assert session.scalar(select(func.count()).select_from(Verdict)) == 2


def test_bad_website_and_gemini_429_do_not_stop_other_companies() -> None:
    sf = _make_session_factory()
    ws = FakeWorksheet(
        [
            ["Broken Co", "not a url", "", "", "", "", "", ""],
            ["RateLimited Co", "ratelimit.com", "", "", "", "", "", ""],
            ["Good Co", "good.com", "", "", "", "", "", ""],
        ]
    )

    def mixed_judge(name: str, domain: str, signals):
        if name == "RateLimited Co":
            return JudgeResult(
                status="failed",
                verdict=None,
                signals_succeeded=2,
                error="ClientError: 429 RESOURCE_EXHAUSTED",
            )
        return _ok_judge(name, domain, signals)

    summary = run_pipeline(
        session_factory=sf,
        worksheet=ws,
        collect_fn=_ok_signals,
        judge_fn=mixed_judge,
    )

    assert summary.status == "completed"
    assert summary.processed == 3
    assert summary.succeeded == 1
    assert summary.failed == 2

    assert ws.rows[1][2] == "Failed"
    assert "Invalid" in ws.rows[1][5]
    assert ws.rows[2][2] == "Retry"
    assert "429" in ws.rows[2][5]
    assert ws.rows[3][2] == "Done"
    assert ws.rows[3][3] == "yes"

    with sf() as session:
        errors = session.scalars(select(RunLog).where(RunLog.level == "ERROR")).all()
        assert len(errors) >= 2


def test_overlapping_run_rejected_when_lock_held() -> None:
    sf = _make_session_factory()
    ws = FakeWorksheet([])
    assert try_acquire_run_lock() is True
    try:
        try:
            run_pipeline(
                session_factory=sf,
                worksheet=ws,
                collect_fn=_ok_signals,
                judge_fn=_ok_judge,
            )
        except RunAlreadyInProgressError:
            pass
        else:
            raise AssertionError("Expected RunAlreadyInProgressError")
    finally:
        release_run_lock()


def test_recovers_stuck_processing_rows_and_stale_runs() -> None:
    sf = _make_session_factory()
    with sf() as session:
        session.add(Run(id="stale-run-1", status="running"))
        session.commit()

    recovered = recover_stale_runs(sf)
    assert recovered == 1

    with sf() as session:
        stale = session.get(Run, "stale-run-1")
        assert stale is not None
        assert stale.status == "failed"
        assert stale.finished_at is not None
        assert "restart" in (stale.error or "").lower()

    ws = FakeWorksheet(
        [["Stuck Co", "https://stuck.example.com", "Processing", "", "", "", "", ""]]
    )
    summary = run_pipeline(
        session_factory=sf,
        worksheet=ws,
        collect_fn=_ok_signals,
        judge_fn=_ok_judge,
    )
    assert summary.processed == 1
    assert summary.succeeded == 1
    assert ws.rows[1][2] == "Done"


def test_max_companies_caps_processed_rows() -> None:
    sf = _make_session_factory()
    rows = [
        [f"Company {i}", f"https://company{i}.example.com", "", "", "", "", "", ""]
        for i in range(7)
    ]
    ws = FakeWorksheet(rows)

    summary = run_pipeline(
        session_factory=sf,
        worksheet=ws,
        collect_fn=_ok_signals,
        judge_fn=_ok_judge,
        max_companies=5,
    )
    assert summary.processed == 5
    assert summary.succeeded == 5
    assert summary.skipped == 2
