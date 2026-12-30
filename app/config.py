"""Environment-based configuration loading.

Never hardcode or log secret values.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True, repr=False)
class Settings:
    """Application settings loaded from environment variables."""

    database_url: str
    sheet_id: str
    google_service_account_file: str | None
    google_service_account_json: str | None
    gemini_api_key: str | None
    trigger_token: str | None
    enable_scheduler: bool = False
    gh_dispatch_token: str | None = None
    gh_repo: str | None = None
    gh_workflow_file: str = "schedule.yml"
    gh_ref: str = "main"

    def __repr__(self) -> str:
        """Avoid accidentally printing secrets in repr/tracebacks."""
        return (
            "Settings("
            f"database_url={'<set>' if self.database_url else '<unset>'}, "
            f"sheet_id={'<set>' if self.sheet_id else '<unset>'}, "
            f"google_service_account_file="
            f"{'<set>' if self.google_service_account_file else '<unset>'}, "
            f"google_service_account_json="
            f"{'<set>' if self.google_service_account_json else '<unset>'}, "
            f"gemini_api_key={'<set>' if self.gemini_api_key else '<unset>'}, "
            f"trigger_token={'<set>' if self.trigger_token else '<unset>'}, "
            f"gh_dispatch_token={'<set>' if self.gh_dispatch_token else '<unset>'}, "
            f"gh_repo={'<set>' if self.gh_repo else '<unset>'}, "
            f"enable_scheduler={self.enable_scheduler}"
            ")"
        )


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def get_settings(*, require_db: bool = True, require_sheet: bool = True) -> Settings:
    """Load settings from the current process environment."""
    database_url = os.getenv("DATABASE_URL", "").strip()
    sheet_id = os.getenv("SHEET_ID", "").strip()
    sa_file = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip() or None
    sa_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip() or None
    gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip() or None
    trigger_token = os.getenv("TRIGGER_TOKEN", "").strip() or None
    enable_scheduler = _env_flag("ENABLE_SCHEDULER", default=False)
    gh_dispatch_token = os.getenv("GH_DISPATCH_TOKEN", "").strip() or None
    gh_repo = os.getenv("GH_REPO", "").strip() or None
    gh_workflow_file = os.getenv("GH_WORKFLOW_FILE", "").strip() or "schedule.yml"
    gh_ref = os.getenv("GH_REF", "").strip() or "main"

    if require_db and not database_url:
        raise ValueError("Missing required environment variable: DATABASE_URL")
    if require_sheet and not sheet_id:
        raise ValueError("Missing required environment variable: SHEET_ID")

    return Settings(
        database_url=database_url,
        sheet_id=sheet_id,
        google_service_account_file=sa_file,
        google_service_account_json=sa_json,
        gemini_api_key=gemini_api_key,
        trigger_token=trigger_token,
        enable_scheduler=enable_scheduler,
        gh_dispatch_token=gh_dispatch_token,
        gh_repo=gh_repo,
        gh_workflow_file=gh_workflow_file,
        gh_ref=gh_ref,
    )


def load_google_service_account_info(settings: Settings | None = None) -> dict[str, Any]:
    """Load Google service account credentials dict.

    Deployment mode reads raw JSON from ``GOOGLE_SERVICE_ACCOUNT_JSON``.
    Local mode reads from the file path in ``GOOGLE_SERVICE_ACCOUNT_FILE``.
    """
    cfg = settings or get_settings(require_db=False, require_sheet=False)

    if cfg.google_service_account_json:
        try:
            data = json.loads(cfg.google_service_account_json)
        except json.JSONDecodeError as exc:
            raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON must decode to a JSON object")
        return data

    if cfg.google_service_account_file:
        path = Path(cfg.google_service_account_file)
        if not path.is_file():
            raise FileNotFoundError(
                "GOOGLE_SERVICE_ACCOUNT_FILE does not point to an existing file"
            )
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError("Service account credentials file is not valid JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("Service account credentials file must contain a JSON object")
        return data

    raise ValueError(
        "Missing Google service account credentials: set "
        "GOOGLE_SERVICE_ACCOUNT_JSON or GOOGLE_SERVICE_ACCOUNT_FILE"
    )
