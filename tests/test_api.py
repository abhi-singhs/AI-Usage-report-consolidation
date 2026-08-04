"""End-to-end coverage of the HTTP API and job runner."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app import jobs as jobstore
from app import main
from app.engine import collect as real_collect

from .fake_github import FakeGitHub


def dated_rows(start: str, end: str):
    from datetime import date, timedelta

    out = []
    day = date.fromisoformat(start)
    last = date.fromisoformat(end)
    while day <= last:
        out.append(
            {
                "date": day.isoformat(),
                "organization": "acme" if day.day % 2 else "beta",
                "user": "ana",
                "model": "gpt-5",
                "ai_credits": "2.5",
            }
        )
        day += timedelta(days=1)
    return out


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.github.com")
    monkeypatch.setenv("CACHE_ENABLED", "false")
    monkeypatch.setenv("REUSE_EXISTING", "false")
    monkeypatch.setenv("INCLUDE_ROSTER", "false")
    monkeypatch.setenv("REQUEST_MIN_INTERVAL", "0")
    monkeypatch.setenv("CREATE_MIN_INTERVAL", "0")
    monkeypatch.setenv("POLL_INITIAL_INTERVAL", "0.5")
    monkeypatch.setattr(jobstore, "JOBS_DIR", tmp_path / "jobs")

    api = FakeGitHub(rows_for=dated_rows)

    async def patched(settings, enterprise, start, end=None, **kwargs):
        kwargs["transport"] = api.transport()
        return await real_collect(settings, enterprise, start, end, **kwargs)

    monkeypatch.setattr(jobstore, "collect", patched)
    jobstore.STORE = jobstore.JobStore()

    with TestClient(main.app) as test_client:
        test_client.fake = api
        yield test_client


@pytest.fixture
def roster_client(monkeypatch, tmp_path):
    """A client whose enterprise has three Copilot licences but only one active user."""
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.github.com")
    monkeypatch.setenv("CACHE_ENABLED", "false")
    monkeypatch.setenv("REUSE_EXISTING", "false")
    monkeypatch.setenv("INCLUDE_ROSTER", "true")
    monkeypatch.setenv("LEDGER_ENABLED", "false")
    monkeypatch.setenv("REQUEST_MIN_INTERVAL", "0")
    monkeypatch.setenv("CREATE_MIN_INTERVAL", "0")
    monkeypatch.setenv("POLL_INITIAL_INTERVAL", "0.5")
    monkeypatch.setattr(jobstore, "JOBS_DIR", tmp_path / "jobs")

    def licences(_start, _end):
        return [
            {
                "date": "2026-07-01",
                "product": "copilot",
                "sku": "copilot_enterprise_seat",
                "unit_type": "user_month",
                "quantity": "1",
                "net_amount": "39",
                "username": login,
                "organization": "acme",
            }
            for login in ("ana", "bo", "cy")
        ]

    api = FakeGitHub(
        rows_for=dated_rows,
        license_rows_for=licences,
        seats=[
            {
                "assignee": {"login": login, "id": index, "node_id": f"U_{index}"},
                "organization": {"login": "acme", "id": 1},
                "plan_type": "enterprise",
                "created_at": "2026-06-01T00:00:00Z",
            }
            for index, login in enumerate(("ana", "bo", "cy"), start=1)
        ],
    )

    async def patched(settings, enterprise, start, end=None, **kwargs):
        kwargs["transport"] = api.transport()
        return await real_collect(settings, enterprise, start, end, **kwargs)

    monkeypatch.setattr(jobstore, "collect", patched)
    jobstore.STORE = jobstore.JobStore()

    with TestClient(main.app) as test_client:
        test_client.fake = api
        yield test_client


def wait_for(client, job_id, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        snap = client.get(f"/api/jobs/{job_id}").json()
        if snap["status"] in ("completed", "failed", "cancelled"):
            return snap
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish: {snap}")


def start(client, **overrides):
    body = {
        "enterprise": "acme",
        "start_date": "2026-07-01",
        "end_date": "2026-07-05",
        "mode": "range",
        **overrides,
    }
    response = client.post("/api/jobs", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_index_and_static_are_served(client):
    assert client.get("/").status_code == 200
    assert "AI Credit Usage" in client.get("/").text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/styles.css").status_code == 200


def test_health_reports_token_state(client):
    body = client.get("/api/health").json()
    assert body["token_configured"] is True
    assert body["api_url"] == "https://api.github.com"
    assert "today" in body


def test_job_lifecycle_and_result(client):
    job = start(client)
    snap = wait_for(client, job["id"])
    assert snap["status"] == "completed"
    assert snap["row_count"] == 5
    assert snap["progress"] == 1.0

    result = client.get(f"/api/jobs/{job['id']}/result").json()
    assert [d["date"] for d in result["days"]] == [
        "2026-07-01", "2026-07-02", "2026-07-03", "2026-07-04", "2026-07-05",
    ]
    assert result["totals"]["credits"] == 12.5
    assert result["schema"]["credit_column"] == "ai_credits"
    assert "organization" in result["values"]


def test_result_supports_group_by_and_filters(client):
    job = start(client)
    wait_for(client, job["id"])

    grouped = client.get(f"/api/jobs/{job['id']}/result?group_by=organization").json()
    assert grouped["group_by"] == ["organization"]
    assert {tuple(g["key"].values())[0] for g in grouped["groups"]} == {"acme", "beta"}

    filtered = client.get(f"/api/jobs/{job['id']}/result?filter_organization=beta").json()
    assert filtered["totals"]["credits"] == 5.0
    assert filtered["filtered_out"] == 3


def test_downloads_csv_and_json(client):
    job = start(client)
    wait_for(client, job["id"])

    csv_response = client.get(f"/api/jobs/{job['id']}/download?format=csv")
    assert csv_response.status_code == 200
    assert csv_response.headers["content-type"].startswith("text/csv")
    assert csv_response.text.splitlines()[0].startswith("date,credits,rows,unique_users")
    assert len(csv_response.text.strip().splitlines()) == 6

    raw = client.get(f"/api/jobs/{job['id']}/download?format=csv&raw=true")
    assert "organization" in raw.text.splitlines()[0]

    as_json = client.get(f"/api/jobs/{job['id']}/download?format=json").json()
    assert as_json["totals"]["rows"] == 5


def test_sse_stream_emits_progress_and_done(client):
    job = start(client)
    seen = []
    with client.stream("GET", f"/api/jobs/{job['id']}/events") as stream:
        for line in stream.iter_lines():
            if line.startswith("data: "):
                seen.append(line)
            if '"type": "done"' in line or '"type":"done"' in line:
                break
    assert seen
    assert any('"type": "progress"' in s or '"type":"progress"' in s for s in seen)


def test_per_day_mode_tracks_each_day(client):
    job = start(client, mode="per-day", start_date="2026-07-01", end_date="2026-07-03")
    snap = wait_for(client, job["id"])
    assert snap["status"] == "completed"
    assert snap["mode_used"] == "per-day"
    assert set(snap["days"]) == {"2026-07-01", "2026-07-02", "2026-07-03"}
    assert all(v == "done" for v in snap["days"].values())
    assert snap["total"] == 3 and snap["completed"] == 3


def test_bad_date_range_is_rejected(client):
    response = client.post(
        "/api/jobs",
        json={"enterprise": "acme", "start_date": "2026-07-10", "end_date": "2026-07-01"},
    )
    assert response.status_code == 400
    assert "on or before" in response.json()["detail"]


def test_bad_enterprise_is_rejected(client):
    response = client.post(
        "/api/jobs",
        json={"enterprise": "https://github.com/enterprises/acme", "start_date": "2026-07-01"},
    )
    assert response.status_code == 400
    assert "slug" in response.json()["detail"]


def test_missing_token_is_rejected(client, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "")
    monkeypatch.setenv("GH_TOKEN", "")
    response = client.post(
        "/api/jobs", json={"enterprise": "acme", "start_date": "2026-07-01"}
    )
    assert response.status_code == 400
    assert "token" in response.json()["detail"].lower()


def test_unknown_job_returns_404(client):
    assert client.get("/api/jobs/deadbeef").status_code == 404
    assert client.get("/api/jobs/deadbeef/result").status_code == 404


def test_result_before_completion_returns_409(client, monkeypatch):
    job = jobstore.STORE.create(
        {"enterprise": "acme", "start_date": "2026-07-01", "end_date": "2026-07-02"}
    )
    job.status = "running"
    assert client.get(f"/api/jobs/{job.id}/result").status_code == 409


def test_job_result_survives_a_store_reset(client):
    job = start(client)
    wait_for(client, job["id"])
    jobstore.STORE = jobstore.JobStore()
    reloaded = client.get(f"/api/jobs/{job['id']}/result")
    assert reloaded.status_code == 200
    assert reloaded.json()["totals"]["rows"] == 5


# --------------------------------------------------------------------- logs


def test_job_writes_a_detailed_step_log(client, isolated_logs):
    job = start(client)
    snap = wait_for(client, job["id"])
    assert snap["status"] == "completed"

    path = isolated_logs / "jobs" / f"{job['id']}.log"
    assert path.exists(), f"no per-job log at {path}"
    text = path.read_text()
    assert "job started" in text
    assert "collection starting" in text
    assert "creating export" in text
    assert "export parsed" in text
    assert "job finished" in text
    assert f"job={job['id']}" in text


def test_job_log_endpoint_serves_the_file(client):
    job = start(client)
    wait_for(client, job["id"])

    response = client.get(f"/api/jobs/{job['id']}/log")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "collection starting" in response.text

    tail = client.get(f"/api/jobs/{job['id']}/log?lines=5")
    assert len(tail.text.splitlines()) == 5

    download = client.get(f"/api/jobs/{job['id']}/log?download=true")
    assert f'filename="job-{job["id"]}.log"' in download.headers["content-disposition"]


def test_job_log_endpoint_404s_for_an_unknown_job(client):
    assert client.get("/api/jobs/deadbeef/log").status_code == 404


def test_job_snapshot_points_at_its_log_file(client, isolated_logs):
    job = start(client)
    snap = wait_for(client, job["id"])
    assert snap["log_file"] == str(isolated_logs / "jobs" / f"{job['id']}.log")


def test_logs_endpoints_list_and_tail(client, isolated_logs):
    job = start(client)
    wait_for(client, job["id"])

    listing = client.get("/api/logs").json()
    assert listing["log_file"] == str(isolated_logs / "app.log")
    names = {item["name"] for item in listing["files"]}
    assert "app.log" in names

    tail = client.get("/api/logs/tail?lines=10")
    assert tail.status_code == 200
    assert tail.text.strip()


def test_the_token_is_never_written_to_the_log(client, isolated_logs):
    job = start(client, token="ghp_abcdefghijklmnopqrstuvwxyz012345")
    wait_for(client, job["id"])

    for path in isolated_logs.rglob("*.log"):
        assert "ghp_abcdefghijklmnopqrstuvwxyz012345" not in path.read_text()


def test_health_reports_the_log_file(client, isolated_logs):
    assert client.get("/api/health").json()["log_file"] == str(isolated_logs / "app.log")


# ------------------------------------------------------------- licence roster


def test_users_endpoint_lists_zero_usage_licence_holders(roster_client):
    job = start(roster_client)
    wait_for(roster_client, job["id"])

    body = roster_client.get(f"/api/jobs/{job['id']}/users").json()
    by_login = {u["login"]: u for u in body["users"]}

    assert set(by_login) == {"ana", "bo", "cy"}
    assert by_login["ana"]["seat_status"] == "active"
    assert by_login["ana"]["user_status"] == "active"
    assert by_login["bo"]["seat_status"] == "active"
    assert by_login["bo"]["user_status"] == "inactive"
    assert by_login["bo"]["credits"] == 0
    # No audit event for any of them - these are long-standing users, not people who
    # were provisioned inside the lookback - but they hold live seats and the audit log
    # was readable, so the accounts are known to exist.
    assert {u["account_status"] for u in body["users"]} == {"active"}
    assert body["totals"]["licensed"] == 3
    assert body["totals"]["licensed_inactive"] == 2
    assert body["totals"]["seat_status_counts"]["active"] == 3
    assert body["totals"]["user_status_counts"] == {"active": 1, "inactive": 2}
    assert body["totals"]["account_status_counts"]["active"] == 3
    # Every seat here was billed to an organisation, so that is the licence source.
    assert by_login["ana"]["license_source"] == "acme"
    assert by_login["ana"]["license_source_type"] == "organization"
    assert by_login["ana"]["assigned_by"] == "org:acme"
    assert body["totals"]["license_source_counts"] == {
        "organization": 3,
        "enterprise_team": 0,
        "": 0,
    }


def test_a_licence_granted_by_an_enterprise_team_is_named_as_such(roster_client):
    """A seat with no organisation, granted through an enterprise team the list knows."""
    fake = roster_client.fake
    fake.license_rows_for = lambda _s, _e: []
    fake.seats = [
        {
            "assignee": {"login": "dee", "id": 4, "node_id": "U_4"},
            "organization": None,
            "plan_type": "enterprise",
            "created_at": "2026-06-01T00:00:00Z",
        }
    ]
    fake.enterprise_teams = {"ent:platform": [{"login": "dee", "id": 4}]}

    job = start(roster_client)
    wait_for(roster_client, job["id"])

    body = roster_client.get(f"/api/jobs/{job['id']}/users").json()
    dee = next(u for u in body["users"] if u["login"] == "dee")
    assert dee["license_source"] == "platform"
    assert dee["license_source_type"] == "enterprise_team"
    assert dee["license_source_origin"] == "team_list"
    assert dee["assigned_by"] == "ent_team:platform"
    assert body["totals"]["license_source_counts"]["enterprise_team"] == 1


def test_users_endpoint_filters_by_each_status(roster_client):
    job = start(roster_client)
    wait_for(roster_client, job["id"])
    base = f"/api/jobs/{job['id']}/users"

    idle = roster_client.get(f"{base}?user_status=inactive").json()
    assert {u["login"] for u in idle["users"]} == {"bo", "cy"}

    licensed = roster_client.get(f"{base}?seat_status=active").json()
    assert {u["login"] for u in licensed["users"]} == {"ana", "bo", "cy"}

    # The two axes are independent, so they compose.
    both = roster_client.get(f"{base}?seat_status=active&user_status=active").json()
    assert {u["login"] for u in both["users"]} == {"ana"}

    unknown = roster_client.get(f"{base}?account_status=active").json()
    assert len(unknown["users"]) == 3
    assert roster_client.get(f"{base}?account_status=deprovisioned").json()["users"] == []


def test_users_csv_download(roster_client):
    job = start(roster_client)
    wait_for(roster_client, job["id"])

    response = roster_client.get(f"/api/jobs/{job['id']}/download?view=users&format=csv")
    assert response.status_code == 200
    assert "users.csv" in response.headers["content-disposition"]
    body = response.text
    assert body.startswith("display_name,login,user_id,seat_status,user_status,account_status")
    assert "assigned_by" in body
    assert "bo,bo,2,active,inactive,active" in body


def test_the_users_endpoint_keeps_both_kinds_of_warning(roster_client):
    """Run warnings and join warnings are different findings; neither may erase the other."""
    job = start(roster_client)
    wait_for(roster_client, job["id"])

    body = roster_client.get(f"/api/jobs/{job['id']}/users").json()
    warnings = body["warnings"]

    # From the join: ana spent on a day her licence evidence does not cover.
    assert any("licence does not cover" in w for w in warnings)
    # From the collection: the licence export is capped, seats are a snapshot, etc.
    assert set(roster_client.get(f"/api/jobs/{job['id']}").json()["warnings"]) <= set(warnings)


def test_roster_survives_a_store_reset(roster_client):
    job = start(roster_client)
    wait_for(roster_client, job["id"])
    jobstore.STORE = jobstore.JobStore()

    body = roster_client.get(f"/api/jobs/{job['id']}/users").json()
    assert body["totals"]["licensed"] == 3
    assert {u["login"] for u in body["users"]} == {"ana", "bo", "cy"}


def test_roster_is_summarised_on_the_job_snapshot(roster_client):
    job = start(roster_client)
    snap = wait_for(roster_client, job["id"])
    assert snap["roster"]["licensed_users"] == 3
    assert "license_report" in snap["roster"]["sources"]
    assert "copilot_seats" in snap["roster"]["sources"]
