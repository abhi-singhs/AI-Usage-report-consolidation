"""CLI argument handling and output rendering."""

from __future__ import annotations

import csv
import json
from datetime import date, timedelta

import pytest

from app import cli
from app import consolidate as consol
from app.engine import collect as real_collect

from .fake_github import FakeGitHub, scim_user, seat

CLI_GUID = "0f0e0d0c-0b0a-4908-8706-050403020100"


def dated_rows(start: str, end: str):
    out = []
    day = date.fromisoformat(start)
    last = date.fromisoformat(end)
    while day <= last:
        out.append(
            {
                "date": day.isoformat(),
                "organization": "acme" if day.day % 2 else "beta",
                "user": "ana" if day.day % 2 else CLI_GUID,
                "ai_credits": "2",
            }
        )
        day += timedelta(days=1)
    return out


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("CACHE_ENABLED", "false")
    monkeypatch.setenv("REUSE_EXISTING", "false")
    monkeypatch.setenv("REQUEST_MIN_INTERVAL", "0")
    monkeypatch.setenv("CREATE_MIN_INTERVAL", "0")
    monkeypatch.setenv("POLL_INITIAL_INTERVAL", "0.01")
    api = FakeGitHub(
        rows_for=dated_rows,
        seats=[seat("ana", 101, plan_type="business", team="platform")],
        scim_users={CLI_GUID: scim_user(CLI_GUID, "gone@corp.example", active=False)},
    )

    async def wrapper(settings, enterprise, start, end=None, **kwargs):
        kwargs["transport"] = api.transport()
        return await real_collect(settings, enterprise, start, end, **kwargs)

    monkeypatch.setattr(cli, "collect", wrapper)
    return api


BASE_ARGS = ["-e", "acme", "-s", "2026-07-01", "--end", "2026-07-04", "-q"]


def test_table_output(patched, capsys):
    assert cli.main(BASE_ARGS) == 0
    out = capsys.readouterr().out
    assert "2026-07-01" in out
    assert "TOTAL" in out
    assert "8.00" in out


def test_json_output(patched, capsys):
    assert cli.main([*BASE_ARGS, "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["days"]) == 4
    assert payload["totals"]["credits"] == 8.0
    assert payload["mode_used"] == "range"


def test_csv_output_to_file(patched, tmp_path, capsys):
    target = tmp_path / "nested" / "report.csv"
    assert cli.main([*BASE_ARGS, "--format", "csv", "--out", str(target)]) == 0
    text = target.read_text()
    assert text.splitlines()[0].startswith("date,credits,rows,unique_users")
    assert len(text.strip().splitlines()) == 5


def test_group_by_and_filter(patched, capsys):
    assert cli.main([*BASE_ARGS, "-g", "organization", "-f", "organization=beta", "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["group_by"] == ["organization"]
    assert {tuple(g["key"].values())[0] for g in payload["groups"]} == {"beta"}
    assert payload["totals"]["credits"] == 4.0


def test_raw_output(patched, capsys):
    assert cli.main([*BASE_ARGS, "--raw", "--format", "csv"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "date,organization,user,ai_credits"


def test_per_day_mode(patched, capsys):
    assert cli.main([*BASE_ARGS, "--mode", "per-day"]) == 0
    assert patched.created == 4


def test_consolidated_csv_output(patched, capsys):
    args = [
        *BASE_ARGS,
        "--consolidated",
        "--format",
        "csv",
    ]
    assert cli.main(args) == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == ",".join(consol.COLUMNS)

    rows = list(csv.DictReader(lines))
    by_login = {row["user_login"]: row for row in rows}
    # The removed user's GUID was resolved through SCIM.
    assert "gone@corp.example" in by_login
    assert by_login["gone@corp.example"]["user_status"] == "suspended"
    assert by_login["gone@corp.example"]["seat_status"] == "no_seat"
    assert by_login["ana"]["plan_type"] == "business"
    assert by_login["ana"]["gh_copilot_license_cost"] == "19.0"
    assert by_login["ana"]["billing_period"] == "2026-07"


def test_consolidated_json_output_carries_the_summary(patched, capsys):
    assert cli.main([*BASE_ARGS, "--consolidated", "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["columns"] == list(consol.COLUMNS)
    assert payload["periods"] == ["2026-07"]
    assert payload["resolved_guids"] == 1
    assert payload["row_count"] == len(payload["rows"])


def test_consolidated_table_output(patched, capsys):
    assert cli.main([*BASE_ARGS, "--consolidated"]) == 0
    out = capsys.readouterr().out
    assert "billing_period" in out
    assert "gone@corp.example" in out


def test_no_resolve_guids_leaves_the_guid_in_place(patched, capsys):
    args = [*BASE_ARGS, "--consolidated", "--format", "json", "--no-resolve-guids"]
    assert cli.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert patched.scim_lookups == []
    assert any(row["user_login"] == CLI_GUID for row in payload["rows"])


def test_no_seats_skips_the_licence_lookup(patched, capsys):
    args = [*BASE_ARGS, "--consolidated", "--format", "json", "--no-seats"]
    assert cli.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert patched.seat_pages == 0
    assert all(row["seat_status"] == "no_seat" for row in payload["rows"])


def test_pricing_overrides_apply(patched, capsys):
    args = [
        *BASE_ARGS,
        "--consolidated",
        "--format",
        "json",
        "--copilot-cost-business",
        "21",
        "--credits-per-usd",
        "50",
        "--currency",
        "eur",
    ]
    assert cli.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    ana = next(r for r in payload["rows"] if r["user_login"] == "ana")
    assert ana["gh_copilot_license_cost"] == 21.0
    assert ana["currency"] == "EUR"
    # 4 credits over the range at 50 credits to the unit.
    assert ana["aic_consumed"] == 4.0
    assert ana["aic_consumed_usd"] == 0.08


def test_missing_token_exits_2(patched, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "")
    monkeypatch.setenv("GH_TOKEN", "")
    assert cli.main(BASE_ARGS) == 2
    assert "no GitHub token" in capsys.readouterr().err


def test_invalid_date_exits_2(patched, capsys):
    assert cli.main(["-e", "acme", "-s", "07-2026-01"]) == 2
    assert "ISO date" in capsys.readouterr().err


def test_invalid_filter_exits_2(patched, capsys):
    assert cli.main([*BASE_ARGS, "-f", "organization"]) == 2
    assert "col=value" in capsys.readouterr().err


def test_progress_goes_to_stderr(patched, capsys):
    assert cli.main(["-e", "acme", "-s", "2026-07-01", "--end", "2026-07-02"]) == 0
    captured = capsys.readouterr()
    assert "[starting]" in captured.err
    assert "[starting]" not in captured.out


# --------------------------------------------------------------------------
# billing month selector
# --------------------------------------------------------------------------


def test_month_flag_covers_the_whole_month(patched, capsys):
    assert cli.main(["-e", "acme", "-m", "2026-06", "-q", "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["start_date"] == "2026-06-01"
    assert payload["end_date"] == "2026-06-30"


def test_month_is_the_unit_of_the_consolidated_export(patched, capsys):
    args = ["-e", "acme", "-m", "2026-06", "-q", "--consolidated", "--format", "json"]
    assert cli.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["periods"] == ["2026-06"]


def test_a_bad_month_exits_2(patched, capsys):
    assert cli.main(["-e", "acme", "-m", "june", "-q"]) == 2
    assert "YYYY-MM" in capsys.readouterr().err


def test_start_date_still_overrides_the_month(patched, capsys):
    args = ["-e", "acme", "-s", "2026-07-01", "--end", "2026-07-02", "-q", "--format", "json"]
    assert cli.main(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert (payload["start_date"], payload["end_date"]) == ("2026-07-01", "2026-07-02")
