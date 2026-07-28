"""End-to-end coverage of the HTTP API and job runner."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app import jobs as jobstore
from app import main
from app.engine import collect as real_collect
from app.github_client import check_token as real_check_token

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
    monkeypatch.setenv("GITHUB_TOKEN", "github_pat_testtoken")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.github.com")
    monkeypatch.setenv("CACHE_ENABLED", "false")
    monkeypatch.setenv("REUSE_EXISTING", "false")
    monkeypatch.setenv("REQUEST_MIN_INTERVAL", "0")
    monkeypatch.setenv("CREATE_MIN_INTERVAL", "0")
    monkeypatch.setenv("POLL_INITIAL_INTERVAL", "0.5")
    monkeypatch.setattr(jobstore, "JOBS_DIR", tmp_path / "jobs")

    api = FakeGitHub(rows_for=dated_rows)

    async def patched(settings, enterprise, start, end=None, **kwargs):
        kwargs["transport"] = api.transport()
        return await real_collect(settings, enterprise, start, end, **kwargs)

    async def patched_check(settings, **kwargs):
        kwargs.setdefault("transport", api.transport())
        return await real_check_token(settings, **kwargs)

    monkeypatch.setattr(jobstore, "collect", patched)
    monkeypatch.setattr(main, "check_token", patched_check)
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
    assert body["token_type"]["kind"] == "fine_grained"
    assert body["token_type"]["supported"] is True
    assert body["allow_unsupported_token"] is False
    assert body["token"]["ok"] is True
    assert body["token"]["usable"] is True


def test_health_flags_a_classic_pat_without_calling_github(client, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_classicpat")
    before = len(client.fake.calls)
    body = client.get("/api/health").json()
    assert body["token_type"]["kind"] == "classic"
    assert body["token_type"]["rejected"] is True
    assert body["token"]["ok"] is False
    assert body["token"]["usable"] is False
    assert "fine-grained" in body["token"]["reason"]
    # The type alone is disqualifying, so we should not have spent an API call.
    assert len(client.fake.calls) == before


def test_token_check_classifies_an_override(client):
    good = client.get("/api/token-check", params={"token": "github_pat_abc"}).json()
    assert good["kind"] == "fine_grained" and good["supported"] is True

    bad = client.get("/api/token-check", params={"token": "ghp_classic"}).json()
    assert bad["kind"] == "classic" and bad["rejected"] is True
    assert "fine-grained" in bad["message"]


def test_token_check_falls_back_to_the_configured_token(client):
    body = client.get("/api/token-check").json()
    assert body["configured"] is True
    assert body["kind"] == "fine_grained"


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


def test_classic_pat_is_rejected_before_the_job_starts(client, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_classicpat")
    response = client.post(
        "/api/jobs", json={"enterprise": "acme", "start_date": "2026-07-01"}
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "fine-grained" in detail
    assert "ALLOW_UNSUPPORTED_TOKEN" in detail
    # Nothing should have been queued.
    assert client.get("/api/jobs").json()["jobs"] == []


def test_classic_pat_override_in_the_request_is_rejected(client):
    response = client.post(
        "/api/jobs",
        json={"enterprise": "acme", "start_date": "2026-07-01", "token": "ghp_classicpat"},
    )
    assert response.status_code == 400
    assert "fine-grained" in response.json()["detail"]


def test_allow_unsupported_token_lets_a_classic_pat_through(client, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_classicpat")
    monkeypatch.setenv("ALLOW_UNSUPPORTED_TOKEN", "true")
    response = client.post(
        "/api/jobs", json={"enterprise": "acme", "start_date": "2026-07-01"}
    )
    assert response.status_code == 200
    snap = wait_for(client, response.json()["id"])
    assert snap["status"] == "completed"


def test_exports_endpoint_rejects_a_classic_pat(client):
    response = client.get(
        "/api/exports", params={"enterprise": "acme", "token": "ghp_classicpat"}
    )
    assert response.status_code == 400
    assert "fine-grained" in response.json()["detail"]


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
