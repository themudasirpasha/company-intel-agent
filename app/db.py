"""Database engine, session management, schema init, and company upsert."""

from __future__ import annotations

from sqlalchemy import Engine, create_engine, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import get_settings
from app.domain import normalize_domain
from app.models import Base, Company, utcnow


def normalize_database_url(url: str) -> str:
    """Normalize Postgres URLs (e.g. from Neon) to use the psycopg v3 driver."""
    trimmed = url.strip()
    if trimmed.startswith("postgres://"):
        return "postgresql+psycopg://" + trimmed[len("postgres://") :]
    if trimmed.startswith("postgresql://"):
        return "postgresql+psycopg://" + trimmed[len("postgresql://") :]
    return trimmed


def create_db_engine(database_url: str | None = None) -> Engine:
    """Create a SQLAlchemy engine for Postgres (Neon) or SQLite (tests)."""
    raw_url = (
        database_url
        if database_url is not None
        else get_settings(require_sheet=False).database_url
    )
    url = normalize_database_url(raw_url)
    kwargs: dict[str, object] = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if url in {"sqlite://", "sqlite:///:memory:"}:
            kwargs["poolclass"] = StaticPool
    return create_engine(url, **kwargs)


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Return a configured sessionmaker bound to the given engine."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db(engine: Engine) -> None:
    """Create all tables if they do not already exist."""
    Base.metadata.create_all(bind=engine)


def upsert_company(
    session: Session,
    *,
    name: str,
    website: str,
    normalized_domain: str | None = None,
) -> Company:
    """Insert or update a company keyed on normalized_domain.

    Works on both PostgreSQL and SQLite using native ON CONFLICT DO UPDATE.
    """
    domain = normalized_domain if normalized_domain is not None else normalize_domain(website)
    now = utcnow()
    dialect = session.bind.dialect.name if session.bind is not None else ""

    values = {
        "name": name.strip(),
        "website": website.strip(),
        "normalized_domain": domain,
        "created_at": now,
        "updated_at": now,
    }
    update_values = {
        "name": values["name"],
        "website": values["website"],
        "updated_at": now,
    }

    if dialect == "postgresql":
        stmt = pg_insert(Company).values(**values).on_conflict_do_update(
            index_elements=[Company.normalized_domain],
            set_=update_values,
        )
        session.execute(stmt)
    elif dialect == "sqlite":
        stmt = sqlite_insert(Company).values(**values).on_conflict_do_update(
            index_elements=[Company.normalized_domain],
            set_=update_values,
        )
        session.execute(stmt)
    else:
        existing = session.scalar(
            select(Company).where(Company.normalized_domain == domain)
        )
        if existing is None:
            existing = Company(**values)
            session.add(existing)
        else:
            existing.name = values["name"]
            existing.website = values["website"]
            existing.updated_at = now
        session.flush()
        return existing

    session.flush()
    company = session.scalar(
        select(Company)
        .where(Company.normalized_domain == domain)
        .execution_options(populate_existing=True)
    )
    if company is None:
        raise RuntimeError(f"Upserted company not found for domain: {domain}")
    return company
