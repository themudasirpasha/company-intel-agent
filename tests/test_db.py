from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.db import create_db_engine, create_session_factory, init_db, upsert_company
from app.models import Company, RunLog, Signal, Verdict


def _make_session_factory():
    engine = create_db_engine("sqlite:///:memory:")
    init_db(engine)
    return create_session_factory(engine)


def test_upsert_company_deduplicates_by_normalized_domain() -> None:
    session_factory = _make_session_factory()
    with session_factory() as session:
        first = upsert_company(
            session,
            name="Acme",
            website="https://www.Acme.COM/about",
        )
        second = upsert_company(
            session,
            name="Acme Corp",
            website="http://acme.com/careers?utm=1",
        )
        session.commit()

        count = session.scalar(select(func.count()).select_from(Company))
        assert count == 1
        assert first.id == second.id
        assert second.name == "Acme Corp"
        assert second.website == "http://acme.com/careers?utm=1"
        assert second.normalized_domain == "acme.com"


def test_unique_constraint_prevents_duplicate_domains() -> None:
    session_factory = _make_session_factory()
    with session_factory() as session:
        session.add(
            Company(
                name="Acme",
                website="https://acme.com",
                normalized_domain="acme.com",
            )
        )
        session.commit()

        session.add(
            Company(
                name="Acme Duplicate",
                website="https://www.acme.com",
                normalized_domain="acme.com",
            )
        )
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
        else:
            raise AssertionError("Expected IntegrityError for duplicate normalized_domain")

        count = session.scalar(select(func.count()).select_from(Company))
        assert count == 1


def test_models_persist_signals_verdicts_and_run_logs() -> None:
    session_factory = _make_session_factory()
    with session_factory() as session:
        company = upsert_company(session, name="Beta Inc", website="https://beta.io")
        session.add(
            Signal(
                run_id="run-1",
                company_id=company.id,
                source="wikipedia",
                ok=True,
                content="Beta Inc is a B2B software company.",
                duration_ms=120,
            )
        )
        session.add(
            Verdict(
                run_id="run-1",
                company_id=company.id,
                fit="maybe",
                confidence=0.4,
                evidence=[{"claim": "B2B software company", "source": "wikipedia"}],
                follow_up_question="Who manages operations automation?",
                signals_succeeded=1,
            )
        )
        session.add(
            RunLog(
                run_id="run-1",
                company_id=company.id,
                stage="enrich.news",
                level="ERROR",
                message="Timeout fetching RSS",
            )
        )
        session.commit()

        assert session.scalar(select(func.count()).select_from(Signal)) == 1
        assert session.scalar(select(func.count()).select_from(Verdict)) == 1
        assert session.scalar(select(func.count()).select_from(RunLog)) == 1
