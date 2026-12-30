"""Verify database and Google Sheet connectivity without printing secrets."""

from __future__ import annotations

from sqlalchemy import text

from app.config import get_settings
from app.db import create_db_engine, init_db
from app.sheets import open_worksheet, read_companies


def main() -> None:
    settings = get_settings(require_db=True, require_sheet=True)

    engine = create_db_engine(settings.database_url)
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    init_db(engine)
    print("DB OK")

    worksheet = open_worksheet(settings)
    rows = read_companies(worksheet)
    print(f"Sheet OK, {len(rows)} rows")


if __name__ == "__main__":
    main()
