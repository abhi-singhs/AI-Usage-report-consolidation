"""CLI argument handling and output rendering."""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from app import cli
from app.engine import collect as real_collect

from .fake_github import FakeGitHub


def dated_rows(start: str, end: str):
    out = []
    day = date.fromisoformat(start)
    last = date.fromisoformat(end)
    while day <= last:
        out.append(
            {
                "date": day.isoformat(),
                "organization": "acme" if day.day % 2 else "beta",
                "user": "ana",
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
    monkeypatch.setenv("INCLUDE_ROSTER", "false")
    monkeypatch.setenv("REQUEST_MIN_INTERVAL", "0")
    monkeypatch.setenv("CREATE_MIN_INTERVAL", "0")
    monkeypatch.setenv("POLL_INITIAL_INTERVAL", "0.01")
    api = FakeGitHub(rows_for=dated_rows)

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


# --------------------------------------------------------- licence roster


@pytest.fixture
def patched_roster(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("CACHE_ENABLED", "false")
    monkeypatch.setenv("REUSE_EXISTING", "false")
    monkeypatch.setenv("INCLUDE_ROSTER", "true")
    monkeypatch.setenv("LEDGER_ENABLED", "false")
    monkeypatch.setenv("REQUEST_MIN_INTERVAL", "0")
    monkeypatch.setenv("CREATE_MIN_INTERVAL", "0")
    monkeypatch.setenv("POLL_INITIAL_INTERVAL", "0.01")

    api = FakeGitHub(
        rows_for=dated_rows,
        license_rows_for=lambda _s, _e: [
            {
                "date": "2026-07-01",
                "product": "copilot",
                "sku": "copilot_business_seat",
                "unit_type": "user_month",
                "quantity": "1",
                "net_amount": "19",
                "username": login,
                "organization": "acme",
            }
            for login in ("ana", "bo")
        ],
    )

    async def wrapper(settings, enterprise, start, end=None, **kwargs):
        kwargs["transport"] = api.transport()
        return await real_collect(settings, enterprise, start, end, **kwargs)

    monkeypatch.setattr(cli, "collect", wrapper)
    return api


def test_users_table_shows_idle_licence_holders(patched_roster, capsys):
    assert cli.main([*BASE_ARGS, "--users"]) == 0
    out = capsys.readouterr().out
    assert "seat" in out and "usage" in out and "account" in out
    # ana used credits, bo held the same licence and used nothing.
    assert "inactive" in out
    assert "bo" in out


def test_users_table_says_where_each_licence_came_from(patched_roster, capsys):
    assert cli.main([*BASE_ARGS, "--users"]) == 0
    out = capsys.readouterr().out
    assert "licence from" in out


def test_the_enterprise_team_list_can_be_skipped(patched_roster, capsys):
    """--no-enterprise-teams must not cost a request to the teams API."""
    assert cli.main([*BASE_ARGS, "--users", "--no-enterprise-teams"]) == 0
    capsys.readouterr()
    assert not [url for _method, url in patched_roster.calls if "/teams" in url]


def test_users_status_filters(patched_roster, capsys):
    assert (
        cli.main([*BASE_ARGS, "--users", "--user-status", "inactive", "--format", "json"]) == 0
    )
    body = json.loads(capsys.readouterr().out)
    assert [u["login"] for u in body["users"]] == ["bo"]

    # The licence export evidenced both seats but neither is on the live seat roster,
    # so both licences have gone since the window.
    assert (
        cli.main([*BASE_ARGS, "--users", "--seat-status", "revoked", "--format", "json"]) == 0
    )
    body = json.loads(capsys.readouterr().out)
    assert sorted(u["login"] for u in body["users"]) == ["ana", "bo"]

    assert (
        cli.main(
            [*BASE_ARGS, "--users", "--account-status", "deprovisioned", "--format", "json"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["users"] == []


def test_users_csv_output(patched_roster, capsys):
    assert cli.main([*BASE_ARGS, "--users", "--format", "csv"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("display_name,login,user_id,seat_status,user_status,account_status")
    assert "license_source,license_source_type,license_source_origin" in out
    assert "ana" in out and "bo" in out


def test_no_roster_flag_skips_the_licence_export(patched_roster, capsys):
    assert cli.main([*BASE_ARGS, "--no-roster"]) == 0
    assert patched_roster.created == 1


# ---------------------------------------------------------------------- logs


def test_log_file_records_every_step(patched, tmp_path, capsys):
    target = tmp_path / "run.log"
    assert cli.main([*BASE_ARGS, "--log-file", str(target)]) == 0
    capsys.readouterr()

    text = target.read_text()
    assert "cli run starting" in text
    assert "creating export" in text
    assert "export parsed" in text
    assert "aggregated rows" in text
    assert "cli run finished" in text


def test_log_level_controls_verbosity(patched, tmp_path, capsys):
    target = tmp_path / "quiet.log"
    assert cli.main([*BASE_ARGS, "--log-file", str(target), "--log-level", "WARNING"]) == 0
    capsys.readouterr()
    # A clean run logs nothing at WARNING, so the file may not even be created.
    assert "cli run starting" not in (target.read_text() if target.exists() else "")


def test_no_log_file_writes_nothing(patched, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LOG_DIR", str(tmp_path / "logs"))
    assert cli.main([*BASE_ARGS, "--no-log-file"]) == 0
    capsys.readouterr()
    assert not (tmp_path / "logs" / "app.log").exists()


def test_the_token_is_never_written_to_the_log(patched, tmp_path, capsys):
    target = tmp_path / "secret.log"
    secret = "ghp_abcdefghijklmnopqrstuvwxyz012345"
    assert cli.main([*BASE_ARGS, "--log-file", str(target), "--token", secret]) == 0
    capsys.readouterr()
    assert secret not in target.read_text()
