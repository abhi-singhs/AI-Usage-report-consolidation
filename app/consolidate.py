"""Join AI credit usage, Copilot licences and SCIM identities into one table.

The output is one row per user per billing month, covering the union of everyone
who holds a Copilot licence and everyone who consumed AI credits - so zero-usage
seats and removed users both stay visible.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Mapping, Sequence

from . import aggregate as agg
from .config import Settings, parse_date
from .scim import (
    ACCOUNT_STATE_DELETED,
    ACCOUNT_STATE_PROVISIONED,
    ACCOUNT_STATE_SUSPENDED,
    ACCOUNT_STATE_UNKNOWN,
    ScimUser,
    guid_of,
)
from .seats import SEAT_STATUS_NONE, Seat, SeatCollection

# Exactly the requested export shape, in the requested order.
COLUMNS: tuple[str, ...] = (
    "user_login",
    "license_assigned_date",
    "gh_copilot_license_cost",
    "default_aic_user_level",
    "aic_billing_dollar_assigned",
    "aic_consumed",
    "user_status",
    "user_revoked_date",
    "plan_type",
    "seat_status",
    "assigned_via",
    "last_activity_at",
    "github_user_id",
    "account_state",
    "default_aic_usd",
    "aic_consumed_usd",
    "currency",
    "billing_period",
)

USER_STATUS_ACTIVE = "active"
USER_STATUS_SUSPENDED = "suspended"
USER_STATUS_REMOVED = "removed"
USER_STATUS_UNKNOWN = "unknown"

_ACCOUNT_TO_USER_STATUS = {
    ACCOUNT_STATE_PROVISIONED: USER_STATUS_ACTIVE,
    ACCOUNT_STATE_SUSPENDED: USER_STATUS_SUSPENDED,
    ACCOUNT_STATE_DELETED: USER_STATUS_REMOVED,
    ACCOUNT_STATE_UNKNOWN: USER_STATUS_UNKNOWN,
}

UNKNOWN_PERIOD = "unknown"

_NON_ALNUM = re.compile(r"[^a-z0-9]")

# GitHub logins are alphanumerics, hyphens and (for EMU short-code suffixes)
# underscores. Anything else - an email, a display name - cannot be a login, so
# it has to be matched to a seat fuzzily.
_LOGIN_SHAPED = re.compile(r"[A-Za-z0-9_-]+")


def looks_like_login(value: Any) -> bool:
    text = str(value or "").strip()
    return bool(text) and _LOGIN_SHAPED.fullmatch(text) is not None


# --------------------------------------------------------------------------
# identity matching
# --------------------------------------------------------------------------


def loose_key(value: Any) -> str:
    """A forgiving identity key: local part of an email, alphanumerics only.

    Only ever used to bridge a SCIM identity to a GitHub login. EMU logins are
    the SCIM ``userName`` normalised and suffixed with the enterprise short code
    (``mona.lisa@corp.com`` becomes ``monalisa_acme``), so the two never match
    exactly. It is deliberately *not* used to key identities, because stripping
    punctuation would merge genuinely different logins such as ``mona-lisa`` and
    ``monalisa``.
    """
    text = str(value or "").strip().lower()
    if not text:
        return ""
    text = text.split("@", 1)[0]
    return _NON_ALNUM.sub("", text)


def _seat_exact_keys(seat: Seat) -> list[str]:
    keys = []
    if seat.login:
        keys.append(seat.login.strip().lower())
    if seat.user_id is not None:
        keys.append(f"id:{seat.user_id}")
    return [k for k in keys if k]


def _seat_loose_keys(seat: Seat) -> list[str]:
    login = (seat.login or "").strip()
    if not login or guid_of(login):
        return []
    keys = [loose_key(login)]
    if "_" in login:
        # Drop the enterprise short-code suffix EMU appends to every handle.
        keys.append(loose_key(login.rsplit("_", 1)[0]))
    return [k for k in keys if k]


def seat_key(seat: Seat) -> str:
    """Stable identity key for a seat, avoiding obfuscated logins."""
    login = (seat.login or "").strip()
    if login and not guid_of(login):
        return login.lower()
    if seat.user_id is not None:
        return f"id:{seat.user_id}"
    return login.lower()


@dataclass
class SeatIndex:
    """Seat lookups, keeping exact and fuzzy matches strictly apart."""

    exact: dict[str, Seat] = field(default_factory=dict)
    loose: dict[str, Seat] = field(default_factory=dict)

    def __contains__(self, key: str) -> bool:
        return key in self.exact or key in self.loose

    def __getitem__(self, key: str) -> Seat:
        seat = self.exact.get(key) or self.loose.get(key)
        if seat is None:
            raise KeyError(key)
        return seat

    def find(self, exact_keys: Sequence[str], loose_keys: Sequence[str] = ()) -> Seat | None:
        for key in exact_keys:
            seat = self.exact.get(key)
            if seat is not None:
                return seat
        for key in loose_keys:
            seat = self.loose.get(key)
            if seat is not None:
                return seat
        return None


def index_seats(seats: Sequence[Seat]) -> SeatIndex:
    """Index seats by exact keys, plus unambiguous fuzzy ones.

    A fuzzy key shared by two different seats is dropped rather than guessed at,
    so a bad match can never silently bill one person for another's usage.
    """
    index = SeatIndex()
    for seat in seats:
        for key in _seat_exact_keys(seat):
            index.exact.setdefault(key, seat)

    groups: dict[str, list[Seat]] = {}
    for seat in seats:
        for key in _seat_loose_keys(seat):
            if key in index.exact:
                continue
            groups.setdefault(key, []).append(seat)

    for key, group in groups.items():
        if len({seat_key(s) for s in group}) == 1:
            index.loose[key] = group[0]
    return index


def _exact_keys(*values: Any) -> list[str]:
    keys: list[str] = []
    for value in values:
        text = str(value or "").strip().lower()
        if text and text not in keys:
            keys.append(text)
    return keys


def _loose_keys(*values: Any) -> list[str]:
    keys: list[str] = []
    for value in values:
        key = loose_key(value)
        if key and key not in keys:
            keys.append(key)
    return keys


@dataclass
class Identity:
    """One person, however they were named in the source data."""

    key: str
    login: str
    guid: str | None = None
    seat: Seat | None = None
    scim: ScimUser | None = None

    @property
    def account_state(self) -> str:
        if self.scim is not None:
            return self.scim.account_state
        if self.seat is not None:
            return ACCOUNT_STATE_PROVISIONED
        return ACCOUNT_STATE_UNKNOWN

    @property
    def user_status(self) -> str:
        return _ACCOUNT_TO_USER_STATUS.get(self.account_state, USER_STATUS_UNKNOWN)

    @property
    def revoked_date(self) -> str | None:
        if self.seat is not None and self.seat.pending_cancellation_date:
            return str(self.seat.pending_cancellation_date)[:10]
        if self.scim is not None and self.scim.account_state in (
            ACCOUNT_STATE_SUSPENDED,
            ACCOUNT_STATE_DELETED,
        ):
            return str(self.scim.last_modified)[:10] if self.scim.last_modified else None
        return None


def resolve_identity(
    value: Any,
    *,
    seat_index: SeatIndex,
    scim_users: Mapping[str, ScimUser],
) -> Identity:
    """Turn a raw user cell into an identity, de-obfuscating GUIDs on the way."""
    guid = guid_of(value)
    scim = scim_users.get(guid) if guid else None
    raw = str(value or "").strip()
    login = (scim.login if scim else raw) or raw

    # Usage rows and the seats API both carry real GitHub logins, so an exact
    # match is all a live user needs. Fuzzy matching is reserved for values that
    # cannot be a login - a SCIM identity, or a report whose user column turns
    # out to hold emails - and index_seats has already dropped every ambiguous
    # fuzzy key, so it cannot silently bill the wrong person.
    exact = _exact_keys(raw, login)
    loose: list[str] = []
    if scim is not None:
        exact += _exact_keys(scim.user_name, scim.email, scim.display_name)
        loose = _loose_keys(login, scim.user_name, scim.email)
    elif not looks_like_login(raw):
        loose = _loose_keys(raw)

    seat = seat_index.find(exact, loose)
    if seat is not None:
        seat_login = (seat.login or "").strip()
        if seat_login and not guid_of(seat_login):
            # The seat carries the real GitHub handle; prefer it over a SCIM userName.
            login = seat_login
        return Identity(key=seat_key(seat), login=login or raw, guid=guid, seat=seat, scim=scim)

    # No seat: key on something that cannot collide with another person.
    key = guid or login.lower()
    return Identity(key=key, login=login or (guid or ""), guid=guid, scim=scim)


def identity_for_seat(seat: Seat, scim_users: Mapping[str, ScimUser]) -> Identity:
    """Identity for a licence holder, including one whose login is obfuscated."""
    guid = guid_of(seat.login)
    scim = scim_users.get(guid) if guid else None
    login = (seat.login or "").strip()
    if guid or not login:
        login = (scim.login if scim else "") or login or (
            f"id:{seat.user_id}" if seat.user_id is not None else ""
        )
    return Identity(key=seat_key(seat), login=login, guid=guid, seat=seat, scim=scim)


# --------------------------------------------------------------------------
# billing periods
# --------------------------------------------------------------------------


def month_of(value: Any) -> str | None:
    parsed = agg.to_date(value)
    return f"{parsed.year:04d}-{parsed.month:02d}" if parsed else None


def month_range(start: str | date, end: str | date) -> list[str]:
    """Every ``YYYY-MM`` touched by the range, inclusive."""
    start_d = parse_date(start, "start_date")
    end_d = parse_date(end, "end_date")
    if end_d < start_d:
        start_d, end_d = end_d, start_d
    months: list[str] = []
    year, month = start_d.year, start_d.month
    while (year, month) <= (end_d.year, end_d.month):
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def _row_month(row: Mapping[str, Any], schema: agg.Schema, fallback: str | None) -> str:
    if schema.date_column:
        month = month_of(row.get(schema.date_column))
        if month:
            return month
    month = month_of(row.get("__date"))
    if month:
        return month
    return fallback or UNKNOWN_PERIOD


# --------------------------------------------------------------------------
# consolidation
# --------------------------------------------------------------------------


@dataclass
class ConsolidatedReport:
    rows: list[dict[str, Any]] = field(default_factory=list)
    periods: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    unresolved_guids: list[str] = field(default_factory=list)
    resolved_guids: int = 0
    seats_matched: int = 0
    users: int = 0

    def summary(self) -> dict[str, Any]:
        return {
            "row_count": len(self.rows),
            "users": self.users,
            "periods": self.periods,
            "resolved_guids": self.resolved_guids,
            "unresolved_guids": self.unresolved_guids,
            "seats_matched": self.seats_matched,
            "warnings": self.warnings,
        }

    def as_dict(self) -> dict[str, Any]:
        return {"columns": list(COLUMNS), **self.summary(), "rows": self.rows}


def _merge_identity(
    identities: dict[str, Identity], identity: Identity
) -> Identity:
    """Store an identity, folding in anything the stored one is still missing.

    The same person can arrive several times - as a GUID, as their live login,
    and again from the seats list - and each arrival knows different things.
    Merging rather than first-one-wins keeps the output independent of row order.
    """
    stored = identities.setdefault(identity.key, identity)
    if stored is not identity:
        if stored.seat is None and identity.seat is not None:
            stored.seat = identity.seat
        if stored.scim is None and identity.scim is not None:
            stored.scim = identity.scim
        if stored.guid is None and identity.guid is not None:
            stored.guid = identity.guid
    return stored


def consolidate(
    rows: Sequence[agg.Row],
    schema: agg.Schema,
    settings: Settings,
    *,
    seats: SeatCollection | None = None,
    scim_users: Mapping[str, ScimUser] | None = None,
    start_date: str | date | None = None,
    end_date: str | date | None = None,
    filters: Mapping[str, Any] | None = None,
) -> ConsolidatedReport:
    """Build the per-user, per-billing-month consolidated table."""
    seats = seats or SeatCollection()
    scim_users = dict(scim_users or {})
    report = ConsolidatedReport()

    if seats.error:
        report.warnings.append(f"Copilot seat data unavailable: {seats.error}")

    periods = (
        month_range(start_date, end_date) if start_date and end_date else []
    )
    seat_index = index_seats(seats.seats)

    # -- usage side ----------------------------------------------------
    usage_rows = agg.apply_filters(rows, filters)
    fallback_period = periods[0] if len(periods) == 1 else None

    identities: dict[str, Identity] = {}
    consumed: dict[tuple[str, str], float] = {}
    seen_periods: set[str] = set(periods)

    for row in usage_rows:
        raw_user = row.get(schema.user_column) if schema.user_column else None
        if raw_user in (None, ""):
            continue
        identity = resolve_identity(raw_user, seat_index=seat_index, scim_users=scim_users)
        if not identity.key:
            continue
        stored = _merge_identity(identities, identity)

        period = _row_month(row, schema, fallback_period)
        seen_periods.add(period)
        credits = agg.to_number(row.get(schema.credit_column)) if schema.credit_column else None
        consumed[(stored.key, period)] = consumed.get((stored.key, period), 0.0) + (
            credits or 0.0
        )

    # -- licence side --------------------------------------------------
    for seat in seats.seats:
        identity = identity_for_seat(seat, scim_users)
        if not identity.key:
            continue
        _merge_identity(identities, identity)

    report.periods = sorted(seen_periods) or [UNKNOWN_PERIOD]
    report.users = len(identities)
    report.resolved_guids = sum(
        1 for i in identities.values() if i.guid and i.scim is not None and i.scim.found
    )
    report.unresolved_guids = sorted(
        {i.guid for i in identities.values() if i.guid and (i.scim is None or not i.scim.found)}
    )
    report.seats_matched = sum(1 for i in identities.values() if i.seat is not None)

    if report.unresolved_guids:
        report.warnings.append(
            f"{len(report.unresolved_guids)} obfuscated GUID login(s) could not be resolved "
            "to a SCIM identity; they are reported as-is."
        )

    # -- emit ----------------------------------------------------------
    out: list[dict[str, Any]] = []
    for period in report.periods:
        for key in sorted(identities, key=lambda k: identities[k].login.lower()):
            identity = identities[key]
            credits = consumed.get((key, period))
            if credits is None and identity.seat is None:
                # Nothing to say about this person in this period.
                continue
            out.append(_render(identity, period, credits or 0.0, settings))

    report.rows = out
    return report


def _render(
    identity: Identity, period: str, credits: float, settings: Settings
) -> dict[str, Any]:
    seat = identity.seat
    return {
        "user_login": identity.login,
        "license_assigned_date": seat.license_assigned_date if seat else None,
        "gh_copilot_license_cost": settings.copilot_cost_for(seat.plan_type) if seat else None,
        "default_aic_user_level": settings.default_aic_user_level or None,
        "aic_billing_dollar_assigned": settings.aic_dollar_assigned,
        "aic_consumed": round(credits, 6),
        "user_status": identity.user_status,
        "user_revoked_date": identity.revoked_date,
        "plan_type": seat.plan_type if seat else None,
        "seat_status": seat.seat_status if seat else SEAT_STATUS_NONE,
        "assigned_via": seat.assigned_via if seat else None,
        "last_activity_at": seat.last_activity_at if seat else None,
        "github_user_id": seat.user_id if seat else None,
        "account_state": identity.account_state,
        "default_aic_usd": settings.default_aic_usd,
        "aic_consumed_usd": settings.credits_to_usd(credits),
        "currency": settings.currency,
        "billing_period": period,
    }


# --------------------------------------------------------------------------
# serialisation
# --------------------------------------------------------------------------


def to_csv(rows: Iterable[Mapping[str, Any]]) -> str:
    """The consolidated table as CSV, with the fixed column order."""
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer, fieldnames=list(COLUMNS), lineterminator="\n", extrasaction="ignore"
    )
    writer.writeheader()
    for row in rows:
        writer.writerow({c: "" if row.get(c) is None else row.get(c) for c in COLUMNS})
    return buffer.getvalue()


__all__ = [
    "COLUMNS",
    "ConsolidatedReport",
    "Identity",
    "SeatIndex",
    "consolidate",
    "identity_for_seat",
    "index_seats",
    "looks_like_login",
    "loose_key",
    "month_of",
    "month_range",
    "resolve_identity",
    "seat_key",
    "to_csv",
]
