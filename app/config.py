"""Configuration and input validation."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "out"
CACHE_DIR = OUT_DIR / "cache"
IDENTITY_DIR = OUT_DIR / "identity"
LOGS_DIR = OUT_DIR / "logs"

load_dotenv(ROOT / ".env")

# Report types accepted by the usage report export API.
REPORT_TYPES = ("detailed", "summarized", "premium_request", "ai_credit")

# Usage: per-row AI credit consumption. Only emitted for users who consumed credits.
REPORT_TYPE = "ai_credit"

# Entitlement: the detailed report carries a per-user Copilot *license* line item, which
# is what tells us who held a seat in a past month regardless of whether they used it.
LICENSE_REPORT_TYPE = "detailed"

API_VERSION = "2026-03-10"


class ConfigError(ValueError):
    """Raised for invalid user-supplied configuration."""


def _env_str(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return default if value is None or value.strip() == "" else value.strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env_str(name) or default)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env_str(name) or default)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    """Runtime settings. Immutable; use :meth:`merge` for per-request overrides."""

    token: str = ""
    api_url: str = "https://api.github.com"
    enterprise: str = ""
    max_concurrency: int = 2
    create_min_interval: float = 1.0
    request_min_interval: float = 0.15
    rate_limit_floor: int = 25
    poll_initial_interval: float = 3.0
    poll_max_interval: float = 20.0
    poll_timeout: float = 900.0
    max_retries: int = 6
    http_timeout: float = 60.0
    reuse_existing: bool = True
    cache_enabled: bool = True
    send_email: bool = False
    include_roster: bool = True
    license_report: bool = True
    seat_roster: bool = True
    consumed_licenses: bool = True
    audit_log: bool = True
    audit_lookback_days: int = 180
    enterprise_teams: bool = True
    enterprise_teams_refresh: bool = False
    ledger_enabled: bool = True

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            token=_env_str("GITHUB_TOKEN") or _env_str("GH_TOKEN"),
            api_url=_env_str("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
            enterprise=_env_str("ENTERPRISE"),
            max_concurrency=max(1, _env_int("MAX_CONCURRENCY", 2)),
            create_min_interval=max(0.0, _env_float("CREATE_MIN_INTERVAL", 1.0)),
            request_min_interval=max(0.0, _env_float("REQUEST_MIN_INTERVAL", 0.15)),
            rate_limit_floor=max(0, _env_int("RATE_LIMIT_FLOOR", 25)),
            poll_initial_interval=max(0.5, _env_float("POLL_INITIAL_INTERVAL", 3.0)),
            poll_max_interval=max(1.0, _env_float("POLL_MAX_INTERVAL", 20.0)),
            poll_timeout=max(10.0, _env_float("POLL_TIMEOUT", 900.0)),
            max_retries=max(0, _env_int("MAX_RETRIES", 6)),
            http_timeout=max(5.0, _env_float("HTTP_TIMEOUT", 60.0)),
            reuse_existing=_env_bool("REUSE_EXISTING", True),
            cache_enabled=_env_bool("CACHE_ENABLED", True),
            include_roster=_env_bool("INCLUDE_ROSTER", True),
            license_report=_env_bool("LICENSE_REPORT", True),
            seat_roster=_env_bool("SEAT_ROSTER", True),
            consumed_licenses=_env_bool("CONSUMED_LICENSES", True),
            audit_log=_env_bool("AUDIT_LOG", True),
            audit_lookback_days=max(1, _env_int("AUDIT_LOOKBACK_DAYS", 180)),
            enterprise_teams=_env_bool("ENTERPRISE_TEAMS", True),
            enterprise_teams_refresh=_env_bool("ENTERPRISE_TEAMS_REFRESH", False),
            ledger_enabled=_env_bool("LEDGER_ENABLED", True),
        )

    def merge(self, **overrides: Any) -> "Settings":
        """Return a copy with non-``None`` overrides applied."""
        clean = {k: v for k, v in overrides.items() if v is not None and hasattr(self, k)}
        if "api_url" in clean and isinstance(clean["api_url"], str):
            clean["api_url"] = clean["api_url"].strip().rstrip("/")
        if "token" in clean and isinstance(clean["token"], str):
            clean["token"] = clean["token"].strip()
            if not clean["token"]:
                del clean["token"]
        if "max_concurrency" in clean:
            clean["max_concurrency"] = max(1, min(10, int(clean["max_concurrency"])))
        return replace(self, **clean)


def today_utc() -> date:
    return datetime.now(timezone.utc).date()


def parse_date(value: str | date, field: str) -> date:
    """Parse an ISO ``YYYY-MM-DD`` string into a date."""
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field} is required (YYYY-MM-DD)")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ConfigError(f"{field} must be an ISO date (YYYY-MM-DD), got {value!r}") from exc


def validate_range(start: str | date, end: str | date | None) -> tuple[date, date]:
    """Validate a date range, clamping the end date to today (UTC)."""
    today = today_utc()
    start_d = parse_date(start, "start_date")
    end_d = today if end in (None, "") else parse_date(end, "end_date")  # type: ignore[arg-type]

    if end_d > today:
        end_d = today
    if start_d > today:
        raise ConfigError(f"start_date {start_d} is in the future (today is {today} UTC)")
    if start_d > end_d:
        raise ConfigError(f"start_date {start_d} must be on or before end_date {end_d}")
    return start_d, end_d


def validate_enterprise(value: str) -> str:
    """Validate an enterprise slug."""
    slug = (value or "").strip().strip("/")
    if not slug:
        raise ConfigError("enterprise slug is required")
    if "/" in slug or " " in slug:
        raise ConfigError(f"enterprise must be a slug, not a URL or name: {value!r}")
    return slug


def date_range(start: date, end: date) -> Iterator[date]:
    """Yield every date from ``start`` to ``end`` inclusive."""
    current = start
    while current <= end:
        yield current
        current += timedelta(days=1)


def day_count(start: date, end: date) -> int:
    return (end - start).days + 1


def ensure_dirs() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    IDENTITY_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
