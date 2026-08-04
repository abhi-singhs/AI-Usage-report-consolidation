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
from .config import OUT_DIR, Settings, day_count, ensure_dirs, validate_enterprise, validate_range
from .engine import Cancelled, CollectResult, collect
from .logging_setup import close_job_log, get_logger, job_log_path, job_logging
from .roster import Roster

JOBS_DIR = OUT_DIR / "jobs"
MAX_LOG = 500

log = get_logger(__name__)

# Activity-log levels as used by the UI, mapped onto the file logger.
_LOG_LEVELS = {
    "debug": log.debug,
    "info": log.info,
    "warn": log.warning,
    "warning": log.warning,
    "error": log.error,
}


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
    roster: dict[str, Any] | None = None
    log_path: str | None = None

    result: CollectResult | None = field(default=None, repr=False)
    schema: agg.Schema | None = field(default=None, repr=False)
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
            "roster": self.roster,
            "row_count": len(self.result.rows) if self.result else 0,
            "schema": self.schema.as_dict() if self.schema else None,
            "log": list(self.log),
            "log_file": self.log_path,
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
        _LOG_LEVELS.get(level, log.info)(text, step="activity")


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
            close_job_log(stale)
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
                        "roster_detail": (
                            job.result.roster.as_dict() if job.result.roster else None
                        ),
                    }
                )
            )
        except OSError as exc:
            log.error(
                "job result could not be persisted",
                step="job_save",
                job=job.id,
                path=str(self._path(job.id)),
                error=f"{type(exc).__name__}: {exc}",
            )
            return
        log.info(
            "job result persisted",
            step="job_save",
            job=job.id,
            path=str(self._path(job.id)),
            rows=len(job.result.rows),
        )

    def _load(self, job_id: str) -> Job | None:
        path = self._path(job_id)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            log.warning(
                "persisted job could not be read",
                step="job_load",
                job=job_id,
                path=str(path),
                error=f"{type(exc).__name__}: {exc}",
            )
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
        job.roster = snap.get("roster")
        job.log_path = snap.get("log_file") or str(job_log_path(job_id))
        job.started_at = snap.get("started_at")
        job.finished_at = snap.get("finished_at")
        rows = payload.get("rows", [])
        headers = payload.get("headers", [])
        roster_detail = payload.get("roster_detail")
        job.result = CollectResult(
            rows=rows,
            headers=headers,
            enterprise=job.params.get("enterprise", ""),
            start_date=job.params.get("start_date", ""),
            end_date=job.params.get("end_date", ""),
            mode_used=job.mode_used or "range",
            roster=Roster.from_dict(roster_detail) if roster_detail else None,
        )
        job.schema = agg.detect_schema(rows, headers)
        job.result.schema = job.schema
        self.jobs[job_id] = job
        self.order.append(job_id)
        log.info(
            "job restored from disk",
            step="job_load",
            job=job_id,
            rows=len(rows),
            status=job.status,
        )
        return job


STORE = JobStore()


# --------------------------------------------------------------------------
# running
# --------------------------------------------------------------------------


_PHASE_LABELS = {
    "starting": "Starting",
    "range_export": "Building range export",
    "per_day": "Requesting daily exports",
    "roster": "Building licence roster",
    "aggregating": "Aggregating",
}


def _make_emitter(job: Job):
    def emit(kind: str, payload: dict[str, Any]) -> None:
        payload = payload or {}
        label = payload.get("label") or payload.get("date") or ""
        if isinstance(payload.get("rate_limit"), dict):
            job.rate_limit = payload["rate_limit"]

        # Every event reaches the log file, even the ones the UI does not render.
        log.debug(
            "event",
            step=f"event:{kind}",
            **{k: v for k, v in payload.items() if k not in ("rate_limit", "step")},
        )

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
        elif kind == "roster_source":
            source = payload.get("source")
            if payload.get("ok"):
                detail = ", ".join(
                    f"{k}={v}" for k, v in payload.items() if k not in ("source", "ok")
                )
                job.add_log("info", f"Roster source {source}: {detail or 'ok'}")
            else:
                job.add_log("warn", f"Roster source {source} unavailable: {payload.get('error')}")
        elif kind == "fallback":
            job.add_log(
                "warn",
                f"Falling back to {payload.get('days')} daily exports: {payload.get('reason')}",
            )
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

    with job_logging(job.id) as job_log:
        job.log_path = str(job_log) if job_log else None
        log.info(
            "job started",
            step="job_start",
            job=job.id,
            enterprise=params.get("enterprise"),
            start=params.get("start_date"),
            end=params.get("end_date"),
            mode=params.get("mode"),
            days=params.get("days"),
            include_roster=params.get("include_roster"),
            concurrency=params.get("max_concurrency"),
            log_file=job.log_path,
        )
        try:
            result = await collect(
                settings,
                params["enterprise"],
                params["start_date"],
                params["end_date"],
                mode=params.get("mode", "auto"),
                emit=emit,
                cancel=job.cancel_event,
                include_roster=params.get("include_roster"),
            )
            job.result = result
            job.schema = result.schema
            job.warnings = result.warnings
            job.exports = result.exports
            job.mode_used = result.mode_used
            job.roster = result.roster.summary() if result.roster else None
            job.status = "completed"
            job.phase = "done"
            job.completed = job.total or 1
            job.total = job.total or 1
            job.message = f"Done - {len(result.rows)} rows"
            job.add_log("info", job.message)
            if result.roster is not None:
                job.add_log(
                    "info",
                    f"Licence roster: {len(result.roster.seats)} seat(s) from "
                    f"{', '.join(result.roster.sources) or 'no source'}",
                )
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
            log.exception("job raised", step="job_error", job=job.id, error=str(exc))
        finally:
            job.finished_at = time.time()
            log.info(
                "job finished",
                step="job_done",
                job=job.id,
                status=job.status,
                rows=len(job.result.rows) if job.result else 0,
                exports=len(job.exports),
                warnings=len(job.warnings),
                seconds=round(job.finished_at - (job.started_at or job.finished_at), 2),
            )
            job.publish({"type": "progress", **job.snapshot()})
            job.publish({"type": "done", "status": job.status})


def start_job(settings: Settings, params: dict[str, Any]) -> Job:
    """Validate params, create the job and schedule it."""
    enterprise = validate_enterprise(params.get("enterprise", ""))
    start_d, end_d = validate_range(params.get("start_date", ""), params.get("end_date"))

    clean = {
        "enterprise": enterprise,
        "start_date": start_d.isoformat(),
        "end_date": end_d.isoformat(),
        "mode": params.get("mode", "auto"),
        "days": day_count(start_d, end_d),
        "max_concurrency": settings.max_concurrency,
        "reuse_existing": settings.reuse_existing,
        "include_roster": (
            settings.include_roster
            if params.get("include_roster") is None
            else bool(params["include_roster"])
        ),
    }
    job = STORE.create(clean)
    job.total = 1 if clean["mode"] != "per-day" else clean["days"]
    log.info("job queued", step="job_queued", job=job.id, **clean)
    job.task = asyncio.create_task(_run(job, settings))
    return job


def cancel_job(job_id: str) -> bool:
    job = STORE.get(job_id)
    if job is None or job.status not in ("queued", "running"):
        log.debug("cancel ignored", step="job_cancel", job=job_id, status=job.status if job else None)
        return False
    job.cancel_event.set()
    log.warning("cancel requested", step="job_cancel", job=job_id)
    return True


def users_for(job: Job, *, filters=None) -> dict[str, Any]:
    """Per-user licence roster joined onto usage for a finished job."""
    if job.result is None:
        return {"users": [], "roster": None, "totals": {}}
    schema = job.schema or agg.detect_schema(job.result.rows, job.result.headers)
    out = agg.user_report(job.result.rows, schema, job.result.roster, filters=filters)
    out["enterprise"] = job.params.get("enterprise")
    out["start_date"] = job.params.get("start_date")
    out["end_date"] = job.params.get("end_date")
    # Collection warnings and join warnings are different findings - "a roster source was
    # unavailable" versus "this user held a licence while their account was gone" - so the
    # run's are added to the report's rather than replacing them.
    seen = list(out.get("warnings") or [])
    out["warnings"] = seen + [w for w in job.warnings if w not in seen]
    return out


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
