"""Orchestrates collection of AI credit usage for a date range.

``auto`` mode asks for one export covering the whole range and aggregates it
locally. If the returned rows carry no usable per-row date - or collapse onto a
single date while the requested span is longer - it automatically falls back to
one export per day, fanned out through the shared rate limiter.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable

from . import aggregate as agg
from .audit import AuditLog, fetch_audit_log
from .config import Settings, date_range, day_count, validate_enterprise, validate_range
from .github_client import GitHubClient, GitHubError
from .ratelimit import RateLimiter
from .reports import ExportResult, ReportError, fetch_export
from .scim import ScimResolver, ScimUser, collect_guids
from .seats import SeatCollection, fetch_seats

EventFn = Callable[[str, dict[str, Any]], None]

MODES = ("auto", "range", "per-day")


class Cancelled(RuntimeError):
    """The job was cancelled by the user."""


@dataclass
class CollectResult:
    rows: list[agg.Row] = field(default_factory=list)
    headers: list[str] = field(default_factory=list)
    schema: agg.Schema = field(default_factory=agg.Schema)
    mode_used: str = "range"
    exports: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    enterprise: str = ""
    start_date: str = ""
    end_date: str = ""
    seats: SeatCollection = field(default_factory=SeatCollection)
    scim_users: dict[str, ScimUser] = field(default_factory=dict)
    scim_summary: dict[str, Any] = field(default_factory=dict)
    audit: AuditLog = field(default_factory=AuditLog)
    audit_summary: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {
            "enterprise": self.enterprise,
            "start_date": self.start_date,
            "end_date": self.end_date,
            "mode_used": self.mode_used,
            "rows": len(self.rows),
            "exports": self.exports,
            "warnings": self.warnings,
            "schema": self.schema.as_dict(),
            "seats": self.seats.summary(),
            "scim": self.scim_summary,
            "audit": self.audit_summary,
        }


def _needs_per_day(rows: list[agg.Row], schema: agg.Schema, span_days: int) -> str | None:
    """Return a reason to fall back to per-day requests, or ``None``."""
    if span_days <= 1 or not rows:
        return None
    if not schema.date_column:
        return "the export has no per-row date column"
    distinct = {d.isoformat() for d in (agg.to_date(r.get(schema.date_column)) for r in rows) if d}
    if len(distinct) <= 1:
        return f"the export only covers {len(distinct)} distinct date(s) across a {span_days}-day range"
    return None


async def _enrich(
    client: GitHubClient,
    settings: Settings,
    result: CollectResult,
    notify: Callable[..., None],
) -> None:
    """Add Copilot licence data, audit history and de-obfuscated GUID logins.

    All three sources are best-effort: a token that cannot read them degrades the
    consolidated export to blank columns plus a warning, never a failed job.
    """
    if settings.fetch_seats:
        notify("phase", phase="seats", message="Fetching Copilot licence assignments")
        result.seats = await fetch_seats(
            client,
            result.enterprise,
            on_page=lambda page, total: notify("seats_page", page=page, seats=total),
        )
        if result.seats.error:
            message = f"Copilot seat data unavailable: {result.seats.error}"
            result.warnings.append(message)
            notify("seats_error", message=message)
        else:
            notify("seats_done", seats=len(result.seats.seats))

    if settings.fetch_audit_log:
        since = settings.audit_since(result.start_date)
        notify(
            "phase",
            phase="audit",
            message="Reading enterprise audit log for suspended and removed users"
            + (f" since {since}" if since else ""),
        )
        result.audit = await fetch_audit_log(
            client,
            result.enterprise,
            since=since,
            max_pages=settings.audit_log_max_pages,
            on_progress=lambda action, total: notify(
                "audit_progress", action=action, events=total
            ),
        )
        result.audit_summary = result.audit.summary()
        if result.audit.error:
            message = (
                f"Enterprise audit log unavailable: {result.audit.error} "
                "The audit log API needs a classic PAT with the read:audit_log scope; "
                "suspension dates and recovered usernames will be blank."
            )
            result.warnings.append(message)
            notify("audit_error", message=message)
        else:
            if result.audit.truncated:
                message = (
                    "Audit log history was truncated at "
                    f"{settings.audit_log_max_pages} page(s) for "
                    f"{', '.join(result.audit.truncated)}; raise AUDIT_LOG_MAX_PAGES or "
                    "shorten AUDIT_LOG_LOOKBACK_DAYS for the full picture."
                )
                result.warnings.append(message)
                notify("audit_truncated", message=message)
            notify("audit_done", **result.audit_summary)

    if not settings.resolve_guids or not result.schema.user_column:
        return

    guids = collect_guids(row.get(result.schema.user_column) for row in result.rows)
    if not guids:
        return

    notify(
        "phase",
        phase="scim",
        message=f"Resolving {len(guids)} obfuscated login(s) via SCIM",
    )
    resolver = ScimResolver(settings=settings, enterprise=result.enterprise)
    done = 0

    def progress(_user: ScimUser) -> None:
        nonlocal done
        done += 1
        notify("scim_progress", completed=done, total=len(guids))

    result.scim_users = await resolver.resolve_all(client, guids, on_progress=progress)
    result.scim_summary = resolver.summary()

    if resolver.disabled_reason:
        message = (
            f"Could not resolve {len(guids)} obfuscated GUID login(s) via SCIM: "
            f"{resolver.disabled_reason} The enterprise SCIM API needs a classic PAT with the "
            "scim:enterprise (or admin:enterprise) scope."
        )
        result.warnings.append(message)
        notify("scim_error", message=message)
    else:
        notify("scim_done", **resolver.summary())


async def collect(
    settings: Settings,
    enterprise: str,
    start: str | date,
    end: str | date | None = None,
    *,
    mode: str = "auto",
    emit: EventFn | None = None,
    cancel: asyncio.Event | None = None,
    transport: Any | None = None,
) -> CollectResult:
    """Collect AI credit usage rows for the range."""
    slug = validate_enterprise(enterprise)
    start_d, end_d = validate_range(start, end)
    start_s, end_s = start_d.isoformat(), end_d.isoformat()
    span = day_count(start_d, end_d)
    mode = mode if mode in MODES else "auto"

    def notify(kind: str, payload: dict[str, Any] | None = None, **extra: Any) -> None:
        if emit:
            event = {**(payload or {}), **extra}
            if limiter is not None:
                event.setdefault("rate_limit", limiter.snapshot())
            emit(kind, event)

    def check_cancel() -> None:
        if cancel is not None and cancel.is_set():
            raise Cancelled("cancelled")

    limiter: RateLimiter | None = None
    limiter = RateLimiter(
        max_concurrency=settings.max_concurrency,
        request_min_interval=settings.request_min_interval,
        create_min_interval=settings.create_min_interval,
        rate_limit_floor=settings.rate_limit_floor,
        max_retries=settings.max_retries,
        on_event=lambda kind, payload: notify(kind, payload),
    )

    result = CollectResult(enterprise=slug, start_date=start_s, end_date=end_s)
    notify("phase", phase="starting", message=f"{slug}: {start_s} to {end_s} ({span} day(s))")

    async with GitHubClient(
        settings, limiter, transport=transport, on_event=lambda k, p: notify(k, p)
    ) as client:
        if mode != "per-day":
            check_cancel()
            notify(
                "phase",
                phase="range_export",
                message="Requesting one export for the whole range",
                total=1,
                completed=0,
            )
            export = await fetch_export(
                client, slug, start_s, end_s, settings, emit=notify, label=f"{start_s}..{end_s}"
            )
            schema = agg.detect_schema(export.rows, export.headers)
            notify("phase", phase="range_export", total=1, completed=1)
            result.exports.append({"range": f"{start_s}..{end_s}", **export.meta()})

            reason = _needs_per_day(export.rows, schema, span) if mode == "auto" else None
            if reason is None:
                if mode == "auto" and not export.rows and span > 1:
                    result.warnings.append(
                        "The export returned no rows for this range - there may be no AI credit "
                        "usage, or the enterprise slug may be wrong."
                    )
                result.rows = export.rows
                result.headers = export.headers
                result.schema = schema
                result.mode_used = "range"
                await _enrich(client, settings, result, notify)
                check_cancel()
                notify("phase", phase="aggregating", message="Aggregating per day")
                return result

            result.warnings.append(f"Falling back to per-day exports because {reason}.")
            notify("fallback", reason=reason, days=span)

        # -- per-day fan-out ------------------------------------------------
        days = list(date_range(start_d, end_d))
        notify(
            "phase",
            phase="per_day",
            message=f"Requesting {len(days)} daily exports "
            f"(concurrency {settings.max_concurrency})",
            total=len(days),
            completed=0,
        )

        completed = 0
        lock = asyncio.Lock()
        per_day: dict[str, ExportResult] = {}
        failures: list[str] = []

        async def one_day(day: date) -> None:
            nonlocal completed
            day_s = day.isoformat()
            check_cancel()
            async with limiter.slot():
                check_cancel()
                notify("day_start", date=day_s)
                try:
                    export = await fetch_export(
                        client, slug, day_s, day_s, settings, emit=notify, label=day_s
                    )
                except (ReportError, GitHubError) as exc:
                    async with lock:
                        completed += 1
                        failures.append(f"{day_s}: {exc}")
                    notify("day_error", date=day_s, error=str(exc), completed=completed)
                    return
            async with lock:
                completed += 1
                per_day[day_s] = export
            notify("day_done", date=day_s, rows=len(export.rows), completed=completed)

        await asyncio.gather(*(one_day(day) for day in days))
        check_cancel()

        rows: list[agg.Row] = []
        headers: list[str] = []
        seen: set[str] = set()
        for day_s in sorted(per_day):
            export = per_day[day_s]
            result.exports.append({"range": day_s, **export.meta()})
            for header in export.headers:
                if header not in seen:
                    seen.add(header)
                    headers.append(header)
            for row in export.rows:
                row = dict(row)
                row.setdefault("__date", day_s)
                rows.append(row)

        if failures:
            result.warnings.append(f"{len(failures)} day(s) failed: " + "; ".join(failures[:5]))

        result.rows = rows
        result.headers = headers
        result.schema = agg.detect_schema(rows, headers)
        result.mode_used = "per-day"
        await _enrich(client, settings, result, notify)
        check_cancel()
        notify("phase", phase="aggregating", message="Aggregating per day")
        return result
