"""Fetch Copilot licence (seat) assignments for an enterprise.

``GET /enterprises/{enterprise}/copilot/billing/seats`` is the only source for
when a licence was assigned, which plan it is, how it was assigned and when the
user was last active. It is a *current* snapshot - GitHub exposes no historical
seat API - so licence columns describe today's state for every billing period.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable

from .github_client import GitHubClient, GitHubError

PER_PAGE = 100
MAX_PAGES = 200  # 20k seats; a safety net against a server that never shrinks a page

SEAT_STATUS_ACTIVE = "active"
SEAT_STATUS_PENDING_CANCELLATION = "pending_cancellation"
SEAT_STATUS_CANCELLED = "cancelled"
SEAT_STATUS_NONE = "no_seat"

PLAN_BUSINESS = "business"
PLAN_ENTERPRISE = "enterprise"


def normalise_plan(plan_type: Any) -> str | None:
    """Reduce whatever the seats API reports to ``business`` or ``enterprise``.

    GitHub has spelled this ``business``, ``Business`` and ``copilot_business``
    at different times, and the seat price is looked up from it, so the export
    reports one of exactly two values (or nothing) rather than passing the raw
    string through.
    """
    plan = str(plan_type or "").strip().lower()
    if not plan:
        return None
    if "enterprise" in plan:
        return PLAN_ENTERPRISE
    if "business" in plan:
        return PLAN_BUSINESS
    return None


def seats_path(enterprise: str) -> str:
    return f"/enterprises/{enterprise}/copilot/billing/seats"


def _date_part(value: Any) -> str | None:
    """Trim an ISO timestamp to its date, leaving plain dates untouched."""
    text = str(value or "").strip()
    if not text:
        return None
    return text[:10] if len(text) >= 10 else text


@dataclass
class Seat:
    """One Copilot licence assignment, flattened."""

    login: str
    user_id: Any = None
    created_at: str | None = None
    updated_at: str | None = None
    pending_cancellation_date: str | None = None
    last_activity_at: str | None = None
    plan_type: str | None = None
    assigning_team: str | None = None
    organization: str | None = None

    @property
    def plan(self) -> str | None:
        """``plan_type`` reduced to business/enterprise."""
        return normalise_plan(self.plan_type)

    @property
    def seat_status(self) -> str:
        return (
            SEAT_STATUS_PENDING_CANCELLATION
            if self.pending_cancellation_date
            else SEAT_STATUS_ACTIVE
        )

    def held_at(self, as_of: date | None = None) -> bool:
        """Was this licence already assigned by ``as_of``?

        The seats API is a snapshot of today, so a licence handed out in July
        would otherwise be reported against June as well.
        """
        if as_of is None:
            return True
        assigned = self.license_assigned_date
        return not assigned or assigned <= as_of.isoformat()

    def status_at(self, as_of: date | None = None) -> str:
        """Seat status as of ``as_of`` rather than as of right now."""
        if not self.held_at(as_of):
            return SEAT_STATUS_NONE
        if not self.pending_cancellation_date:
            return SEAT_STATUS_ACTIVE
        if as_of is None:
            return SEAT_STATUS_PENDING_CANCELLATION
        cancelled = _date_part(self.pending_cancellation_date)
        if cancelled and cancelled <= as_of.isoformat():
            return SEAT_STATUS_CANCELLED
        return SEAT_STATUS_PENDING_CANCELLATION

    @property
    def assigned_via(self) -> str:
        if self.assigning_team:
            return f"team:{self.assigning_team}"
        if self.organization:
            return f"organization:{self.organization}"
        return "manual"

    @property
    def license_assigned_date(self) -> str | None:
        return _date_part(self.created_at)

    def as_dict(self) -> dict[str, Any]:
        return {
            "login": self.login,
            "user_id": self.user_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "pending_cancellation_date": self.pending_cancellation_date,
            "last_activity_at": self.last_activity_at,
            "plan_type": self.plan_type,
            "assigning_team": self.assigning_team,
            "organization": self.organization,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Seat":
        return cls(
            login=str(payload.get("login") or ""),
            user_id=payload.get("user_id"),
            created_at=payload.get("created_at"),
            updated_at=payload.get("updated_at"),
            pending_cancellation_date=payload.get("pending_cancellation_date"),
            last_activity_at=payload.get("last_activity_at"),
            plan_type=payload.get("plan_type"),
            assigning_team=payload.get("assigning_team"),
            organization=payload.get("organization"),
        )


def _name_of(value: Any) -> str | None:
    """Pull a display name out of a team/organization object or a bare string."""
    if isinstance(value, dict):
        for key in ("name", "slug", "login"):
            if value.get(key):
                return str(value[key])
        return None
    text = str(value or "").strip()
    return text or None


def parse_seat(payload: Any) -> Seat | None:
    """Normalise one seat record; ``None`` when it carries no identifiable user."""
    if not isinstance(payload, dict):
        return None
    assignee = payload.get("assignee") if isinstance(payload.get("assignee"), dict) else {}
    login = str((assignee or {}).get("login") or payload.get("login") or "").strip()
    user_id = (assignee or {}).get("id", payload.get("user_id"))
    if not login and user_id is None:
        return None
    return Seat(
        login=login,
        user_id=user_id,
        created_at=payload.get("created_at"),
        updated_at=payload.get("updated_at"),
        pending_cancellation_date=payload.get("pending_cancellation_date"),
        last_activity_at=payload.get("last_activity_at"),
        plan_type=payload.get("plan_type"),
        assigning_team=_name_of(payload.get("assigning_team")),
        organization=_name_of(payload.get("organization")),
    )


@dataclass
class SeatCollection:
    """Every seat we could read, plus why we might have read none."""

    seats: list[Seat] = field(default_factory=list)
    total_seats: int | None = None
    error: str | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "seats": len(self.seats),
            "total_seats": self.total_seats,
            "error": self.error,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "seats": [s.as_dict() for s in self.seats],
            "total_seats": self.total_seats,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> "SeatCollection":
        payload = payload or {}
        return cls(
            seats=[Seat.from_dict(s) for s in payload.get("seats", []) if isinstance(s, dict)],
            total_seats=payload.get("total_seats"),
            error=payload.get("error"),
        )


async def fetch_seats(
    client: GitHubClient,
    enterprise: str,
    *,
    on_page: Callable[[int, int], None] | None = None,
) -> SeatCollection:
    """Page through every Copilot seat in the enterprise.

    A permission or availability failure is captured on the result rather than
    raised, so the rest of the report still renders with blank licence columns.
    """
    out = SeatCollection()
    page = 1

    while page <= MAX_PAGES:
        try:
            payload = await client.get_json(
                seats_path(enterprise), params={"per_page": PER_PAGE, "page": page}
            )
        except GitHubError as exc:
            if page == 1:
                out.error = str(exc)
                return out
            # Partial data beats none; note the truncation and stop.
            out.error = f"stopped after page {page - 1}: {exc}"
            return out

        if isinstance(payload, dict):
            raw = payload.get("seats") or []
            if out.total_seats is None and isinstance(payload.get("total_seats"), int):
                out.total_seats = payload["total_seats"]
        elif isinstance(payload, list):
            raw = payload
        else:
            raw = []

        parsed = [seat for seat in (parse_seat(item) for item in raw) if seat is not None]
        out.seats.extend(parsed)
        if on_page:
            on_page(page, len(out.seats))

        if len(raw) < PER_PAGE:
            break
        page += 1

    return out


__all__ = [
    "PER_PAGE",
    "PLAN_BUSINESS",
    "PLAN_ENTERPRISE",
    "SEAT_STATUS_ACTIVE",
    "SEAT_STATUS_CANCELLED",
    "SEAT_STATUS_NONE",
    "SEAT_STATUS_PENDING_CANCELLATION",
    "normalise_plan",
    "Seat",
    "SeatCollection",
    "fetch_seats",
    "parse_seat",
    "seats_path",
]
