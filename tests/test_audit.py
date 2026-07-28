"""Enterprise audit log: parsing, paging, degradation and the columns it fills."""

from __future__ import annotations

from datetime import date

import pytest

from app import audit
from app import consolidate as consol
from app.config import Settings
from app.engine import collect
from app.github_client import GitHubClient
from app.ratelimit import RateLimiter

from .fake_github import FakeGitHub, audit_event, scim_user, seat

GUID = "3f2a9c1e-4b5d-4e6f-8a7b-9c0d1e2f3a4b"
GONE_GUID = "11111111-2222-3333-4444-555555555555"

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
)


def usage_rows(start: str, end: str):
    """A live user, a suspended EMU whose SCIM record is gone, and a rejoiner."""
    return [
        {"date": "2026-06-15", "user": "ana_acme", "ai_credits": "150"},
        {"date": "2026-06-20", "user": GONE_GUID, "ai_credits": "50"},
        {"date": "2026-06-05", "user": GUID, "ai_credits": "10"},
        {"date": "2026-07-02", "user": GUID, "ai_credits": "25"},
    ]


def audit_history() -> list[dict]:
    return [
        # carla was suspended, then reinstated a fortnight later.
        audit_event(
            audit.ACTION_DEPROVISION,
            user="carla_acme",
            user_id=404,
            scim_user_id=GUID,
            actor="admin-octocat",
            timestamp="2026-06-10T08:00:00Z",
        ),
        audit_event(
            audit.ACTION_PROVISION,
            user="carla_acme",
            user_id=404,
            scim_user_id=GUID,
            actor="admin-octocat",
            timestamp="2026-06-24T08:00:00Z",
        ),
        # eve was suspended and never came back; SCIM has forgotten her entirely,
        # so the audit log is the only thing that still knows her username.
        audit_event(
            audit.ACTION_DEPROVISION,
            user="eve_acme",
            user_id=505,
            scim_user_id=GONE_GUID,
            actor="hr-bot",
            timestamp="2026-06-18T11:45:00Z",
        ),
        audit_event(
            audit.ACTION_REMOVE_MEMBER,
            user="bo_acme",
            user_id=202,
            actor="admin-octocat",
            timestamp="2026-07-05T16:20:00Z",
        ),
    ]


def fake_api(**overrides) -> FakeGitHub:
    api = FakeGitHub(
        rows_for=usage_rows,
        seats=[
            seat("ana_acme", 101, plan_type="business", team="platform"),
            seat("bo_acme", 202, plan_type="enterprise", organization="acme-eng"),
        ],
        # GONE_GUID is deliberately absent: SCIM answers 404 for it.
        scim_users={GUID: scim_user(GUID, "carla@corp.example")},
        audit_events=audit_history(),
    )
    for key, value in overrides.items():
        setattr(api, key, value)
    return api


def client_for(api: FakeGitHub, settings: Settings = BASE) -> GitHubClient:
    limiter = RateLimiter(max_concurrency=1, request_min_interval=0.0, create_min_interval=0.0)
    return GitHubClient(settings, limiter, transport=api.transport())


async def collected(api: FakeGitHub, settings: Settings = BASE):
    return await collect(
        settings,
        "acme",
        "2026-06-01",
        "2026-07-31",
        mode="range",
        transport=api.transport(),
    )


def report_for(result, settings: Settings = BASE) -> consol.ConsolidatedReport:
    return consol.consolidate(
        result.rows,
        result.schema,
        settings,
        seats=result.seats,
        scim_users=result.scim_users,
        audit=result.audit,
        start_date=result.start_date,
        end_date=result.end_date,
    )


def row_for(report: consol.ConsolidatedReport, login: str, period: str) -> dict:
    for row in report.rows:
        if row["user_login"] == login and row["billing_period"] == period:
            return row
    raise AssertionError(f"no row for {login} in {period}: {[r['user_login'] for r in report.rows]}")


# --------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------


def test_epoch_milliseconds_become_iso_utc():
    assert audit.to_iso(1781078400000) == "2026-06-10T08:00:00Z"
    assert audit.date_of(1781078400000) == "2026-06-10"


def test_iso_strings_and_junk_survive_parsing():
    assert audit.to_iso("2026-06-10T08:00:00Z") == "2026-06-10T08:00:00Z"
    assert audit.to_iso(None) is None
    assert audit.to_iso("") is None
    assert audit.to_iso(True) is None


def test_event_keeps_username_actor_and_guid():
    event = audit.parse_event(
        audit_event(
            audit.ACTION_DEPROVISION,
            user="eve_acme",
            user_id=505,
            scim_user_id=GONE_GUID.upper(),
            actor="hr-bot",
            timestamp="2026-06-18T11:45:00Z",
        )
    )
    assert event is not None
    assert event.login == "eve_acme"
    assert event.actor == "hr-bot"
    assert event.scim_user_id == GONE_GUID  # normalised to lower case
    assert event.date == "2026-06-18"


def test_events_naming_nobody_are_dropped():
    assert audit.parse_event({"action": "external_identity.deprovision"}) is None
    assert audit.parse_event({"actor": "admin"}) is None
    assert audit.parse_event("not a dict") is None


def test_target_login_is_accepted_as_the_username():
    event = audit.parse_event(
        {"action": audit.ACTION_REMOVE_MEMBER, "target_login": "bo_acme", "actor": "admin"}
    )
    assert event is not None and event.login == "bo_acme"


# --------------------------------------------------------------------------
# per-user history
# --------------------------------------------------------------------------


def test_latest_event_decides_the_state():
    log = audit.collect_audit(audit_history())
    carla = log.find(guid=GUID)
    assert carla is not None
    assert carla.state == audit.AUDIT_STATE_ACTIVE  # deprovision then provision
    assert carla.suspended_at() == "2026-06-10"
    assert carla.suspended_by() == "admin-octocat"
    assert carla.reinstated_at() == "2026-06-24"
    assert carla.revoked_date() is None

    eve = log.find(guid=GONE_GUID)
    assert eve is not None
    assert eve.state == audit.AUDIT_STATE_SUSPENDED
    assert eve.suspended_by() == "hr-bot"
    assert eve.reinstated_at() is None
    assert eve.revoked_date() == "2026-06-18"

    bo = log.find(login="bo_acme")
    assert bo is not None
    assert bo.state == audit.AUDIT_STATE_REMOVED
    assert bo.removed_at() == "2026-07-05"
    assert bo.removed_by() == "admin-octocat"


def test_state_is_answered_as_of_a_date_not_as_of_now():
    """A month that closed before the event must not know about it."""
    carla = audit.collect_audit(audit_history()).find(guid=GUID)

    # Nothing had happened yet.
    assert carla.state_at(date(2026, 5, 31)) is None
    assert carla.suspended_at(date(2026, 5, 31)) is None

    # Suspended on 10 June, so June closes with her suspended...
    assert carla.state_at(date(2026, 6, 15)) == audit.AUDIT_STATE_SUSPENDED
    assert carla.revoked_date(date(2026, 6, 15)) == "2026-06-10"
    assert carla.reinstated_at(date(2026, 6, 15)) is None

    # ...and reinstated on the 24th, so by month end she is active again.
    assert carla.state_at(date(2026, 6, 30)) == audit.AUDIT_STATE_ACTIVE
    assert carla.revoked_date(date(2026, 6, 30)) is None
    assert carla.reinstated_at(date(2026, 6, 30)) == "2026-06-24"


def test_a_later_removal_does_not_reach_back_into_an_earlier_month():
    bo = audit.collect_audit(audit_history()).find(login="bo_acme")
    assert bo.state_at(date(2026, 6, 30)) is None       # removed in July
    assert bo.removed_at(date(2026, 6, 30)) is None
    assert bo.state_at(date(2026, 7, 31)) == audit.AUDIT_STATE_REMOVED
    assert bo.removed_at(date(2026, 7, 31)) == "2026-07-05"


def test_out_of_order_events_still_resolve_newest_last():
    log = audit.collect_audit(list(reversed(audit_history())))
    assert log.find(guid=GUID).state == audit.AUDIT_STATE_ACTIVE
    assert log.find(login="carla_acme").suspended_at() == "2026-06-10"


def test_guid_and_login_index_to_the_same_person():
    log = audit.collect_audit(audit_history())
    assert log.find(guid=GUID) is log.find(login="carla_acme")
    assert log.find(guid=GUID) is log.find(user_id=404)
    assert log.login_for_guid(GONE_GUID) == "eve_acme"
    assert log.login_for_guid("nobody") is None


def test_records_are_deduplicated_across_index_keys():
    log = audit.collect_audit(audit_history())
    assert len(log.records) == 3
    summary = log.summary()
    assert summary["events"] == 4
    assert summary["suspended"] == 1
    assert summary["removed"] == 1
    assert summary["logins_recovered"] == 2


def test_events_arriving_under_different_keys_merge_into_one_record():
    log = audit.collect_audit(
        [
            audit_event(audit.ACTION_REMOVE_MEMBER, user="zoe_acme", timestamp="2026-07-01T00:00:00Z"),
            audit_event(
                audit.ACTION_DEPROVISION,
                user="zoe_acme",
                scim_user_id=GUID,
                timestamp="2026-06-01T00:00:00Z",
            ),
        ]
    )
    assert len(log.records) == 1
    record = log.find(guid=GUID)
    assert record is log.find(login="zoe_acme")
    assert record.state == audit.AUDIT_STATE_REMOVED
    assert record.suspended_at() == "2026-06-01"


def test_round_trips_through_json_for_job_persistence():
    original = audit.collect_audit(audit_history())
    restored = audit.AuditLog.from_dict(original.as_dict())
    assert restored.summary() == original.summary()
    assert restored.login_for_guid(GONE_GUID) == "eve_acme"


def test_round_trip_keeps_alternate_keys_a_record_was_reachable_by():
    """A reprovisioned user gets a new GUID; a renamed one a new login.

    Both leave a record reachable under more keys than the single identity triple
    it settled on, and a job reloaded from disk has to resolve all of them or its
    re-exported CSV would silently differ from the original run's.
    """
    second_guid = "99999999-8888-7777-6666-555555555555"
    original = audit.collect_audit(
        [
            audit_event(
                audit.ACTION_DEPROVISION,
                user="old_handle",
                user_id=505,
                scim_user_id=GONE_GUID,
                timestamp="2026-06-01T00:00:00Z",
            ),
            audit_event(
                audit.ACTION_PROVISION,
                user="new_handle",
                user_id=505,
                scim_user_id=second_guid,
                timestamp="2026-06-20T00:00:00Z",
            ),
        ]
    )
    assert len(original.records) == 1
    restored = audit.AuditLog.from_dict(original.as_dict())

    assert len(restored.records) == 1
    for guid in (GONE_GUID, second_guid):
        assert restored.find(guid=guid) is not None, guid
    for login in ("old_handle", "new_handle"):
        assert restored.find(login=login) is not None, login
    assert restored.find(user_id=505) is restored.find(guid=second_guid)
    assert set(restored.users) == set(original.users)
    assert restored.login_for_guid(second_guid) == original.login_for_guid(second_guid)
    assert restored.event_count == 2


# --------------------------------------------------------------------------
# fetching
# --------------------------------------------------------------------------


async def test_one_phrase_per_action_bounded_by_the_lookback():
    api = fake_api()
    async with client_for(api) as client:
        log = await audit.fetch_audit_log(client, "acme", since="2025-12-01")
    assert log.error is None
    assert log.event_count == 4
    assert api.audit_phrases == [
        f"action:{action} created:>=2025-12-01" for action in audit.ACTIONS
    ]


async def test_no_lookback_means_no_date_bound():
    api = fake_api()
    async with client_for(api) as client:
        await audit.fetch_audit_log(client, "acme", since=None)
    assert api.audit_phrases[0] == f"action:{audit.ACTION_DEPROVISION}"


async def test_paging_stops_on_a_short_page():
    api = fake_api(audit_events=audit_history() * 60)  # 240 events, 3 full pages
    async with client_for(api) as client:
        log = await audit.fetch_audit_log(client, "acme", max_pages=5)
    assert log.event_count == 240
    assert log.truncated == []


async def test_running_out_of_pages_is_reported_as_truncated():
    api = fake_api(audit_events=[
        audit_event(audit.ACTION_DEPROVISION, user=f"user{i}", user_id=i)
        for i in range(250)
    ])
    async with client_for(api) as client:
        log = await audit.fetch_audit_log(client, "acme", max_pages=1)
    assert log.event_count == 100
    assert log.truncated == [audit.ACTION_DEPROVISION]


async def test_a_forbidden_audit_log_degrades_instead_of_raising():
    api = fake_api(audit_status=403)
    async with client_for(api) as client:
        log = await audit.fetch_audit_log(client, "acme")
    assert log.error is not None
    assert log.event_count == 0
    # One attempt only - the scope is missing, so the other actions would fail too.
    assert len(api.audit_phrases) == 1


# --------------------------------------------------------------------------
# the consolidated export
# --------------------------------------------------------------------------


async def test_audit_log_recovers_the_username_scim_has_forgotten():
    api = fake_api()
    result = await collected(api)
    report = report_for(result)

    # SCIM answers 404 for GONE_GUID, so without the audit log this row would be
    # the bare GUID. The deprovision event still names her.
    logins = {row["user_login"] for row in report.rows}
    assert "eve_acme" in logins
    assert GONE_GUID not in logins
    assert report.audit_logins_recovered == 1
    assert not report.unresolved_guids


async def test_without_the_audit_log_the_guid_is_all_there_is():
    api = fake_api()
    result = await collected(api, BASE.merge(fetch_audit_log=False))
    report = report_for(result)
    assert any(row["user_login"] == GONE_GUID for row in report.rows)
    assert result.audit.event_count == 0


async def test_a_suspension_is_reported_in_the_month_it_happened():
    api = fake_api()
    report = report_for(await collected(api))
    row = row_for(report, "eve_acme", "2026-06")
    assert row["user_status"] == "suspended"
    assert row["suspended_at"] == "2026-06-18"
    assert row["user_revoked_date"] == "2026-06-18"


async def test_a_month_that_closed_before_the_suspension_reports_them_active():
    """June must not know about a July event - that is the point of as-of dates."""
    api = fake_api(audit_events=[
        audit_event(
            audit.ACTION_DEPROVISION,
            user="ana_acme",
            user_id=101,
            timestamp="2026-07-20T09:00:00Z",
        )
    ])
    report = report_for(await collected(api))

    june = row_for(report, "ana_acme", "2026-06")
    assert june["user_status"] == "active"
    assert june["suspended_at"] is None
    assert june["user_revoked_date"] is None

    july = row_for(report, "ana_acme", "2026-07")
    assert july["user_status"] == "suspended"
    assert july["suspended_at"] == "2026-07-20"
    assert july["user_revoked_date"] == "2026-07-20"


async def test_a_reinstated_user_is_active_again_by_the_end_of_the_month():
    api = fake_api()
    report = report_for(await collected(api))
    # Suspended 10 June, reinstated 24 June, so June closes with her active.
    row = row_for(report, "carla_acme", "2026-06")
    assert row["user_status"] == "active"
    assert row["suspended_at"] == "2026-06-10"
    assert row["user_revoked_date"] is None


async def test_enterprise_removal_lands_in_its_own_month():
    api = fake_api()
    report = report_for(await collected(api))
    assert row_for(report, "bo_acme", "2026-06")["removed_at"] is None
    july = row_for(report, "bo_acme", "2026-07")
    assert july["removed_at"] == "2026-07-05"
    # No SCIM record for bo, so the audit log decides.
    assert july["user_status"] == "removed"
    assert report.removed_users == 1


async def test_scim_state_that_post_dates_the_month_does_not_reach_back():
    api = fake_api()
    result = await collected(api)
    # SCIM says suspended, but only as of 20 July - June was fine.
    result.scim_users[GUID] = result.scim_users[GUID].__class__(
        guid=GUID, found=True, user_name="carla@corp.example", active=False,
        last_modified="2026-07-20T12:00:00Z",
    )
    result.audit = audit.AuditLog()
    report = report_for(result)
    assert row_for(report, "carla@corp.example", "2026-06")["user_status"] == "active"
    july = row_for(report, "carla@corp.example", "2026-07")
    assert july["user_status"] == "suspended"
    assert july["user_revoked_date"] == "2026-07-20"


async def test_a_suspension_scim_confirms_still_gets_the_audit_log_date():
    api = fake_api()
    result = await collected(api)
    result.scim_users[GUID] = result.scim_users[GUID].__class__(
        guid=GUID, found=True, user_name="carla@corp.example", active=False,
        last_modified="2026-06-30T12:00:00Z",
    )
    result.audit = audit.collect_audit(
        [
            audit_event(
                audit.ACTION_DEPROVISION,
                user="carla_acme",
                scim_user_id=GUID,
                timestamp="2026-06-10T08:00:00Z",
            )
        ]
    )
    row = row_for(report_for(result), "carla_acme", "2026-07")
    assert row["user_status"] == "suspended"
    # The audit log dates the event; SCIM only knows when the record was touched.
    assert row["user_revoked_date"] == "2026-06-10"


async def test_scim_last_modified_is_the_fallback_when_audit_says_nothing():
    api = fake_api()
    result = await collected(api)
    result.scim_users[GUID] = result.scim_users[GUID].__class__(
        guid=GUID, found=True, user_name="carla@corp.example", active=False,
        last_modified="2026-06-30T12:00:00Z",
    )
    result.audit = audit.AuditLog()
    row = row_for(report_for(result), "carla@corp.example", "2026-07")
    assert row["user_status"] == "suspended"
    assert row["user_revoked_date"] == "2026-06-30"


async def test_an_unreadable_audit_log_leaves_the_columns_blank_and_warns():
    api = fake_api(audit_status=403)
    result = await collected(api)
    report = report_for(result)
    assert all(row["suspended_at"] is None for row in report.rows)
    assert any("audit log" in w.lower() for w in report.warnings)
    assert any("read:audit_log" in w for w in result.warnings)
    # Everything else still works.
    assert any(row["user_login"] == "ana_acme" for row in report.rows)


async def test_the_run_summary_counts_suspended_and_removed_users():
    api = fake_api()
    result = await collected(api)
    assert result.audit_summary["events"] == 4
    assert result.audit_summary["logins_recovered"] == 2
    report = report_for(result)
    assert report.suspended_users == 1
    assert report.removed_users == 1


@pytest.mark.parametrize("lookback,expected", [(180, "2025-12-03"), (0, None)])
def test_lookback_reaches_back_from_the_range_start(lookback, expected):
    settings = BASE.merge(audit_log_lookback_days=lookback)
    assert settings.audit_since("2026-06-01") == expected
