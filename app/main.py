"""FastAPI app: REST endpoints, SSE progress stream and the static UI."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import aggregate as agg
from . import consolidate as consol
from . import jobs as jobstore
from .config import ConfigError, Settings, ensure_dirs, today_utc
from .github_client import GitHubClient, GitHubError, check_token
from .ratelimit import RateLimiter
from .reports import list_exports

STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_dirs()
    yield


app = FastAPI(title="AI Credit Usage Reports", version="1.0.0", lifespan=lifespan)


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
        fetch_seats=payload.get("fetch_seats"),
        resolve_guids=payload.get("resolve_guids"),
        default_aic_user_level=payload.get("default_aic_user_level"),
        aic_billing_dollar_assigned=payload.get("aic_billing_dollar_assigned"),
        copilot_cost_business=payload.get("copilot_cost_business"),
        copilot_cost_enterprise=payload.get("copilot_cost_enterprise"),
        credits_per_usd=payload.get("credits_per_usd"),
        currency=payload.get("currency"),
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
    fetch_seats: bool | None = None
    resolve_guids: bool | None = None
    default_aic_user_level: float | None = None
    aic_billing_dollar_assigned: float | None = None
    copilot_cost_business: float | None = None
    copilot_cost_enterprise: float | None = None
    credits_per_usd: float | None = None
    currency: str | None = None


@app.exception_handler(ConfigError)
async def _config_error(_: Request, exc: ConfigError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.exception_handler(GitHubError)
async def _github_error(_: Request, exc: GitHubError) -> JSONResponse:
    return JSONResponse(status_code=exc.status or 502, content={"detail": str(exc)})


# --------------------------------------------------------------------------
# meta
# --------------------------------------------------------------------------


@app.get("/api/health")
async def health() -> dict[str, Any]:
    settings = base_settings()
    info = settings.token_info()
    check = await check_token(settings) if settings.token else {"ok": False, "reason": info.message}
    return {
        "token_configured": bool(settings.token),
        "token": check,
        "token_type": info.as_dict(),
        "allow_unsupported_token": settings.allow_unsupported_token,
        "api_url": settings.api_url,
        "enterprise": settings.enterprise,
        "today": today_utc().isoformat(),
        "defaults": {
            "max_concurrency": settings.max_concurrency,
            "reuse_existing": settings.reuse_existing,
            "cache_enabled": settings.cache_enabled,
            "poll_timeout": settings.poll_timeout,
            "fetch_seats": settings.fetch_seats,
            "resolve_guids": settings.resolve_guids,
            "credits_per_usd": settings.credits_per_usd,
            "currency": settings.currency,
            "default_aic_user_level": settings.default_aic_user_level,
            "aic_billing_dollar_assigned": settings.aic_dollar_assigned,
            "copilot_cost_business": settings.copilot_cost_business,
            "copilot_cost_enterprise": settings.copilot_cost_enterprise,
        },
    }


@app.get("/api/token-check")
async def token_check(token: str | None = None) -> dict[str, Any]:
    """Classify a token locally — no network call, so it is safe to call on keystroke."""
    settings = merged_settings({"token": token})
    return {
        "configured": bool(settings.token),
        **settings.token_info().as_dict(),
        "allow_unsupported_token": settings.allow_unsupported_token,
    }


@app.get("/api/exports")
async def exports(
    enterprise: str,
    token: str | None = None,
    api_url: str | None = None,
) -> dict[str, Any]:
    settings = merged_settings({"token": token, "api_url": api_url})
    if not settings.token:
        raise HTTPException(status_code=400, detail="No GitHub token configured")
    settings.require_supported_token()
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
        # Reject classic/OAuth tokens up front so the user sees it in the form
        # rather than as a failed job.
        settings.require_supported_token()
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


@app.get("/api/jobs/{job_id}/consolidated")
async def consolidated(job_id: str, request: Request) -> dict[str, Any]:
    """Per-user, per-billing-month view joining usage, licences and SCIM identities."""
    job = _job_or_404(job_id)
    if job.result is None:
        raise HTTPException(status_code=409, detail=f"Job is {job.status}; no result yet")
    report = jobstore.consolidated_for(job, filters=_parse_filters(request))
    return {
        **report.as_dict(),
        "enterprise": job.params.get("enterprise"),
        "start_date": job.params.get("start_date"),
        "end_date": job.params.get("end_date"),
    }


@app.get("/api/jobs/{job_id}/download")
async def download(
    job_id: str,
    request: Request,
    fmt: str = Query(default="csv", alias="format"),
    group_by: str | None = None,
    raw: bool = False,
    view: str = Query(default="rollup", description="rollup | consolidated"),
):
    job = _job_or_404(job_id)
    if job.result is None:
        raise HTTPException(status_code=409, detail=f"Job is {job.status}; no result yet")

    groups = [g.strip() for g in (group_by or "").split(",") if g.strip()]
    filters = _parse_filters(request)
    stem = f"ai-credits-{job.params.get('enterprise')}-{job.params.get('start_date')}_{job.params.get('end_date')}"

    if view == "consolidated" or fmt == "consolidated":
        report = jobstore.consolidated_for(job, filters=filters)
        if fmt == "json":
            return JSONResponse(
                content=report.as_dict(),
                headers={"Content-Disposition": f'attachment; filename="{stem}-consolidated.json"'},
            )
        return _csv_response(consol.to_csv(report.rows), f"{stem}-consolidated.csv")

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
    from fastapi.responses import Response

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
