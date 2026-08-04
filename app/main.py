"""FastAPI app: REST endpoints, SSE progress stream and the static UI."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import aggregate as agg
from . import jobs as jobstore
from .config import ConfigError, Settings, ensure_dirs, today_utc
from .github_client import GitHubClient, GitHubError, check_token
from .logging_setup import (
    configure_logging,
    get_logger,
    job_log_path,
    log_files,
    log_path,
    read_job_log,
)
from .ratelimit import RateLimiter
from .reports import list_exports

STATIC_DIR = Path(__file__).parent / "static"

log = get_logger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_dirs()
    target = configure_logging()
    log.info(
        "service starting",
        step="startup",
        log_file=str(target) if target else "disabled",
        api_url=base_settings().api_url,
    )
    try:
        yield
    finally:
        log.info("service stopping", step="shutdown")


app = FastAPI(title="AI Credit Usage Reports", version="1.0.0", lifespan=lifespan)


@app.middleware("http")
async def _log_requests(request: Request, call_next):
    """One line per HTTP request, with its status and duration."""
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception as exc:
        log.exception(
            "request failed",
            step="http",
            method=request.method,
            path=request.url.path,
            error=f"{type(exc).__name__}: {exc}",
            ms=round((time.perf_counter() - started) * 1000, 1),
        )
        raise
    log.info(
        "request",
        step="http",
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        ms=round((time.perf_counter() - started) * 1000, 1),
    )
    return response


def base_settings() -> Settings:
    return Settings.from_env()


def merged_settings(payload: dict[str, Any] | None = None) -> Settings:
    payload = payload or {}
    return base_settings().merge(
        token=payload.get("token"),
        api_url=payload.get("api_url"),
        max_concurrency=payload.get("max_concurrency"),
        reuse_existing=payload.get("reuse_existing"),
        cache_enabled=payload.get("cache_enabled"),
        send_email=payload.get("send_email"),
        include_roster=payload.get("include_roster"),
        enterprise_teams=payload.get("enterprise_teams"),
        enterprise_teams_refresh=payload.get("refresh_enterprise_teams"),
    )


class JobRequest(BaseModel):
    enterprise: str = Field(..., description="Enterprise slug")
    start_date: str
    end_date: str | None = None
    mode: str = "auto"
    token: str | None = None
    api_url: str | None = None
    max_concurrency: int | None = None
    reuse_existing: bool | None = None
    cache_enabled: bool | None = None
    send_email: bool | None = None
    include_roster: bool | None = Field(
        default=None,
        description="Also build the Copilot licence roster so idle licence holders appear",
    )
    enterprise_teams: bool | None = Field(
        default=None,
        description="Use the local enterprise team list to say where a licence came from",
    )
    refresh_enterprise_teams: bool | None = Field(
        default=None,
        description="Re-read the enterprise team list from the API instead of the local copy",
    )


@app.exception_handler(ConfigError)
async def _config_error(_: Request, exc: ConfigError) -> JSONResponse:
    log.warning("invalid configuration", step="error", error=str(exc))
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(GitHubError)
async def _github_error(_: Request, exc: GitHubError) -> JSONResponse:
    log.error("GitHub API error", step="error", status=exc.status, error=str(exc), url=exc.url)
    return JSONResponse(status_code=exc.status or 502, content={"detail": str(exc)})


# --------------------------------------------------------------------------
# meta
# --------------------------------------------------------------------------


@app.get("/api/health")
async def health() -> dict[str, Any]:
    settings = base_settings()
    info = await check_token(settings) if settings.token else {"ok": False, "reason": "no token"}
    return {
        "token_configured": bool(settings.token),
        "token": info,
        "api_url": settings.api_url,
        "enterprise": settings.enterprise,
        "today": today_utc().isoformat(),
        "defaults": {
            "max_concurrency": settings.max_concurrency,
            "reuse_existing": settings.reuse_existing,
            "cache_enabled": settings.cache_enabled,
            "include_roster": settings.include_roster,
            "poll_timeout": settings.poll_timeout,
        },
        "log_file": str(log_path()),
    }


# --------------------------------------------------------------------------
# logs
# --------------------------------------------------------------------------


@app.get("/api/logs")
async def logs() -> dict[str, Any]:
    """The log files on disk, newest first."""
    return {"log_file": str(log_path()), "files": log_files()}


@app.get("/api/logs/tail")
async def logs_tail(lines: int = Query(default=200, ge=1, le=5000)) -> Response:
    """The tail of the shared application log, as plain text."""
    path = log_path()
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"No log file at {path}")
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not read {path}: {exc}") from exc
    return Response(content="\n".join(text.splitlines()[-lines:]), media_type="text/plain")


@app.get("/api/exports")
async def exports(
    enterprise: str,
    token: str | None = None,
    api_url: str | None = None,
) -> dict[str, Any]:
    settings = merged_settings({"token": token, "api_url": api_url})
    if not settings.token:
        raise HTTPException(status_code=400, detail="No GitHub token configured")
    limiter = RateLimiter(
        max_concurrency=1,
        request_min_interval=settings.request_min_interval,
        create_min_interval=settings.create_min_interval,
        rate_limit_floor=settings.rate_limit_floor,
        max_retries=settings.max_retries,
    )
    async with GitHubClient(settings, limiter) as client:
        items = await list_exports(client, enterprise)
    return {"usage_report_exports": items}


# --------------------------------------------------------------------------
# jobs
# --------------------------------------------------------------------------


@app.post("/api/jobs")
async def create_job(request: JobRequest) -> dict[str, Any]:
    settings = merged_settings(request.model_dump())
    if not settings.token:
        raise HTTPException(
            status_code=400,
            detail="No GitHub token. Set GITHUB_TOKEN in .env or paste one in the token field.",
        )
    try:
        job = jobstore.start_job(settings, request.model_dump())
    except ConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return job.snapshot()


@app.get("/api/jobs")
async def list_jobs() -> dict[str, Any]:
    return {"jobs": jobstore.STORE.list()}


def _job_or_404(job_id: str) -> jobstore.Job:
    job = jobstore.STORE.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Unknown job {job_id}")
    return job


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str) -> dict[str, Any]:
    return _job_or_404(job_id).snapshot()


@app.post("/api/jobs/{job_id}/cancel")
async def cancel(job_id: str) -> dict[str, Any]:
    _job_or_404(job_id)
    return {"cancelled": jobstore.cancel_job(job_id)}


@app.get("/api/jobs/{job_id}/log")
async def job_log(
    job_id: str,
    lines: int | None = Query(default=None, ge=1, le=100000),
    download: bool = False,
) -> Response:
    """The detailed step log for one job, as plain text."""
    _job_or_404(job_id)
    text = read_job_log(job_id, limit=lines)
    if not text:
        raise HTTPException(
            status_code=404,
            detail=f"No log file for job {job_id} (looked in {job_log_path(job_id)})",
        )
    headers = (
        {"Content-Disposition": f'attachment; filename="job-{job_id}.log"'} if download else {}
    )
    return Response(content=text, media_type="text/plain", headers=headers)


@app.get("/api/jobs/{job_id}/events")
async def events(job_id: str, request: Request) -> StreamingResponse:
    job = _job_or_404(job_id)
    queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
    job.subscribers.append(queue)

    async def stream():
        try:
            yield _sse({"type": "progress", **job.snapshot()})
            if job.status in ("completed", "failed", "cancelled"):
                yield _sse({"type": "done", "status": job.status})
                return
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield _sse(event)
                if event.get("type") == "done":
                    break
        finally:
            if queue in job.subscribers:
                job.subscribers.remove(queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


def _sse(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, default=str)}\n\n"


def _parse_filters(request: Request) -> dict[str, str]:
    return {
        key[len("filter_") :]: value
        for key, value in request.query_params.items()
        if key.startswith("filter_") and value
    }


@app.get("/api/jobs/{job_id}/result")
async def result(
    job_id: str,
    request: Request,
    group_by: str | None = Query(default=None, description="Comma-separated dimension columns"),
) -> dict[str, Any]:
    job = _job_or_404(job_id)
    if job.result is None:
        raise HTTPException(status_code=409, detail=f"Job is {job.status}; no result yet")
    groups = [g.strip() for g in (group_by or "").split(",") if g.strip()]
    return jobstore.result_for(job, group_by=groups, filters=_parse_filters(request))


@app.get("/api/jobs/{job_id}/users")
async def users(
    job_id: str,
    request: Request,
    seat_status: str | None = Query(
        default=None,
        description="Filter by licence disposition: active, pending_cancellation, revoked, "
        "inactive, none (comma-separated)",
    ),
    user_status: str | None = Query(
        default=None,
        description="Filter by usage in the window: active, inactive (comma-separated)",
    ),
    account_status: str | None = Query(
        default=None,
        description="Filter by account state: active, deprovisioned, unknown (comma-separated)",
    ),
) -> dict[str, Any]:
    """The full licence roster joined onto usage, including zero-usage seat holders."""
    job = _job_or_404(job_id)
    if job.result is None:
        raise HTTPException(status_code=409, detail=f"Job is {job.status}; no result yet")
    payload = jobstore.users_for(job, filters=_parse_filters(request))
    for field, wanted in (
        ("seat_status", seat_status),
        ("user_status", user_status),
        ("account_status", account_status),
    ):
        if not wanted:
            continue
        values = {v.strip() for v in wanted.split(",") if v.strip()}
        payload["users"] = [u for u in payload["users"] if u.get(field) in values]
    return payload


@app.get("/api/jobs/{job_id}/download")
async def download(
    job_id: str,
    request: Request,
    fmt: str = Query(default="csv", alias="format"),
    group_by: str | None = None,
    raw: bool = False,
    view: str = Query(default="days", description="days | users"),
):
    job = _job_or_404(job_id)
    if job.result is None:
        raise HTTPException(status_code=409, detail=f"Job is {job.status}; no result yet")

    groups = [g.strip() for g in (group_by or "").split(",") if g.strip()]
    filters = _parse_filters(request)
    stem = f"ai-credits-{job.params.get('enterprise')}-{job.params.get('start_date')}_{job.params.get('end_date')}"

    if view == "users":
        payload = jobstore.users_for(job, filters=filters)
        if fmt == "json":
            return JSONResponse(
                content=payload,
                headers={"Content-Disposition": f'attachment; filename="{stem}-users.json"'},
            )
        return _csv_response(agg.users_to_csv(payload), f"{stem}-users.csv")

    if raw:
        rows = agg.apply_filters(job.result.rows, filters)
        if fmt == "json":
            return JSONResponse(
                content={"rows": rows, "headers": job.result.headers},
                headers={"Content-Disposition": f'attachment; filename="{stem}-raw.json"'},
            )
        body = agg.rows_to_csv(rows, job.result.headers)
        return _csv_response(body, f"{stem}-raw.csv")

    payload = jobstore.result_for(job, group_by=groups, filters=filters)
    if fmt == "json":
        return JSONResponse(
            content=payload,
            headers={"Content-Disposition": f'attachment; filename="{stem}.json"'},
        )
    return _csv_response(agg.days_to_csv(payload), f"{stem}.csv")


def _csv_response(body: str, filename: str):
    return Response(
        content=body,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
