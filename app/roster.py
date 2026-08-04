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
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from . import identity as ident
from .aggregate import norm, to_date, to_number
from .audit_log import fetch_audit_events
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
    plan_type: str | None = None
    seat_created_at: str | None = None
    pending_cancellation_date: str | None = None
    last_activity_at: str | None = None
    last_activity_editor: str | None = None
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
            "plan_type": self.plan_type,
            "seat_created_at": self.seat_created_at,
            "pending_cancellation_date": self.pending_cancellation_date,
            "last_activity_at": self.last_activity_at,
            "last_activity_editor": self.last_activity_editor,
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
        self.licensed_day_set |= other.licensed_day_set
        # Disjoint licensed periods add up. max() is only the right answer for records
        # that never carried a day set, where the number is a seat-window estimate of
        # the same window rather than a count of different days.
        self.licensed_days = max(self.licensed_days, other.licensed_days)
        self.license_cost += other.license_cost
        for org in other.organizations:
            if org not in self.organizations:
                self.organizations.append(org)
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
                plan_type=value.get("plan_type"),
                seat_created_at=value.get("seat_created_at"),
                pending_cancellation_date=value.get("pending_cancellation_date"),
                last_activity_at=value.get("last_activity_at"),
                last_activity_editor=value.get("last_activity_editor"),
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
