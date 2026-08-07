"""Schema detection, filtering and per-day aggregation of usage report rows.

The ``ai_credit`` report schema is not fully documented and has changed shape
before, so every column is discovered heuristically at runtime and the raw
header list is always surfaced to the caller rather than silently dropped.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping, Sequence

from .config import today_utc
from .logging_setup import get_logger

Row = dict[str, Any]

log = get_logger(__name__)

# Candidate column names, most specific first. Compared after normalisation
# (lowercased, non-alphanumeric stripped).
DATE_CANDIDATES = (
    "date",
    "usagedate",
    "day",
    "usageday",
    "billingdate",
    "reportdate",
    "timestamp",
    "usageat",
    "occurredat",
    "createdat",
    "periodstart",
    "startdate",
)

CREDIT_CANDIDATES = (
    "aicredits",
    "aicredit",
    "credits",
    "credit",
    "creditsused",
    "creditamount",
    "totalcredits",
    "quantity",
    "netamount",
    "totalamount",
    "grossamount",
    "amount",
    "value",
    "usage",
    "units",
)

USER_CANDIDATES = (
    "username",
    "user",
    "userlogin",
    "login",
    "actor",
    "handle",
    "userid",
    "email",
)

DIMENSION_CANDIDATES = (
    "organization",
    "org",
    "organizationname",
    "repository",
    "repo",
    "repositoryname",
    "username",
    "user",
    "login",
    "actor",
    "model",
    "modelname",
    "product",
    "sku",
    "costcenter",
    "costcentername",
    "costcentre",
    "unittype",
    "usagetype",
    "producttype",
    "workflow",
    "feature",
    "agent",
    "enterprise",
    "billingtype",
    "pricingmodel",
    "requesttype",
)

# Columns that are numeric but are not meaningful to sum.
NON_SUMMABLE = {"unitprice", "priceperunit", "pricepermillion", "rate", "multiplier", "id"}

_NUMBER_RE = re.compile(r"^-?[\d,]*\.?\d+(?:[eE][-+]?\d+)?$")


def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def to_number(value: Any) -> float | None:
    """Coerce a cell to a float, tolerating currency symbols and thousands separators."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    text = text.replace("$", "").replace("\u20ac", "").replace("\u00a3", "").strip()
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    if not _NUMBER_RE.match(text):
        return None
    try:
        return float(text.replace(",", ""))
    except ValueError:
        return None


def to_date(value: Any) -> date | None:
    """Coerce a cell to a date, tolerating datetimes and a few common formats."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    head = text[:10]
    try:
        return date.fromisoformat(head)
    except ValueError:
        pass

    normalised = text.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(normalised).date()
    except ValueError:
        pass

    for fmt in ("%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d", "%d-%b-%Y", "%b %d, %Y", "%Y%m%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue

    if text.isdigit() and len(text) in (10, 13):
        try:
            seconds = int(text) / (1000 if len(text) == 13 else 1)
            return datetime.utcfromtimestamp(seconds).date()
        except (ValueError, OSError, OverflowError):
            return None
    return None


@dataclass
class Schema:
    """What we worked out about the shape of the report."""

    headers: list[str] = field(default_factory=list)
    date_column: str | None = None
    credit_column: str | None = None
    user_column: str | None = None
    measures: list[str] = field(default_factory=list)
    dimensions: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "headers": self.headers,
            "date_column": self.date_column,
            "credit_column": self.credit_column,
            "user_column": self.user_column,
            "measures": self.measures,
            "dimensions": self.dimensions,
        }


def _pick(headers: Sequence[str], candidates: Sequence[str]) -> str | None:
    lookup = {norm(h): h for h in headers}
    for candidate in candidates:
        if candidate in lookup:
            return lookup[candidate]
    for candidate in candidates:
        for key, original in lookup.items():
            if candidate in key:
                return original
    return None


def detect_schema(rows: Sequence[Row], headers: Sequence[str] | None = None) -> Schema:
    """Infer date, credit, user, measure and dimension columns from the data."""
    ordered: list[str] = [h for h in (headers or []) if not str(h).startswith("__")]
    seen = set(ordered)
    for row in rows:
        for key in row:
            if key not in seen and not str(key).startswith("__"):
                seen.add(key)
                ordered.append(key)

    schema = Schema(headers=ordered)
    if not ordered:
        log.debug("schema detection found no columns", step="detect_schema", rows=len(rows))
        return schema

    sample = rows[:500]

    date_col = _pick(ordered, DATE_CANDIDATES)
    if date_col and sample and not any(to_date(r.get(date_col)) for r in sample):
        date_col = None
    if date_col is None:
        for header in ordered:
            values = [r.get(header) for r in sample if r.get(header) not in (None, "")]
            if values and all(to_date(v) is not None for v in values[:50]):
                date_col = header
                break
    schema.date_column = date_col

    numeric: list[str] = []
    for header in ordered:
        if header == date_col:
            continue
        values = [r.get(header) for r in sample if r.get(header) not in (None, "")]
        if not values:
            continue
        parsed = [to_number(v) for v in values[:100]]
        if all(p is not None for p in parsed):
            numeric.append(header)

    schema.measures = [h for h in numeric if norm(h) not in NON_SUMMABLE]

    credit_col = _pick(schema.measures, CREDIT_CANDIDATES)
    if credit_col is None and schema.measures:
        credit_col = schema.measures[0]
    schema.credit_column = credit_col

    numeric_set = set(numeric)
    dims: list[str] = []
    for header in ordered:
        if header == date_col or header in numeric_set:
            continue
        values = [r.get(header) for r in sample if r.get(header) not in (None, "")]
        if not values:
            continue
        distinct = len({str(v) for v in values})
        if distinct <= max(200, len(sample) // 2) or norm(header) in DIMENSION_CANDIDATES:
            dims.append(header)

    preferred = [h for h in dims if norm(h) in DIMENSION_CANDIDATES]
    rest = [h for h in dims if h not in preferred]
    schema.dimensions = preferred + rest
    schema.user_column = _pick(schema.dimensions, USER_CANDIDATES) or _pick(ordered, USER_CANDIDATES)
    log.debug(
        "schema detected",
        step="detect_schema",
        rows=len(rows),
        columns=len(ordered),
        date_column=schema.date_column,
        credit_column=schema.credit_column,
        user_column=schema.user_column,
        measures=len(schema.measures),
        dimensions=len(schema.dimensions),
    )
    return schema


def _matches(row: Row, filters: Mapping[str, Any]) -> bool:
    for column, wanted in filters.items():
        if wanted in (None, "", [], ()):
            continue
        actual = row.get(column)
        actual_text = "" if actual is None else str(actual)
        if isinstance(wanted, (list, tuple, set)):
            allowed = {str(w).strip().lower() for w in wanted if str(w).strip()}
            if allowed and actual_text.strip().lower() not in allowed:
                return False
        else:
            if str(wanted).strip().lower() not in actual_text.lower():
                return False
    return True


def apply_filters(rows: Sequence[Row], filters: Mapping[str, Any] | None) -> list[Row]:
    if not filters:
        return list(rows)
    return [row for row in rows if _matches(row, filters)]


def distinct_values(rows: Sequence[Row], columns: Iterable[str], limit: int = 200) -> dict[str, list[str]]:
    """Collect the distinct values of each dimension, for UI filter dropdowns."""
    out: dict[str, list[str]] = {}
    for column in columns:
        values: set[str] = set()
        for row in rows:
            value = row.get(column)
            if value in (None, ""):
                continue
            values.add(str(value))
            if len(values) > limit:
                break
        out[column] = sorted(values)[:limit]
    return out


def _blank_bucket(measures: Sequence[str]) -> dict[str, Any]:
    return {"rows": 0, "credits": 0.0, "users": set(), "measures": {m: 0.0 for m in measures}}


def _finish(bucket: dict[str, Any]) -> dict[str, Any]:
    return {
        "rows": bucket["rows"],
        "credits": round(bucket["credits"], 6),
        "unique_users": len(bucket["users"]),
        "measures": {k: round(v, 6) for k, v in bucket["measures"].items()},
    }


def aggregate(
    rows: Sequence[Row],
    schema: Schema,
    *,
    group_by: Sequence[str] | None = None,
    filters: Mapping[str, Any] | None = None,
    fallback_date: str | None = None,
) -> dict[str, Any]:
    """Roll rows up per day, optionally split by one or more dimensions.

    ``fallback_date`` is used for rows with no usable date value, which is how
    per-day fan-out results (one export per day) get attributed correctly.
    """
    group_by = [g for g in (group_by or []) if g in schema.headers]
    filtered = apply_filters(rows, filters)

    per_day: dict[str, dict[str, Any]] = {}
    per_group: dict[tuple[str, ...], dict[str, Any]] = {}
    breakdown: dict[tuple[str, ...], dict[str, Any]] = {}
    totals = _blank_bucket(schema.measures)
    undated = 0

    for row in filtered:
        day_value = to_date(row.get(schema.date_column)) if schema.date_column else None
        if day_value is not None:
            day = day_value.isoformat()
        elif row.get("__date"):
            day = str(row["__date"])
        elif fallback_date:
            day = fallback_date
            undated += 1
        else:
            day = "unknown"
            undated += 1

        credits = to_number(row.get(schema.credit_column)) if schema.credit_column else None
        credits = credits or 0.0
        user = row.get(schema.user_column) if schema.user_column else None

        targets = [per_day.setdefault(day, _blank_bucket(schema.measures)), totals]
        if group_by:
            key = tuple(str(row.get(g, "") or "") for g in group_by)
            targets.append(per_group.setdefault(key, _blank_bucket(schema.measures)))
            targets.append(breakdown.setdefault((day, *key), _blank_bucket(schema.measures)))

        for bucket in targets:
            bucket["rows"] += 1
            bucket["credits"] += credits
            if user:
                bucket["users"].add(str(user))
            for measure in schema.measures:
                value = to_number(row.get(measure))
                if value is not None:
                    bucket["measures"][measure] += value

    days = [{"date": day, **_finish(bucket)} for day, bucket in sorted(per_day.items())]

    groups = [
        {"key": dict(zip(group_by, key)), **_finish(bucket)}
        for key, bucket in sorted(per_group.items(), key=lambda kv: -kv[1]["credits"])
    ]

    detail = [
        {"date": key[0], "key": dict(zip(group_by, key[1:])), **_finish(bucket)}
        for key, bucket in sorted(breakdown.items())
    ]

    result = {
        "schema": schema.as_dict(),
        "group_by": group_by,
        "days": days,
        "groups": groups,
        "detail": detail,
        "totals": _finish(totals),
        "row_count": len(filtered),
        "filtered_out": len(rows) - len(filtered),
        "undated_rows": undated,
    }
    log.info(
        "aggregated rows",
        step="aggregate",
        rows_in=len(rows),
        rows_kept=len(filtered),
        filtered_out=len(rows) - len(filtered),
        undated=undated,
        days=len(days),
        groups=len(groups),
        group_by=",".join(group_by) or None,
        credits=result["totals"].get("credits"),
    )
    return result


# --------------------------------------------------------------------------
# serialisation
# --------------------------------------------------------------------------


def days_to_csv(result: Mapping[str, Any]) -> str:
    """Per-day summary as CSV (with group columns when a group-by is active)."""
    group_by = list(result.get("group_by") or [])
    schema = result.get("schema") or {}
    credit_column = schema.get("credit_column")
    measures = [m for m in (schema.get("measures") or []) if m != credit_column]
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")

    header = ["date", *group_by, "credits", "rows", "unique_users", *measures]
    writer.writerow(header)

    source = result.get("detail") if group_by else result.get("days")
    for item in source or []:
        key = item.get("key") or {}
        writer.writerow(
            [
                item.get("date", ""),
                *[key.get(g, "") for g in group_by],
                item.get("credits", 0),
                item.get("rows", 0),
                item.get("unique_users", 0),
                *[(item.get("measures") or {}).get(m, 0) for m in measures],
            ]
        )
    return buffer.getvalue()


def rows_to_csv(rows: Sequence[Row], headers: Sequence[str]) -> str:
    """Raw rows as CSV."""
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer, fieldnames=list(headers), lineterminator="\n", extrasaction="ignore"
    )
    writer.writeheader()
    for row in rows:
        writer.writerow({k: row.get(k, "") for k in headers})
    return buffer.getvalue()


# --------------------------------------------------------------------------
# per-user view: licence roster LEFT JOIN usage
# --------------------------------------------------------------------------


# Three orthogonal facts about a person in the reported window, kept apart because
# collapsing them is what made the old single ``status`` unable to say things like
# "held a licence that is pending cancellation and consumed nothing".
#
# 1. seat_status  - what happened to the licence.
SEAT_STATUS_ACTIVE = "active"
SEAT_STATUS_PENDING_CANCELLATION = "pending_cancellation"
SEAT_STATUS_REVOKED = "revoked"
SEAT_STATUS_INACTIVE = "inactive"
SEAT_STATUS_NONE = "none"

SEAT_STATUSES = (
    SEAT_STATUS_ACTIVE,
    SEAT_STATUS_PENDING_CANCELLATION,
    SEAT_STATUS_REVOKED,
    SEAT_STATUS_INACTIVE,
    SEAT_STATUS_NONE,
)

# 2. user_status - did this person consume anything in the window.
USER_STATUS_ACTIVE = "active"
USER_STATUS_INACTIVE = "inactive"

USER_STATUSES = (USER_STATUS_ACTIVE, USER_STATUS_INACTIVE)

# 3. account_status - does the account still exist.
ACCOUNT_STATUS_ACTIVE = "active"
ACCOUNT_STATUS_DEPROVISIONED = "deprovisioned"
ACCOUNT_STATUS_UNKNOWN = "unknown"

ACCOUNT_STATUSES = (
    ACCOUNT_STATUS_ACTIVE,
    ACCOUNT_STATUS_DEPROVISIONED,
    ACCOUNT_STATUS_UNKNOWN,
)

# What supplied `user_revoked_date`. One column carries two different facts - the day the
# account went, and the day the seat did - so this names which, in the JSON only: the CSV keeps
# one date column, because a reader wanting the distinction wants the audit trail behind it too.
# A seat date is labelled with the audit action itself rather than this generic stand-in
# whenever the event named one.
REVOKED_DATE_ACCOUNT = "account_deprovision"
REVOKED_DATE_SEAT = "seat_revocation"
REVOKED_DATE_NONE = ""

# Where a licence came from: the organisation that was billed for the seat, or the
# enterprise team it was granted through. Empty when no source could say.
LICENSE_SOURCE_ORG = "organization"
LICENSE_SOURCE_TEAM = "enterprise_team"
LICENSE_SOURCE_UNKNOWN = ""

LICENSE_SOURCE_TYPES = (
    LICENSE_SOURCE_ORG,
    LICENSE_SOURCE_TEAM,
    LICENSE_SOURCE_UNKNOWN,
)

# How each kind of licence source is spelled in the single `assigned_by` column. The
# prefix is what keeps one column readable *and* machine-sortable: "acme-eng" and
# "Payments" say nothing on their own about which of the two things they name.
LICENSE_SOURCE_PREFIXES = {
    LICENSE_SOURCE_ORG: "org",
    LICENSE_SOURCE_TEAM: "ent_team",
}


def assigned_by(source: Any, source_type: Any) -> str:
    """One field naming what granted the licence: ``org:acme`` or ``ent_team:Payments``.

    Empty when no source could say, rather than a bare name that leaves a reader guessing
    which kind of thing it is. A person attributed to several enterprise teams gets each
    one prefixed - ``ent_team:a; ent_team:b`` - so every value in the field parses the
    same way.
    """
    prefix = LICENSE_SOURCE_PREFIXES.get(str(source_type or ""))
    text = str(source or "").strip()
    if not prefix or not text:
        return ""
    names = [name.strip() for name in text.split(";") if name.strip()]
    return "; ".join(f"{prefix}:{name}" for name in names)


def _blank_user(measures: Sequence[str]) -> dict[str, Any]:
    return {"rows": 0, "credits": 0.0, "days": set(), "measures": {m: 0.0 for m in measures}}


def _account_status(active: bool | None, *, seated: bool, audit_log_read: bool) -> str:
    """Account lifecycle, from the audit log's provision/deprovision events.

    Those events only fire when somebody is provisioned or deprovisioned, and the audit
    log is only queried back as far as ``AUDIT_LOOKBACK_DAYS``, so long-standing users
    generate no event at all. Holding a live Copilot seat is the standing evidence that
    fills the gap: the seats API resolved an assignee for them today, so the account
    exists. A positive deprovision event still wins - that pairing, a live seat billed to
    an account that has gone, is the whole point of reporting this.

    ``unknown`` is kept for anyone with neither kind of evidence, and for every user when
    the audit log could not be read at all. Reading it needs ``read:audit_log``, a
    different scope from the billing permission the rest of the tool runs on, and a silent
    ``active`` there would turn a missing scope into a claim that nobody has left.
    """
    if active is not None:
        return ACCOUNT_STATUS_ACTIVE if active else ACCOUNT_STATUS_DEPROVISIONED
    if seated and audit_log_read:
        return ACCOUNT_STATUS_ACTIVE
    return ACCOUNT_STATUS_UNKNOWN


def _seat_status(seat: Any | None, licensed: bool, *, seat_roster_read: bool) -> str:
    """What happened to the licence, as distinct from what the person did with it.

    ``revoked`` is deliberately not inferred from a licence-export day set that stops
    early: a partial export would be indistinguishable from a real revocation, and this
    tool warns rather than guesses. A licence that lapsed mid-window still shows up, as
    ``unlicensed_active_days``, wherever the person kept spending after it.
    """
    if seat is None:
        return SEAT_STATUS_NONE
    if not licensed:
        # In the roster, but the record covers no day of this window - a seat assigned
        # after it closed, or cancelled before it opened.
        return SEAT_STATUS_INACTIVE

    cancellation = to_date(getattr(seat, "pending_cancellation_date", None))
    if cancellation is not None:
        return (
            SEAT_STATUS_PENDING_CANCELLATION
            if cancellation > today_utc()
            else SEAT_STATUS_REVOKED
        )

    sources = list(getattr(seat, "sources", None) or [])
    if seat_roster_read and "copilot_seats" not in sources:
        # The live seat roster was read and this person is not on it, yet an export
        # evidenced their licence during the window: the seat has gone since.
        return SEAT_STATUS_REVOKED
    return SEAT_STATUS_ACTIVE


def _seat_licensed_day_set(seat: Any, start: date | None, end: date | None) -> set[str] | None:
    """The exact days a roster record proves a licence for, or ``None`` when unknowable.

    Prefers the days the licence export actually evidenced. Falls back to expanding the
    seat's own window, which is all we have for someone no export covered.
    """
    evidenced = getattr(seat, "licensed_day_set", None)
    if evidenced:
        return set(evidenced)
    if start is None or end is None:
        return None
    seat_start = to_date(getattr(seat, "seat_created_at", None)) or start
    seat_end = to_date(getattr(seat, "pending_cancellation_date", None)) or end
    first, last = max(start, seat_start), min(end, seat_end)
    days: set[str] = set()
    while first <= last:
        days.add(first.isoformat())
        first += timedelta(days=1)
    return days


def _revoked_date(
    account_status: str,
    deprovisioned_at: Any,
    seat_status: str,
    seat_revoked_at: Any,
    seat_revoked_origin: Any,
) -> tuple[str, str]:
    """When this person's access ended, and which piece of evidence said so.

    Two sources answer the same practical question - "when did this stop?" - from opposite
    ends. The account deprovision is the stronger one and always wins: it says the *person*
    went, which takes the licence with it. It is also rare. Most people simply have a seat
    taken away, generate no ``external_identity`` event at all, and so used to show a licence
    that was visibly gone with nothing to date it.

    The seat evidence fills exactly that gap, and only where the licence has actually ended:
    gating on ``revoked`` is what keeps the date honest, because a seat that was cancelled and
    later re-granted is back on the live roster and reads ``active``, so a stale removal date
    is dropped without needing to read the grant events to contradict it.

    The date is never invented. Both sources are bounded by ``AUDIT_LOOKBACK_DAYS``, so an
    ending older than the lookback still leaves the field blank beside a status that knows
    perfectly well the licence has gone.
    """
    # The account date is only read where the status agrees, so the two stay in lockstep: a
    # person the audit log deprovisioned and something later re-provisioned reads `active`,
    # and a stale date beside that would be read as a revocation that never stuck. An
    # unparseable one falls through rather than blocking the seat evidence behind it.
    if account_status == ACCOUNT_STATUS_DEPROVISIONED and deprovisioned_at:
        return str(deprovisioned_at), REVOKED_DATE_ACCOUNT
    if seat_status == SEAT_STATUS_REVOKED and seat_revoked_at:
        return str(seat_revoked_at), str(seat_revoked_origin or "") or REVOKED_DATE_SEAT
    return "", REVOKED_DATE_NONE


def user_report(
    rows: Sequence[Row],
    schema: Schema,
    roster: Any | None = None,
    *,
    filters: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Every licensed user with their credit usage, including the ones who used none.

    The usage report only emits rows for users who consumed credits, so a licence
    roster is the left side of this join. Report usernames are resolved through the
    identity ledger first, which is what reconnects a row whose username was rewritten
    to an opaque SCIM identifier when the account was removed.
    """
    filtered = apply_filters(rows, filters)
    ledger = getattr(roster, "ledger", None)
    seats: Mapping[str, Any] = getattr(roster, "seats", {}) or {}
    # Tells "not on the live seat roster" apart from "the live seat roster was never
    # read", which is the difference between a revoked seat and no evidence either way.
    roster_sources = list(getattr(roster, "sources", None) or [])
    seat_roster_read = "copilot_seats" in roster_sources
    audit_log_read = "audit_log" in roster_sources

    # Roster membership alone is not entitlement. A record only proves the person held a
    # licence *in this window* if it covers at least one day of it, and that is only a
    # question we can ask when the window itself parses.
    window_start = to_date(getattr(roster, "start_date", "") or "")
    window_end = to_date(getattr(roster, "end_date", "") or "")
    window_known = window_start is not None and window_end is not None

    usage: dict[str, dict[str, Any]] = {}
    logins_seen: dict[str, str] = {}
    out_of_window_rows = 0

    for row in filtered:
        raw_login = row.get(schema.user_column) if schema.user_column else None
        raw_login = "" if raw_login is None else str(raw_login).strip()
        if not raw_login:
            continue

        identity = ledger.resolve(raw_login) if ledger is not None else None
        key = identity.key if identity is not None else f"login:{raw_login.lower()}"
        logins_seen.setdefault(key, raw_login)

        bucket = usage.setdefault(key, _blank_user(schema.measures))
        bucket["rows"] += 1
        credits = to_number(row.get(schema.credit_column)) if schema.credit_column else None
        bucket["credits"] += credits or 0.0
        for measure in schema.measures:
            value = to_number(row.get(measure))
            if value is not None:
                bucket["measures"][measure] += value
        day = to_date(row.get(schema.date_column)) if schema.date_column else None
        if day is None and row.get("__date"):
            day = to_date(row.get("__date"))
        if day is None:
            continue
        if window_known and not (window_start <= day <= window_end):
            # Entitlement is clamped to the window, so activity has to be too, or a row
            # the export returned just outside the range lifts active_days above
            # licensed_days on its own. Counted rather than dropped silently.
            out_of_window_rows += 1
            continue
        bucket["days"].add(day.isoformat())

    entries: list[dict[str, Any]] = []

    def build(key: str, seat: Any | None) -> dict[str, Any]:
        bucket = usage.get(key)
        base: dict[str, Any] = (
            seat.as_dict()
            if seat is not None
            else {
                "login": logins_seen.get(key, key.split(":", 1)[-1]),
                "user_id": None,
                "display_name": logins_seen.get(key, key.split(":", 1)[-1]),
                "identity_key": key,
                "organizations": [],
                "license_org": "",
                "seat_assigning_team": "",
                "enterprise_teams": [],
                "license_source": "",
                "license_source_type": "",
                "license_source_origin": "",
                "plan_type": None,
                "seat_created_at": None,
                "pending_cancellation_date": None,
                "last_activity_at": None,
                "last_activity_editor": None,
                "seat_revoked_at": None,
                "seat_revoked_origin": "",
                "licensed_days": 0,
                "license_cost": 0.0,
                "sources": [],
            }
        )

        identity = ledger.resolve(key) if ledger is not None else None
        if identity is None and ledger is not None:
            identity = ledger.resolve(base.get("login"))
        if identity is not None:
            if identity.login:
                base["login"] = identity.login
            base["display_name"] = identity.display_name
            base["aliases"] = [a for a in identity.aliases if a != identity.login]
            base["saml_name_id"] = identity.saml_name_id
            base["scim_external_id"] = identity.scim_external_id
            base["emails"] = identity.emails
            base["account_active"] = identity.active
            base["user_revoked_date"] = identity.deprovisioned_at or ""
        else:
            base.setdefault("aliases", [])
            base.setdefault("saml_name_id", None)
            base.setdefault("scim_external_id", None)
            base.setdefault("emails", [])
            base.setdefault("account_active", None)
            base.setdefault("user_revoked_date", "")

        report_login = logins_seen.get(key)
        base["report_login"] = report_login
        base["identity_resolved"] = bool(
            report_login and report_login != base.get("login")
        )

        # The live seat roster reports the end of the *current* billing cycle, so for any
        # window that is not the current month the cancellation names a day beyond it.
        # Flagged rather than hidden: the seat really is scheduled to end, just not here.
        cancellation = to_date(base.get("pending_cancellation_date"))
        base["pending_cancellation_after_window"] = bool(
            cancellation is not None and window_end is not None and cancellation > window_end
        )

        licensed = seat is not None
        if licensed and window_known and not to_number(base.get("licensed_days")):
            # In the roster but covering none of the window: a seat that was assigned
            # after the window closed, or cancelled before it opened. Reporting it as a
            # licence holder is what inflates the licence count for a historical month.
            licensed = False
        credits = round(bucket["credits"], 6) if bucket else 0.0

        # Days with usage that the licence evidence does not cover. Real when a licence
        # was removed mid-window, or when the usage needed no seat at all - so it is
        # reported as its own number rather than left to look like bad arithmetic.
        usage_days: set[str] = set(bucket["days"]) if bucket else set()
        licensed_day_set = (
            _seat_licensed_day_set(seat, window_start, window_end) if seat is not None else set()
        )
        unlicensed_days = (
            sorted(usage_days - licensed_day_set) if licensed_day_set is not None else []
        )
        base.update(
            {
                "licensed": licensed,
                "credits": credits,
                "rows": bucket["rows"] if bucket else 0,
                "active_days": len(usage_days),
                "unlicensed_active_days": len(unlicensed_days),
                "measures": (
                    {k: round(v, 6) for k, v in bucket["measures"].items()}
                    if bucket
                    else {m: 0.0 for m in schema.measures}
                ),
            }
        )
        # Working evidence, not a reported column: at enterprise scale this is a list per
        # user per day and it has already been reduced to the numbers above.
        base.pop("licensed_day_set", None)
        seat_sources = list(getattr(seat, "sources", None) or [])
        base["seat_status"] = _seat_status(seat, licensed, seat_roster_read=seat_roster_read)
        base["user_status"] = USER_STATUS_ACTIVE if credits else USER_STATUS_INACTIVE
        base["account_status"] = _account_status(
            base.get("account_active"),
            seated="copilot_seats" in seat_sources,
            audit_log_read=audit_log_read,
        )
        base["user_revoked_date"], base["user_revoked_date_source"] = _revoked_date(
            base["account_status"],
            base.get("user_revoked_date"),
            base["seat_status"],
            base.get("seat_revoked_at"),
            base.get("seat_revoked_origin"),
        )
        base["assigned_by"] = assigned_by(
            base.get("license_source"), base.get("license_source_type")
        )
        return base

    for key, seat in seats.items():
        entry = build(key, seat)
        # A roster record that covered none of the window and consumed nothing in it is
        # not a fact about this window, so it is not a row in a report about this window.
        if entry["licensed"] or entry["rows"]:
            entries.append(entry)
    for key in usage:
        if key not in seats:
            entries.append(build(key, None))

    entries.sort(key=lambda item: (-item["credits"], str(item.get("display_name") or "").lower()))

    licensed_total = sum(1 for e in entries if e["licensed"])
    licensed_inactive = [
        e for e in entries if e["licensed"] and e["user_status"] == USER_STATUS_INACTIVE
    ]
    unlicensed_active = [
        e for e in entries if not e["licensed"] and e["user_status"] == USER_STATUS_ACTIVE
    ]
    # A live, billed seat belonging to an account that no longer exists. The sharpest
    # reclaim signal the tool can produce, and invisible while account state was an
    # unlabelled boolean nobody reported.
    licensed_deprovisioned = [
        e
        for e in entries
        if e["licensed"] and e["account_status"] == ACCOUNT_STATUS_DEPROVISIONED
    ]
    # Licensed people who were nonetheless active on a day their licence does not cover.
    # Worth separating from an absent licence, which is people with no licence at all.
    active_beyond_licence = [
        e for e in entries if e["licensed"] and e["unlicensed_active_days"]
    ]

    totals = {
        "users": len(entries),
        "licensed": licensed_total,
        "licensed_active": licensed_total - len(licensed_inactive),
        "licensed_inactive": len(licensed_inactive),
        "unlicensed_active": len(unlicensed_active),
        "licensed_deprovisioned": len(licensed_deprovisioned),
        "seat_status_counts": {
            value: sum(1 for e in entries if e["seat_status"] == value)
            for value in SEAT_STATUSES
        },
        "user_status_counts": {
            value: sum(1 for e in entries if e["user_status"] == value)
            for value in USER_STATUSES
        },
        "account_status_counts": {
            value: sum(1 for e in entries if e["account_status"] == value)
            for value in ACCOUNT_STATUSES
        },
        "identities_resolved": sum(1 for e in entries if e.get("identity_resolved")),
        "license_source_counts": {
            value: sum(1 for e in entries if (e.get("license_source_type") or "") == value)
            for value in LICENSE_SOURCE_TYPES
        },
        "credits": round(sum(e["credits"] for e in entries), 6),
        "users_active_beyond_licence": len(active_beyond_licence),
        "out_of_window_rows": out_of_window_rows,
    }

    warnings: list[str] = []
    if out_of_window_rows:
        warnings.append(
            f"{out_of_window_rows} usage row(s) fell outside the reported window and are "
            "not counted in active days. Entitlement is clamped to the window, so activity "
            "is too; the credits on those rows are still included."
        )
    if active_beyond_licence:
        warnings.append(
            f"{len(active_beyond_licence)} licensed user(s) were active on days their "
            "licence does not cover. That is real rather than an arithmetic error - a "
            "licence removed mid-window, or usage that needed no seat - and the per-user "
            "unlicensed_active_days column says how many days each."
        )
    if licensed_deprovisioned:
        warnings.append(
            f"{len(licensed_deprovisioned)} user(s) held a Copilot licence in this window "
            "while their account was deprovisioned. Check whether those seats are still "
            "being billed."
        )

    log.info(
        "per-user report built",
        step="user_report",
        rows_in=len(rows),
        rows_kept=len(filtered),
        seats=len(seats),
        **{k: v for k, v in totals.items() if not isinstance(v, dict)},
    )

    return {
        "users": entries,
        "roster": roster.summary() if roster is not None else None,
        "totals": totals,
        "warnings": warnings,
    }


USER_CSV_COLUMNS = (
    "display_name",
    "login",
    "user_id",
    "seat_status",
    "user_status",
    "account_status",
    "user_revoked_date",
    "licensed",
    "credits",
    "licensed_days",
    "active_days",
    "unlicensed_active_days",
    "rows",
    "organizations",
    "assigned_by",
    "plan_type",
    "seat_created_at",
    "pending_cancellation_date",
    "last_activity_at",
    "report_login",
    "aliases",
    "saml_name_id",
    "scim_external_id",
    "sources",
)


def format_pending_cancellation(user: Mapping[str, Any]) -> str:
    """The one cancellation cell, marked when the seat ends after the reported window.

    ``/copilot/billing/seats`` is a snapshot of today, and its pending cancellation is the
    end of the current billing cycle. Printing that bare against a past month reads as a
    licence that ended inside it, so the suffix says which window the date belongs to.
    """
    value = user.get("pending_cancellation_date")
    if value in (None, ""):
        return ""
    text = str(value)
    return f"{text} (after window)" if user.get("pending_cancellation_after_window") else text


def users_to_csv(result: Mapping[str, Any]) -> str:
    """The per-user roster join as CSV."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(USER_CSV_COLUMNS)
    for user in result.get("users") or []:
        cells = []
        for column in USER_CSV_COLUMNS:
            if column == "pending_cancellation_date":
                cells.append(format_pending_cancellation(user))
                continue
            value = user.get(column)
            cells.append("; ".join(str(v) for v in value) if isinstance(value, list) else value)
        writer.writerow(cells)
    return buffer.getvalue()
