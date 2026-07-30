"""Orchestrates collection of AI credit usage for a date range.

``auto`` mode asks for one export covering the whole range and aggregates it
locally. If the returned rows carry no usable per-row date - or collapse onto a
single date while the requested span is longer - it automatically falls back to
one export per day, fanned out through the shared rate limiter.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable

from . import aggregate as agg
from .config import Settings, date_range, day_count, validate_enterprise, validate_range
from .github_client import GitHubClient, GitHubError
from .logging_setup import get_logger
from .ratelimit import RateLimiter
from .reports import ExportResult, ReportError, fetch_export
from .roster import Roster, build_roster

EventFn = Callable[[str, dict[str, Any]], None]

MODES = ("auto", "range", "per-day")

log = get_logger(__name__)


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
    roster: Roster | None = None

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
            "roster": self.roster.summary() if self.roster else None,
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
    include_roster: bool | None = None,
) -> CollectResult:
    """Collect AI credit usage rows for the range, plus the licence roster."""
    slug = validate_enterprise(enterprise)
    start_d, end_d = validate_range(start, end)
    start_s, end_s = start_d.isoformat(), end_d.isoformat()
    span = day_count(start_d, end_d)
    mode = mode if mode in MODES else "auto"
    want_roster = settings.include_roster if include_roster is None else include_roster

    def notify(kind: str, payload: dict[str, Any] | None = None, **extra: Any) -> None:
        if emit:
            event = {**(payload or {}), **extra}
            if limiter is not None:
                event.setdefault("rate_limit", limiter.snapshot())
            emit(kind, event)

    def check_cancel() -> None:
        if cancel is not None and cancel.is_set():
            log.warning("run cancelled", step="cancel", enterprise=slug)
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
    log.info(
        "collection starting",
        step="collect_start",
        enterprise=slug,
        start=start_s,
        end=end_s,
        days=span,
        mode=mode,
        roster=want_roster,
        concurrency=settings.max_concurrency,
        api_url=settings.api_url,
        reuse_existing=settings.reuse_existing,
        cache_enabled=settings.cache_enabled,
    )
    collect_started = time.perf_counter()

    async with GitHubClient(
        settings, limiter, transport=transport, on_event=lambda k, p: notify(k, p)
    ) as client:

        async def finish() -> CollectResult:
            """Attach the licence roster, then hand the result back."""
            if want_roster:
                check_cancel()
                notify(
                    "phase",
                    phase="roster",
                    message="Building the Copilot licence roster",
                )
                try:
                    with log.timed("roster", enterprise=slug, range=f"{start_s}..{end_s}") as done:
                        result.roster = await build_roster(
                            client, slug, start_s, end_s, settings, emit=notify
                        )
                        done["seats"] = len(result.roster.seats)
                        done["sources"] = ",".join(result.roster.sources) or "none"
                except (ReportError, GitHubError) as exc:
                    result.warnings.append(f"Could not build the licence roster: {exc}")
                    log.error("licence roster unavailable", step="roster", error=str(exc))
                else:
                    result.warnings.extend(result.roster.warnings)
                    if not result.roster.seats:
                        result.warnings.append(
                            "No Copilot licences were found, so zero-usage licence holders "
                            "cannot be listed. Check the token has enterprise billing and "
                            "read:enterprise access."
                        )
                        log.warning("no Copilot licences found", step="roster", enterprise=slug)
            else:
                log.debug("roster skipped", step="roster", reason="disabled for this run")

            notify("phase", phase="aggregating", message="Aggregating per day")
            for warning in result.warnings:
                log.warning("run warning", step="warning", detail=warning)
            log.info(
                "collection finished",
                step="collect_done",
                enterprise=slug,
                mode_used=result.mode_used,
                rows=len(result.rows),
                columns=len(result.headers),
                exports=len(result.exports),
                warnings=len(result.warnings),
                seats=len(result.roster.seats) if result.roster else 0,
                ms=round((time.perf_counter() - collect_started) * 1000, 1),
                rate_limit_requests=limiter.state.requests,
                rate_limit_retries=limiter.state.retries,
            )
            return result

        if mode != "per-day":
            check_cancel()
            notify(
                "phase",
                phase="range_export",
                message="Requesting one export for the whole range",
                total=1,
                completed=0,
            )
            log.info(
                "requesting a single export for the whole range",
                step="range_export",
                enterprise=slug,
                range=f"{start_s}..{end_s}",
            )
            export = await fetch_export(
                client, slug, start_s, end_s, settings, emit=notify, label=f"{start_s}..{end_s}"
            )
            schema = agg.detect_schema(export.rows, export.headers)
            notify("phase", phase="range_export", total=1, completed=1)
            result.exports.append({"range": f"{start_s}..{end_s}", **export.meta()})
            log.info(
                "range export ready",
                step="range_export",
                rows=len(export.rows),
                columns=len(export.headers),
                report_id=export.report_id,
                cached=export.cached,
                reused=export.reused,
                date_column=schema.date_column,
                credit_column=schema.credit_column,
                user_column=schema.user_column,
            )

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
                return await finish()

            result.warnings.append(f"Falling back to per-day exports because {reason}.")
            notify("fallback", reason=reason, days=span)
            log.warning("falling back to per-day exports", step="fallback", reason=reason, days=span)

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
        log.info(
            "per-day fan-out starting",
            step="per_day",
            days=len(days),
            concurrency=settings.max_concurrency,
        )
        fan_out_started = time.perf_counter()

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
                log.debug("day export starting", step="day", date=day_s)
                try:
                    export = await fetch_export(
                        client, slug, day_s, day_s, settings, emit=notify, label=day_s
                    )
                except (ReportError, GitHubError) as exc:
                    async with lock:
                        completed += 1
                        failures.append(f"{day_s}: {exc}")
                    notify("day_error", date=day_s, error=str(exc), completed=completed)
                    log.error(
                        "day export failed",
                        step="day",
                        date=day_s,
                        completed=completed,
                        total=len(days),
                        error=str(exc),
                    )
                    return
            async with lock:
                completed += 1
                per_day[day_s] = export
            notify("day_done", date=day_s, rows=len(export.rows), completed=completed)
            log.info(
                "day export done",
                step="day",
                date=day_s,
                rows=len(export.rows),
                completed=completed,
                total=len(days),
            )

        await asyncio.gather(*(one_day(day) for day in days))
        check_cancel()
        log.info(
            "per-day fan-out finished",
            step="per_day",
            days=len(days),
            succeeded=len(per_day),
            failed=len(failures),
            ms=round((time.perf_counter() - fan_out_started) * 1000, 1),
        )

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
        log.info(
            "per-day rows merged",
            step="merge",
            rows=len(rows),
            columns=len(headers),
            days=len(per_day),
        )
        return await finish()
