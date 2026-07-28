"""GUID resolution, Copilot seats and the consolidated per-user export."""

from __future__ import annotations

import csv
import io
import json
import time

import pytest

from app import aggregate as agg
from app import consolidate as consol
from app import scim, seats as seatmod
from app.config import Settings
from app.engine import collect
from app.github_client import GitHubClient
from app.ratelimit import RateLimiter

from .fake_github import FakeGitHub, scim_user, seat

GUID = "3f2a9c1e-4b5d-4e6f-8a7b-9c0d1e2f3a4b"
GUID_WITH_SEAT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

BASE = Settings(
    token="github_pat_testtoken",
    api_url="https://api.github.com",
    request_min_interval=0.0,
    create_min_interval=0.0,
    poll_initial_interval=0.001,
    poll_max_interval=0.002,
    poll_timeout=5.0,
    cache_enabled=False,
    reuse_existing=False,
    max_retries=1,
    default_aic_user_level=300.0,
)


def usage_rows(start: str, end: str):
    """Two months of usage: a live user, a removed (GUID) user and a rejoiner."""
    return [
        {"date": "2026-06-15", "user": "ana_acme", "ai_credits": "150"},
        {"date": "2026-06-20", "user": GUID, "ai_credits": "50"},
        {"date": "2026-07-02", "user": "ana_acme", "ai_credits": "250"},
        {"date": "2026-07-03", "user": GUID_WITH_SEAT, "ai_credits": "25"},
    ]


def fake_api() -> FakeGitHub:
    return FakeGitHub(
        rows_for=usage_rows,
        seats=[
            seat("ana_acme", 101, plan_type="business", team="platform"),
            seat("bo_acme", 202, plan_type="enterprise", organization="acme-eng"),
            seat("dana_acme", 303, plan_type="business", pending_cancellation_date="2026-08-01"),
        ],
        scim_users={
            GUID: scim_user(GUID, "carla@corp.example", active=False),
            GUID_WITH_SEAT: scim_user(GUID_WITH_SEAT, "dana@corp.example"),
        },
    )


async def collected(api: FakeGitHub, settings: Settings = BASE):
    return await collect(
        settings,
        "acme",
        "2026-06-01",
        "2026-07-31",
        mode="range",
        transport=api.transport(),
    )


def client_for(api: FakeGitHub, settings: Settings = BASE) -> GitHubClient:
    limiter = RateLimiter(max_concurrency=1, request_min_interval=0.0, create_min_interval=0.0)
    return GitHubClient(settings, limiter, transport=api.transport())


# --------------------------------------------------------------------------
# GUID detection
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        GUID,
        GUID.upper(),
        f"user-{GUID}",
        f"ghost_{GUID}",
    ],
)
def test_obfuscated_logins_are_detected(value):
    assert scim.looks_like_guid(value)
    assert scim.guid_of(value) == GUID


@pytest.mark.parametrize(
    "value",
    ["ana_acme", "", None, "3f2a9c1e-4b5d-4e6f-8a7b", "user", "a-b-c-d-e", f"{GUID}-extra"],
)
def test_real_logins_are_left_alone(value):
    assert not scim.looks_like_guid(value)
    assert scim.guid_of(value) is None


def test_collect_guids_is_distinct_and_ordered():
    found = scim.collect_guids(["ana", GUID, "bo", GUID.upper(), GUID_WITH_SEAT])
    assert found == [GUID, GUID_WITH_SEAT]


# --------------------------------------------------------------------------
# SCIM
# --------------------------------------------------------------------------


def test_parse_scim_user_maps_the_resource():
    user = scim.parse_scim_user(GUID, scim_user(GUID, "carla@corp.example", active=False))
    assert user.found is True
    assert user.user_name == "carla@corp.example"
    assert user.email == "carla@corp.example"
    assert user.active is False
    assert user.account_state == scim.ACCOUNT_STATE_SUSPENDED
    assert user.login == "carla@corp.example"


async def test_resolver_looks_each_guid_up_once():
    api = fake_api()
    resolver = scim.ScimResolver(settings=BASE, enterprise="acme")
    async with client_for(api) as client:
        first = await resolver.resolve(client, GUID)
        again = await resolver.resolve(client, GUID.upper())
    assert first is again
    assert api.scim_lookups == [GUID]
    assert resolver.summary()["resolved"] == 1


async def test_resolver_marks_a_missing_scim_record_as_deleted():
    api = fake_api()
    missing = "11111111-2222-3333-4444-555555555555"
    resolver = scim.ScimResolver(settings=BASE, enterprise="acme")
    async with client_for(api) as client:
        user = await resolver.resolve(client, missing)
    assert user is not None and user.found is False
    assert user.account_state == scim.ACCOUNT_STATE_DELETED
    assert user.login == missing


async def test_resolver_stops_after_a_permission_failure():
    api = fake_api()
    api.scim_status = 403
    resolver = scim.ScimResolver(settings=BASE, enterprise="acme")
    async with client_for(api) as client:
        found = await resolver.resolve_all(client, [GUID, GUID_WITH_SEAT])
    assert found == {}
    assert resolver.disabled_reason is not None
    # One failed attempt, then it gives up instead of burning the budget.
    assert api.scim_lookups == [GUID]


async def test_resolver_uses_the_disk_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(scim, "SCIM_CACHE_DIR", tmp_path)
    api = fake_api()
    cached_settings = Settings(**{**BASE.__dict__, "cache_enabled": True})

    resolver = scim.ScimResolver(settings=cached_settings, enterprise="acme")
    async with client_for(api) as client:
        await resolver.resolve(client, GUID)

    fresh = scim.ScimResolver(settings=cached_settings, enterprise="acme")
    async with client_for(api) as client:
        user = await fresh.resolve(client, GUID)

    assert user is not None and user.user_name == "carla@corp.example"
    assert fresh.cache_hits == 1
    assert api.scim_lookups == [GUID]  # the second resolver never called out


async def test_a_stale_scim_cache_entry_is_refetched(tmp_path, monkeypatch):
    """Account state is live data, so a cached answer must expire."""
    monkeypatch.setattr(scim, "SCIM_CACHE_DIR", tmp_path)
    api = fake_api()
    cached = Settings(**{**BASE.__dict__, "cache_enabled": True, "scim_cache_ttl": 3600.0})

    async with client_for(api) as client:
        await scim.ScimResolver(settings=cached, enterprise="acme").resolve(client, GUID)
    assert api.scim_lookups == [GUID]

    # Age every cache entry past the TTL.
    stale = time.time() - 7200
    for path in tmp_path.glob("*.json"):
        payload = json.loads(path.read_text())
        payload["fetched_at"] = stale
        path.write_text(json.dumps(payload))

    fresh = scim.ScimResolver(settings=cached, enterprise="acme")
    async with client_for(api) as client:
        await fresh.resolve(client, GUID)
    assert fresh.cache_hits == 0
    assert api.scim_lookups == [GUID, GUID]


async def test_a_zero_ttl_disables_the_scim_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(scim, "SCIM_CACHE_DIR", tmp_path)
    api = fake_api()
    uncached = Settings(**{**BASE.__dict__, "cache_enabled": True, "scim_cache_ttl": 0.0})

    for _ in range(2):
        async with client_for(api) as client:
            await scim.ScimResolver(settings=uncached, enterprise="acme").resolve(client, GUID)

    assert api.scim_lookups == [GUID, GUID]
    assert list(tmp_path.glob("*.json")) == []


# --------------------------------------------------------------------------
# seats
# --------------------------------------------------------------------------


def test_parse_seat_flattens_the_payload():
    parsed = seatmod.parse_seat(seat("ana_acme", 101, team="platform"))
    assert parsed is not None
    assert parsed.login == "ana_acme"
    assert parsed.user_id == 101
    assert parsed.license_assigned_date == "2026-01-15"
    assert parsed.assigned_via == "team:platform"
    assert parsed.seat_status == seatmod.SEAT_STATUS_ACTIVE


def test_seat_pending_cancellation_is_reflected_in_the_status():
    parsed = seatmod.parse_seat(seat("dana_acme", 303, pending_cancellation_date="2026-08-01"))
    assert parsed is not None
    assert parsed.seat_status == seatmod.SEAT_STATUS_PENDING_CANCELLATION


def test_parse_seat_ignores_records_without_a_user():
    assert seatmod.parse_seat({"created_at": "2026-01-01T00:00:00Z"}) is None
    assert seatmod.parse_seat("nonsense") is None


async def test_fetch_seats_pages_through_everything():
    many = [seat(f"user{i}_acme", i) for i in range(seatmod.PER_PAGE + 5)]
    api = FakeGitHub(rows_for=usage_rows, seats=many)
    async with client_for(api) as client:
        collection = await seatmod.fetch_seats(client, "acme")
    assert len(collection.seats) == seatmod.PER_PAGE + 5
    assert collection.total_seats == seatmod.PER_PAGE + 5
    assert api.seat_pages == 2
    assert collection.error is None


async def test_fetch_seats_reports_a_permission_failure_instead_of_raising():
    api = fake_api()
    api.seats_status = 403
    async with client_for(api) as client:
        collection = await seatmod.fetch_seats(client, "acme")
    assert collection.seats == []
    assert collection.error is not None and "403" in collection.error


# --------------------------------------------------------------------------
# billing periods and identity matching
# --------------------------------------------------------------------------


def test_month_range_is_inclusive_and_crosses_years():
    assert consol.month_range("2026-06-01", "2026-07-31") == ["2026-06", "2026-07"]
    assert consol.month_range("2026-12-20", "2027-01-05") == ["2026-12", "2027-01"]
    assert consol.month_range("2026-07-04", "2026-07-04") == ["2026-07"]


def test_month_of_tolerates_timestamps():
    assert consol.month_of("2026-07-04T11:22:33Z") == "2026-07"
    assert consol.month_of("") is None


def test_loose_key_strips_the_emu_suffix_and_email_domain():
    index = consol.index_seats([seatmod.parse_seat(seat("dana_acme", 303))])
    assert consol.loose_key("dana@corp.example") in index
    assert index[consol.loose_key("dana@corp.example")].login == "dana_acme"


def test_a_plain_login_only_matches_a_seat_exactly():
    """A live login must never be fuzzy-matched onto somebody else's seat."""
    index = consol.index_seats([seatmod.parse_seat(seat("ana_acme", 101))])
    identity = consol.resolve_identity("ana", seat_index=index, scim_users={})
    assert identity.seat is None
    assert identity.login == "ana"
    assert identity.key == "ana"


def test_punctuation_only_differences_stay_separate_users():
    settings = Settings(**{**BASE.__dict__, "default_aic_user_level": 0.0})
    rows = [
        {"date": "2026-07-01", "user": "mona-lisa", "ai_credits": "10"},
        {"date": "2026-07-01", "user": "monalisa", "ai_credits": "5"},
    ]
    report = consol.consolidate(
        rows,
        agg.detect_schema(rows, ["date", "user", "ai_credits"]),
        settings,
        start_date="2026-07-01",
        end_date="2026-07-31",
    )
    consumed = {r["user_login"]: r["aic_consumed"] for r in report.rows}
    assert consumed == {"mona-lisa": 10.0, "monalisa": 5.0}


def test_an_ambiguous_fuzzy_key_is_not_guessed_at():
    """Two seats collapsing to the same loose key must both be left alone."""
    index = consol.index_seats(
        [
            seatmod.parse_seat(seat("mona-lisa_acme", 1)),
            seatmod.parse_seat(seat("monalisa_acme", 2)),
        ]
    )
    assert "monalisa" not in index.loose
    # Each exact login still resolves to its own seat.
    assert index.exact["mona-lisa_acme"].user_id == 1
    assert index.exact["monalisa_acme"].user_id == 2


def test_a_seat_whose_own_login_is_obfuscated_still_appears():
    guid_seat = seatmod.parse_seat(seat(GUID, 42, plan_type="enterprise"))
    assert guid_seat is not None
    users = {GUID: scim.parse_scim_user(GUID, scim_user(GUID, "mona@corp.example"))}
    report = consol.consolidate(
        [],
        agg.Schema(),
        BASE,
        seats=seatmod.SeatCollection(seats=[guid_seat]),
        scim_users=users,
        start_date="2026-07-01",
        end_date="2026-07-31",
    )
    assert len(report.rows) == 1
    row = report.rows[0]
    assert row["user_login"] == "mona@corp.example"
    assert row["github_user_id"] == 42
    assert row["plan_type"] == "enterprise"
    assert report.seats_matched == 1


def test_a_seat_with_only_a_user_id_is_still_reported():
    only_id = seatmod.parse_seat({"assignee": {"id": 99}, "plan_type": "business"})
    assert only_id is not None
    report = consol.consolidate(
        [],
        agg.Schema(),
        BASE,
        seats=seatmod.SeatCollection(seats=[only_id]),
        start_date="2026-07-01",
        end_date="2026-07-31",
    )
    assert [r["user_login"] for r in report.rows] == ["id:99"]
    assert report.rows[0]["github_user_id"] == 99


@pytest.mark.parametrize("guid_first", [True, False])
def test_status_does_not_depend_on_row_order(guid_first):
    """A person seen as both a GUID and a live login must merge either way."""
    live = {"date": "2026-07-02", "user": "monalisa_acme", "ai_credits": "4"}
    obfuscated = {"date": "2026-07-01", "user": GUID, "ai_credits": "10"}
    rows = [obfuscated, live] if guid_first else [live, obfuscated]

    report = consol.consolidate(
        rows,
        agg.detect_schema(rows, ["date", "user", "ai_credits"]),
        BASE,
        seats=seatmod.SeatCollection(
            seats=[seatmod.parse_seat(seat("monalisa_acme", 5, plan_type="business"))]
        ),
        scim_users={
            GUID: scim.parse_scim_user(
                GUID, scim_user(GUID, "mona.lisa@corp.example", active=False)
            )
        },
        start_date="2026-07-01",
        end_date="2026-07-31",
    )

    assert len(report.rows) == 1
    row = report.rows[0]
    assert row["user_login"] == "monalisa_acme"
    assert row["aic_consumed"] == 14.0
    assert row["user_status"] == "suspended"
    assert row["account_state"] == "suspended"
    assert row["user_revoked_date"] == "2026-06-30"
    assert report.resolved_guids == 1


def test_an_email_user_column_still_finds_the_seat():
    """Some reports key usage by email; that must not duplicate the person."""
    rows = [{"date": "2026-07-01", "user_email": "ana@corp.example", "ai_credits": "100"}]
    report = consol.consolidate(
        rows,
        agg.detect_schema(rows, ["date", "user_email", "ai_credits"]),
        BASE,
        seats=seatmod.SeatCollection(
            seats=[seatmod.parse_seat(seat("ana_acme", 101, plan_type="business"))]
        ),
        start_date="2026-07-01",
        end_date="2026-07-31",
    )
    assert len(report.rows) == 1
    assert report.rows[0]["user_login"] == "ana_acme"
    assert report.rows[0]["aic_consumed"] == 100.0
    assert report.rows[0]["plan_type"] == "business"


@pytest.mark.parametrize(
    "value, is_login",
    [("ana", True), ("ana_acme", True), ("mona-lisa", True), ("a@b.com", False),
     ("mona.lisa", False), ("Mona Lisa", False), ("", False)],
)
def test_login_shape_detection(value, is_login):
    assert consol.looks_like_login(value) is is_login


# --------------------------------------------------------------------------
# consolidation
# --------------------------------------------------------------------------


async def build_report(settings: Settings = BASE):
    api = fake_api()
    result = await collected(api, settings)
    return api, consol.consolidate(
        result.rows,
        result.schema,
        settings,
        seats=result.seats,
        scim_users=result.scim_users,
        start_date=result.start_date,
        end_date=result.end_date,
    )


async def test_collect_gathers_seats_and_resolves_guids():
    api = fake_api()
    result = await collected(api)
    assert len(result.seats.seats) == 3
    assert set(result.scim_users) == {GUID, GUID_WITH_SEAT}
    assert result.scim_summary["resolved"] == 2


async def test_consolidated_rows_cover_every_user_and_period():
    _, report = await build_report()
    assert report.periods == ["2026-06", "2026-07"]

    by_period = {}
    for row in report.rows:
        by_period.setdefault(row["billing_period"], set()).add(row["user_login"])

    # Seat holders appear in every period even with no usage; the removed user
    # only shows up in the month they actually consumed credits.
    assert "bo_acme" in by_period["2026-06"] and "bo_acme" in by_period["2026-07"]
    assert "carla@corp.example" in by_period["2026-06"]
    assert "carla@corp.example" not in by_period["2026-07"]


async def test_usage_is_bucketed_into_the_right_month():
    _, report = await build_report()
    ana = {r["billing_period"]: r for r in report.rows if r["user_login"] == "ana_acme"}
    assert ana["2026-06"]["aic_consumed"] == 150.0
    assert ana["2026-07"]["aic_consumed"] == 250.0
    assert ana["2026-06"]["aic_consumed_usd"] == 1.5
    assert ana["2026-07"]["aic_consumed_usd"] == 2.5


async def test_a_guid_matching_a_live_seat_reports_the_real_login():
    _, report = await build_report()
    dana = [r for r in report.rows if r["user_login"] == "dana_acme"]
    assert dana, "the GUID should have been matched back to its Copilot seat"
    july = next(r for r in dana if r["billing_period"] == "2026-07")
    assert july["aic_consumed"] == 25.0
    assert july["github_user_id"] == 303
    assert july["seat_status"] == "pending_cancellation"
    assert july["user_revoked_date"] == "2026-08-01"
    assert july["account_state"] == "provisioned"


async def test_a_removed_user_keeps_their_identity_and_status():
    _, report = await build_report()
    carla = next(r for r in report.rows if r["user_login"] == "carla@corp.example")
    assert carla["user_status"] == "suspended"
    assert carla["account_state"] == "suspended"
    assert carla["user_revoked_date"] == "2026-06-30"
    assert carla["seat_status"] == "no_seat"
    assert carla["plan_type"] is None


async def test_licence_and_pricing_columns_follow_the_plan():
    _, report = await build_report()
    ana = next(r for r in report.rows if r["user_login"] == "ana_acme")
    bo = next(r for r in report.rows if r["user_login"] == "bo_acme")
    assert ana["plan_type"] == "business"
    assert ana["gh_copilot_license_cost"] == 19.0
    assert ana["assigned_via"] == "team:platform"
    assert ana["license_assigned_date"] == "2026-01-15"
    assert bo["gh_copilot_license_cost"] == 39.0
    assert bo["assigned_via"] == "organization:acme-eng"
    # 300 credits at 100 credits to the dollar.
    assert ana["default_aic_user_level"] == 300.0
    assert ana["default_aic_usd"] == 3.0
    assert ana["aic_billing_dollar_assigned"] == 3.0
    assert ana["currency"] == "USD"


async def test_an_explicit_dollar_budget_overrides_the_derived_one():
    settings = Settings(**{**BASE.__dict__, "aic_billing_dollar_assigned": 12.5})
    _, report = await build_report(settings)
    row = report.rows[0]
    assert row["aic_billing_dollar_assigned"] == 12.5
    assert row["default_aic_usd"] == 3.0


async def test_unresolvable_guids_are_reported_as_is_with_a_warning():
    api = fake_api()
    api.scim_status = 403
    result = await collected(api)
    report = consol.consolidate(
        result.rows,
        result.schema,
        BASE,
        seats=result.seats,
        scim_users=result.scim_users,
        start_date=result.start_date,
        end_date=result.end_date,
    )
    assert GUID in report.unresolved_guids
    assert any("could not be resolved" in w for w in report.warnings)
    assert any(row["user_login"] == GUID for row in report.rows)
    assert any("SCIM" in w for w in result.warnings)


async def test_missing_seat_data_degrades_to_blank_licence_columns():
    api = fake_api()
    api.seats_status = 403
    result = await collected(api)
    report = consol.consolidate(
        result.rows,
        result.schema,
        BASE,
        seats=result.seats,
        scim_users=result.scim_users,
        start_date=result.start_date,
        end_date=result.end_date,
    )
    assert all(row["plan_type"] is None for row in report.rows)
    assert all(row["seat_status"] == "no_seat" for row in report.rows)
    assert any("seat data unavailable" in w for w in report.warnings)


# --------------------------------------------------------------------------
# CSV
# --------------------------------------------------------------------------


async def test_csv_has_exactly_the_requested_columns_in_order():
    _, report = await build_report()
    body = consol.to_csv(report.rows)
    reader = csv.reader(io.StringIO(body))
    header = next(reader)
    assert header == [
        "user_login",
        "license_assigned_date",
        "gh_copilot_license_cost",
        "default_aic_user_level",
        "aic_billing_dollar_assigned",
        "aic_consumed",
        "user_status",
        "user_revoked_date",
        "plan_type",
        "seat_status",
        "assigned_via",
        "last_activity_at",
        "github_user_id",
        "account_state",
        "default_aic_usd",
        "aic_consumed_usd",
        "currency",
        "billing_period",
    ]
    assert header == list(consol.COLUMNS)
    assert len(list(reader)) == len(report.rows)


def test_csv_writes_blanks_rather_than_none():
    body = consol.to_csv([{c: None for c in consol.COLUMNS}])
    assert body.splitlines()[1] == "," * (len(consol.COLUMNS) - 1)
