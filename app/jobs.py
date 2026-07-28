"""In-memory job runner with a live progress event bus and disk persistence."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from . import aggregate as agg
from . import consolidate as consol
from .audit import AuditLog
from .config import (
    OUT_DIR,
    Settings,
    current_month,
    day_count,
    ensure_dirs,
    month_bounds,
    parse_month,
    validate_enterprise,
    validate_range,
)
from .engine import Cancelled, CollectResult, collect
from .scim import ScimUser
from .seats import SeatCollection

JOBS_DIR = OUT_DIR / "jobs"
MAX_LOG = 500


@dataclass
class Job:
    id: str
    params: dict[str, Any]
    status: str = "queued"
    phase: str = "queued"
    message: str = ""
    total: int = 0
    completed: int = 0
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    error: str | None = None
    warnings: list[str] = field(default_factory=list)
    exports: list[dict[str, Any]] = field(default_factory=list)
    mode_used: str | None = None
    rate_limit: dict[str, Any] = field(default_factory=dict)
    log: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=MAX_LOG))
    days: dict[str, str] = field(default_factory=dict)

    result: CollectResult | None = field(default=None, repr=False)
    schema: agg.Schema | None = field(default=None, repr=False)
    settings: Settings | None = field(default=None, repr=False)
    task: asyncio.Task | None = field(default=None, repr=False)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    subscribers: list[asyncio.Queue] = field(default_factory=list, repr=False)

    # -- progress ------------------------------------------------------

    @property
    def progress(self) -> float:
        if self.status in ("completed",):
            return 1.0
        if not self.total:
            return 0.05 if self.status == "running" else 0.0
        return min(1.0, self.completed / self.total)

    def snapshot(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "phase": self.phase,
            "message": self.message,
            "total": self.total,
            "completed": self.completed,
            "progress": round(self.progress, 4),
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed": round((self.finished_at or time.time()) - (self.started_at or self.created_at), 1),
            "error": self.error,
            "warnings": self.warnings,
            "exports": self.exports,
            "mode_used": self.mode_used,
            "rate_limit": self.rate_limit,
            "params": {k: v for k, v in self.params.items() if k != "token"},
            "days": self.days,
            "row_count": len(self.result.rows) if self.result else 0,
            "schema": self.schema.as_dict() if self.schema else None,
            "seats": self.result.seats.summary() if self.result else {},
            "scim": self.result.scim_summary if self.result else {},
            "audit": self.result.audit_summary if self.result else {},
            "log": list(self.log),
        }

    def publish(self, event: dict[str, Any]) -> None:
        for queue in list(self.subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass

    def add_log(self, level: str, text: str) -> None:
        entry = {"t": time.time(), "level": level, "text": text}
        self.log.append(entry)
        self.publish({"type": "log", **entry})


class JobStore:
    """Holds running and finished jobs for this process."""

    def __init__(self, max_jobs: int = 50) -> None:
        self.jobs: dict[str, Job] = {}
        self.order: deque[str] = deque()
        self.max_jobs = max_jobs

    def create(self, params: dict[str, Any]) -> Job:
        job = Job(id=uuid.uuid4().hex[:12], params=params)
        self.jobs[job.id] = job
        self.order.append(job.id)
        while len(self.order) > self.max_jobs:
            stale = self.order.popleft()
            self.jobs.pop(stale, None)
        return job

    def get(self, job_id: str) -> Job | None:
        job = self.jobs.get(job_id)
        if job is not None:
            return job
        return self._load(job_id)

    def list(self) -> list[dict[str, Any]]:
        return [self.jobs[j].snapshot() for j in reversed(self.order) if j in self.jobs]

    # -- persistence ---------------------------------------------------

    def _path(self, job_id: str):
        return JOBS_DIR / f"{job_id}.json"

    def save(self, job: Job) -> None:
        if job.result is None:
            return
        ensure_dirs()
        JOBS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            self._path(job.id).write_text(
                json.dumps(
                    {
                        "snapshot": job.snapshot(),
                        "headers": job.result.headers,
                        "rows": job.result.rows,
                        "seats": job.result.seats.as_dict(),
                        "scim_users": {
                            guid: user.as_dict()
                            for guid, user in job.result.scim_users.items()
                        },
                        "scim_summary": job.result.scim_summary,
                        "audit": job.result.audit.as_dict(),
                        "audit_summary": job.result.audit_summary,
                        "pricing": (job.settings or Settings.from_env()).pricing(),
                    }
                )
            )
        except OSError:
            pass

    def _load(self, job_id: str) -> Job | None:
        path = self._path(job_id)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return None
        snap = payload.get("snapshot", {})
        job = Job(id=job_id, params=snap.get("params", {}))
        job.status = snap.get("status", "completed")
        job.phase = snap.get("phase", "done")
        job.total = snap.get("total", 0)
        job.completed = snap.get("completed", 0)
        job.warnings = snap.get("warnings", [])
        job.exports = snap.get("exports", [])
        job.mode_used = snap.get("mode_used")
        job.days = snap.get("days", {})
        job.started_at = snap.get("started_at")
        job.finished_at = snap.get("finished_at")
        rows = payload.get("rows", [])
        headers = payload.get("headers", [])
        job.result = CollectResult(
            rows=rows,
            headers=headers,
            enterprise=job.params.get("enterprise", ""),
            start_date=job.params.get("start_date", ""),
            end_date=job.params.get("end_date", ""),
            mode_used=job.mode_used or "range",
            seats=SeatCollection.from_dict(payload.get("seats")),
            scim_users={
                guid: ScimUser.from_dict(data)
                for guid, data in (payload.get("scim_users") or {}).items()
                if isinstance(data, dict)
            },
            scim_summary=payload.get("scim_summary") or {},
            audit=AuditLog.from_dict(payload.get("audit")),
            audit_summary=payload.get("audit_summary") or {},
        )
        job.schema = agg.detect_schema(rows, headers)
        job.result.schema = job.schema
        job.settings = Settings.from_env().with_pricing(payload.get("pricing"))
        self.jobs[job_id] = job
        self.order.append(job_id)
        return job


STORE = JobStore()


# --------------------------------------------------------------------------
# running
# --------------------------------------------------------------------------


_PHASE_LABELS = {
    "starting": "Starting",
    "range_export": "Building range export",
    "per_day": "Requesting daily exports",
    "seats": "Fetching Copilot licences",
    "scim": "Resolving obfuscated logins",
    "audit": "Reading the audit log",
    "aggregating": "Aggregating",
}


def _make_emitter(job: Job):
    def emit(kind: str, payload: dict[str, Any]) -> None:
        payload = payload or {}
        label = payload.get("label") or payload.get("date") or ""
        if isinstance(payload.get("rate_limit"), dict):
            job.rate_limit = payload["rate_limit"]

        if kind == "phase":
            job.phase = payload.get("phase", job.phase)
            job.message = payload.get("message", _PHASE_LABELS.get(job.phase, job.phase))
            if payload.get("total") is not None:
                job.total = int(payload["total"])
            if payload.get("completed") is not None:
                job.completed = int(payload["completed"])
            if payload.get("message"):
                job.add_log("info", payload["message"])
        elif kind == "create":
            job.add_log("info", f"Creating export for {label}")
        elif kind == "created":
            job.add_log("info", f"Export {payload.get('report_id')} queued for {label}")
        elif kind == "reuse":
            job.add_log("info", f"Reusing completed export {payload.get('report_id')} for {label}")
        elif kind == "cache_hit":
            job.add_log("info", f"Cache hit for {label} ({payload.get('rows')} rows)")
        elif kind == "poll":
            job.message = f"Waiting on {label} ({payload.get('status')}, poll {payload.get('polls')})"
        elif kind == "download":
            job.add_log("info", f"Downloading {payload.get('files')} file(s) for {label}")
        elif kind == "downloaded":
            job.add_log("info", f"Parsed {payload.get('rows')} rows for {label}")
        elif kind == "empty":
            job.add_log("warn", f"No data files returned for {label}")
        elif kind == "fallback":
            job.add_log(
                "warn",
                f"Falling back to {payload.get('days')} daily exports: {payload.get('reason')}",
            )
        elif kind == "seats_done":
            job.add_log("info", f"Read {payload.get('seats')} Copilot licence assignment(s)")
        elif kind == "seats_error":
            job.add_log("warn", str(payload.get("message")))
        elif kind == "scim_progress":
            job.message = f"Resolving logins ({payload.get('completed')}/{payload.get('total')})"
        elif kind == "scim_done":
            job.add_log(
                "info",
                f"Resolved {payload.get('resolved')}/{payload.get('guids')} obfuscated login(s) "
                f"({payload.get('cache_hits')} from cache)",
            )
        elif kind == "scim_error":
            job.add_log("warn", str(payload.get("message")))
        elif kind == "audit_progress":
            job.message = f"Audit log: {payload.get('events')} event(s) from {payload.get('action')}"
        elif kind == "audit_done":
            job.add_log(
                "info",
                f"Audit log: {payload.get('events')} event(s), "
                f"{payload.get('suspended')} suspended and {payload.get('removed')} removed user(s), "
                f"{payload.get('logins_recovered')} username(s) recovered",
            )
        elif kind in ("audit_error", "audit_truncated"):
            job.add_log("warn", str(payload.get("message")))
        elif kind == "day_start":
            job.days[str(payload.get("date"))] = "running"
        elif kind == "day_done":
            job.days[str(payload.get("date"))] = "done"
            job.completed = int(payload.get("completed", job.completed))
        elif kind == "day_error":
            job.days[str(payload.get("date"))] = "error"
            job.completed = int(payload.get("completed", job.completed))
            job.add_log("error", f"{payload.get('date')}: {payload.get('error')}")
        elif kind == "rate_limit_pause":
            job.add_log(
                "warn",
                f"Rate limited - pausing {payload.get('seconds')}s ({payload.get('reason')})",
            )
        elif kind == "retry":
            job.add_log(
                "warn",
                f"Retry {payload.get('attempt')} in {payload.get('seconds')}s ({payload.get('reason')})",
            )

        job.publish({"type": "progress", **job.snapshot()})

    return emit


async def _run(job: Job, settings: Settings) -> None:
    job.status = "running"
    job.started_at = time.time()
    emit = _make_emitter(job)
    params = job.params

    try:
        result = await collect(
            settings,
            params["enterprise"],
            params["start_date"],
            params["end_date"],
            mode=params.get("mode", "auto"),
            emit=emit,
            cancel=job.cancel_event,
        )
        job.result = result
        job.schema = result.schema
        job.warnings = result.warnings
        job.exports = result.exports
        job.mode_used = result.mode_used
        job.status = "completed"
        job.phase = "done"
        job.completed = job.total or 1
        job.total = job.total or 1
        job.message = f"Done - {len(result.rows)} rows"
        job.add_log("info", job.message)
        STORE.save(job)
    except Cancelled:
        job.status = "cancelled"
        job.phase = "cancelled"
        job.message = "Cancelled"
        job.add_log("warn", "Job cancelled")
    except asyncio.CancelledError:
        job.status = "cancelled"
        job.phase = "cancelled"
        job.message = "Cancelled"
        job.add_log("warn", "Job cancelled")
        raise
    except Exception as exc:  # surfaced to the UI
        job.status = "failed"
        job.phase = "failed"
        job.error = str(exc)
        job.message = "Failed"
        job.add_log("error", str(exc))
    finally:
        job.finished_at = time.time()
        job.publish({"type": "progress", **job.snapshot()})
        job.publish({"type": "done", "status": job.status})


def start_job(settings: Settings, params: dict[str, Any]) -> Job:
    """Validate params, create the job and schedule it."""
    enterprise = validate_enterprise(params.get("enterprise", ""))
    # A billing month is the unit the dashboard reports in; explicit dates are
    # still honoured so saved jobs and scripted callers keep working.
    if params.get("start_date"):
        start_d, end_d = validate_range(params["start_date"], params.get("end_date"))
        month = parse_month(start_d)
    else:
        month = parse_month(params.get("month") or current_month())
        start_d, end_d = month_bounds(month)

    clean = {
        "enterprise": enterprise,
        "month": month,
        "start_date": start_d.isoformat(),
        "end_date": end_d.isoformat(),
        "mode": params.get("mode", "auto"),
        "days": day_count(start_d, end_d),
        "max_concurrency": settings.max_concurrency,
        "reuse_existing": settings.reuse_existing,
    }
    job = STORE.create(clean)
    job.settings = settings
    job.total = 1 if clean["mode"] != "per-day" else clean["days"]
    job.task = asyncio.create_task(_run(job, settings))
    return job


def cancel_job(job_id: str) -> bool:
    job = STORE.get(job_id)
    if job is None or job.status not in ("queued", "running"):
        return False
    job.cancel_event.set()
    return True


def result_for(job: Job, *, group_by=None, filters=None) -> dict[str, Any]:
    """Aggregate a finished job's rows with the requested view."""
    if job.result is None:
        return {"days": [], "groups": [], "detail": [], "totals": {}, "schema": {}}
    schema = job.schema or agg.detect_schema(job.result.rows, job.result.headers)
    fallback = job.params.get("start_date") if job.params.get("days") == 1 else None
    out = agg.aggregate(
        job.result.rows,
        schema,
        group_by=group_by,
        filters=filters,
        fallback_date=fallback,
    )
    out["mode_used"] = job.mode_used
    out["warnings"] = job.warnings
    out["enterprise"] = job.params.get("enterprise")
    out["start_date"] = job.params.get("start_date")
    out["end_date"] = job.params.get("end_date")
    out["values"] = agg.distinct_values(job.result.rows, schema.dimensions)
    return out


def consolidated_for(
    job: Job, *, filters=None, settings: Settings | None = None
) -> consol.ConsolidatedReport:
    """Build the per-user, per-billing-month table for a finished job."""
    if job.result is None:
        return consol.ConsolidatedReport()
    active = settings or job.settings or Settings.from_env()
    schema = job.schema or agg.detect_schema(job.result.rows, job.result.headers)
    report = consol.consolidate(
        job.result.rows,
        schema,
        active,
        seats=job.result.seats,
        scim_users=job.result.scim_users,
        audit=job.result.audit,
        start_date=job.params.get("start_date"),
        end_date=job.params.get("end_date"),
        filters=filters,
    )
    return report
