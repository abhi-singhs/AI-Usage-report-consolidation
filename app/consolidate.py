"""Join AI credit usage, Copilot licences and SCIM identities into one table.

The output is one row per user per billing month, covering the union of everyone
who holds a Copilot licence and everyone who consumed AI credits - so zero-usage
seats and removed users both stay visible.
"""

from __future__ import annotations

import csv
import io
import re
from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Mapping, Sequence

from . import aggregate as agg
from .audit import (
    AUDIT_STATE_ACTIVE,
    AUDIT_STATE_REMOVED,
    AUDIT_STATE_SUSPENDED,
    AuditLog,
    UserAudit,
)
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

# Exactly the requested export shape, in the requested order. Every state column
# describes the selected billing month, not today.
COLUMNS: tuple[str, ...] = (
    "user_login",
    "license_assigned_date",
    "gh_copilot_license_cost",
    "aic_consumed",
    "user_status",
    "user_revoked_date",
    "plan_type",
    "seat_status",
    "assigned_via",
    "last_activity_at",
    "github_user_id",
    "aic_consumed_usd",
    "currency",
    "billing_period",
    "suspended_at",
    "removed_at",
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

# What the audit log's view of an account means in account_state terms.
_AUDIT_TO_ACCOUNT_STATE = {
    AUDIT_STATE_ACTIVE: ACCOUNT_STATE_PROVISIONED,
    AUDIT_STATE_SUSPENDED: ACCOUNT_STATE_SUSPENDED,
    AUDIT_STATE_REMOVED: ACCOUNT_STATE_DELETED,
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
    """One person, however they were named in the source data.

    Every state question is asked *as of a date* rather than "now", because the
    report describes a billing month that has usually already ended: the seats
    API and SCIM only ever answer for today, and replaying dated audit events is
    what turns those snapshots back into the state that actually applied then.
    """

    key: str
    login: str
    guid: str | None = None
    seat: Seat | None = None
    scim: ScimUser | None = None
    audit: UserAudit | None = None

    # -- account state --------------------------------------------------

    def _scim_state_at(self, as_of: date | None) -> str | None:
        """SCIM's live state, discounted when it clearly post-dates the month."""
        if self.scim is None:
            return None
        state = self.scim.account_state
        if as_of is not None and state in (ACCOUNT_STATE_SUSPENDED, ACCOUNT_STATE_DELETED):
            changed = str(self.scim.last_modified or "")[:10]
            if changed and changed > as_of.isoformat():
                # The record was still healthy throughout the month in question.
                return ACCOUNT_STATE_PROVISIONED
        return state

    def account_state_at(self, as_of: date | None = None) -> str:
        # Dated audit history is the only source that can speak about a past
        # month, so it leads whenever it has something to say about that month.
        if self.audit is not None:
            state = self.audit.state_at(as_of)
            if state is not None:
                return _AUDIT_TO_ACCOUNT_STATE.get(state, ACCOUNT_STATE_UNKNOWN)
        scim_state = self._scim_state_at(as_of)
        if scim_state is not None:
            return scim_state
        if self.seat is not None and self.seat.held_at(as_of):
            return ACCOUNT_STATE_PROVISIONED
        return ACCOUNT_STATE_UNKNOWN

    def user_status_at(self, as_of: date | None = None) -> str:
        return _ACCOUNT_TO_USER_STATUS.get(
            self.account_state_at(as_of), USER_STATUS_UNKNOWN
        )

    def revoked_date_at(self, as_of: date | None = None) -> str | None:
        """When access went away, blank while they still had it that month."""
        if self.seat is not None:
            cancelled = str(self.seat.pending_cancellation_date or "")[:10]
            if cancelled and (as_of is None or cancelled <= as_of.isoformat()):
                return cancelled
        if self.account_state_at(as_of) not in (
            ACCOUNT_STATE_SUSPENDED,
            ACCOUNT_STATE_DELETED,
        ):
            return None
        # The audit log dates the event itself, so it beats SCIM's lastModified,
        # which only says when the record was last touched, for any reason.
        if self.audit is not None:
            revoked = self.audit.revoked_date(as_of)
            if revoked:
                return revoked
        if self.scim is not None and self.scim.last_modified:
            changed = str(self.scim.last_modified)[:10]
            if as_of is None or changed <= as_of.isoformat():
                return changed
        return None

    # -- licence --------------------------------------------------------

    def held_licence_at(self, as_of: date | None = None) -> bool:
        return self.seat is not None and self.seat.held_at(as_of)

    def seat_status_at(self, as_of: date | None = None) -> str:
        if self.seat is None:
            return SEAT_STATUS_NONE
        return self.seat.status_at(as_of)

    def suspended_at(self, as_of: date | None = None) -> str | None:
        return self.audit.suspended_at(as_of) if self.audit else None

    def removed_at(self, as_of: date | None = None) -> str | None:
        return self.audit.removed_at(as_of) if self.audit else None


def resolve_identity(
    value: Any,
    *,
    seat_index: SeatIndex,
    scim_users: Mapping[str, ScimUser],
    audit: AuditLog | None = None,
) -> Identity:
    """Turn a raw user cell into an identity, de-obfuscating GUIDs on the way."""
    guid = guid_of(value)
    scim = scim_users.get(guid) if guid else None
    raw = str(value or "").strip()
    login = (scim.login if scim else raw) or raw

    # SCIM answers with ``userName``, which is the IdP identifier - normally an
    # email address - and never the GitHub login: mona.lisa@corp.com is the
    # handle monalisa_acme on github.com. The audit log records the actual login
    # in ``user`` on every external identity event, so it wins outright whenever
    # the raw value could not already be a login.
    record = audit.find(login=raw, guid=guid) if audit is not None else None
    if guid and record is not None and record.login:
        login = record.login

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
    if record is not None and record.login:
        exact += _exact_keys(record.login)

    seat = seat_index.find(exact, loose)
    if seat is not None:
        seat_login = (seat.login or "").strip()
        if seat_login and not guid_of(seat_login):
            # The seat carries the real GitHub handle; prefer it over a SCIM userName.
            login = seat_login
        identity = Identity(
            key=seat_key(seat), login=login or raw, guid=guid, seat=seat, scim=scim
        )
    else:
        # No seat: key on something that cannot collide with another person.
        key = guid or login.lower()
        identity = Identity(key=key, login=login or (guid or ""), guid=guid, scim=scim)

    if record is None and audit is not None:
        record = audit.find(
            login=identity.login,
            user_id=identity.seat.user_id if identity.seat else None,
        )
    identity.audit = record
    return identity


def identity_for_seat(
    seat: Seat,
    scim_users: Mapping[str, ScimUser],
    audit: AuditLog | None = None,
) -> Identity:
    """Identity for a licence holder, including one whose login is obfuscated."""
    guid = guid_of(seat.login)
    scim = scim_users.get(guid) if guid else None
    login = (seat.login or "").strip()
    record = (
        audit.find(login=seat.login, guid=guid, user_id=seat.user_id)
        if audit is not None
        else None
    )
    if guid or not login:
        # Same precedence as resolve_identity: the audit log knows the GitHub
        # login, SCIM only knows the IdP's userName.
        login = (
            (record.login if record else "")
            or (scim.login if scim else "")
            or login
            or (f"id:{seat.user_id}" if seat.user_id is not None else "")
        )
    return Identity(
        key=seat_key(seat), login=login, guid=guid, seat=seat, scim=scim, audit=record
    )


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


def period_end(period: str | None) -> date | None:
    """The last day of a ``YYYY-MM`` billing period, which is the "as of" date.

    State columns are answered as of this date, so a month that has already
    closed is described as it was then rather than as things stand today.
    """
    if not period or period == UNKNOWN_PERIOD:
        return None
    try:
        year, month = (int(part) for part in str(period).split("-", 1))
    except (TypeError, ValueError):
        return None
    if not 1 <= month <= 12:
        return None
    last = monthrange(year, month)[1]
    return date(year, month, last)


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
    suspended_users: int = 0
    removed_users: int = 0
    audit_logins_recovered: int = 0

    def summary(self) -> dict[str, Any]:
        return {
            "row_count": len(self.rows),
            "users": self.users,
            "periods": self.periods,
            "resolved_guids": self.resolved_guids,
            "unresolved_guids": self.unresolved_guids,
            "seats_matched": self.seats_matched,
            "suspended_users": self.suspended_users,
            "removed_users": self.removed_users,
            "audit_logins_recovered": self.audit_logins_recovered,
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
        if stored.audit is None and identity.audit is not None:
            stored.audit = identity.audit
        if stored.guid is None and identity.guid is not None:
            stored.guid = identity.guid
        if guid_of(stored.login) and identity.login and not guid_of(identity.login):
            # A later sighting knows the real username; an earlier GUID does not.
            stored.login = identity.login
    return stored


def consolidate(
    rows: Sequence[agg.Row],
    schema: agg.Schema,
    settings: Settings,
    *,
    seats: SeatCollection | None = None,
    scim_users: Mapping[str, ScimUser] | None = None,
    audit: AuditLog | None = None,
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
    if audit is not None and audit.error:
        report.warnings.append(f"Enterprise audit log unavailable: {audit.error}")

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
        identity = resolve_identity(
            raw_user, seat_index=seat_index, scim_users=scim_users, audit=audit
        )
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
        identity = identity_for_seat(seat, scim_users, audit)
        if not identity.key:
            continue
        _merge_identity(identities, identity)

    report.periods = sorted(seen_periods) or [UNKNOWN_PERIOD]
    report.users = len(identities)
    report.resolved_guids = sum(
        1 for i in identities.values() if i.guid and i.scim is not None and i.scim.found
    )
    report.unresolved_guids = sorted(
        {
            i.guid
            for i in identities.values()
            if i.guid
            and (i.scim is None or not i.scim.found)
            and not (i.audit is not None and i.audit.login)
        }
    )
    last_period = report.periods[-1] if report.periods else None
    final_as_of = period_end(last_period) if last_period else None
    report.seats_matched = sum(
        1 for i in identities.values() if i.held_licence_at(final_as_of)
    )
    report.suspended_users = sum(
        1
        for i in identities.values()
        if i.user_status_at(final_as_of) == USER_STATUS_SUSPENDED
    )
    report.removed_users = sum(
        1
        for i in identities.values()
        if i.user_status_at(final_as_of) == USER_STATUS_REMOVED
    )
    # GUIDs the audit log named that SCIM could not - the whole point of asking it.
    report.audit_logins_recovered = sum(
        1
        for i in identities.values()
        if i.guid
        and i.audit is not None
        and i.audit.login
        and (i.scim is None or not i.scim.found)
    )

    if report.unresolved_guids:
        report.warnings.append(
            f"{len(report.unresolved_guids)} obfuscated GUID login(s) could not be resolved "
            "to a SCIM identity or an audit log username; they are reported as-is."
        )

    # -- emit ----------------------------------------------------------
    out: list[dict[str, Any]] = []
    for period in report.periods:
        as_of = period_end(period)
        for key in sorted(identities, key=lambda k: identities[k].login.lower()):
            identity = identities[key]
            credits = consumed.get((key, period))
            if credits is None and not identity.held_licence_at(as_of):
                # No usage and no licence that month - nothing to say about them.
                continue
            out.append(_render(identity, period, credits or 0.0, settings, as_of))

    report.rows = out
    return report


def _render(
    identity: Identity,
    period: str,
    credits: float,
    settings: Settings,
    as_of: date | None = None,
) -> dict[str, Any]:
    seat = identity.seat
    # A licence assigned in July says nothing about June, so the licence columns
    # only describe a seat this person actually held during the billing month.
    held = identity.held_licence_at(as_of)
    licensed = seat if held else None
    return {
        "user_login": identity.login,
        "license_assigned_date": licensed.license_assigned_date if licensed else None,
        "gh_copilot_license_cost": (
            settings.copilot_cost_for(licensed.plan_type) if licensed else None
        ),
        "aic_consumed": round(credits, 6),
        "user_status": identity.user_status_at(as_of),
        "user_revoked_date": identity.revoked_date_at(as_of),
        "plan_type": licensed.plan if licensed else None,
        "seat_status": identity.seat_status_at(as_of),
        "assigned_via": licensed.assigned_via if licensed else None,
        "last_activity_at": seat.last_activity_at if seat else None,
        "github_user_id": seat.user_id if seat else None,
        "aic_consumed_usd": settings.credits_to_usd(credits),
        "currency": settings.currency,
        "billing_period": period,
        "suspended_at": identity.suspended_at(as_of),
        "removed_at": identity.removed_at(as_of),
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
    "period_end",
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
