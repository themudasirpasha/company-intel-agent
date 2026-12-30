"""Google Sheets reader/writer using gspread and service account credentials."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import gspread
from google.oauth2.service_account import Credentials

from app.config import Settings, get_settings, load_google_service_account_info

SCOPES = ("https://www.googleapis.com/auth/spreadsheets",)
DEFAULT_TAB_NAME = "Sheet1"
EXPECTED_HEADERS = (
    "Company",
    "Website",
    "Status",
    "Fit",
    "Confidence",
    "Evidence",
    "Follow-up",
    "Updated At",
)


@dataclass(frozen=True)
class SheetRow:
    """Single company row read from the Google Sheet."""

    row_number: int
    company: str
    website: str
    status: str = ""
    fit: str = ""
    confidence: str = ""
    evidence: str = ""
    follow_up: str = ""
    updated_at: str = ""


def get_gspread_client(settings: Settings | None = None) -> gspread.Client:
    """Authorize and return a gspread client using service account credentials."""
    info = load_google_service_account_info(settings)
    creds = Credentials.from_service_account_info(info, scopes=SCOPES)
    return gspread.authorize(creds)


def open_worksheet(
    settings: Settings | None = None,
    tab_name: str = DEFAULT_TAB_NAME,
) -> gspread.Worksheet:
    """Open the configured Google Sheet and return the target worksheet."""
    cfg = settings or get_settings(require_db=False, require_sheet=True)
    client = get_gspread_client(cfg)
    spreadsheet = client.open_by_key(cfg.sheet_id)
    return spreadsheet.worksheet(tab_name)


def build_header_map(header_row: list[str]) -> dict[str, int]:
    """Map canonical header names to 1-based column indices."""
    normalized_actual = {
        cell.strip().lower(): idx for idx, cell in enumerate(header_row, start=1) if cell.strip()
    }
    header_map: dict[str, int] = {}
    missing: list[str] = []
    for header in EXPECTED_HEADERS:
        col_idx = normalized_actual.get(header.lower())
        if col_idx is None:
            missing.append(header)
        else:
            header_map[header] = col_idx

    if missing:
        raise ValueError(f"Sheet is missing required header column(s): {', '.join(missing)}")
    return header_map


def _cell(row: list[str], col_idx: int) -> str:
    zero_idx = col_idx - 1
    if zero_idx < 0 or zero_idx >= len(row):
        return ""
    return row[zero_idx].strip()


def read_companies(worksheet: gspread.Worksheet) -> list[SheetRow]:
    """Read all non-empty company rows from Sheet1 (row 1 is headers)."""
    values: list[list[str]] = worksheet.get_all_values()
    if not values:
        return []

    header_map = build_header_map(values[0])
    rows: list[SheetRow] = []
    for row_number, raw_row in enumerate(values[1:], start=2):
        if not any(cell.strip() for cell in raw_row):
            continue
        rows.append(
            SheetRow(
                row_number=row_number,
                company=_cell(raw_row, header_map["Company"]),
                website=_cell(raw_row, header_map["Website"]),
                status=_cell(raw_row, header_map["Status"]),
                fit=_cell(raw_row, header_map["Fit"]),
                confidence=_cell(raw_row, header_map["Confidence"]),
                evidence=_cell(raw_row, header_map["Evidence"]),
                follow_up=_cell(raw_row, header_map["Follow-up"]),
                updated_at=_cell(raw_row, header_map["Updated At"]),
            )
        )
    return rows


def col_index_to_letter(col_idx: int) -> str:
    """Convert a 1-based column index into an A1 column letter (e.g. 1 -> 'A')."""
    if col_idx < 1:
        raise ValueError(f"Column index must be >= 1, got {col_idx}")
    letters: list[str] = []
    current = col_idx
    while current > 0:
        current, remainder = divmod(current - 1, 26)
        letters.append(chr(ord("A") + remainder))
    return "".join(reversed(letters))


def format_evidence(evidence: list[dict[str, Any]]) -> str:
    """Format structured evidence claims into compact cell text."""
    lines: list[str] = []
    for item in evidence:
        claim = str(item.get("claim", "")).strip()
        source = str(item.get("source", "")).strip()
        if not claim:
            continue
        lines.append(f"[{source}] {claim}" if source else claim)
    return "\n".join(lines)


def write_status(
    worksheet: gspread.Worksheet,
    row_number: int,
    status: str,
    *,
    header_map: dict[str, int] | None = None,
) -> None:
    """Update only the Status cell for a row without overwriting verdict columns."""
    if row_number < 2:
        raise ValueError(f"row_number must be >= 2 (row 1 is headers), got {row_number}")
    mapping = header_map if header_map is not None else build_header_map(worksheet.row_values(1))
    cell_ref = f"{col_index_to_letter(mapping['Status'])}{row_number}"
    worksheet.batch_update([{"range": cell_ref, "values": [[status]]}])


def write_verdict(
    worksheet: gspread.Worksheet,
    row_number: int,
    *,
    status: str,
    fit: str = "",
    confidence: float | None = None,
    evidence: str = "",
    follow_up: str = "",
    updated_at: str | None = None,
    header_map: dict[str, int] | None = None,
) -> None:
    """Write verdict columns back to a single row without touching Company/Website."""
    if row_number < 2:
        raise ValueError(f"row_number must be >= 2 (row 1 is headers), got {row_number}")

    mapping = header_map if header_map is not None else build_header_map(worksheet.row_values(1))
    timestamp = updated_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    confidence_val = f"{confidence:.2f}" if confidence is not None else ""

    updates = {
        "Status": status,
        "Fit": fit,
        "Confidence": confidence_val,
        "Evidence": evidence,
        "Follow-up": follow_up,
        "Updated At": timestamp,
    }
    payload = [
        {
            "range": f"{col_index_to_letter(mapping[column])}{row_number}",
            "values": [[value]],
        }
        for column, value in updates.items()
    ]
    worksheet.batch_update(payload)
