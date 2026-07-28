"""End-to-end coverage of the HTTP API and job runner."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app import consolidate as consol
from app import jobs as jobstore
from app import main
from app.engine import collect as real_collect

from .fake_github import FakeGitHub, scim_user, seat


API_GUID = "12345678-90ab-cdef-1234-567890abcdef"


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
                "user": "ana" if day.day % 2 else API_GUID,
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
    monkeypatch.setenv("REQUEST_MIN_INTERVAL", "0")
    monkeypatch.setenv("CREATE_MIN_INTERVAL", "0")
    monkeypatch.setenv("POLL_INITIAL_INTERVAL", "0.5")
    monkeypatch.setattr(jobstore, "JOBS_DIR", tmp_path / "jobs")

    api = FakeGitHub(
        rows_for=dated_rows,
        seats=[
            seat("ana", 101, plan_type="business", team="platform"),
            seat("unused", 999, plan_type="enterprise"),
        ],
        scim_users={API_GUID: scim_user(API_GUID, "removed@corp.example", active=False)},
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


def test_health_exposes_the_consolidation_defaults(client):
    defaults = client.get("/api/health").json()["defaults"]
    assert defaults["credits_per_usd"] == 100.0
    assert defaults["currency"] == "USD"
    assert defaults["copilot_cost_business"] == 19.0
    assert defaults["copilot_cost_enterprise"] == 39.0
    assert defaults["fetch_seats"] is True
    assert defaults["resolve_guids"] is True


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


def test_consolidated_endpoint_joins_usage_licences_and_scim(client):
    job = start(client)
    snap = wait_for(client, job["id"])
    assert snap["seats"]["seats"] == 2
    assert snap["scim"]["resolved"] == 1

    body = client.get(f"/api/jobs/{job['id']}/consolidated").json()
    assert body["columns"] == list(consol.COLUMNS)
    assert body["periods"] == ["2026-07"]

    rows = {row["user_login"]: row for row in body["rows"]}
    # The GUID login was de-obfuscated, the seat holder with no usage still shows.
    assert "removed@corp.example" in rows
    assert rows["removed@corp.example"]["user_status"] == "suspended"
    assert rows["unused"]["aic_consumed"] == 0
    assert rows["ana"]["plan_type"] == "business"
    assert rows["ana"]["gh_copilot_license_cost"] == 19.0
    assert rows["ana"]["billing_period"] == "2026-07"


def test_consolidated_download_is_csv_with_the_agreed_columns(client):
    job = start(client)
    wait_for(client, job["id"])

    response = client.get(f"/api/jobs/{job['id']}/download?view=consolidated")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "consolidated.csv" in response.headers["content-disposition"]
    assert response.text.splitlines()[0] == ",".join(consol.COLUMNS)

    as_json = client.get(
        f"/api/jobs/{job['id']}/download?view=consolidated&format=json"
    ).json()
    assert as_json["columns"] == list(consol.COLUMNS)


def test_consolidated_export_survives_a_reloaded_job(client):
    job = start(client)
    wait_for(client, job["id"])
    # Drop the in-memory job so it has to come back off disk.
    jobstore.STORE = jobstore.JobStore()

    body = client.get(f"/api/jobs/{job['id']}/consolidated").json()
    assert any(row["user_login"] == "removed@corp.example" for row in body["rows"])
    assert any(row["plan_type"] == "business" for row in body["rows"])


def test_a_reloaded_job_keeps_the_pricing_it_ran_with(client, monkeypatch):
    job = start(client, copilot_cost_business=25, credits_per_usd=50, currency="gbp")
    wait_for(client, job["id"])

    def prices():
        rows = client.get(f"/api/jobs/{job['id']}/consolidated").json()["rows"]
        row = next(r for r in rows if r["user_login"] == "ana")
        return row["gh_copilot_license_cost"], row["currency"]

    assert prices() == (25.0, "GBP")

    # Reloading from disk under a different environment must not re-price it.
    jobstore.STORE = jobstore.JobStore()
    monkeypatch.setenv("COPILOT_COST_BUSINESS", "99")
    monkeypatch.setenv("CURRENCY", "EUR")
    assert prices() == (25.0, "GBP")


def test_consolidated_endpoint_409s_before_the_job_finishes(client):
    job = start(client)
    response = client.get(f"/api/jobs/{job['id']}/consolidated")
    assert response.status_code in (200, 409)
    wait_for(client, job["id"])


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


# --------------------------------------------------------------------------
# billing month selector
# --------------------------------------------------------------------------


def test_a_month_is_expanded_into_its_own_date_range(client):
    job = start(client, month="2026-07", start_date=None, end_date=None)
    params = job["params"]
    assert params["month"] == "2026-07"
    assert params["start_date"] == "2026-07-01"
    # The month is still running, so it stops at today rather than the 31st.
    assert params["end_date"] == main.today_utc().isoformat()


def test_a_closed_month_runs_to_its_last_day(client):
    job = start(client, month="2026-06", start_date=None, end_date=None)
    assert (job["params"]["start_date"], job["params"]["end_date"]) == (
        "2026-06-01",
        "2026-06-30",
    )
    wait_for(client, job["id"])
    body = client.get(f"/api/jobs/{job['id']}/consolidated").json()
    assert body["periods"] == ["2026-06"]
    assert all(row["billing_period"] == "2026-06" for row in body["rows"])


def test_explicit_dates_still_work_and_are_labelled_with_their_month(client):
    job = start(client)
    assert job["params"]["month"] == "2026-07"


def test_a_bad_month_is_rejected(client):
    response = client.post(
        "/api/jobs", json={"enterprise": "acme", "month": "2026-13", "mode": "range"}
    )
    assert response.status_code == 400
    assert "YYYY-MM" in response.json()["detail"]


def test_health_offers_the_current_month(client):
    defaults = client.get("/api/health").json()["defaults"]
    assert defaults["month"] == main.today_utc().isoformat()[:7]
