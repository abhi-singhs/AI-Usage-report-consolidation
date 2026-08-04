"""The local enterprise team list and the licence-source it feeds."""

from __future__ import annotations

import json

import pytest

from app import enterprise_teams as eteams
from app.config import Settings
from app.github_client import GitHubClient, GitHubError
from app.ratelimit import RateLimiter

from .fake_github import FakeGitHub

BASE = Settings(
    token="test-token",
    api_url="https://api.github.com",
    request_min_interval=0.0,
    create_min_interval=0.0,
    max_retries=1,
)


def no_rows(_start: str, _end: str):
    return []


async def call(api: FakeGitHub, coro):
    """Run one enterprise-team call against the fake API."""
    limiter = RateLimiter(
        max_concurrency=BASE.max_concurrency,
        request_min_interval=BASE.request_min_interval,
        create_min_interval=BASE.create_min_interval,
        max_retries=BASE.max_retries,
    )
    async with GitHubClient(BASE, limiter, transport=api.transport()) as client:
        return await coro(client)


def team_calls(api: FakeGitHub) -> list[str]:
    return [url for method, url in api.calls if "/teams" in url and method == "GET"]


# ------------------------------------------------------------------ fetching


@pytest.mark.asyncio
async def test_members_are_indexed_by_login_and_by_user_id():
    api = FakeGitHub(
        rows_for=no_rows,
        enterprise_teams={
            "ent:platform": [{"login": "ana", "id": 1}, {"login": "bo", "id": 2}],
            "ent:data": [{"login": "bo", "id": 2}],
        },
    )
    teams = await call(api, lambda c: eteams.fetch(c, "acme"))

    assert {team["name"] for team in teams.teams} == {"platform", "data"}
    assert teams.members_by_login["ana"] == ["platform"]
    assert sorted(teams.members_by_user_id[2]) == ["data", "platform"]
    assert teams.member_count == 2
    # The numeric ID answers first, which is what survives a rename.
    assert teams.teams_for(2, "a-handle-they-left") == ["data", "platform"]
    assert teams.teams_for(None, "ANA") == ["platform"]
    assert teams.teams_for(None, "nobody") == []


@pytest.mark.asyncio
async def test_membership_pages_are_followed():
    members = [{"login": f"user{n}", "id": n} for n in range(150)]
    api = FakeGitHub(rows_for=no_rows, enterprise_teams={"ent:big": members})

    teams = await call(api, lambda c: eteams.fetch(c, "acme"))

    assert len(teams.members_by_login) == 150
    assert teams.members_by_login["user149"] == ["big"]


@pytest.mark.asyncio
async def test_one_unreadable_team_does_not_lose_the_others(monkeypatch):
    api = FakeGitHub(
        rows_for=no_rows,
        enterprise_teams={"ent:platform": [{"login": "ana", "id": 1}], "ent:data": []},
    )
    real = eteams.fetch_team_members

    async def flaky(client, enterprise, slug):
        if slug == "ent:data":
            raise GitHubError("HTTP 403", status=403)
        return await real(client, enterprise, slug)

    monkeypatch.setattr(eteams, "fetch_team_members", flaky)
    teams = await call(api, lambda c: eteams.fetch(c, "acme"))

    assert [team["name"] for team in teams.teams] == ["platform"]
    assert teams.members_by_login["ana"] == ["platform"]


# --------------------------------------------------------------------- cache


@pytest.mark.asyncio
async def test_the_list_is_fetched_once_and_then_read_from_the_snapshot(tmp_path):
    api = FakeGitHub(
        rows_for=no_rows, enterprise_teams={"ent:platform": [{"login": "ana", "id": 1}]}
    )

    first = await call(api, lambda c: eteams.load_or_fetch(c, "acme", directory=tmp_path))
    assert first.origin == "api"
    assert eteams.path_for("acme", tmp_path).exists()
    fetched = len(team_calls(api))
    assert fetched > 0

    second = await call(api, lambda c: eteams.load_or_fetch(c, "acme", directory=tmp_path))
    assert second.origin == "cache"
    assert second.members_by_login["ana"] == ["platform"]
    assert second.teams_for(1) == ["platform"]
    # Cache-first means the second run costs no request at all.
    assert len(team_calls(api)) == fetched


@pytest.mark.asyncio
async def test_a_refresh_re_reads_the_list_from_the_api(tmp_path):
    api = FakeGitHub(
        rows_for=no_rows, enterprise_teams={"ent:platform": [{"login": "ana", "id": 1}]}
    )
    await call(api, lambda c: eteams.load_or_fetch(c, "acme", directory=tmp_path))
    api.enterprise_teams = {"ent:platform": [{"login": "ana", "id": 1}, {"login": "bo", "id": 2}]}

    stale = await call(api, lambda c: eteams.load_or_fetch(c, "acme", directory=tmp_path))
    assert "bo" not in stale.members_by_login

    fresh = await call(
        api, lambda c: eteams.load_or_fetch(c, "acme", refresh=True, directory=tmp_path)
    )
    assert fresh.origin == "api"
    assert fresh.members_by_login["bo"] == ["platform"]


@pytest.mark.asyncio
async def test_a_refused_list_is_a_missing_answer_not_a_failure(tmp_path):
    api = FakeGitHub(rows_for=no_rows, enterprise_teams_status=403)

    teams = await call(api, lambda c: eteams.load_or_fetch(c, "acme", directory=tmp_path))

    assert not teams
    assert teams.origin == "none"
    assert "403" in teams.error
    assert teams.teams_for(1, "ana") == []


@pytest.mark.asyncio
async def test_a_refused_refresh_falls_back_to_the_snapshot(tmp_path):
    api = FakeGitHub(
        rows_for=no_rows, enterprise_teams={"ent:platform": [{"login": "ana", "id": 1}]}
    )
    await call(api, lambda c: eteams.load_or_fetch(c, "acme", directory=tmp_path))

    api.enterprise_teams_status = 403
    teams = await call(
        api, lambda c: eteams.load_or_fetch(c, "acme", refresh=True, directory=tmp_path)
    )

    assert teams.origin == "cache"
    assert teams.members_by_login["ana"] == ["platform"]
    assert "403" in teams.error


def test_an_unreadable_snapshot_is_ignored(tmp_path):
    path = eteams.path_for("acme", tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")

    assert eteams.load_cached("acme", tmp_path) is None


def test_the_snapshot_keeps_every_team_and_member(tmp_path):
    result = eteams.EnterpriseTeams(
        teams=[{"id": 1, "name": "platform", "slug": "ent:platform",
                "members": [{"login": "ana", "id": 1}]}],
        captured_at="2026-08-01T00:00:00+00:00",
        origin="api",
    )
    eteams.save(result, "acme", tmp_path)

    payload = json.loads(eteams.path_for("acme", tmp_path).read_text())
    assert payload["enterprise"] == "acme"
    assert payload["teams"][0]["members"] == [{"login": "ana", "id": 1}]


# ------------------------------------------------------- telling teams apart


def test_an_enterprise_team_is_told_apart_from_an_organisation_team():
    assert eteams.is_enterprise_team({"type": "enterprise", "name": "Platform"})
    assert eteams.is_enterprise_team({"slug": "ent:platform", "name": "Platform"})
    assert eteams.is_enterprise_team({"enterprise_id": 9, "name": "Platform"})
    assert eteams.is_enterprise_team({"access_source": "enterprise", "name": "Platform"})
    assert not eteams.is_enterprise_team({"type": "organization", "name": "Backend"})
    assert not eteams.is_enterprise_team({"slug": "backend", "name": "Backend"})
    assert not eteams.is_enterprise_team(None)


def test_only_an_enterprise_assigning_team_is_named():
    assert eteams.team_name_if_enterprise({"type": "enterprise", "name": "Platform"}) == "Platform"
    assert eteams.team_name_if_enterprise({"type": "organization", "name": "Backend"}) == ""
    # No name, only a slug: the "ent:" namespace is stripped for display.
    assert eteams.team_name_if_enterprise({"slug": "ent:platform"}) == "platform"


# ------------------------------------------------- reading a seat-added event


def test_a_nested_team_object_is_read_from_a_seat_event():
    event = {
        "action": "copilot.cfb_seat_added",
        "user": "ana",
        "seat_assignment": {"team": {"type": "enterprise", "name": "Platform", "slug": "ent:pl"}},
    }
    assert eteams.team_from_seat_event(event) == "Platform"


def test_a_seat_assignment_serialised_as_json_is_read():
    event = {
        "action": "copilot.cfb_seat_added",
        "seat_assignment": json.dumps(
            {"assigning_entity_type": "EnterpriseTeam", "assigning_entity_name": "Data Platform"}
        ),
    }
    assert eteams.team_from_seat_event(event) == "Data Platform"


def test_a_bare_enterprise_slug_is_enough():
    event = {"action": "copilot.cfb_seat_added", "seat_assignment": "ent:platform"}
    assert eteams.team_from_seat_event(event) == "platform"


def test_an_organisation_team_grant_names_nothing():
    """The organisation already answers for it, and it outranks a team anyway."""
    event = {
        "action": "copilot.cfb_seat_added",
        "owner": "acme",
        "owner_type": "Organization",
        "seat_assignment": {"team": {"type": "organization", "name": "Backend", "slug": "backend"}},
    }
    assert eteams.team_from_seat_event(event) == ""


def test_a_seat_event_with_nothing_to_say_stays_blank():
    assert eteams.team_from_seat_event({"action": "copilot.cfb_seat_added", "user": "ana"}) == ""
    assert eteams.team_from_seat_event({"seat_assignment": "{broken"}) == ""
    assert eteams.team_from_seat_event(None) == ""
