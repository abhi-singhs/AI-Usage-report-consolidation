"""Configuration and input validation."""

from __future__ import annotations

import os
import re
from calendar import monthrange
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "out"
CACHE_DIR = OUT_DIR / "cache"
SCIM_CACHE_DIR = CACHE_DIR / "scim"

load_dotenv(ROOT / ".env")

REPORT_TYPE = "ai_credit"
API_VERSION = "2026-03-10"

# GitHub prices AI credits at 100 credits per US dollar.
DEFAULT_CREDITS_PER_USD = 100.0

# List price per Copilot seat per month, by the ``plan_type`` the seats API reports.
DEFAULT_COPILOT_COST_BUSINESS = 19.0
DEFAULT_COPILOT_COST_ENTERPRISE = 39.0

# Settings the consolidated export's numbers depend on; saved with each job so a
# reloaded one does not silently re-price itself from the current environment.
PRICING_FIELDS: tuple[str, ...] = (
    "credits_per_usd",
    "currency",
    "copilot_cost_business",
    "copilot_cost_enterprise",
)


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


def _positive_float(name: str, default: float) -> float:
    """Read a float that must stay above zero (used for divisors)."""
    value = _env_float(name, default)
    return value if value > 0 else default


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

    # -- consolidation ---------------------------------------------------
    fetch_seats: bool = True
    resolve_guids: bool = True
    fetch_audit_log: bool = True
    # GitHub retains enterprise audit events for 180 days by default, so asking
    # for more than that buys nothing.
    audit_log_lookback_days: int = 180
    audit_log_max_pages: int = 10
    credits_per_usd: float = DEFAULT_CREDITS_PER_USD
    currency: str = "USD"
    copilot_cost_business: float = DEFAULT_COPILOT_COST_BUSINESS
    copilot_cost_enterprise: float = DEFAULT_COPILOT_COST_ENTERPRISE
    # SCIM answers are live state, not history, so their cache expires.
    scim_cache_ttl: float = 86400.0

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
            fetch_seats=_env_bool("FETCH_SEATS", True),
            resolve_guids=_env_bool("RESOLVE_GUIDS", True),
            fetch_audit_log=_env_bool("FETCH_AUDIT_LOG", True),
            audit_log_lookback_days=max(0, _env_int("AUDIT_LOG_LOOKBACK_DAYS", 180)),
            audit_log_max_pages=max(1, _env_int("AUDIT_LOG_MAX_PAGES", 10)),
            credits_per_usd=_positive_float("CREDITS_PER_USD", DEFAULT_CREDITS_PER_USD),
            currency=_env_str("CURRENCY", "USD").upper(),
            copilot_cost_business=max(
                0.0, _env_float("COPILOT_COST_BUSINESS", DEFAULT_COPILOT_COST_BUSINESS)
            ),
            copilot_cost_enterprise=max(
                0.0, _env_float("COPILOT_COST_ENTERPRISE", DEFAULT_COPILOT_COST_ENTERPRISE)
            ),
            scim_cache_ttl=max(0.0, _env_float("SCIM_CACHE_TTL", 86400.0)),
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
        if "currency" in clean and isinstance(clean["currency"], str):
            clean["currency"] = clean["currency"].strip().upper() or self.currency
        if "credits_per_usd" in clean:
            rate = float(clean["credits_per_usd"])
            clean["credits_per_usd"] = rate if rate > 0 else self.credits_per_usd
        return replace(self, **clean)

    # -- pricing -----------------------------------------------------------

    def pricing(self) -> dict[str, Any]:
        """The settings a consolidated export's numbers depend on."""
        return {name: getattr(self, name) for name in PRICING_FIELDS}

    def with_pricing(self, values: Any) -> "Settings":
        """Restore saved pricing, so a reloaded job exports the same numbers."""
        if not isinstance(values, dict):
            return self
        clean = {k: v for k, v in values.items() if k in PRICING_FIELDS}
        return replace(self, **clean) if clean else self

    def copilot_cost_for(self, plan_type: Any) -> float | None:
        """List price for a seat, from the ``plan_type`` the seats API reports."""
        plan = str(plan_type or "").strip().lower()
        if not plan:
            return None
        if "enterprise" in plan:
            return self.copilot_cost_enterprise
        if "business" in plan:
            return self.copilot_cost_business
        return None

    def credits_to_usd(self, credits: float | None) -> float | None:
        """Convert AI credits to money at the configured rate (default 100 = $1)."""
        if credits is None:
            return None
        return round(float(credits) / self.credits_per_usd, 6)

    def audit_since(self, start: str | date) -> str | None:
        """Earliest date to ask the audit log for.

        A suspension that explains a row in the report usually happened *before*
        the reporting window - somebody suspended in May still shows up in June's
        licence snapshot - so the lookback reaches back from the range start.
        """
        if self.audit_log_lookback_days <= 0:
            return None
        start_d = parse_date(start, "start_date")
        return (start_d - timedelta(days=self.audit_log_lookback_days)).isoformat()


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


MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")


def parse_month(value: str | date, field: str = "month") -> str:
    """Validate a ``YYYY-MM`` billing month and return it normalised."""
    if isinstance(value, date):
        return f"{value.year:04d}-{value.month:02d}"
    text = str(value or "").strip()
    match = MONTH_RE.match(text)
    if not match:
        raise ConfigError(f"{field} must be a billing month (YYYY-MM), got {value!r}")
    year, month = int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12:
        raise ConfigError(f"{field} must be a billing month (YYYY-MM), got {value!r}")
    return f"{year:04d}-{month:02d}"


def month_bounds(value: str | date) -> tuple[date, date]:
    """First and last day of a billing month, with the end clamped to today.

    Asking for days that have not happened yet only makes the usage report do
    extra work for rows that cannot exist, so a month in progress stops at today.
    """
    month = parse_month(value)
    year, index = int(month[:4]), int(month[5:])
    start = date(year, index, 1)
    end = date(year, index, monthrange(year, index)[1])
    today = today_utc()
    if start > today:
        raise ConfigError(f"month {month} is in the future (today is {today} UTC)")
    return start, min(end, today)


def current_month() -> str:
    today = today_utc()
    return f"{today.year:04d}-{today.month:02d}"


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
    SCIM_CACHE_DIR.mkdir(parents=True, exist_ok=True)
