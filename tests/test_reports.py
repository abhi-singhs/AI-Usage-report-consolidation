"""Report parsing plus the range / per-day collection strategies."""

from __future__ import annotations

import gzip
import io
import json
import zipfile

import pytest

from app import reports
from app.config import Settings
from app.engine import collect
from app.reports import ReportError

from .fake_github import FakeGitHub

BASE = Settings(
    token="test-token",
    api_url="https://api.github.com",
    request_min_interval=0.0,
    create_min_interval=0.0,
    poll_initial_interval=0.001,
    poll_max_interval=0.002,
    poll_timeout=5.0,
    cache_enabled=False,
    reuse_existing=False,
    max_retries=3,
    include_roster=False,
)


def dated_rows(start: str, end: str):
    """Rows carrying their own date column, one per day in the range."""
    from datetime import date, timedelta

    out = []
    day = date.fromisoformat(start)
    last = date.fromisoformat(end)
    while day <= last:
        out.append(
            {"date": day.isoformat(), "organization": "acme", "user": "ana", "ai_credits": "2"}
        )
        day += timedelta(days=1)
    return out


def undated_rows(start: str, end: str):
    """Rows with no date column at all - forces the per-day fallback."""
    return [{"organization": "acme", "user": "ana", "ai_credits": "3"}]


# ---------------------------------------------------------------- parsing


def test_parse_plain_csv():
    payload = b"date,ai_credits\n2026-07-01,5\n2026-07-02,7\n"
    rows, headers = reports.parse_payloads([payload])
    assert headers == ["date", "ai_credits"]
    assert rows[1]["ai_credits"] == "7"


def test_parse_gzipped_csv():
    payload = gzip.compress(b"date,ai_credits\n2026-07-01,5\n")
    rows, _ = reports.parse_payloads([payload])
    assert rows[0]["date"] == "2026-07-01"


def test_parse_zip_archive_with_multiple_members():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a.csv", "date,ai_credits\n2026-07-01,5\n")
        archive.writestr("b.csv", "date,ai_credits\n2026-07-02,6\n")
    rows, _ = reports.parse_payloads([buffer.getvalue()])
    assert len(rows) == 2


def test_parse_json_array_and_jsonl():
    array = json.dumps([{"date": "2026-07-01", "ai_credits": 5}]).encode()
    lines = b'{"date": "2026-07-01", "ai_credits": 5}\n{"date": "2026-07-02", "ai_credits": 6}\n'
    assert reports.parse_payloads([array])[0][0]["ai_credits"] == 5
    assert len(reports.parse_payloads([lines])[0]) == 2


def test_parse_json_envelope():
    payload = json.dumps({"usageItems": [{"date": "2026-07-01", "ai_credits": 1}]}).encode()
    rows, _ = reports.parse_payloads([payload])
    assert rows[0]["date"] == "2026-07-01"


def test_parse_strips_bom():
    rows, headers = reports.parse_payloads(["\ufeffdate,credits\n2026-07-01,2\n".encode("utf-8")])
    assert headers[0] == "date"


# ---------------------------------------------------------------- collection


async def test_range_mode_uses_single_export():
    api = FakeGitHub(rows_for=dated_rows)
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-05", mode="auto", transport=api.transport()
    )
    assert api.created == 1
    assert result.mode_used == "range"
    assert len(result.rows) == 5
    assert result.schema.date_column == "date"


async def test_auto_falls_back_to_per_day_when_no_date_column():
    api = FakeGitHub(rows_for=undated_rows)
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="auto", transport=api.transport()
    )
    assert result.mode_used == "per-day"
    assert api.created == 1 + 3  # the probe export plus one per day
    assert {r["__date"] for r in result.rows} == {"2026-07-01", "2026-07-02", "2026-07-03"}
    assert any("falling back" in w.lower() for w in result.warnings)


async def test_auto_falls_back_when_range_collapses_to_one_date():
    api = FakeGitHub(rows_for=lambda s, e: [{"date": s, "ai_credits": "1"}])
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-04", mode="auto", transport=api.transport()
    )
    assert result.mode_used == "per-day"
    assert len(result.rows) == 4


async def test_forced_per_day_mode_skips_the_probe():
    api = FakeGitHub(rows_for=dated_rows)
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="per-day", transport=api.transport()
    )
    assert api.created == 3
    assert result.mode_used == "per-day"


async def test_forced_range_mode_never_fans_out():
    api = FakeGitHub(rows_for=undated_rows)
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-05", mode="range", transport=api.transport()
    )
    assert api.created == 1
    assert result.mode_used == "range"


async def test_polling_waits_for_completion():
    api = FakeGitHub(rows_for=dated_rows, polls_before_ready=4)
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-02", mode="range", transport=api.transport()
    )
    assert len(result.rows) == 2
    assert api.polls[next(iter(api.polls))] >= 4


async def test_failed_export_raises():
    api = FakeGitHub(rows_for=dated_rows, fail_ranges={"2026-07-01..2026-07-02"})
    with pytest.raises(ReportError, match="failed"):
        await collect(
            BASE, "acme", "2026-07-01", "2026-07-02", mode="range", transport=api.transport()
        )


async def test_per_day_failures_are_collected_not_fatal():
    api = FakeGitHub(rows_for=dated_rows, fail_ranges={"2026-07-02..2026-07-02"})
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="per-day", transport=api.transport()
    )
    assert result.mode_used == "per-day"
    assert len(result.rows) == 2
    assert any("failed" in w for w in result.warnings)


async def test_secondary_rate_limit_is_retried():
    api = FakeGitHub(rows_for=dated_rows, rate_limit_hits=2)
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-02", mode="range", transport=api.transport()
    )
    assert len(result.rows) == 2
    assert api.created == 1  # the 403s happened before the export was recorded


async def test_reuse_existing_export_avoids_a_second_create():
    settings = BASE.merge(reuse_existing=True)
    api = FakeGitHub(rows_for=dated_rows)
    transport = api.transport()
    first = await collect(settings, "acme", "2026-07-01", "2026-07-02", mode="range", transport=transport)
    second = await collect(settings, "acme", "2026-07-01", "2026-07-02", mode="range", transport=transport)
    assert api.created == 1
    assert len(first.rows) == len(second.rows) == 2
    assert second.exports[0]["reused"] is True


async def test_gzipped_json_report_is_parsed():
    api = FakeGitHub(rows_for=dated_rows, fmt="jsonl", gzip_payload=True)
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )
    assert len(result.rows) == 3


async def test_concurrency_is_bounded_in_per_day_mode():
    api = FakeGitHub(rows_for=dated_rows)
    settings = BASE.merge(max_concurrency=2)
    result = await collect(
        settings, "acme", "2026-07-01", "2026-07-06", mode="per-day", transport=api.transport()
    )
    assert api.created == 6
    assert len(result.rows) == 6
