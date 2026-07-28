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

load_dotenv(ROOT / ".env")

REPORT_TYPE = "ai_credit"
API_VERSION = "2026-03-10"

# The billing usage-report endpoints only accept fine-grained tokens. Classic
# PATs and OAuth tokens are rejected by the API regardless of their scopes, so
# catch them locally and explain what to do instead of surfacing a bare 403.
TOKEN_PREFIXES: tuple[tuple[str, str, str], ...] = (
    ("github_pat_", "fine_grained", "fine-grained personal access token"),
    ("ghp_", "classic", "classic personal access token"),
    ("gho_", "oauth", "OAuth access token (for example from `gh auth login`)"),
    ("ghu_", "app_user", "GitHub App user access token"),
    ("ghs_", "app_installation", "GitHub App installation access token"),
    ("ghr_", "refresh", "GitHub App refresh token"),
)

SUPPORTED_TOKEN_KINDS = frozenset({"fine_grained"})
REJECTED_TOKEN_KINDS = frozenset({"classic", "oauth", "refresh"})

FINE_GRAINED_HELP = (
    "You need a fine-grained personal access token: create one at "
    "https://github.com/settings/personal-access-tokens/new — set Resource owner to your "
    'enterprise, then grant the enterprise permission "Enterprise billing" (read). '
    'The token starts with "github_pat_".'
)


class ConfigError(ValueError):
    """Raised for invalid user-supplied configuration."""


class TokenTypeError(ConfigError):
    """Raised when the token is a type the usage-report API will not accept."""


@dataclass(frozen=True)
class TokenInfo:
    """What kind of credential we were given, and whether it can work."""

    kind: str = "missing"
    label: str = "no token"
    supported: bool = False
    rejected: bool = False
    message: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "label": self.label,
            "supported": self.supported,
            "rejected": self.rejected,
            "message": self.message,
        }


def classify_token(token: str | None) -> TokenInfo:
    """Identify a GitHub credential from its prefix."""
    value = (token or "").strip()
    if not value:
        return TokenInfo(
            kind="missing",
            label="no token",
            message="No token configured. " + FINE_GRAINED_HELP,
        )

    for prefix, kind, label in TOKEN_PREFIXES:
        if not value.startswith(prefix):
            continue
        if kind in SUPPORTED_TOKEN_KINDS:
            return TokenInfo(kind=kind, label=label, supported=True)
        if kind in REJECTED_TOKEN_KINDS:
            return TokenInfo(
                kind=kind,
                label=label,
                rejected=True,
                message=(
                    f"This is a {label} ({prefix}…). The enterprise billing usage-report "
                    "API only accepts fine-grained tokens, so this will be rejected no "
                    "matter which scopes it has. " + FINE_GRAINED_HELP
                ),
            )
        return TokenInfo(
            kind=kind,
            label=label,
            message=(
                f"This looks like a {label} ({prefix}…). These use fine-grained "
                "permissions, so it may work if it has enterprise billing read access, "
                "but it is untested here. If the API rejects it, use a fine-grained "
                "personal access token instead."
            ),
        )

    return TokenInfo(
        kind="unknown",
        label="unrecognised token format",
        message=(
            "The token does not match any known GitHub token prefix. The usage-report "
            "API needs a fine-grained token. " + FINE_GRAINED_HELP
        ),
    )


def ensure_supported_token(token: str | None, *, allow_unsupported: bool = False) -> TokenInfo:
    """Classify a token and raise if it is one the API is known to reject."""
    info = classify_token(token)
    if info.kind == "missing":
        raise TokenTypeError(info.message)
    if info.rejected and not allow_unsupported:
        raise TokenTypeError(
            info.message + " (Set ALLOW_UNSUPPORTED_TOKEN=true to try anyway.)"
        )
    return info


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
    allow_unsupported_token: bool = False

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
            allow_unsupported_token=_env_bool("ALLOW_UNSUPPORTED_TOKEN", False),
        )

    def token_info(self) -> TokenInfo:
        """Classify the configured token without raising."""
        return classify_token(self.token)

    def require_supported_token(self) -> TokenInfo:
        """Classify the configured token, raising if the API will reject it."""
        return ensure_supported_token(
            self.token, allow_unsupported=self.allow_unsupported_token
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
