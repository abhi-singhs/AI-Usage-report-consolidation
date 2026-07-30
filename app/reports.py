"""Create, poll, download and parse GitHub usage report exports."""

from __future__ import annotations

import asyncio
import csv
import gzip
import hashlib
import io
import json
import time
import zipfile
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Iterable

from .config import CACHE_DIR, REPORT_TYPE, Settings, ensure_dirs
from .github_client import GitHubClient, GitHubError
from .logging_setup import get_logger

Row = dict[str, Any]
EventFn = Callable[[str, dict[str, Any]], None]

log = get_logger(__name__)


class ReportError(RuntimeError):
    """A usage report export failed or timed out."""


@dataclass
class ExportResult:
    """Rows from one export, plus how we got them."""

    rows: list[Row] = field(default_factory=list)
    headers: list[str] = field(default_factory=list)
    report_id: str | None = None
    reused: bool = False
    cached: bool = False
    start_date: str | None = None
    end_date: str | None = None
    files: int = 0
    report_type: str = REPORT_TYPE

    def meta(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "report_type": self.report_type,
            "reused": self.reused,
            "cached": self.cached,
            "rows": len(self.rows),
            "files": self.files,
            "start_date": self.start_date,
            "end_date": self.end_date,
        }


# --------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------


def _decompress(payload: bytes) -> list[bytes]:
    """Unwrap gzip / zip containers, returning one blob per contained file."""
    if payload[:2] == b"\x1f\x8b":
        return [gzip.decompress(payload)]
    if payload[:4] == b"PK\x03\x04":
        blobs: list[bytes] = []
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            for name in archive.namelist():
                if name.endswith("/"):
                    continue
                blobs.append(archive.read(name))
        return blobs
    return [payload]


def _normalise_key(key: str) -> str:
    return str(key).strip().lstrip("\ufeff")


def _parse_blob(blob: bytes) -> list[Row]:
    """Parse a single report file as JSON, JSON lines or CSV."""
    text = blob.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return []

    if text[0] in "[{":
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            rows: list[Row] = []
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    rows.append({_normalise_key(k): v for k, v in item.items()})
            if rows:
                return rows
        else:
            return _rows_from_json(data)

    reader = csv.DictReader(io.StringIO(text))
    parsed: list[Row] = []
    for record in reader:
        parsed.append(
            {
                _normalise_key(k): v
                for k, v in record.items()
                if k is not None and _normalise_key(k) != ""
            }
        )
    return parsed


def _rows_from_json(data: Any) -> list[Row]:
    if isinstance(data, list):
        return [{_normalise_key(k): v for k, v in item.items()} for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("usageItems", "usage_items", "items", "data", "rows", "records", "usage"):
            value = data.get(key)
            if isinstance(value, list):
                return _rows_from_json(value)
        return [{_normalise_key(k): v for k, v in data.items()}]
    return []


def parse_payloads(payloads: Iterable[bytes]) -> tuple[list[Row], list[str]]:
    """Parse downloaded artifacts into rows plus the ordered header union."""
    rows: list[Row] = []
    headers: list[str] = []
    seen: set[str] = set()
    for index, payload in enumerate(payloads, start=1):
        blobs = _decompress(payload)
        before = len(rows)
        for blob in blobs:
            for row in _parse_blob(blob):
                rows.append(row)
                for key in row:
                    if key not in seen:
                        seen.add(key)
                        headers.append(key)
        log.debug(
            "parsed artifact",
            step="parse_artifact",
            artifact=index,
            bytes=len(payload),
            files=len(blobs),
            rows=len(rows) - before,
        )
    log.debug("parsed all artifacts", step="parse", rows=len(rows), columns=len(headers))
    return rows, headers


# --------------------------------------------------------------------------
# cache
# --------------------------------------------------------------------------


def _cache_key(enterprise: str, start: str, end: str, api_url: str, report_type: str) -> str:
    digest = hashlib.sha256(
        f"{api_url}|{enterprise}|{report_type}|{start}|{end}".encode()
    ).hexdigest()
    return digest[:32]


def cache_read(
    enterprise: str,
    start: str,
    end: str,
    settings: Settings,
    report_type: str = REPORT_TYPE,
) -> ExportResult | None:
    if not settings.cache_enabled:
        log.debug("cache disabled", step="cache_read", range=f"{start}..{end}")
        return None
    path = CACHE_DIR / f"{_cache_key(enterprise, start, end, settings.api_url, report_type)}.json"
    if not path.exists():
        log.debug(
            "cache miss",
            step="cache_read",
            range=f"{start}..{end}",
            report_type=report_type,
            path=str(path),
        )
        return None
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        log.warning(
            "cache entry unreadable, ignoring",
            step="cache_read",
            path=str(path),
            error=f"{type(exc).__name__}: {exc}",
        )
        return None
    log.info(
        "cache hit",
        step="cache_read",
        range=f"{start}..{end}",
        report_type=report_type,
        rows=len(payload.get("rows", [])),
        path=str(path),
    )
    return ExportResult(
        rows=payload.get("rows", []),
        headers=payload.get("headers", []),
        report_id=payload.get("report_id"),
        cached=True,
        start_date=start,
        end_date=end,
        files=payload.get("files", 0),
        report_type=report_type,
    )


def cache_write(
    enterprise: str,
    start: str,
    end: str,
    settings: Settings,
    result: ExportResult,
    report_type: str = REPORT_TYPE,
) -> None:
    if not settings.cache_enabled:
        return
    ensure_dirs()
    path = CACHE_DIR / f"{_cache_key(enterprise, start, end, settings.api_url, report_type)}.json"
    try:
        path.write_text(
            json.dumps(
                {
                    "enterprise": enterprise,
                    "report_type": report_type,
                    "start_date": start,
                    "end_date": end,
                    "report_id": result.report_id,
                    "files": result.files,
                    "headers": result.headers,
                    "rows": result.rows,
                    "written_at": time.time(),
                }
            )
        )
    except OSError as exc:
        log.warning(
            "cache write failed",
            step="cache_write",
            path=str(path),
            error=f"{type(exc).__name__}: {exc}",
        )
        return
    log.debug(
        "cache written",
        step="cache_write",
        range=f"{start}..{end}",
        report_type=report_type,
        rows=len(result.rows),
        path=str(path),
    )


# --------------------------------------------------------------------------
# API operations
# --------------------------------------------------------------------------


def _reports_path(enterprise: str) -> str:
    return f"/enterprises/{enterprise}/settings/billing/reports"


async def list_exports(client: GitHubClient, enterprise: str) -> list[dict[str, Any]]:
    data = await client.get_json(_reports_path(enterprise))
    if isinstance(data, dict):
        items = data.get("usage_report_exports") or data.get("usageReportExports") or []
    elif isinstance(data, list):
        items = data
    else:
        items = []
    found = [item for item in items if isinstance(item, dict)]
    log.debug("listed exports", step="list_exports", enterprise=enterprise, exports=len(found))
    return found


async def find_reusable_export(
    client: GitHubClient,
    enterprise: str,
    start: str,
    end: str,
    report_type: str = REPORT_TYPE,
) -> dict[str, Any] | None:
    """Find an already-completed export covering exactly this type and range."""
    try:
        exports = await list_exports(client, enterprise)
    except GitHubError as exc:
        log.warning(
            "could not list exports to reuse",
            step="reuse_lookup",
            range=f"{start}..{end}",
            error=str(exc),
        )
        return None
    matches = [
        item
        for item in exports
        if item.get("report_type") == report_type
        and str(item.get("start_date")) == start
        and str(item.get("end_date")) == end
        and item.get("status") == "completed"
        and item.get("download_urls")
    ]
    matches.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    log.debug(
        "reuse lookup",
        step="reuse_lookup",
        range=f"{start}..{end}",
        report_type=report_type,
        candidates=len(matches),
        chosen=matches[0].get("id") if matches else None,
    )
    return matches[0] if matches else None


async def create_export(
    client: GitHubClient,
    enterprise: str,
    start: str,
    end: str,
    *,
    send_email: bool = False,
    report_type: str = REPORT_TYPE,
) -> dict[str, Any]:
    body = {
        "report_type": report_type,
        "start_date": start,
        "end_date": end,
        "send_email": bool(send_email),
    }
    log.info(
        "creating export",
        step="create_export",
        enterprise=enterprise,
        range=f"{start}..{end}",
        report_type=report_type,
        send_email=bool(send_email),
    )
    data = await client.post_json(_reports_path(enterprise), body)
    if not isinstance(data, dict) or not data.get("id"):
        log.error("create export returned no id", step="create_export", response=repr(data)[:200])
        raise ReportError(f"Unexpected create-export response: {data!r}")
    log.info(
        "export created",
        step="create_export",
        report_id=data.get("id"),
        status=data.get("status"),
        range=f"{start}..{end}",
    )
    return data


async def get_export(client: GitHubClient, enterprise: str, report_id: str) -> dict[str, Any]:
    data = await client.get_json(f"{_reports_path(enterprise)}/{report_id}")
    if not isinstance(data, dict):
        raise ReportError(f"Unexpected get-export response: {data!r}")
    return data


async def wait_for_export(
    client: GitHubClient,
    enterprise: str,
    report_id: str,
    settings: Settings,
    *,
    emit: EventFn | None = None,
    label: str = "",
) -> dict[str, Any]:
    """Poll an export until it completes, fails, or the timeout elapses."""
    interval = settings.poll_initial_interval
    deadline = time.monotonic() + settings.poll_timeout
    polls = 0
    started = time.monotonic()

    log.info(
        "waiting for export",
        step="poll_export",
        report_id=report_id,
        label=label or "range",
        timeout=settings.poll_timeout,
    )

    while True:
        data = await get_export(client, enterprise, report_id)
        status = data.get("status")
        polls += 1
        if emit:
            emit(
                "poll",
                {"report_id": report_id, "status": status, "polls": polls, "label": label},
            )
        log.debug(
            "export poll",
            step="poll_export",
            report_id=report_id,
            label=label or "range",
            status=status,
            poll=polls,
            waited=round(time.monotonic() - started, 1),
        )

        if status == "completed":
            log.info(
                "export completed",
                step="poll_export",
                report_id=report_id,
                label=label or "range",
                polls=polls,
                waited=round(time.monotonic() - started, 1),
                files=len(data.get("download_urls") or []),
            )
            return data
        if status == "failed":
            log.error(
                "export failed on GitHub's side",
                step="poll_export",
                report_id=report_id,
                label=label or "range",
                polls=polls,
            )
            raise ReportError(f"Export {report_id} ({label or 'range'}) failed on GitHub's side")
        if time.monotonic() >= deadline:
            log.error(
                "export timed out",
                step="poll_export",
                report_id=report_id,
                label=label or "range",
                status=status,
                polls=polls,
                timeout=settings.poll_timeout,
            )
            raise ReportError(
                f"Export {report_id} ({label or 'range'}) still {status} after "
                f"{int(settings.poll_timeout)}s; try a shorter range"
            )

        await asyncio.sleep(min(interval, max(0.0, deadline - time.monotonic())))
        interval = min(interval * 1.5, settings.poll_max_interval)


async def fetch_export(
    client: GitHubClient,
    enterprise: str,
    start: str,
    end: str,
    settings: Settings,
    *,
    emit: EventFn | None = None,
    label: str = "",
    report_type: str = REPORT_TYPE,
) -> ExportResult:
    """Get rows for one date range: cache -> reuse -> create -> poll -> download."""

    def notify(kind: str, **payload: Any) -> None:
        if emit:
            emit(
                kind,
                {"label": label or f"{start}..{end}", "report_type": report_type, **payload},
            )

    tag = label or f"{start}..{end}"

    with log.timed(
        "fetch_export",
        label=tag,
        enterprise=enterprise,
        range=f"{start}..{end}",
        report_type=report_type,
    ) as done:
        cached = cache_read(enterprise, start, end, settings, report_type)
        if cached is not None:
            notify("cache_hit", rows=len(cached.rows))
            done["source"] = "cache"
            done["rows"] = len(cached.rows)
            return cached

        export: dict[str, Any] | None = None
        reused = False

        if settings.reuse_existing:
            export = await find_reusable_export(client, enterprise, start, end, report_type)
            if export:
                reused = True
                notify("reuse", report_id=export.get("id"))
                log.info(
                    "reusing an existing export",
                    step="reuse_export",
                    label=tag,
                    report_id=export.get("id"),
                )

        if export is None:
            notify("create")
            export = await create_export(
                client,
                enterprise,
                start,
                end,
                send_email=settings.send_email,
                report_type=report_type,
            )
            notify("created", report_id=export.get("id"))

        report_id = str(export.get("id"))
        if export.get("status") != "completed" or not export.get("download_urls"):
            export = await wait_for_export(
                client, enterprise, report_id, settings, emit=emit, label=label
            )

        urls = [u for u in (export.get("download_urls") or []) if u]
        if not urls:
            notify("empty", report_id=report_id)
            log.warning(
                "export returned no data files",
                step="download_export",
                label=tag,
                report_id=report_id,
            )
            result = ExportResult(
                report_id=report_id,
                reused=reused,
                start_date=start,
                end_date=end,
                report_type=report_type,
            )
            cache_write(enterprise, start, end, settings, result, report_type)
            done["source"] = "empty"
            done["rows"] = 0
            return result

        notify("download", files=len(urls))
        log.info(
            "downloading export artifacts",
            step="download_export",
            label=tag,
            report_id=report_id,
            files=len(urls),
        )
        payloads = [await client.download(url) for url in urls]
        rows, headers = parse_payloads(payloads)
        notify("downloaded", rows=len(rows), files=len(urls))
        log.info(
            "export parsed",
            step="download_export",
            label=tag,
            report_id=report_id,
            files=len(urls),
            rows=len(rows),
            columns=len(headers),
        )

        result = ExportResult(
            rows=rows,
            headers=headers,
            report_id=report_id,
            reused=reused,
            start_date=start,
            end_date=end,
            files=len(urls),
            report_type=report_type,
        )
        cache_write(enterprise, start, end, settings, result, report_type)
        done["source"] = "reuse" if reused else "created"
        done["report_id"] = report_id
        done["rows"] = len(rows)
        return result


def iso(value: date | str) -> str:
    return value.isoformat() if isinstance(value, date) else str(value)
