"""Run one full pipeline execution and print a short summary.

Usage:
    .venv\\Scripts\\python.exe run_once.py
    .venv\\Scripts\\python.exe run_once.py --run-id abc123 --max-companies 5
"""

from __future__ import annotations

import argparse

from app.db import create_db_engine, create_session_factory, init_db
from app.pipeline import run_pipeline


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def main() -> None:
    parser = argparse.ArgumentParser(description="Execute one company-intel pipeline run.")
    parser.add_argument(
        "--run-id",
        default=None,
        help="Optional existing queued run ID created by the API.",
    )
    parser.add_argument(
        "--max-companies",
        type=_positive_int,
        default=None,
        help="Optional cap on the number of companies to process in this run.",
    )
    args = parser.parse_args()

    engine = create_db_engine()
    init_db(engine)
    session_factory = create_session_factory(engine)
    summary = run_pipeline(
        session_factory=session_factory,
        run_id=args.run_id,
        max_companies=args.max_companies,
    )
    print(
        f"Run {summary.run_id} [{summary.status}]: "
        f"processed={summary.processed}, succeeded={summary.succeeded}, "
        f"failed={summary.failed}, skipped={summary.skipped}"
    )
    if summary.status == "failed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
