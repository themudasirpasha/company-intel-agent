"""Run one full pipeline execution locally and print a short summary.

Usage:
    .venv\\Scripts\\python.exe run_once.py
"""

from __future__ import annotations

from app.db import create_db_engine, create_session_factory, init_db
from app.pipeline import run_pipeline


def main() -> None:
    engine = create_db_engine()
    init_db(engine)
    session_factory = create_session_factory(engine)
    summary = run_pipeline(session_factory=session_factory)
    print(
        f"Run {summary.run_id} [{summary.status}]: "
        f"processed={summary.processed}, succeeded={summary.succeeded}, "
        f"failed={summary.failed}, skipped={summary.skipped}"
    )


if __name__ == "__main__":
    main()
