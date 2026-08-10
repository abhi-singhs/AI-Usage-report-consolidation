"""Who actually held a Copilot licence, independent of whether they used it.

Four sources, in decreasing order of authority for a *past* month:

``detailed`` usage report
    Carries a per-user Copilot licence line item, so it answers "who was billed for a
    seat in this window" historically. This is the only source that is both per-user
    and retrospective.
``/enterprises/{ent}/copilot/billing/seats``
    The live seat roster. Authoritative for *now*, and the source of the stable numeric
    user ID, seat start date, plan and pending cancellation.
``/enterprises/{ent}/consumed-licenses``
    Enterprise licence consumption, including ``github_com_saml_name_id`` - the IdP
    identity that survives a login change.
``/enterprises/{ent}/audit-log``
    Login *history*. ``user.rename`` events pair the handle a past report embedded with
    the handle it became, which is what makes an old report row traceable to a person.

A fifth source answers a narrower question - *where* a licence came from, an organisation
or an enterprise team. See :func:`_settle_license_source` for the order of precedence and
:mod:`app.enterprise_teams` for the local team list it leans on.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from . import enterprise_teams as eteams
from . import identity as ident
from .aggregate import LICENSE_SOURCE_ORG, LICENSE_SOURCE_TEAM, norm, to_date, to_number
from .audit_log import (
    fetch_audit_events,
    fetch_seat_assignment_events,
    fetch_seat_revocation_events,
)
from .config import IDENTITY_DIR, LICENSE_REPORT_TYPE, Settings, today_utc
from .github_client import GitHubClient, GitHubError
from .logging_setup import get_logger
from .reports import ReportError, fetch_export

EventFn = Callable[[str, dict[str, Any]], None]

log = get_logger(__name__)

PER_PAGE = 100
MAX_PAGES = 200

# GitHub caps the detailed usage report at 31 days.
MAX_DETAILED_SPAN_DAYS = 31

# A Copilot *licence* row, as opposed to metered AI credit consumption.
_LICENCE_HINTS = ("seat", "licen", "subscription", "usermonth", "usermonths")
_USAGE_HINTS = ("credit", "premiumrequest", "premiumrequests", "token", "request", "aicredit")


def _text(row: Mapping[str, Any], *names: str) -> str:
    """Read the first matching column from a report row, tolerating naming drift."""
    lookup = {norm(k): v for k, v in row.items()}
    for name in names:
        value = lookup.get(norm(name))
        if value not in (None, ""):
            return str(value)
    return ""


def is_copilot_license_row(row: Mapping[str, Any]) -> bool:
    """True when a ``detailed`` report row is a Copilot seat charge, not credit usage."""
    product = norm(_text(row, "product"))
    sku = norm(_text(row, "sku"))
    unit = norm(_text(row, "unit_type", "unittype"))
    blob = f"{product} {sku} {unit}"

    if "copilot" not in blob:
        return False
    if any(hint in sku or hint in unit for hint in _USAGE_HINTS):
        return False
    return any(hint in blob for hint in _LICENCE_HINTS) or sku.startswith("copilot")


@dataclass
class SeatRecord:
    """One person's licence position over the reporting window."""

    login: str = ""
    user_id: int | None = None
    display_name: str = ""
    identity_key: str = ""
    organizations: list[str] = field(default_factory=list)
    # The organisation the licence was *granted through*, as opposed to every organisation
    # the person happens to belong to. Only the Copilot seat and the licence export know
    # it; consumed-licences member roles deliberately do not feed this.
    license_org: str = ""
    # The enterprise team named by the seat's own ``assigning_team``, kept apart from the
    # settled list below because it ranks behind the local team list as evidence.
    seat_assigning_team: str = ""
    # Every enterprise team this person is attributed to, settled once all sources are in.
    enterprise_teams: list[str] = field(default_factory=list)
    # Settled once the roster has every source: where this licence came from, what kind of
    # thing that is, and which piece of evidence decided it.
    license_source: str = ""
    license_source_type: str = ""
    license_source_origin: str = ""
    plan_type: str | None = None
    seat_created_at: str | None = None
    pending_cancellation_date: str | None = None
    last_activity_at: str | None = None
    last_activity_editor: str | None = None
    # The day a Copilot seat-removal audit event fired for this person, ``YYYY-MM-DD``, and the
    # action that supplied it. This is the only evidence that dates a licence ending for somebody
    # whose account was never deprovisioned, which is most people who simply had a seat taken
    # away. Deliberately not folded into ``pending_cancellation_date``: that is what the live
    # seats API says is scheduled, this is what the audit log says already happened.
    seat_revoked_at: str | None = None
    seat_revoked_origin: str = ""
    licensed_days: int = 0
    # The exact days a licence line item was seen for this person. Kept as a set, not a
    # count, because one person routinely arrives as two records - the licence export
    # knows a login, the seat roster knows the numeric ID - and two disjoint licensed
    # periods for one person have to add up rather than compete. ``licensed_days`` is
    # derived from this once the roster has settled; it only stands on its own when no
    # export covered the person and the seat window had to be estimated instead.
    licensed_day_set: set[str] = field(default_factory=set)
    license_cost: float = 0.0
    sources: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "login": self.login,
            "user_id": self.user_id,
            "display_name": self.display_name or self.login,
            "identity_key": self.identity_key,
            "organizations": list(self.organizations),
            "license_org": self.license_org,
            "seat_assigning_team": self.seat_assigning_team,
            "enterprise_teams": list(self.enterprise_teams),
            "license_source": self.license_source,
            "license_source_type": self.license_source_type,
            "license_source_origin": self.license_source_origin,
            "plan_type": self.plan_type,
            "seat_created_at": self.seat_created_at,
            "pending_cancellation_date": self.pending_cancellation_date,
            "last_activity_at": self.last_activity_at,
            "last_activity_editor": self.last_activity_editor,
            "seat_revoked_at": self.seat_revoked_at,
            "seat_revoked_origin": self.seat_revoked_origin,
            "licensed_days": self.licensed_days,
            "licensed_day_set": sorted(self.licensed_day_set),
            "license_cost": round(self.license_cost, 6),
            "sources": list(self.sources),
        }

    def merge(self, other: "SeatRecord") -> None:
        """Fold a duplicate record for the same person into this one."""
        self.login = self.login or other.login
        if self.user_id is None:
            self.user_id = other.user_id
        self.display_name = self.display_name or other.display_name
        self.license_org = self.license_org or other.license_org
        self.seat_assigning_team = self.seat_assigning_team or other.seat_assigning_team
        self.license_source = self.license_source or other.license_source
        self.license_source_type = self.license_source_type or other.license_source_type
        self.license_source_origin = self.license_source_origin or other.license_source_origin
        self.plan_type = self.plan_type or other.plan_type
        self.seat_created_at = self.seat_created_at or other.seat_created_at
        self.pending_cancellation_date = (
            self.pending_cancellation_date or other.pending_cancellation_date
        )
        if other.last_activity_at and (
            not self.last_activity_at or other.last_activity_at > self.last_activity_at
        ):
            self.last_activity_at = other.last_activity_at
            self.last_activity_editor = other.last_activity_editor
        # The later removal is the one that describes how the seat stands now, and its origin
        # travels with it - a date from one action beside the name of another would be a lie
        # about which event was read.
        if other.seat_revoked_at and (
            not self.seat_revoked_at or other.seat_revoked_at > self.seat_revoked_at
        ):
            self.seat_revoked_at = other.seat_revoked_at
            self.seat_revoked_origin = other.seat_revoked_origin
        self.licensed_day_set |= other.licensed_day_set
        # Disjoint licensed periods add up. max() is only the right answer for records
        # that never carried a day set, where the number is a seat-window estimate of
        # the same window rather than a count of different days.
        self.licensed_days = max(self.licensed_days, other.licensed_days)
        self.license_cost += other.license_cost
        for org in other.organizations:
            if org not in self.organizations:
                self.organizations.append(org)
        for team in other.enterprise_teams:
            if team not in self.enterprise_teams:
                self.enterprise_teams.append(team)
        for source in other.sources:
            if source not in self.sources:
                self.sources.append(source)


@dataclass
class Roster:
    """The licence roster for a window, plus the identity ledger backing it."""

    seats: dict[str, SeatRecord] = field(default_factory=dict)
    ledger: ident.Ledger = field(default_factory=ident.Ledger)
    sources: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    enterprise: str = ""
    start_date: str = ""
    end_date: str = ""
    snapshot_path: str | None = None
    # Provenance of the enterprise team list: how many teams, when it was captured and
    # whether it came from the local snapshot or the API.
    team_list: dict[str, Any] | None = None

    def record_for(self, identity: ident.Identity) -> SeatRecord:
        record = self.seats.get(identity.key)
        if record is None:
            record = SeatRecord(identity_key=identity.key)
            self.seats[identity.key] = record
        record.login = identity.login or record.login
        record.user_id = identity.user_id if identity.user_id is not None else record.user_id
        record.display_name = identity.display_name
        for org in identity.organizations:
            if org not in record.organizations:
                record.organizations.append(org)
        return record

    def reconcile(self) -> None:
        """Re-key seats after the ledger has merged identities.

        A person seen first in the licence export (no numeric ID) and again in the seat
        roster (with one) starts out as two records under two different keys. Once the
        ledger has joined them, both must collapse onto the identity's current key.
        """
        merged: dict[str, SeatRecord] = {}
        for key, record in self.seats.items():
            identity = self.ledger.resolve(key) or self.ledger.resolve(record.login)
            target = identity.key if identity is not None else key
            record.identity_key = target
            if identity is not None:
                record.login = identity.login or record.login
                record.display_name = identity.display_name
                if record.user_id is None:
                    record.user_id = identity.user_id
            existing = merged.get(target)
            if existing is None:
                merged[target] = record
            else:
                existing.merge(record)
        self.seats = merged

    def summary(self) -> dict[str, Any]:
        return {
            "enterprise": self.enterprise,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "licensed_users": len(self.seats),
            "identities": len(self.ledger),
            "sources": list(self.sources),
            "warnings": list(self.warnings),
            "snapshot_path": self.snapshot_path,
            "team_list": dict(self.team_list) if self.team_list else None,
        }

    def as_dict(self) -> dict[str, Any]:
        """Full serialisation, so a persisted job can rebuild the per-user view."""
        return {
            **self.summary(),
            "seats": {key: seat.as_dict() for key, seat in self.seats.items()},
            "identities_detail": [i.as_dict() for i in self.ledger.all()],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "Roster":
        seats = {
            key: SeatRecord(
                login=str(value.get("login") or ""),
                user_id=value.get("user_id"),
                display_name=str(value.get("display_name") or ""),
                identity_key=str(value.get("identity_key") or key),
                organizations=list(value.get("organizations") or []),
                license_org=str(value.get("license_org") or ""),
                seat_assigning_team=str(value.get("seat_assigning_team") or ""),
                enterprise_teams=list(value.get("enterprise_teams") or []),
                license_source=str(value.get("license_source") or ""),
                license_source_type=str(value.get("license_source_type") or ""),
                license_source_origin=str(value.get("license_source_origin") or ""),
                plan_type=value.get("plan_type"),
                seat_created_at=value.get("seat_created_at"),
                pending_cancellation_date=value.get("pending_cancellation_date"),
                last_activity_at=value.get("last_activity_at"),
                last_activity_editor=value.get("last_activity_editor"),
                seat_revoked_at=value.get("seat_revoked_at"),
                seat_revoked_origin=str(value.get("seat_revoked_origin") or ""),
                licensed_days=int(value.get("licensed_days") or 0),
                licensed_day_set=set(value.get("licensed_day_set") or []),
                license_cost=float(value.get("license_cost") or 0.0),
                sources=list(value.get("sources") or []),
            )
            for key, value in (payload.get("seats") or {}).items()
        }
        ledger = ident.Ledger(
            ident.Identity.from_dict(item) for item in payload.get("identities_detail") or []
        )
        return cls(
            seats=seats,
            ledger=ledger,
            sources=list(payload.get("sources") or []),
            warnings=list(payload.get("warnings") or []),
            enterprise=str(payload.get("enterprise") or ""),
            start_date=str(payload.get("start_date") or ""),
            end_date=str(payload.get("end_date") or ""),
            snapshot_path=payload.get("snapshot_path"),
            team_list=payload.get("team_list"),
        )


# --------------------------------------------------------------------------
# API fetchers
# --------------------------------------------------------------------------


async def _paginate(
    client: GitHubClient,
    path: str,
    extract: Callable[[Any], list[dict[str, Any]]],
    *,
    per_page: int = PER_PAGE,
) -> list[dict[str, Any]]:
    """Walk a page-numbered collection endpoint until it runs dry."""
    items: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        data = await client.get_json(path, params={"per_page": per_page, "page": page})
        batch = extract(data)
        items.extend(batch)
        log.debug(
            "page fetched",
            step="paginate",
            path=path,
            page=page,
            items=len(batch),
            total=len(items),
        )
        if len(batch) < per_page:
            break
    return items


async def fetch_copilot_seats(client: GitHubClient, enterprise: str) -> list[dict[str, Any]]:
    """List every Copilot seat currently billed across the enterprise."""

    def extract(data: Any) -> list[dict[str, Any]]:
        if isinstance(data, Mapping):
            seats = data.get("seats") or []
        elif isinstance(data, list):
            seats = data
        else:
            seats = []
        return [seat for seat in seats if isinstance(seat, dict)]

    return await _paginate(client, f"/enterprises/{enterprise}/copilot/billing/seats", extract)


async def fetch_consumed_licenses(client: GitHubClient, enterprise: str) -> list[dict[str, Any]]:
    """List enterprise licence consumption, which carries the SAML NameID."""

    def extract(data: Any) -> list[dict[str, Any]]:
        if isinstance(data, Mapping):
            users = data.get("users") or []
        elif isinstance(data, list):
            users = data
        else:
            users = []
        return [user for user in users if isinstance(user, dict)]

    return await _paginate(client, f"/enterprises/{enterprise}/consumed-licenses", extract)


# --------------------------------------------------------------------------
# assembly
# --------------------------------------------------------------------------


def _apply_license_rows(roster: Roster, rows: Sequence[Mapping[str, Any]]) -> int:
    """Fold Copilot licence line items from a ``detailed`` export into the roster."""
    matched = 0

    for row in rows:
        if not is_copilot_license_row(row):
            continue
        login = _text(row, "username", "user", "login")
        if not login:
            continue
        matched += 1

        observation = ident.from_usage_login(login)
        if observation is None:
            continue
        org = _text(row, "organization", "org")
        if org:
            observation.organizations.append(org)
        observation.sources = ["license_report"]
        identity = roster.ledger.observe(observation)

        record = roster.record_for(identity)
        if "license_report" not in record.sources:
            record.sources.append("license_report")
        # The organisation on a licence line item is the one that was billed for the seat,
        # which is exactly the "licence from" answer - unlike the membership list, which
        # also collects organisations that granted nothing.
        if org and not record.license_org:
            record.license_org = org

        day = to_date(_text(row, "date", "usage_date", "day"))
        if day is not None:
            # Straight onto the record. Collecting these by identity key and applying
            # them afterwards used to drop any set whose key had moved on since the row
            # was read, and reconcile() unions the sets for us once it collapses records.
            record.licensed_day_set.add(day.isoformat())

        cost = to_number(_text(row, "net_amount", "gross_amount", "quantity"))
        if cost is not None:
            record.license_cost += cost

    return matched


def _seat_covers_window(seat: Mapping[str, Any], start: Any, end: Any) -> bool:
    """True when a live seat's own dates place it inside the reporting window.

    ``/copilot/billing/seats`` answers "who is billed *right now*", so for any window
    that is not today it also returns seats that did not exist yet. A seat assigned
    after the window closed, or cancelled before it opened, was never part of it.
    """
    start_d, end_d = to_date(start), to_date(end)
    if start_d is None or end_d is None:
        # No usable window to test against: keep the seat rather than guess it away.
        return True
    created = to_date(seat.get("created_at"))
    if created is not None and created > end_d:
        return False
    # A pending cancellation is the date the seat stops being billed, so a seat whose
    # cancellation already landed before the window opened did not cover any of it.
    cancelled = to_date(seat.get("pending_cancellation_date"))
    if cancelled is not None and cancelled < start_d:
        return False
    return True


def _as_iso_date(value: Any) -> Any:
    """A date-only string when the value parses as a date, else the value untouched.

    The seats API hands back full timestamps (``2026-08-31T00:00:00Z``) for what is a
    billing-cycle boundary, and a timestamp in a column of dates reads as more precision
    than the field has. Anything unparseable is passed through rather than dropped.
    """
    parsed = to_date(value)
    return parsed.isoformat() if parsed is not None else value


def _apply_seats(
    roster: Roster, seats: Sequence[Mapping[str, Any]], start: str = "", end: str = ""
) -> tuple[int, int]:
    """Fold the live Copilot seat roster into the roster, window-first.

    Returns ``(applied, outside_window)``. Seats outside the window still teach the
    identity ledger - that is what reconnects a usage row whose login has since been
    rewritten - but they never mint a licence record for a window they did not cover.
    """
    applied = 0
    outside = 0
    for seat in seats:
        observation = ident.from_seat(seat)
        if observation is None:
            continue
        identity = roster.ledger.observe(observation)

        in_window = _seat_covers_window(seat, start, end)
        if not in_window and roster.seats.get(identity.key) is None:
            # Not licensed in this window by any source: enrich the ledger only.
            outside += 1
            continue

        record = roster.record_for(identity)
        applied += 1

        if "copilot_seats" not in record.sources:
            record.sources.append("copilot_seats")
        record.plan_type = seat.get("plan_type") or record.plan_type
        if in_window:
            # Only an in-window seat may describe this window's entitlement dates;
            # a later seat's start would otherwise drive _seat_licensed_days.
            record.seat_created_at = seat.get("created_at") or record.seat_created_at
            # A pending cancellation is the end of the *current* billing cycle, so for any
            # window that is not the current month it names a day outside it. Kept as a
            # plain date; the per-user report marks the ones that land after the window.
            record.pending_cancellation_date = (
                _as_iso_date(seat.get("pending_cancellation_date"))
                or record.pending_cancellation_date
            )
            organization = seat.get("organization")
            org_login = (
                str(organization.get("login") or "").strip()
                if isinstance(organization, Mapping)
                else ""
            )
            if org_login and not record.license_org:
                record.license_org = org_login
            # A seat can be granted through a team, and that team can be an enterprise one.
            # An organisation team is ignored here: the organisation above already answers
            # for it, and it is the higher-precedence answer anyway.
            team = eteams.team_name_if_enterprise(seat.get("assigning_team"))
            if team and not record.seat_assigning_team:
                record.seat_assigning_team = team
        activity = seat.get("last_activity_at")
        if activity and (not record.last_activity_at or str(activity) > record.last_activity_at):
            record.last_activity_at = str(activity)
            record.last_activity_editor = seat.get("last_activity_editor")
    return applied, outside


def _span_days(start: str, end: str) -> int:
    """Inclusive day count for a window, or 0 when the dates are unusable."""
    start_d, end_d = to_date(start), to_date(end)
    if start_d is None or end_d is None:
        return 0
    return (end_d - start_d).days + 1


def _within(day: Any, start: Any, end: Any) -> bool:
    """True when a day falls inside the reporting window, or the window is unusable."""
    start_d, end_d, day_d = to_date(start), to_date(end), to_date(day)
    if start_d is None or end_d is None or day_d is None:
        return True
    return start_d <= day_d <= end_d


def _seat_licensed_days(record: SeatRecord, start: str, end: str) -> int:
    """Days inside the window that a live seat covers, from its assignment date."""
    start_d, end_d = to_date(start), to_date(end)
    if start_d is None or end_d is None:
        return 0
    seat_start = to_date(record.seat_created_at) or start_d
    seat_end = to_date(record.pending_cancellation_date) or end_d
    first = max(start_d, seat_start)
    last = min(end_d, seat_end)
    return max(0, (last - first).days + 1)


def _write_snapshot(
    enterprise: str, seats: Sequence[Mapping[str, Any]], directory=None
) -> str | None:
    """Persist today's raw seat roster so past months stay reconstructable."""
    if not seats:
        return None
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", enterprise or "default")
    target = (directory or IDENTITY_DIR) / f"seats-{safe}-{today_utc().isoformat()}.json"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(
                {
                    "enterprise": enterprise,
                    "captured_at": ident.now_iso(),
                    "total_seats": len(seats),
                    "seats": list(seats),
                },
                default=str,
            )
        )
    except OSError as exc:
        log.warning(
            "seat snapshot could not be written",
            step="seat_snapshot",
            path=str(target),
            error=f"{type(exc).__name__}: {exc}",
        )
        return None
    log.debug("seat snapshot written", step="seat_snapshot", path=str(target), seats=len(seats))
    return str(target)


# --------------------------------------------------------------------------
# where the licence came from
# --------------------------------------------------------------------------


def _record_handles(roster: Roster, record: SeatRecord) -> list[str]:
    """Every handle this person is known by, so a renamed login still matches a list."""
    handles = [record.login]
    identity = roster.ledger.resolve(record.identity_key) or roster.ledger.resolve(record.login)
    if identity is not None:
        handles.append(identity.login)
        handles.extend(identity.aliases)
    seen: set[str] = set()
    ordered: list[str] = []
    for handle in handles:
        text = str(handle or "").strip()
        if text and text.lower() not in seen:
            seen.add(text.lower())
            ordered.append(text)
    return ordered


def _audit_team_for(
    audit_teams: Mapping[str, str], record: SeatRecord, handles: Sequence[str]
) -> str:
    """The seat-grant event's team for this person, by numeric ID then by handle."""
    if not audit_teams:
        return ""
    if record.user_id is not None:
        found = audit_teams.get(f"id:{record.user_id}")
        if found:
            return found
    for handle in handles:
        found = audit_teams.get(f"login:{handle.lower()}")
        if found:
            return found
    return ""


def _seat_revocation_for(
    revocations: Mapping[str, tuple[str, str]], record: SeatRecord, handles: Sequence[str]
) -> tuple[str, str] | None:
    """The seat-removal event for this person, by numeric ID then by handle."""
    if not revocations:
        return None
    if record.user_id is not None:
        found = revocations.get(f"id:{record.user_id}")
        if found:
            return found
    for handle in handles:
        found = revocations.get(f"login:{handle.lower()}")
        if found:
            return found
    return None


def _settle_license_source(
    roster: Roster,
    teams: eteams.EnterpriseTeams | None,
    audit_teams: Mapping[str, str] | None = None,
) -> dict[str, int]:
    """Decide, per person, whether the licence came from an organisation or a team.

    First match wins, in decreasing order of how directly the evidence ties the licence to
    the thing that granted it:

    1. the organisation that was billed for the seat, from the Copilot seat or the licence
       export - never the membership list, which also holds organisations that granted
       nothing;
    2. the local enterprise team list, which the enterprise keeps as its source of truth;
    3. the seat's own ``assigning_team``, when it names an enterprise team;
    4. a ``copilot.cfb_seat_added`` audit event.

    Nothing is invented: a person no source can place is left blank, because a wrong
    attribution is worse for a reclaim decision than an admitted gap.
    """
    counts = {"granting_org": 0, "team_list": 0, "assigning_team": 0, "audit_log": 0, "none": 0}

    for record in roster.seats.values():
        handles = _record_handles(roster, record)
        listed = teams.teams_for(record.user_id, *handles) if teams else []
        audited = _audit_team_for(audit_teams or {}, record, handles)

        merged: list[str] = []
        for team in [*listed, record.seat_assigning_team, audited]:
            if team and team not in merged:
                merged.append(team)
        record.enterprise_teams = merged

        if record.license_org:
            record.license_source = record.license_org
            record.license_source_type = LICENSE_SOURCE_ORG
            record.license_source_origin = "granting_org"
        elif listed:
            record.license_source = "; ".join(listed)
            record.license_source_type = LICENSE_SOURCE_TEAM
            record.license_source_origin = "team_list"
        elif record.seat_assigning_team:
            record.license_source = record.seat_assigning_team
            record.license_source_type = LICENSE_SOURCE_TEAM
            record.license_source_origin = "assigning_team"
        elif audited:
            record.license_source = audited
            record.license_source_type = LICENSE_SOURCE_TEAM
            record.license_source_origin = "audit_log"
        else:
            record.license_source = ""
            record.license_source_type = ""
            record.license_source_origin = ""

        counts[record.license_source_origin or "none"] += 1

    return counts


async def _resolve_license_sources(
    client: GitHubClient,
    roster: Roster,
    settings: Settings,
    teams: eteams.EnterpriseTeams | None,
    *,
    emit: EventFn | None = None,
) -> None:
    """Settle the licence source, reading the audit log only if something is still open.

    The seat-grant query is a paginated audit-log read, so it is worth skipping when the
    organisation, the team list and the seat payload have already placed everybody.
    """

    def notify(kind: str, **payload: Any) -> None:
        if emit:
            emit(kind, payload)

    counts = _settle_license_source(roster, teams)
    if not counts["none"] or not settings.audit_log:
        log.info("licence sources settled", step="license_source", **counts)
        return

    notify("phase", phase="roster", message="Reading seat assignments from the audit log")
    try:
        pull = await fetch_seat_assignment_events(
            client, roster.enterprise, lookback_days=settings.audit_lookback_days
        )
    except GitHubError as exc:
        notify("roster_source", source="seat_assignments", ok=False, error=str(exc))
        log.warning(
            "seat assignment events unavailable",
            step="roster_source",
            source="seat_assignments",
            error=str(exc),
        )
        return

    if pull.all_failed:
        notify("roster_source", source="seat_assignments", ok=False, error=pull.error_summary())
        log.warning(
            "seat assignment events unreadable",
            step="roster_source",
            source="seat_assignments",
            error=pull.error_summary(),
        )
        return

    # Oldest first, so the most recent grant for a person is the one left standing.
    audit_teams: dict[str, str] = {}
    for event in pull.events:
        team = eteams.team_from_seat_event(event)
        if not team:
            continue
        user_id = event.get("user_id")
        if user_id not in (None, ""):
            audit_teams[f"id:{user_id}"] = team
        login = str(event.get("user") or "").strip()
        if login:
            audit_teams[f"login:{login.lower()}"] = team

    if audit_teams:
        roster.sources.append("seat_assignments")
    counts = _settle_license_source(roster, teams, audit_teams)
    notify(
        "roster_source",
        source="seat_assignments",
        ok=True,
        events=len(pull.events),
        teams=len(audit_teams),
    )
    log.info(
        "licence sources settled",
        step="license_source",
        seat_events=len(pull.events),
        **counts,
    )


async def _resolve_seat_revocations(
    client: GitHubClient,
    roster: Roster,
    settings: Settings,
    *,
    emit: EventFn | None = None,
) -> None:
    """Date each licence that has ended, from the Copilot seat-unassignment audit events.

    This is the only source that can date a removal for somebody whose account was never
    deprovisioned - the ``external_identity`` events never fire for them, so without this the
    report can say a licence is gone but never when it went.

    A paginated read, so it is skipped unless a removal could actually matter. A seat can only
    read as revoked two ways: the live seat roster was read and somebody is missing from it, or
    their cancellation date has already passed. With neither on the table there is nothing for a
    date to attach to and the audit log is left alone.
    """

    def notify(kind: str, **payload: Any) -> None:
        if emit:
            emit(kind, payload)

    if not settings.audit_log:
        return
    revocable = "copilot_seats" in roster.sources or any(
        record.pending_cancellation_date for record in roster.seats.values()
    )
    if not revocable:
        log.debug(
            "seat revocations skipped",
            step="seat_revocation",
            reason="no seat could read as revoked",
        )
        return

    notify("phase", phase="roster", message="Reading seat removals from the audit log")
    try:
        pull = await fetch_seat_revocation_events(
            client, roster.enterprise, lookback_days=settings.audit_lookback_days
        )
    except GitHubError as exc:
        roster.warnings.append(
            f"Copilot seat removal events could not be read, so a licence that has ended "
            f"shows no date unless the account itself was deprovisioned ({exc})."
        )
        notify("roster_source", source="seat_revocations", ok=False, error=str(exc))
        log.warning(
            "seat revocation events unavailable",
            step="roster_source",
            source="seat_revocations",
            error=str(exc),
        )
        return

    if pull.all_failed:
        roster.warnings.append(
            "Copilot seat removal events could not be read, so a licence that has ended "
            "shows no date unless the account itself was deprovisioned "
            f"({pull.error_summary()})."
        )
        notify("roster_source", source="seat_revocations", ok=False, error=pull.error_summary())
        log.warning(
            "seat revocation events unreadable",
            step="roster_source",
            source="seat_revocations",
            error=pull.error_summary(),
        )
        return

    # Keyed by every handle an event can name, keeping the later day per person: a seat
    # unassigned, granted again and unassigned a second time is described by its most recent
    # removal. Compared on the day itself rather than taken from the tail of a chronological
    # list, because that list is ordered by `@timestamp` while the day comes from `created_at`,
    # and correctness should not rest on the two agreeing.
    revocations: dict[str, tuple[str, str]] = {}
    for event in pull.events:
        day = ident.audit_event_date(event, ident.SEAT_REMOVAL_DATE_FIELDS)
        if not day:
            continue
        action = str(event.get("action") or "").strip()
        keys: list[str] = []
        user_id = event.get("user_id")
        if user_id not in (None, ""):
            keys.append(f"id:{user_id}")
        login = str(event.get("user") or "").strip()
        if login:
            keys.append(f"login:{login.lower()}")
        for key in keys:
            seen = revocations.get(key)
            if seen is None or day > seen[0]:
                revocations[key] = (day, action)

    if pull.failures:
        roster.warnings.append(
            "Part of the Copilot seat removal history could not be read, so some ended "
            f"licences may show no date ({pull.error_summary()})."
        )

    # Events only date a licence the roster already knows about. A removal for somebody with
    # no record is dropped rather than made into one: inventing a seat here would add a
    # licence holder to a report about a window that seat may never have covered.
    dated = 0
    for record in roster.seats.values():
        found = _seat_revocation_for(revocations, record, _record_handles(roster, record))
        if found is None:
            continue
        day, action = found
        if not record.seat_revoked_at or day > record.seat_revoked_at:
            record.seat_revoked_at = day
            record.seat_revoked_origin = action
            dated += 1

    roster.sources.append("seat_revocations")
    notify(
        "roster_source",
        source="seat_revocations",
        ok=True,
        events=len(pull.events),
        revoked=dated,
    )
    log.info(
        "seat revocations applied",
        step="roster_source",
        source="seat_revocations",
        events=len(pull.events),
        users=len(revocations),
        dated=dated,
    )


async def build_roster(
    client: GitHubClient,
    enterprise: str,
    start: str,
    end: str,
    settings: Settings,
    *,
    emit: EventFn | None = None,
) -> Roster:
    """Assemble the licence roster for a window from every source we can reach."""

    def notify(kind: str, **payload: Any) -> None:
        if emit:
            emit(kind, payload)

    roster = Roster(enterprise=enterprise, start_date=start, end_date=end)
    if settings.ledger_enabled:
        roster.ledger = ident.Ledger.load(enterprise)
        log.debug(
            "identity ledger loaded",
            step="ledger_load",
            enterprise=enterprise,
            identities=len(roster.ledger),
        )

    log.info(
        "roster build starting",
        step="roster_build",
        enterprise=enterprise,
        range=f"{start}..{end}",
        license_report=settings.license_report,
        seat_roster=settings.seat_roster,
        consumed_licenses=settings.consumed_licenses,
        audit_log=settings.audit_log,
    )

    # 1. Historical entitlement: Copilot licence rows in the detailed usage report.
    if settings.license_report:
        span = _span_days(start, end)
        if span > MAX_DETAILED_SPAN_DAYS:
            roster.warnings.append(
                f"The detailed licence export is limited to {MAX_DETAILED_SPAN_DAYS} days and "
                f"this range is {span}; falling back to the live seat roster for entitlement. "
                "Run one calendar month at a time for an exact historical roster."
            )
            notify("roster_source", source="license_report", ok=False, error="range too long")
            log.warning(
                "licence export skipped",
                step="roster_source",
                source="license_report",
                reason="range too long",
                days=span,
                max_days=MAX_DETAILED_SPAN_DAYS,
            )
        else:
            notify("phase", phase="roster", message="Requesting the detailed licence export")
            try:
                export = await fetch_export(
                    client,
                    enterprise,
                    start,
                    end,
                    settings,
                    emit=emit,
                    label=f"licences {start}..{end}",
                    report_type=LICENSE_REPORT_TYPE,
                )
            except (ReportError, GitHubError) as exc:
                roster.warnings.append(f"Licence export unavailable ({exc}).")
                notify("roster_source", source="license_report", ok=False, error=str(exc))
                log.error(
                    "licence export unavailable",
                    step="roster_source",
                    source="license_report",
                    error=str(exc),
                )
            else:
                matched = _apply_license_rows(roster, export.rows)
                roster.sources.append("license_report")
                notify(
                    "roster_source",
                    source="license_report",
                    ok=True,
                    rows=len(export.rows),
                    licences=matched,
                )
                log.info(
                    "licence export applied",
                    step="roster_source",
                    source="license_report",
                    rows=len(export.rows),
                    licence_rows=matched,
                    seats=len(roster.seats),
                )
                if export.rows and not matched:
                    roster.warnings.append(
                        "The detailed export returned rows but none looked like a Copilot "
                        "licence charge; falling back to the live seat roster for entitlement."
                    )

    # 2. Live seats: stable user IDs, plan, seat start, pending cancellation.
    seats: list[dict[str, Any]] = []
    if settings.seat_roster:
        notify("phase", phase="roster", message="Listing Copilot seats")
        try:
            seats = await fetch_copilot_seats(client, enterprise)
        except GitHubError as exc:
            roster.warnings.append(f"Copilot seat roster unavailable ({exc}).")
            notify("roster_source", source="copilot_seats", ok=False, error=str(exc))
            log.error(
                "Copilot seat roster unavailable",
                step="roster_source",
                source="copilot_seats",
                error=str(exc),
            )
        else:
            applied, outside = _apply_seats(roster, seats, start, end)
            roster.sources.append("copilot_seats")
            roster.snapshot_path = _write_snapshot(enterprise, seats)
            if outside:
                roster.warnings.append(
                    f"{outside} of {len(seats)} current Copilot seat(s) were assigned after "
                    f"{end} or cancelled before {start}, so they held no licence in this "
                    "window and are not counted as licence holders for it. The seat list is "
                    "a snapshot of today, not of the reported month."
                )
            notify(
                "roster_source",
                source="copilot_seats",
                ok=True,
                seats=applied,
                outside_window=outside,
            )
            log.info(
                "Copilot seats applied",
                step="roster_source",
                source="copilot_seats",
                fetched=len(seats),
                applied=applied,
                outside_window=outside,
                snapshot=roster.snapshot_path,
            )

    # 3. Identity enrichment: SAML NameID survives a login change.
    if settings.consumed_licenses:
        notify("phase", phase="roster", message="Reading consumed licences")
        try:
            users = await fetch_consumed_licenses(client, enterprise)
        except GitHubError as exc:
            notify("roster_source", source="consumed_licenses", ok=False, error=str(exc))
            log.warning(
                "consumed licences unavailable",
                step="roster_source",
                source="consumed_licenses",
                error=str(exc),
            )
        else:
            observed = 0
            for user in users:
                observation = ident.from_consumed_license(user)
                if observation is not None:
                    roster.ledger.observe(observation)
                    observed += 1
            roster.sources.append("consumed_licenses")
            notify("roster_source", source="consumed_licenses", ok=True, users=len(users))
            log.info(
                "consumed licences applied",
                step="roster_source",
                source="consumed_licenses",
                users=len(users),
                identities=observed,
            )

    # 4. Login history: what a handle in an old report has since become.
    if settings.audit_log:
        notify("phase", phase="roster", message="Reading the audit log for login history")
        try:
            pull = await fetch_audit_events(
                client, enterprise, lookback_days=settings.audit_lookback_days
            )
        except GitHubError as exc:
            notify("roster_source", source="audit_log", ok=False, error=str(exc))
            log.warning(
                "audit log unavailable",
                step="roster_source",
                source="audit_log",
                error=str(exc),
            )
        else:
            if pull.all_failed:
                # Reading the audit log needs read:audit_log, which is a different scope
                # from the billing permission the rest of the tool runs on, so a token
                # that works everywhere else can still be refused here.
                roster.warnings.append(
                    "The audit log could not be read, so a login that has been renamed "
                    "or deprovisioned since the report ran cannot be traced back to a "
                    f"person. Check the token carries read:audit_log ({pull.error_summary()})."
                )
                notify(
                    "roster_source", source="audit_log", ok=False, error=pull.error_summary()
                )
                log.warning(
                    "audit log unreadable for every action",
                    step="roster_source",
                    source="audit_log",
                    error=pull.error_summary(),
                )
            else:
                observed = 0
                renames = 0
                for event in pull.events:
                    observation = ident.from_audit_event(event)
                    if observation is None:
                        continue
                    roster.ledger.observe(observation)
                    observed += 1
                    if event.get("old_login"):
                        renames += 1
                # Recorded whenever the log was actually readable, events or not. A quiet
                # audit log is still an answer - it is the difference between "nobody was
                # deprovisioned in the lookback" and "nobody could check".
                roster.sources.append("audit_log")
                if pull.failures:
                    roster.warnings.append(
                        "Part of the audit log could not be read, so some login history "
                        f"may be missing ({pull.error_summary()})."
                    )
                notify(
                    "roster_source",
                    source="audit_log",
                    ok=True,
                    events=len(pull.events),
                    renames=renames,
                )
                log.info(
                    "audit log applied",
                    step="roster_source",
                    source="audit_log",
                    events=len(pull.events),
                    identities=observed,
                    renames=renames,
                )

    # 5. Licence provenance: the local enterprise team list, which is the enterprise's own
    #    record of who sits in which team and so of who could have been licensed through
    #    one. Cache-first: the API is only called when there is no snapshot to trust.
    teams: eteams.EnterpriseTeams | None = None
    if settings.enterprise_teams:
        notify("phase", phase="roster", message="Loading the enterprise team list")
        teams = await eteams.load_or_fetch(
            client, enterprise, refresh=settings.enterprise_teams_refresh
        )
        roster.team_list = teams.as_dict()
        if teams:
            roster.sources.append("enterprise_teams")
            if teams.origin == "cache":
                roster.warnings.append(
                    "Enterprise team membership came from the local snapshot captured at "
                    f"{teams.captured_at or 'an unknown time'}, not from the API. Set "
                    "ENTERPRISE_TEAMS_REFRESH=true (or pass --refresh-enterprise-teams) to "
                    "re-read it."
                )
        elif teams.error:
            # These endpoints need a classic token with read:enterprise and reject
            # fine-grained ones, so a token that works everywhere else can fail here.
            roster.warnings.append(
                "The enterprise team list could not be read, so a licence granted through "
                "an enterprise team shows blank unless the seat itself names the team. "
                "These endpoints need a classic token with read:enterprise and do not "
                f"accept fine-grained tokens ({teams.error})."
            )
        notify(
            "roster_source",
            source="enterprise_teams",
            ok=bool(teams),
            teams=len(teams.teams),
            members=teams.member_count,
            origin=teams.origin,
            error=teams.error,
        )
        log.info(
            "enterprise team list applied",
            step="roster_source",
            source="enterprise_teams",
            teams=len(teams.teams),
            members=teams.member_count,
            origin=teams.origin,
            error=teams.error or "none",
        )

    # Collapse records that the ledger has since joined onto one person.
    before_reconcile = len(roster.seats)
    roster.reconcile()
    log.debug(
        "roster reconciled",
        step="reconcile",
        before=before_reconcile,
        after=len(roster.seats),
        identities=len(roster.ledger),
    )

    # Two records claiming the same handle is the visible symptom of an ambiguity the
    # ledger deliberately refuses to guess at: either an identity was re-issued (one
    # person, two records) or the handle was released and reused (two people who
    # correctly stay apart). Surfacing it beats silently picking one and being wrong.
    duplicates: dict[str, list[str]] = {}
    for record in roster.ledger.all():
        if record.login:
            duplicates.setdefault(record.login.strip().lower(), []).append(
                record.display_name
            )
    shared = {login: names for login, names in duplicates.items() if len(names) > 1}
    if shared:
        listing = "; ".join(
            f"{login} ({', '.join(sorted(names))})" for login, names in sorted(shared.items())
        )
        roster.warnings.append(
            f"{len(shared)} handle(s) are claimed by more than one identity: {listing}. "
            "That is either a re-issued SAML NameID or SCIM identity for one person, or "
            "a handle that was released and reassigned. They are kept apart so nobody's "
            "usage is misattributed - check them before reclaiming licences."
        )
        log.warning(
            "handles claimed by more than one identity",
            step="duplicates",
            handles=len(shared),
            detail=listing,
        )

    # Settle licensed days now that reconcile has unioned every day set onto one record.
    inferred = 0
    for record in roster.seats.values():
        record.display_name = record.display_name or record.login
        # Days the export actually evidenced beat any estimate; the seat window is only
        # a stand-in for people no export covered.
        record.licensed_day_set = {
            day for day in record.licensed_day_set if _within(day, start, end)
        }
        if record.licensed_day_set:
            record.licensed_days = len(record.licensed_day_set)
        elif not record.licensed_days:
            record.licensed_days = _seat_licensed_days(record, start, end)
            inferred += 1

    # Where each licence came from, now that every record is whole and re-keyed.
    await _resolve_license_sources(client, roster, settings, teams, emit=emit)

    # When each licence that has ended did so, for the same reason: handles have settled, so a
    # removal event for a since-renamed login still finds its person.
    await _resolve_seat_revocations(client, roster, settings, emit=emit)

    if settings.ledger_enabled:
        roster.ledger.save(enterprise)
        log.debug(
            "identity ledger saved",
            step="ledger_save",
            enterprise=enterprise,
            identities=len(roster.ledger),
        )

    log.info(
        "roster build finished",
        step="roster_build",
        enterprise=enterprise,
        seats=len(roster.seats),
        identities=len(roster.ledger),
        sources=",".join(roster.sources) or "none",
        licensed_days_inferred=inferred,
        warnings=len(roster.warnings),
    )
    return roster


__all__ = [
    "Roster",
    "SeatRecord",
    "build_roster",
    "fetch_consumed_licenses",
    "fetch_copilot_seats",
    "is_copilot_license_row",
]
