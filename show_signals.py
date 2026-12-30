"""Print the latest stored enrichment signals for a company domain.

Usage:
    .venv\\Scripts\\python.exe show_signals.py stripe.com
"""

from __future__ import annotations

import argparse

from sqlalchemy import select

from app.db import create_db_engine, create_session_factory
from app.domain import normalize_domain
from app.models import Company, Signal


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Print the latest stored signals for a company from the database."
    )
    parser.add_argument("domain", help="Company domain or URL, e.g. stripe.com")
    args = parser.parse_args()

    try:
        normalized = normalize_domain(args.domain)
    except ValueError as exc:
        print(f"Invalid domain: {exc}")
        raise SystemExit(1) from None

    engine = create_db_engine()
    session_factory = create_session_factory(engine)

    with session_factory() as session:
        company = session.scalar(
            select(Company).where(Company.normalized_domain == normalized)
        )
        if company is None:
            print(f"No company found for domain: {normalized}")
            return

        latest_signal = session.scalar(
            select(Signal)
            .where(Signal.company_id == company.id)
            .order_by(Signal.fetched_at.desc(), Signal.id.desc())
            .limit(1)
        )
        if latest_signal is None:
            print(f"No signals stored for {company.name} ({normalized})")
            return

        signals = session.scalars(
            select(Signal)
            .where(
                Signal.company_id == company.id,
                Signal.run_id == latest_signal.run_id,
            )
            .order_by(Signal.source.asc(), Signal.id.asc())
        ).all()

    print(f"Company: {company.name} ({normalized})")
    print(f"Latest run: {latest_signal.run_id}")
    for sig in signals:
        status = "ok" if sig.ok else "failed"
        text_len = len(sig.content) if sig.content else 0
        created = sig.fetched_at.isoformat() if sig.fetched_at else ""
        error = sig.error or "-"
        print(
            f"- source={sig.source} | status={status} | error={error} | "
            f"created={created} | text_length={text_len}"
        )


if __name__ == "__main__":
    main()
