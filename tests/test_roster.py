"""The licence roster, the identity ledger and the per-user join."""

from __future__ import annotations

import itertools
import sys
import time

import pytest

from app import aggregate as agg
from app import audit_log
from app import identity as ident
from app.config import Settings
from app.engine import collect
from app.roster import is_copilot_license_row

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
    include_roster=True,
    ledger_enabled=False,
)


def seat(login: str, user_id: int, *, org: str = "acme", **extra):
    return {
        "assignee": {"login": login, "id": user_id, "node_id": f"U_{user_id}"},
        "organization": {"login": org, "id": 1},
        "plan_type": "enterprise",
        "created_at": "2026-06-15T00:00:00Z",
        "last_activity_at": None,
        "pending_cancellation_date": None,
        **extra,
    }


def usage_rows(_start: str, _end: str):
    """Only ana consumed credits; bo and cy did not appear in the usage export."""
    return [
        {"date": "2026-07-01", "organization": "acme", "user": "ana", "ai_credits": "12"},
        {"date": "2026-07-02", "organization": "acme", "user": "ana", "ai_credits": "8"},
    ]


def rename_event(
    *,
    old_login: str,
    new_login: str,
    user_id: int | None = None,
    idp_username: str | None = None,
    name_id: str | None = None,
    ts: int = 1_780_000_000_000,
):
    """A ``user.rename`` audit entry, shaped like the real payload."""
    return {
        "@timestamp": ts,
        "created_at": ts,
        "action": "user.rename",
        "actor": "acme_admin",
        "actor_id": 1,
        "user": new_login,
        "old_login": old_login,
        "user_id": user_id,
        "external_identity_nameid": name_id,
        "external_identity_username": idp_username,
    }


def identity_event(
    action: str,
    *,
    login: str,
    user_id: int | None = None,
    idp_username: str | None = None,
    name_id: str | None = None,
    ts: int = 1_780_000_000_000,
):
    """An ``external_identity.*`` audit entry."""
    return {
        "@timestamp": ts,
        "created_at": ts,
        "action": action,
        "actor": "acme_admin",
        "user": login,
        "user_id": user_id,
        "external_identity_nameid": name_id,
        "external_identity_username": idp_username,
    }


def licence_rows(_start: str, _end: str):
    return [
        {
            "date": "2026-07-01",
            "product": "copilot",
            "sku": "copilot_enterprise_seat",
            "unit_type": "user_month",
            "quantity": "1",
            "net_amount": "39",
            "username": "ana",
            "organization": "acme",
        },
        {
            "date": "2026-07-01",
            "product": "copilot",
            "sku": "copilot_enterprise_seat",
            "unit_type": "user_month",
            "quantity": "1",
            "net_amount": "39",
            "username": "bo",
            "organization": "acme",
        },
        {
            "date": "2026-07-01",
            "product": "copilot",
            "sku": "ai_credits",
            "unit_type": "credit",
            "quantity": "12",
            "net_amount": "0.12",
            "username": "ana",
            "organization": "acme",
        },
    ]


# ------------------------------------------------------------------ schema


def test_license_rows_are_told_apart_from_credit_usage():
    licences = [row for row in licence_rows("", "") if is_copilot_license_row(row)]
    assert [row["username"] for row in licences] == ["ana", "bo"]


def test_non_copilot_rows_are_ignored():
    assert not is_copilot_license_row(
        {"product": "actions", "sku": "actions_linux", "unit_type": "minute"}
    )


# ---------------------------------------------------------------- identity


def test_scim_style_logins_are_recognised_as_opaque():
    assert ident.is_opaque_login("7f3c9d2a-1b4e-4c8a-9f6d-2e5b8c1a4d7f")
    assert ident.is_opaque_login("ghost")
    assert not ident.is_opaque_login("ana")
    assert not ident.is_opaque_login("ana_acme")


def test_a_deprovisioned_emu_handle_is_recognised_as_opaque():
    """What an EMU login becomes once the account is gone: hex plus the shortcode."""
    assert ident.is_opaque_login("aa2bbd3898b8910656bb0eaadd1c25_LTIMGHCE")
    assert ident.is_opaque_login("4fa7148c4a46637ec5f0b1393f58ae_ACME")
    # Real handles that merely look similar must survive.
    assert not ident.is_opaque_login("Subhra-10834188_LTIMGHCE")
    assert not ident.is_opaque_login("decaf_acme")
    assert not ident.is_opaque_login("ana_acme")


def test_ledger_joins_a_renamed_user_to_their_original_login():
    ledger = ident.Ledger()
    ledger.observe(ident.Identity(user_id=42, login="ana", name="Ana Diaz"))
    # The account is deprovisioned and the login becomes a SCIM identifier.
    ledger.observe(
        ident.Identity(user_id=42, login="7f3c9d2a-1b4e-4c8a-9f6d-2e5b8c1a4d7f", sources=["usage"])
    )

    resolved = ledger.resolve("7f3c9d2a-1b4e-4c8a-9f6d-2e5b8c1a4d7f")
    assert resolved is not None
    assert resolved.user_id == 42
    # The readable handle wins over the opaque one, and history is kept.
    assert resolved.display_name == "Ana Diaz"
    assert "7f3c9d2a-1b4e-4c8a-9f6d-2e5b8c1a4d7f" in resolved.aliases


def test_ledger_bridges_an_audit_rename_to_a_saml_identity():
    """The audit log carries the IdP identity, which joins it to consumed-licences."""
    ledger = ident.Ledger()
    ledger.observe(
        ident.from_consumed_license(
            {
                "github_com_login": "bo",
                "github_com_name": "Bo Chen",
                "github_com_saml_name_id": "bo@acme.com",
                "github_com_member_roles": ["acme:Member"],
            }
        )
    )
    ledger.observe(
        ident.from_audit_event(
            rename_event(
                old_login="bo",
                new_login="aa2bbd3898b8910656bb0eaadd1c25_acme",
                user_id=77,
                idp_username="bo@acme.com",
            )
        )
    )
    ledger.observe(
        ident.from_audit_event(
            identity_event(
                "external_identity.deprovision",
                login="aa2bbd3898b8910656bb0eaadd1c25_acme",
                user_id=77,
                idp_username="bo@acme.com",
            )
        )
    )

    by_hash = ledger.resolve("aa2bbd3898b8910656bb0eaadd1c25_acme")
    assert by_hash is not None
    assert by_hash.display_name == "Bo Chen"
    assert by_hash.user_id == 77
    assert by_hash.active is False
    assert ledger.resolve("bo") is by_hash
    assert by_hash.organizations == ["acme"]


def test_a_rename_chain_collapses_to_one_person():
    """Several hops must leave one identity holding every handle it ever wore."""
    ledger = ident.Ledger()
    for old, new in (("ana", "ana-diaz"), ("ana-diaz", "adiaz_acme")):
        ledger.observe(
            ident.from_audit_event(rename_event(old_login=old, new_login=new, user_id=42))
        )

    assert len(ledger) == 1
    record = ledger.resolve("ana")
    assert record is not None
    assert record.user_id == 42
    assert ledger.resolve("ana-diaz") is record
    assert ledger.resolve("adiaz_acme") is record


def test_an_audit_event_does_not_claim_a_scim_id():
    """Recording an opaque handle as `scim_id` here would let a second opaque handle
    for the same person read as a contradiction and block the merge."""
    observation = ident.from_audit_event(
        rename_event(
            old_login="dee_acme",
            new_login="aa2bbd3898b8910656bb0eaadd1c25_acme",
            user_id=9,
            idp_username="dee@acme.com",
        )
    )
    assert observation.scim_id is None
    assert observation.scim_external_id == "dee@acme.com"
    assert observation.emails == ["dee@acme.com"]
    assert set(observation.aliases) == {"dee_acme", "aa2bbd3898b8910656bb0eaadd1c25_acme"}
    # The readable handle is what a human should see, not the hash it became.
    assert observation.display_name == "dee_acme"


def test_an_audit_event_without_a_usable_subject_is_ignored():
    assert ident.from_audit_event({"action": "user.rename"}) is None
    assert ident.from_audit_event({}) is None


def test_ledger_round_trips_through_disk(tmp_path):
    ledger = ident.Ledger()
    ledger.observe(ident.Identity(user_id=7, login="cy", name="Cy Patel"))
    ledger.save("acme", tmp_path)

    reloaded = ident.Ledger.load("acme", tmp_path)
    assert reloaded.resolve(7).name == "Cy Patel"
    assert reloaded.resolve("cy").user_id == 7


# ------------------------------------------------------------------ roster


@pytest.mark.asyncio
async def test_zero_usage_licence_holders_appear_in_the_user_report():
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1), seat("bo", 2), seat("cy", 3)],
    )
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )

    assert result.roster is not None
    report = agg.user_report(result.rows, result.schema, result.roster)
    by_login = {user["login"]: user for user in report["users"]}

    # All three licence holders are listed, not just the one with usage.
    assert set(by_login) == {"ana", "bo", "cy"}
    assert by_login["ana"]["credits"] == 20.0
    assert by_login["ana"]["seat_status"] == "active"
    assert by_login["ana"]["user_status"] == "active"
    assert by_login["bo"]["credits"] == 0.0
    assert by_login["bo"]["seat_status"] == "active"
    assert by_login["bo"]["user_status"] == "inactive"
    assert by_login["cy"]["user_status"] == "inactive"
    assert report["totals"]["licensed"] == 3
    assert report["totals"]["licensed_inactive"] == 2
    assert report["totals"]["user_status_counts"] == {"active": 1, "inactive": 2}


@pytest.mark.asyncio
async def test_usage_from_a_removed_user_resolves_back_to_a_person():
    """A user removed mid-cycle shows up in usage under a hashed handle, not a name."""
    hashed = "aa2bbd3898b8910656bb0eaadd1c25_acme"

    def rows(_start: str, _end: str):
        return [
            {"date": "2026-07-01", "organization": "acme", "user": hashed, "ai_credits": "30"}
        ]

    api = FakeGitHub(
        rows_for=rows,
        license_rows_for=lambda _s, _e: [],
        seats=[seat("ana", 1)],
        consumed_licenses=[
            {
                "github_com_login": "dee",
                "github_com_name": "Dee Okafor",
                "github_com_saml_name_id": "dee@acme.com",
            }
        ],
        audit_events=[
            rename_event(
                old_login="dee",
                new_login=hashed,
                user_id=55,
                idp_username="dee@acme.com",
            )
        ],
    )
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )

    report = agg.user_report(result.rows, result.schema, result.roster)
    orphan = next(u for u in report["users"] if u["credits"] == 30.0)

    # The hashed handle in the report is resolved back to the real person.
    assert orphan["display_name"] == "Dee Okafor"
    assert orphan["report_login"] == hashed
    assert orphan["identity_resolved"] is True
    assert orphan["seat_status"] == "none"
    assert orphan["user_status"] == "active"
    assert report["totals"]["identities_resolved"] == 1


@pytest.mark.asyncio
async def test_the_audit_log_is_queried_per_action_with_a_created_bound():
    """Without an explicit `created:` the API silently returns only three months."""
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1)],
    )
    await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )

    phrases = [url for _method, url in api.calls if "audit-log" in url]
    assert all("created%3A%3E%3D" in url or "created:>=" in url for url in phrases)
    # One query per action, never a combined phrase, so a category the token cannot read
    # fails on its own rather than taking the readable ones down with it. Matched up to the
    # `created:` bound, so an action name that prefixes another cannot satisfy it by accident.
    for action in (*audit_log.AUDIT_ACTIONS, *audit_log.SEAT_REVOCATION_ACTIONS):
        queried = [
            url for url in phrases if f"{action}+created" in url or f"{action} created" in url
        ]
        assert len(queried) == 1, action


def test_an_unusable_lookback_window_falls_back_to_full_retention():
    """A zero or negative window must not silently collapse to a one-day query."""
    full = audit_log.since_date(audit_log.MAX_LOOKBACK_DAYS)

    assert audit_log.since_date(9999) == full, "retention ceiling not applied"
    assert audit_log.since_date(0) == full
    assert audit_log.since_date(-5) == full
    assert audit_log.since_date(30) > full, "a valid window must still be honoured"


@pytest.mark.asyncio
async def test_the_audit_log_follows_its_link_cursor():
    """Pagination is a Link header cursor, not page=N."""
    events = [
        rename_event(old_login=f"old{i}", new_login=f"new{i}", user_id=1000 + i)
        for i in range(7)
    ]
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=lambda _s, _e: [],
        audit_events=events,
        audit_page_size=3,
    )
    settings = BASE.merge(audit_lookback_days=30)
    result = await collect(
        settings, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )

    assert result.roster is not None
    # Every page was walked, so every renamed handle resolves.
    for i in range(7):
        assert result.roster.ledger.resolve(f"old{i}") is not None
    rename_calls = [url for _m, url in api.calls if "action%3Auser.rename" in url]
    assert len(rename_calls) > 1, "the cursor was never followed"


@pytest.mark.asyncio
async def test_an_unreadable_audit_log_warns_instead_of_failing():
    """read:audit_log is a different scope from the billing permission, so a token
    that works everywhere else can still be refused here."""
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1)],
        audit_status=403,
    )
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )

    assert result.roster is not None
    assert {r.login for r in result.roster.seats.values()} == {"ana", "bo"}
    assert any("read:audit_log" in w for w in result.warnings)
    assert "audit_log" not in result.roster.sources


@pytest.mark.asyncio
async def test_a_partly_readable_audit_log_still_applies_what_it_got():
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=lambda _s, _e: [],
        audit_events=[rename_event(old_login="ana", new_login="ana_acme", user_id=3)],
        audit_action_status={"external_identity.update": 403},
    )
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )

    assert result.roster is not None
    assert result.roster.ledger.resolve("ana") is not None
    assert "audit_log" in result.roster.sources
    assert any("some login history may be missing" in w for w in result.warnings)


@pytest.mark.asyncio
async def test_roster_survives_an_unavailable_seat_endpoint():
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats_status=403,
        audit_status=403,
    )
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )

    # The licence export alone still yields the roster.
    assert result.roster is not None
    assert {r.login for r in result.roster.seats.values()} == {"ana", "bo"}
    assert any("seat roster unavailable" in w.lower() for w in result.warnings)


@pytest.mark.asyncio
async def test_licensed_days_come_from_the_licence_export():
    def two_days(_start: str, _end: str):
        rows = licence_rows("", "")[:2]
        return rows + [{**rows[1], "date": "2026-07-02"}]

    api = FakeGitHub(rows_for=usage_rows, license_rows_for=two_days, seats=[])
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )

    seats = {record.login: record for record in result.roster.seats.values()}
    assert seats["ana"].licensed_days == 1
    assert seats["bo"].licensed_days == 2
    assert seats["bo"].license_cost == 78.0


@pytest.mark.asyncio
async def test_roster_can_be_switched_off():
    api = FakeGitHub(rows_for=usage_rows, license_rows_for=licence_rows, seats=[seat("bo", 2)])
    result = await collect(
        BASE,
        "acme",
        "2026-07-01",
        "2026-07-03",
        mode="range",
        transport=api.transport(),
        include_roster=False,
    )
    assert result.roster is None
    assert api.created == 1  # only the ai_credit export


# ------------------------------------------------------------------- output


@pytest.mark.asyncio
async def test_users_csv_lists_every_licence_holder():
    api = FakeGitHub(
        rows_for=usage_rows, license_rows_for=licence_rows, seats=[seat("ana", 1), seat("cy", 3)]
    )
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )
    csv_text = agg.users_to_csv(agg.user_report(result.rows, result.schema, result.roster))

    lines = csv_text.strip().splitlines()
    assert lines[0].startswith(
        "display_name,login,user_id,seat_status,user_status,account_status,"
        "user_revoked_date,licensed,credits"
    )
    assert "organizations,assigned_by" in lines[0]
    assert len(lines) == 4  # header + ana + bo + cy
    # Nobody was deprovisioned here, so the revoked-date cell is empty for all of them.
    assert any(line.startswith("bo,bo,,revoked,inactive,unknown,,True,0") for line in lines)
    # Every licence here was billed to an organisation, so that is what the column says.
    assert all("org:acme" in line for line in lines[1:])


def test_user_report_without_a_roster_still_lists_usage():
    rows = usage_rows("", "")
    schema = agg.detect_schema(rows, list(rows[0]))
    report = agg.user_report(rows, schema, None)
    assert len(report["users"]) == 1
    assert report["users"][0]["seat_status"] == "none"
    assert report["users"][0]["user_status"] == "active"
    assert report["users"][0]["account_status"] == "unknown"
    assert report["roster"] is None


@pytest.mark.asyncio
async def test_long_ranges_skip_the_31_day_capped_licence_export():
    api = FakeGitHub(
        rows_for=usage_rows, license_rows_for=licence_rows, seats=[seat("ana", 1)]
    )
    result = await collect(
        BASE, "acme", "2026-05-01", "2026-07-03", mode="range", transport=api.transport()
    )

    assert "license_report" not in result.roster.sources
    assert any("limited to 31 days" in w for w in result.roster.warnings)
    # The seat roster still provides entitlement.
    assert {r.login for r in result.roster.seats.values()} == {"ana"}
    assert api.created == 1


def test_a_late_bridging_observation_collapses_earlier_records(tmp_path):
    """One person seen through three sources must not end up as three rows.

    Each observation is minted before it is linkable to the others: the usage report
    only knows a login, the consumed-licences row only a SAML NameID, and only the
    audit rename carries both plus the handle the login became.
    """
    hashed = "aa2bbd3898b8910656bb0eaadd1c25_acme"
    ledger = ident.Ledger()
    ledger.observe(ident.from_usage_login("dee_acme"))
    ledger.observe(
        ident.from_consumed_license(
            {
                "github_com_login": "",
                "github_com_name": "Dee Okafor",
                "github_com_saml_name_id": "dee@acme.com",
            }
        )
    )
    ledger.observe(
        ident.from_audit_event(
            rename_event(
                old_login="dee_acme",
                new_login=hashed,
                user_id=31,
                idp_username="dee@acme.com",
            )
        )
    )

    assert len(ledger) == 1
    ledger.save("acme", tmp_path)

    reloaded = ident.Ledger.load("acme", tmp_path)
    assert len(reloaded) == 1
    by_login = reloaded.resolve("dee_acme")
    by_saml = reloaded.resolve("dee@acme.com")
    by_hash = reloaded.resolve(hashed)
    assert by_login is by_saml is by_hash
    assert by_login.display_name == "Dee Okafor"


def test_a_ledger_written_with_duplicates_self_heals_on_load(tmp_path):
    """Ledgers written before duplicates were collapsed must repair themselves."""
    path = ident.Ledger.path_for("acme", tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '{"enterprise": "acme", "identities": ['
        '{"login": "dee_acme", "sources": ["usage_report"]},'
        '{"login": "dee_acme", "name": "Dee Okafor", "user_id": 9,'
        ' "saml_name_id": "dee@acme.com", "sources": ["consumed_licenses"]}]}'
    )

    reloaded = ident.Ledger.load("acme", tmp_path)
    assert len(reloaded) == 1
    resolved = reloaded.resolve("dee_acme")
    assert resolved.user_id == 9
    assert resolved.display_name == "Dee Okafor"
    assert set(resolved.sources) == {"usage_report", "consumed_licenses"}


def test_a_shared_team_mailbox_does_not_merge_two_people(tmp_path):
    """An email is a lookup hint, never grounds for collapsing two records."""
    ledger = ident.Ledger()
    ledger.observe(ident.Identity(user_id=1, login="alice", name="Alice A",
                                  emails=["team@acme.com"]))
    ledger.observe(ident.Identity(user_id=2, login="bob", name="Bob B",
                                  emails=["team@acme.com"]))
    assert len(ledger) == 2

    ledger.save("acme", tmp_path)
    reloaded = ident.Ledger.load("acme", tmp_path)
    assert len(reloaded) == 2
    assert reloaded.resolve("alice").name == "Alice A"
    assert reloaded.resolve("bob").name == "Bob B"


def test_a_released_and_reused_login_does_not_merge_two_people():
    """Two user IDs are definitively two people, whatever login they share."""
    ledger = ident.Ledger()
    ledger.observe(ident.Identity(user_id=10, login="temp", name="First Holder"))
    ledger.observe(ident.Identity(user_id=11, login="temp", name="Second Holder"))

    assert len(ledger) == 2
    assert ledger.resolve(10).name == "First Holder"
    assert ledger.resolve(11).name == "Second Holder"


def test_an_email_local_part_never_fuses_two_people():
    """`resolve` may guess `dee@acme.com` -> `dee`, but a merge must not."""
    ledger = ident.Ledger()
    ledger.observe(ident.Identity(user_id=1, login="dee", name="Dee One"))
    ledger.observe(ident.Identity(user_id=2, login="dee_acme", name="Dee Two",
                                  scim_external_id="dee@corp.example"))

    assert len(ledger) == 2
    # The forgiving lookup still works for a human searching the UI.
    assert ledger.resolve("dee@somewhere.example").name == "Dee One"


def test_many_records_sharing_a_strong_id_collapse_without_recursing():
    """Collapsing is iterative; a deep chain must not hit the recursion limit."""
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(1000)
    try:
        ledger = ident.Ledger(
            ident.Identity(login=f"u{i}", saml_name_id="shared@acme.com")
            for i in range(1500)
        )
    finally:
        sys.setrecursionlimit(limit)
    assert len(ledger) == 1


def test_observing_a_known_person_does_not_rescan_the_ledger():
    """Steady-state observe must stay O(1)-ish, or a roster pass goes quadratic."""
    size = 4000
    ledger = ident.Ledger(
        ident.Identity(user_id=i, login=f"user{i}") for i in range(size)
    )
    start = time.perf_counter()
    for i in range(size):
        ledger.observe(ident.Identity(user_id=i, login=f"user{i}", sources=["usage"]))
    elapsed = time.perf_counter() - start

    assert len(ledger) == size
    # Generous bound: the quadratic version took ~14s for this input.
    assert elapsed < 2.0, f"observe looks quadratic again: {elapsed:.2f}s for {size}"


def test_a_bare_login_does_not_fuse_two_contradicting_records():
    """A weak match on two records that contradict each other proves nothing."""
    ledger = ident.Ledger()
    ledger.observe(ident.Identity(login="shared", name="Pat", saml_name_id="pat@x"))
    ledger.observe(ident.Identity(login="other", name="Quinn", saml_name_id="quinn@x",
                                  aliases=["shared"]))
    ledger.observe(ident.from_usage_login("shared"))

    assert len(ledger) == 2
    assert sorted(i.display_name for i in ledger.all()) == ["Pat", "Quinn"]


def test_a_key_upgrade_absorbs_the_incumbent_instead_of_evicting_it():
    """Re-keying must never overwrite whoever already occupies the new key."""
    ledger = ident.Ledger()
    ledger.observe(ident.Identity(user_id=5, login="alice", name="Alice Alvarez",
                                  saml_name_id="a@x", organizations=["eng"]))
    ledger.observe(ident.Identity(login="bob", scim_id="Y", organizations=["ops"]))
    # This observation asserts that account 5 and SCIM resource Y are one account.
    ledger.observe(ident.Identity(user_id=5, scim_id="Y"))

    record = ledger.resolve("alice")
    assert record is not None, "the incumbent was evicted"
    assert len(ledger) == 1
    assert {"alice", "bob"} <= set(record.aliases)
    assert set(record.organizations) == {"eng", "ops"}
    assert ledger.resolve("bob") is record
    assert ledger.resolve("Y") is record


def test_a_changed_saml_name_id_does_not_split_one_github_account():
    """A domain migration re-issues the NameID; the numeric user ID still rules."""
    ledger = ident.Ledger()
    ledger.observe(ident.Identity(user_id=7, login="ren", saml_name_id="ren@old.example"))
    ledger.observe(ident.Identity(user_id=7, login="ren", saml_name_id="ren@new.example"))
    assert len(ledger) == 1


def test_a_reissued_identity_is_kept_apart_rather_than_guessed_at():
    """The irreducible ambiguity, resolved on the safe side.

    Same handle, different SAML NameID, nothing else in common: that is either one
    person whose IdP identity was re-issued, or a handle that was released and given
    to somebody else. Nothing in the data distinguishes them. Splitting leaves a
    visible duplicate row; fusing silently erases a person and misattributes their
    credits, so the ledger splits and the roster reports it.
    """
    ledger = ident.Ledger()
    ledger.observe(
        ident.from_consumed_license(
            {"github_com_login": "dee_acme", "github_com_name": "Dee Okafor",
             "github_com_saml_name_id": "dee@acme.com"}
        )
    )
    ledger.observe(
        ident.from_consumed_license(
            {"github_com_login": "dee_acme", "github_com_name": "Dee Okafor",
             "github_com_saml_name_id": "dee@newcorp.example"}
        )
    )
    assert len(ledger) == 2
    # Nobody's identifiers were overwritten by the other record.
    assert {i.saml_name_id for i in ledger.all()} == {"dee@acme.com", "dee@newcorp.example"}


def test_a_recycled_handle_never_fuses_two_people_without_numeric_ids():
    """The destructive half of that ambiguity, across two full roster passes.

    `from_consumed_license` and `from_usage_login` never supply a numeric user ID, and
    an audit event is not guaranteed to carry one either, so an EMU enterprise cannot
    rely on it to keep people apart.
    """

    def roster_pass(ledger, *, login, name, name_id, hashed):
        ledger.observe(ident.from_usage_login(hashed))
        ledger.observe(
            ident.from_consumed_license(
                {"github_com_login": login, "github_com_name": name,
                 "github_com_saml_name_id": name_id}
            )
        )
        ledger.observe(
            ident.from_audit_event(
                rename_event(old_login=login, new_login=hashed, idp_username=name_id)
            )
        )

    ledger = ident.Ledger()
    roster_pass(ledger, login="contractor", name="Ana Alvarez",
                name_id="ana@acme.com", hashed="6b1f0e427c3d4a199e528d0a3f7c1b64_acme")
    assert len(ledger) == 1
    roster_pass(ledger, login="contractor", name="Bo Baxter",
                name_id="bo@acme.com", hashed="c4a7d9e12f684b538a071e9d6c2b5f30_acme")

    assert len(ledger) == 2, "a recycled handle fused two people"
    assert {i.display_name for i in ledger.all()} == {"Ana Alvarez", "Bo Baxter"}


def test_an_audit_user_id_keeps_a_recycled_handle_apart():
    """When the audit log does supply the numeric ID, it settles the question outright."""
    ledger = ident.Ledger()
    ledger.observe(
        ident.from_audit_event(
            rename_event(old_login="contractor", new_login="ana_acme", user_id=101,
                         idp_username="ana@acme.com")
        )
    )
    ledger.observe(
        ident.from_audit_event(
            rename_event(old_login="contractor", new_login="bo_acme", user_id=202,
                         idp_username="bo@acme.com")
        )
    )

    assert len(ledger) == 2
    assert ledger.resolve("ana_acme").user_id == 101
    assert ledger.resolve("bo_acme").user_id == 202


def test_a_login_never_outvotes_a_strong_identifier():
    """A login gets no vote: this ledger holds history, so a departed user's record
    keeps its handle forever and a recycled handle is indistinguishable from a
    re-issued identity."""
    assert ident.Ledger._conflicts(
        ident.Identity(login="same", saml_name_id="a@x", scim_id="S1"),
        ident.Identity(login="same", saml_name_id="b@x", scim_id="S2"),
    )
    # Agreement anywhere strong still wins, however much else was re-issued.
    assert not ident.Ledger._conflicts(
        ident.Identity(login="one", saml_name_id="a@x", scim_id="S"),
        ident.Identity(login="two", saml_name_id="b@x", scim_id="S"),
    )


def test_key_collisions_always_mean_the_same_person():
    """`_insert` absorbs on collision, which is only safe while this holds."""
    values = {
        "user_id": [None, 0, 5, 6],
        "saml_name_id": [None, "a@x", "b@x"],
        "scim_external_id": [None, "e1", "e2"],
        "scim_id": [None, "s1", "s2"],
        "login": ["ann", "bea"],
    }
    records = [
        ident.Identity(**dict(zip(values, combo)))
        for combo in itertools.product(*values.values())
    ]
    by_key: dict[str, list[ident.Identity]] = {}
    for record in records:
        by_key.setdefault(record.key, []).append(record)

    for group in by_key.values():
        for left, right in itertools.combinations(group, 2):
            assert not ident.Ledger._conflicts(left, right), (left.as_dict(), right.as_dict())

    for left, right in itertools.combinations(records, 2):
        assert ident.Ledger._conflicts(left, right) == ident.Ledger._conflicts(right, left)


def test_the_deprovisioned_emu_bridge_leaves_no_orphan():
    """The hashed handle in the report must join the person the audit log names."""
    hashed = "aa2bbd3898b8910656bb0eaadd1c25_acme"
    ledger = ident.Ledger()
    ledger.observe(ident.from_usage_login(hashed))
    ledger.observe(
        ident.from_consumed_license(
            {"github_com_login": "dee", "github_com_name": "Dee Okafor",
             "github_com_saml_name_id": "dee@acme.com"}
        )
    )
    ledger.observe(
        ident.from_audit_event(
            rename_event(old_login="dee", new_login=hashed, user_id=12,
                         idp_username="dee@acme.com")
        )
    )

    assert len(ledger) == 1, "the usage record was left as an orphan"
    assert ledger.resolve(hashed).display_name == "Dee Okafor"


def test_a_recycled_login_resolves_to_its_current_holder(tmp_path):
    """A released handle belongs to whoever holds it now, not whoever held it first.

    Otherwise the new hire's credits are billed to the person who was renamed, and if
    the new hire has no seat their row vanishes from the roster entirely.
    """
    ledger = ident.Ledger()
    ledger.observe(ident.Identity(user_id=1005, login="user5", name="Person Five"))
    ledger.observe(ident.Identity(user_id=1005, login="user5_old"))
    ledger.observe(ident.Identity(user_id=9999, login="user5", name="New Hire"))

    assert len(ledger) == 2
    assert ledger.resolve("user5").user_id == 9999
    assert ledger.resolve("user5_old").user_id == 1005
    assert ledger.resolve(1005).display_name == "Person Five"

    ledger.save("acme", tmp_path)
    reloaded = ident.Ledger.load("acme", tmp_path)
    assert reloaded.resolve("user5").user_id == 9999
    assert reloaded.resolve("user5_old").user_id == 1005


def test_a_recycled_login_keeps_each_persons_credits_apart():
    """The end-to-end symptom of the index tiering: no misattributed usage."""
    ledger = ident.Ledger()
    ledger.observe(ident.Identity(user_id=1005, login="user5", name="Person Five"))
    ledger.observe(ident.Identity(user_id=1005, login="user5_old"))
    ledger.observe(ident.Identity(user_id=9999, login="user5", name="New Hire"))

    rows = [
        {"date": "2026-07-01", "user": "user5_old", "ai_credits": "20"},
        {"date": "2026-07-01", "user": "user5", "ai_credits": "10"},
    ]
    schema = agg.detect_schema(rows, ["date", "user", "ai_credits"])
    report = agg.user_report(rows, schema, _RosterStub(ledger))
    by_name = {u["display_name"]: u["credits"] for u in report["users"]}

    assert by_name == {"Person Five": 20.0, "New Hire": 10.0}


class _RosterStub:
    """Just enough of a Roster for user_report: a ledger and no seats."""

    def __init__(self, ledger):
        self.ledger = ledger
        self.seats = {}

    def summary(self):
        return {"licensed_users": 0}


@pytest.mark.asyncio
async def test_a_contested_handle_is_reported_as_a_warning():
    """The split is only safe if an admin can see it, so the roster says so."""
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=lambda _s, _e: [],
        seats=[],
        consumed_licenses=[
            {"github_com_login": "contractor", "github_com_name": "Ana Alvarez",
             "github_com_saml_name_id": "ana@acme.com"},
            {"github_com_login": "contractor", "github_com_name": "Bo Baxter",
             "github_com_saml_name_id": "bo@acme.com"},
        ],
    )
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )

    warning = next(w for w in result.roster.warnings if "claimed by more than one" in w)
    assert "contractor" in warning
    assert "Ana Alvarez" in warning and "Bo Baxter" in warning


# ------------------------------------------------- seat snapshot vs. window
#
# /copilot/billing/seats answers "who is billed right now". Reporting a past month
# through it counted every seat assigned since, which is what turned a month with
# ~3,200 licence holders into a ~16,000 row report.


WINDOW = ("2026-07-01", "2026-07-03")


async def roster_for(seats, **kwargs):
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=kwargs.pop("license_rows_for", licence_rows),
        seats=seats,
        **kwargs,
    )
    return await collect(
        BASE, "acme", *WINDOW, mode="range", transport=api.transport()
    )


@pytest.mark.asyncio
async def test_a_seat_assigned_after_the_window_is_not_a_licence_holder():
    result = await roster_for(
        [seat("ana", 1), seat("late", 9, created_at="2026-09-01T00:00:00Z")],
        license_rows_for=lambda _s, _e: [],
    )

    assert {r.login for r in result.roster.seats.values()} == {"ana"}
    assert any("assigned after" in w for w in result.roster.warnings)


@pytest.mark.asyncio
async def test_a_seat_cancelled_before_the_window_is_not_a_licence_holder():
    result = await roster_for(
        [
            seat("ana", 1),
            seat("gone", 9, pending_cancellation_date="2026-06-01T00:00:00Z"),
        ],
        license_rows_for=lambda _s, _e: [],
    )

    assert {r.login for r in result.roster.seats.values()} == {"ana"}


@pytest.mark.asyncio
async def test_a_seat_starting_inside_the_window_is_licensed_for_part_of_it():
    """Boundaries count: a seat that starts on the last day still covers that day."""
    result = await roster_for(
        [
            seat("mid", 1, created_at="2026-07-02T00:00:00Z"),
            seat("edge", 2, created_at="2026-07-03T00:00:00Z"),
        ],
        license_rows_for=lambda _s, _e: [],
    )

    days = {r.login: r.licensed_days for r in result.roster.seats.values()}
    assert days == {"mid": 2, "edge": 1}


@pytest.mark.asyncio
async def test_the_licence_count_follows_the_window_not_the_seat_snapshot():
    """The reported shape of the bug: a small month behind a large current roster."""
    in_window = [seat("ana", 1), seat("bo", 2)]
    assigned_later = [
        seat(f"later{n}", 100 + n, created_at="2026-09-01T00:00:00Z") for n in range(20)
    ]
    result = await roster_for(in_window + assigned_later)

    report = agg.user_report(result.rows, result.schema, result.roster)

    assert {r.login for r in result.roster.seats.values()} == {"ana", "bo"}
    assert len(report["users"]) == 2
    assert report["totals"]["licensed"] == 2
    assert all(u["licensed_days"] > 0 for u in report["users"])


@pytest.mark.asyncio
async def test_a_seat_outside_the_window_still_teaches_the_identity_ledger():
    """Excluding a seat from entitlement must not cost us the identity behind it."""
    result = await roster_for(
        [seat("ana", 1), seat("late", 9, created_at="2026-09-01T00:00:00Z")],
        license_rows_for=lambda _s, _e: [],
    )

    assert result.roster.ledger.resolve("late") is not None
    assert result.roster.ledger.resolve("late").user_id == 9


@pytest.mark.asyncio
async def test_an_undated_window_keeps_every_seat():
    """With no usable window there is nothing to test a seat against, so keep it."""
    from app.roster import _seat_covers_window

    late = seat("late", 9, created_at="2026-09-01T00:00:00Z")
    assert _seat_covers_window(late, "", "") is True
    assert _seat_covers_window(late, "not-a-date", "also-not") is True
    assert _seat_covers_window(late, *WINDOW) is False


# ------------------------------------------------------ pending cancellation
#
# The seats API answers "who is billed right now", and its pending cancellation
# is the end of the *current* billing cycle - the last day of this month. Read
# against a past window it looked like a licence that ended inside that window.


def cancellation_cell(report, login: str) -> str:
    """The one cancellation column, as the CSV and the browser table render it."""
    user = next(u for u in report["users"] if u["login"] == login)
    return agg.format_pending_cancellation(user)


@pytest.mark.asyncio
async def test_a_cancellation_after_the_window_is_marked_as_such():
    result = await roster_for(
        [seat("ana", 1, pending_cancellation_date="2026-08-31T00:00:00Z")],
        license_rows_for=lambda _s, _e: [],
    )
    report = agg.user_report(result.rows, result.schema, result.roster)
    ana = next(u for u in report["users"] if u["login"] == "ana")

    # Stored as a plain date, reported as a date that belongs to another window.
    assert ana["pending_cancellation_date"] == "2026-08-31"
    assert ana["pending_cancellation_after_window"] is True
    assert cancellation_cell(report, "ana") == "2026-08-31 (after window)"
    assert "2026-08-31 (after window)" in agg.users_to_csv(report)
    # A cancellation beyond the window takes nothing away from it.
    assert ana["licensed_days"] == 3


@pytest.mark.asyncio
async def test_a_cancellation_inside_the_window_is_reported_plainly():
    result = await roster_for(
        [seat("ana", 1, pending_cancellation_date="2026-07-02T00:00:00Z")],
        license_rows_for=lambda _s, _e: [],
    )
    report = agg.user_report(result.rows, result.schema, result.roster)
    ana = next(u for u in report["users"] if u["login"] == "ana")

    assert ana["pending_cancellation_date"] == "2026-07-02"
    assert ana["pending_cancellation_after_window"] is False
    assert cancellation_cell(report, "ana") == "2026-07-02"
    assert "after window" not in agg.users_to_csv(report)
    # 1 and 2 July, then the seat stops.
    assert ana["licensed_days"] == 2


@pytest.mark.asyncio
async def test_a_seat_with_no_cancellation_leaves_the_column_empty():
    result = await roster_for([seat("ana", 1)], license_rows_for=lambda _s, _e: [])
    report = agg.user_report(result.rows, result.schema, result.roster)
    ana = next(u for u in report["users"] if u["login"] == "ana")

    assert ana["pending_cancellation_date"] is None
    assert ana["pending_cancellation_after_window"] is False
    assert cancellation_cell(report, "ana") == ""


def test_an_unparseable_cancellation_is_passed_through_unmarked():
    """Degrade rather than guess: an unrecognised value is neither dated nor marked."""
    assert agg.format_pending_cancellation({"pending_cancellation_date": "soon"}) == "soon"
    assert agg.format_pending_cancellation({}) == ""


def test_a_user_with_no_roster_record_has_no_cancellation():
    """The usage_unlicensed branch builds its own base dict and must carry the flag."""
    rows = usage_rows("", "")
    schema = agg.detect_schema(rows, list(rows[0]))
    report = agg.user_report(rows, schema, None)

    ana = next(u for u in report["users"] if u["login"] == "ana")
    assert ana["pending_cancellation_date"] is None
    assert ana["pending_cancellation_after_window"] is False


# ------------------------------------------------------ ledger key round-trip
#
# Roster.reconcile and user_report both look an identity up by its own
# Identity.key. The alias index is built from bare identifiers, so a prefixed
# key used to miss and fall through to a weaker login lookup.


def test_ledger_resolves_every_form_of_its_own_key():
    ledger = ident.Ledger()
    minted = [
        ident.Identity(user_id=42, login="ana", sources=["seat"]),
        ident.Identity(login="bo", saml_name_id="bo@acme.com", sources=["consumed"]),
        ident.Identity(login="cy", scim_external_id="cy-ext-1234", sources=["audit"]),
        ident.Identity(login="dee", sources=["usage"]),
    ]
    stored = [ledger.observe(observation) for observation in minted]

    for identity in stored:
        resolved = ledger.resolve(identity.key)
        assert resolved is not None, f"{identity.key} did not resolve"
        assert resolved.key == identity.key


def test_resolving_an_unknown_key_still_returns_nothing():
    """The prefix unwrap must not invent a match out of the prefix itself."""
    ledger = ident.Ledger()
    ledger.observe(ident.Identity(login="ana", sources=["usage"]))

    assert ledger.resolve("login:nobody") is None
    assert ledger.resolve("saml:nobody@acme.com") is None
    assert ledger.resolve("login:") is None


def test_a_seat_record_reconciles_onto_a_ledger_identity_without_its_login():
    """A record whose login is opaque must still collapse onto the real person."""
    from app.roster import Roster

    hashed = "aa2bbd3898b8910656bb0eaadd1c25_acme"
    roster = Roster(enterprise="acme", start_date=WINDOW[0], end_date=WINDOW[1])

    # Seen first in the licence export under the deprovisioned handle...
    opaque = roster.ledger.observe(ident.from_usage_login(hashed))
    roster.record_for(opaque).sources.append("license_report")
    # ...then the audit log says that handle used to be "dee".
    roster.ledger.observe(
        ident.from_audit_event(rename_event(old_login=hashed, new_login="dee", user_id=7))
    )
    roster.reconcile()

    assert len(roster.seats) == 1
    record = next(iter(roster.seats.values()))
    assert record.user_id == 7
    assert record.identity_key == "id:7"


@pytest.mark.asyncio
async def test_a_licence_held_in_the_window_survives_a_seat_re_added_later():
    """Licensed in June, removed in July, re-added in September: still licensed in June.

    The live seat is outside the window and cannot confer entitlement, but the licence
    export is the authority for a past window and must not be overridden by it.
    """
    result = await roster_for(
        [seat("ana", 1, created_at="2026-09-01T00:00:00Z")],
    )

    report = agg.user_report(result.rows, result.schema, result.roster)
    ana = next(u for u in report["users"] if u["login"] == "ana")

    assert ana["licensed"] is True
    # The live seat is dated outside the window, so it never confers entitlement here and
    # the record stands on the licence export alone: a licence held then, gone now.
    assert ana["seat_status"] == "revoked"
    assert ana["user_status"] == "active"
    assert "license_report" in ana["sources"]
    # The later seat's start date must not leak in as this window's entitlement.
    assert ana["seat_created_at"] is None


@pytest.mark.asyncio
async def test_the_window_guard_never_drops_a_real_licence_holder():
    """The one way the licensed_days guard could do harm, proved harmless.

    If the detailed export dates its rows in a column _apply_license_rows does not
    recognise, per-user day counts come out empty. build_roster then falls back to the
    seat window intersected with the report window, and an export-only record has no
    seat start - so it gets the full span, not zero, and stays a licence holder.
    """
    def licences_dated_oddly(_start: str, _end: str):
        rows = []
        for row in licence_rows("", ""):
            row = dict(row)
            row["period_start"] = row.pop("date")
            rows.append(row)
        return rows

    result = await roster_for([], license_rows_for=licences_dated_oddly)
    report = agg.user_report(result.rows, result.schema, result.roster)

    assert {u["login"] for u in report["users"]} == {"ana", "bo"}
    assert all(u["licensed"] for u in report["users"])
    assert all(u["licensed_days"] == 3 for u in report["users"])  # the whole window


# ------------------------------------------- licensed days vs. active days
#
# Licence days used to be reduced to a count the moment they were recorded, then
# combined with max(). Usage days were kept as a set and unioned. One person
# arriving as two records - the licence export knows a login, the seat roster
# knows the numeric ID - therefore had their licence days chosen and their usage
# days added, so active days could exceed licensed days.


def test_two_licensed_periods_for_one_person_add_up():
    """The reported shape: licensed 8, active 9, from 5 + 4 licensed days."""
    from app.roster import Roster, SeatRecord

    roster = Roster(enterprise="acme", start_date="2026-07-01", end_date="2026-07-31")
    early = SeatRecord(login="ana", licensed_day_set={f"2026-07-{d:02d}" for d in range(1, 6)})
    late = SeatRecord(login="ana", licensed_day_set={f"2026-07-{d:02d}" for d in range(20, 24)})

    early.merge(late)

    # max() would have said 5.
    assert len(early.licensed_day_set) == 9
    assert early.licensed_day_set.isdisjoint({"2026-07-06"})


@pytest.mark.asyncio
async def test_licence_days_survive_an_identity_merge_that_happens_later():
    """Days recorded under a deprovisioned handle must join the person's real record.

    The licence export names the person twice - once under the handle their account
    was rewritten to, once under the readable one - and only the audit rename joins
    them, after both records already exist.
    """
    hashed = "aa2bbd3898b8910656bb0eaadd1c25_acme"

    def split_licence_rows(_start: str, _end: str):
        template = licence_rows("", "")[0]
        rows = []
        for day, login in (("2026-07-01", hashed), ("2026-07-02", hashed),
                           ("2026-07-03", "dee")):
            rows.append({**template, "date": day, "username": login})
        return rows

    api = FakeGitHub(
        rows_for=lambda _s, _e: [
            {"date": "2026-07-01", "organization": "acme", "user": hashed, "ai_credits": "5"},
            {"date": "2026-07-02", "organization": "acme", "user": hashed, "ai_credits": "5"},
            {"date": "2026-07-03", "organization": "acme", "user": "dee", "ai_credits": "5"},
        ],
        license_rows_for=split_licence_rows,
        seats=[],
        audit_events=[rename_event(old_login=hashed, new_login="dee", user_id=7)],
    )
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )
    report = agg.user_report(result.rows, result.schema, result.roster)

    assert len(report["users"]) == 1
    person = report["users"][0]
    # 2 days under the hashed handle + 1 under the readable one.
    assert person["licensed_days"] == 3
    assert person["active_days"] == 3
    assert person["active_days"] <= person["licensed_days"]
    assert person["unlicensed_active_days"] == 0


@pytest.mark.asyncio
async def test_usage_dated_outside_the_window_does_not_inflate_active_days():
    """Entitlement is clamped to the window, so activity has to be clamped too."""
    def straddling_usage(_start: str, _end: str):
        return [
            {"date": "2026-07-01", "organization": "acme", "user": "ana", "ai_credits": "5"},
            {"date": "2026-07-02", "organization": "acme", "user": "ana", "ai_credits": "5"},
            # One day past the requested end: an export boundary artefact.
            {"date": "2026-07-04", "organization": "acme", "user": "ana", "ai_credits": "5"},
        ]

    api = FakeGitHub(
        rows_for=straddling_usage,
        license_rows_for=lambda _s, _e: [
            {**licence_rows("", "")[0], "date": d} for d in ("2026-07-01", "2026-07-02")
        ],
        seats=[],
    )
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )
    report = agg.user_report(result.rows, result.schema, result.roster)
    ana = next(u for u in report["users"] if u["login"] == "ana")

    assert ana["active_days"] == 2  # not 3
    assert ana["licensed_days"] == 2
    assert report["totals"]["out_of_window_rows"] == 1
    assert any("outside the reported window" in w for w in report["warnings"])


@pytest.mark.asyncio
async def test_genuine_usage_without_a_licence_is_still_reported():
    """Clamping must not hide the real finding it was brought in to disambiguate."""
    def usage_after_the_licence_ends(_start: str, _end: str):
        return [
            {"date": "2026-07-01", "organization": "acme", "user": "ana", "ai_credits": "5"},
            {"date": "2026-07-03", "organization": "acme", "user": "ana", "ai_credits": "5"},
        ]

    api = FakeGitHub(
        rows_for=usage_after_the_licence_ends,
        # Licensed on the 1st only; active again on the 3rd.
        license_rows_for=lambda _s, _e: [{**licence_rows("", "")[0], "date": "2026-07-01"}],
        seats=[],
    )
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )
    report = agg.user_report(result.rows, result.schema, result.roster)
    ana = next(u for u in report["users"] if u["login"] == "ana")

    assert ana["licensed_days"] == 1
    assert ana["active_days"] == 2
    assert ana["unlicensed_active_days"] == 1
    assert report["totals"]["users_active_beyond_licence"] == 1
    assert any("licence does not cover" in w for w in report["warnings"])


# ----------------------------------------- seat, user and account statuses
#
# One `status` field used to answer three different questions at once, so it
# could not say "licensed, scheduled to stop, and consuming nothing" - which is
# the whole point of the report. The three are now derived independently.


def _report_for(records, *, sources, start="2026-07-01", end="2026-07-31", rows=()):
    """Run the join over a hand-built roster, so each rule can be isolated."""
    from app.roster import Roster

    roster = Roster(enterprise="acme", start_date=start, end_date=end, sources=list(sources))
    for key, record in records.items():
        record.identity_key = key
        roster.seats[key] = record

    rows = list(rows) or [
        {"date": start, "organization": "acme", "user": "nobody", "ai_credits": "0"}
    ]
    schema = agg.detect_schema(rows, list(rows[0]))
    report = agg.user_report(rows, schema, roster)
    return {u["login"]: u for u in report["users"]}, report


def test_a_seat_scheduled_to_stop_is_pending_cancellation_not_simply_licensed():
    from app.config import today_utc
    from app.roster import SeatRecord
    from datetime import timedelta

    future = (today_utc() + timedelta(days=45)).isoformat()
    users, _ = _report_for(
        {
            "id:1": SeatRecord(
                login="ana",
                user_id=1,
                licensed_days=31,
                seat_created_at="2026-06-01T00:00:00Z",
                pending_cancellation_date=future,
                sources=["copilot_seats"],
            )
        },
        sources=["copilot_seats"],
    )

    assert users["ana"]["seat_status"] == "pending_cancellation"
    # Still a licence holder for the window, and still doing nothing with it.
    assert users["ana"]["licensed"] is True
    assert users["ana"]["user_status"] == "inactive"


def test_a_pending_cancellation_beyond_the_window_is_both_pending_and_marked():
    """The two axes are different questions and a past-month report shows both.

    ``seat_status`` asks whether the cancellation is still ahead of today; the reported
    column asks whether it falls inside the window being read.
    """
    from app.config import today_utc
    from app.roster import SeatRecord
    from datetime import timedelta

    future = (today_utc() + timedelta(days=45)).isoformat()
    users, _ = _report_for(
        {
            "id:1": SeatRecord(
                login="ana",
                user_id=1,
                licensed_days=31,
                seat_created_at="2026-06-01T00:00:00Z",
                pending_cancellation_date=future,
                sources=["copilot_seats"],
            )
        },
        sources=["copilot_seats"],
    )

    assert users["ana"]["seat_status"] == "pending_cancellation"
    assert users["ana"]["pending_cancellation_after_window"] is True
    assert agg.format_pending_cancellation(users["ana"]) == f"{future} (after window)"


def test_a_cancellation_that_has_already_passed_reads_as_revoked():
    from app.roster import SeatRecord

    users, _ = _report_for(
        {
            "id:1": SeatRecord(
                login="ana",
                user_id=1,
                licensed_days=10,
                seat_created_at="2026-06-01T00:00:00Z",
                pending_cancellation_date="2026-07-10",
                sources=["copilot_seats"],
            )
        },
        sources=["copilot_seats"],
    )

    assert users["ana"]["seat_status"] == "revoked"


def test_a_licence_holder_missing_from_the_live_seat_roster_reads_as_revoked():
    """Evidenced by the export, absent from the seats API: the seat has gone since."""
    from app.roster import SeatRecord

    record = SeatRecord(login="ana", licensed_day_set={"2026-07-01"}, licensed_days=1,
                        sources=["license_report"])

    seen, _ = _report_for({"login:ana": record}, sources=["license_report", "copilot_seats"])
    assert seen["ana"]["seat_status"] == "revoked"

    # ...but only because the seat roster was actually read. Without it, absence from
    # the seats API is no evidence at all, and guessing "revoked" would be a warning
    # dressed up as a fact.
    unread, _ = _report_for({"login:ana": record}, sources=["license_report"])
    assert unread["ana"]["seat_status"] == "active"


def test_a_roster_record_covering_none_of_the_window_reads_as_inactive():
    from app.roster import SeatRecord

    rows = [{"date": "2026-07-02", "organization": "acme", "user": "ana", "ai_credits": "7"}]
    users, report = _report_for(
        # In the roster, but with no licensed day inside the window.
        {"login:ana": SeatRecord(login="ana", licensed_days=0, sources=["copilot_seats"])},
        sources=["copilot_seats"],
        rows=rows,
    )

    assert users["ana"]["seat_status"] == "inactive"
    assert users["ana"]["licensed"] is False
    # Distinct from "no licence record at all", which is what `none` means.
    assert users["ana"]["user_status"] == "active"
    assert report["totals"]["unlicensed_active"] == 1


@pytest.mark.asyncio
async def test_a_deprovisioned_account_holding_a_licence_is_reported_and_warned_about():
    """A live seat billed to an account that no longer exists: the reclaim signal."""
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1), seat("bo", 2)],
        audit_events=[
            identity_event("external_identity.provision", login="ana", user_id=1),
            identity_event("external_identity.deprovision", login="bo", user_id=2),
        ],
    )
    result = await collect(
        BASE, "acme", *WINDOW, mode="range", transport=api.transport()
    )
    report = agg.user_report(result.rows, result.schema, result.roster)
    by_login = {u["login"]: u for u in report["users"]}

    assert by_login["ana"]["account_status"] == "active"
    assert by_login["bo"]["account_status"] == "deprovisioned"
    assert by_login["bo"]["seat_status"] == "active"
    assert report["totals"]["licensed_deprovisioned"] == 1
    assert report["totals"]["account_status_counts"] == {
        "active": 1,
        "deprovisioned": 1,
        "unknown": 0,
    }
    assert any("account was deprovisioned" in w for w in report["warnings"])


@pytest.mark.asyncio
async def test_a_long_standing_seat_holder_counts_as_an_active_account():
    """No provision event inside the lookback, but a live seat says the account exists.

    external_identity events only fire at provision and deprovision time, and the audit
    log is only read back as far as AUDIT_LOOKBACK_DAYS, so everyone who joined before
    that generates nothing. Reporting the whole long-standing population as `unknown`
    made the column useless for exactly the people it needed to describe.
    """
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1)],
        audit_events=[],  # readable, and quiet
    )
    result = await collect(
        BASE, "acme", *WINDOW, mode="range", transport=api.transport()
    )
    report = agg.user_report(result.rows, result.schema, result.roster)
    by_login = {u["login"]: u for u in report["users"]}

    assert by_login["ana"]["seat_status"] == "active"
    assert by_login["ana"]["account_status"] == "active"
    # bo is in the licence export only, so there is no standing seat to infer from.
    assert by_login["bo"]["seat_status"] == "revoked"
    assert by_login["bo"]["account_status"] == "unknown"


@pytest.mark.asyncio
async def test_a_deprovision_event_beats_a_live_seat():
    """The seat-holder inference must never bury the finding it exists to surface."""
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1), seat("bo", 2)],
        audit_events=[identity_event("external_identity.deprovision", login="bo", user_id=2)],
    )
    result = await collect(
        BASE, "acme", *WINDOW, mode="range", transport=api.transport()
    )
    report = agg.user_report(result.rows, result.schema, result.roster)
    by_login = {u["login"]: u for u in report["users"]}

    assert by_login["bo"]["seat_status"] == "active"
    assert by_login["bo"]["account_status"] == "deprovisioned"
    assert report["totals"]["licensed_deprovisioned"] == 1


@pytest.mark.asyncio
async def test_an_unreadable_audit_log_leaves_the_account_status_unknown():
    """Missing read:audit_log must not be reported as "everyone is still here".

    A live seat is only evidence of an existing account when something could have told
    us otherwise. With the audit log refused outright, nothing could, so holding a seat
    proves nothing and the honest answer is unknown.
    """
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1)],
        audit_status=403,
    )
    result = await collect(
        BASE, "acme", *WINDOW, mode="range", transport=api.transport()
    )
    report = agg.user_report(result.rows, result.schema, result.roster)

    assert {u["account_status"] for u in report["users"]} == {"unknown"}
    assert report["totals"]["licensed_deprovisioned"] == 0
    assert any("read:audit_log" in w for w in result.warnings)
    # Nothing could be read, so nothing is asserted about when anybody left either.
    assert {u["user_revoked_date"] for u in report["users"]} == {""}


# ------------------------------------------------------------ when the account went
#
# The deprovision event that sets account_status already carries the day it happened.
# One column reports it, for deprovisioned users and nobody else.


def test_a_deprovision_event_records_the_day_the_account_went():
    ledger = ident.Ledger()
    ledger.observe(
        ident.from_audit_event(
            identity_event("external_identity.deprovision", login="bo", user_id=2)
        )
    )

    bo = ledger.resolve("bo")
    assert bo is not None
    assert bo.active is False
    # 1_780_000_000_000ms, the fixture's timestamp, is this day in UTC.
    assert bo.deprovisioned_at == "2026-05-28"


def test_a_reprovisioned_account_carries_no_revocation_date():
    """Somebody who came back is not in a removed state, so the old date must go."""
    ledger = ident.Ledger()
    ledger.observe(
        ident.from_audit_event(
            identity_event("external_identity.deprovision", login="bo", user_id=2)
        )
    )
    ledger.observe(
        ident.from_audit_event(
            identity_event(
                "external_identity.provision", login="bo", user_id=2, ts=1_781_000_000_000
            )
        )
    )

    bo = ledger.resolve("bo")
    assert bo is not None
    assert bo.active is True
    assert bo.deprovisioned_at is None


def test_a_revocation_date_survives_a_saved_and_reloaded_ledger(tmp_path):
    ledger = ident.Ledger()
    ledger.observe(
        ident.from_audit_event(
            identity_event("external_identity.deprovision", login="bo", user_id=2)
        )
    )
    ledger.save("acme", tmp_path)

    reloaded = ident.Ledger.load("acme", tmp_path).resolve("bo")
    assert reloaded is not None
    assert reloaded.deprovisioned_at == "2026-05-28"


@pytest.mark.asyncio
async def test_the_revoked_date_is_reported_for_deprovisioned_users_only():
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1), seat("bo", 2)],
        audit_events=[
            identity_event("external_identity.provision", login="ana", user_id=1),
            identity_event(
                "external_identity.deprovision", login="bo", user_id=2, ts=1_780_100_000_000  # 2026-05-30 UTC
            ),
        ],
    )
    result = await collect(
        BASE, "acme", *WINDOW, mode="range", transport=api.transport()
    )
    report = agg.user_report(result.rows, result.schema, result.roster)
    by_login = {u["login"]: u for u in report["users"]}

    assert by_login["bo"]["account_status"] == "deprovisioned"
    assert by_login["bo"]["user_revoked_date"] == "2026-05-30"
    # Still here, so there is nothing to date.
    assert by_login["ana"]["account_status"] == "active"
    assert by_login["ana"]["user_revoked_date"] == ""

    csv_text = agg.users_to_csv(report)
    assert "user_revoked_date" in csv_text.splitlines()[0]
    assert any(
        line.startswith("bo,bo,2,active,") and "deprovisioned,2026-05-30," in line
        for line in csv_text.splitlines()
    )


# ------------------------------------------------- when a licence ended without the account
#
# Most people never generate an external_identity event: their seat is simply taken
# away and the account stays. The Copilot seat-unassignment event is the only thing that
# can date that, so it is the fallback behind the account deprovision.


def revocation_event(
    *,
    login: str,
    user_id: int | None = None,
    action: str = "copilot.cfb_seat_assignment_unassigned",
    ts: int = 1_780_000_000_000,
    created_at: int | None = None,
):
    """A Copilot seat-removal audit entry, shaped like the real payload.

    The two timestamp fields carry the same instant in life; ``created_at`` is separable here
    so the field the removal date is actually read from can be pinned down.
    """
    return {
        "@timestamp": ts,
        "created_at": ts if created_at is None else created_at,
        "action": action,
        "actor": "acme_admin",
        "operation_type": "modify",
        "user": login,
        "user_id": user_id,
        "owner": "acme",
        "owner_type": "Business",
    }


@pytest.mark.asyncio
async def test_a_seat_removal_dates_a_licence_the_account_events_never_saw():
    """The reported case: a revoked seat, an account nothing deprovisioned, a blank date."""
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        # bo held a licence in the window but is gone from the live roster.
        seats=[seat("ana", 1)],
        audit_events=[revocation_event(login="bo", ts=1_780_100_000_000)],  # 2026-05-30 UTC
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    bo = {u["login"]: u for u in report["users"]}["bo"]

    assert bo["seat_status"] == "revoked"
    # A seat ending says nothing about whether the account still exists, so this must not
    # be talked up to `deprovisioned` just because a date was found.
    assert bo["account_status"] == "unknown"
    assert bo["user_revoked_date"] == "2026-05-30"
    assert bo["user_revoked_date_source"] == "copilot.cfb_seat_assignment_unassigned"

    # The fallback fills the existing column; it does not add one.
    header = agg.users_to_csv(report).splitlines()[0].split(",")
    assert "user_revoked_date" in header
    assert "user_revoked_date_source" not in header


@pytest.mark.asyncio
async def test_an_account_deprovision_outranks_a_seat_removal():
    """The account going is the stronger fact, and it takes the licence with it."""
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1)],
        audit_events=[
            revocation_event(login="bo", ts=1_780_100_000_000),  # 2026-05-30
            identity_event(
                "external_identity.deprovision", login="bo", user_id=2, ts=1_780_600_000_000
            ),  # 2026-06-04
        ],
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    bo = {u["login"]: u for u in report["users"]}["bo"]

    assert bo["account_status"] == "deprovisioned"
    assert bo["user_revoked_date"] == "2026-06-04"
    assert bo["user_revoked_date_source"] == "account_deprovision"


@pytest.mark.asyncio
async def test_a_live_seat_drops_a_stale_removal_date():
    """Cancelled then re-granted is back on the live roster, so the old date must not show.

    This is why no seat-grant events are read to contradict a removal: `seat_status` has
    already settled the question, and the gate does the clearing for free.
    """
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1), seat("bo", 2)],
        audit_events=[revocation_event(login="ana", user_id=1, ts=1_780_100_000_000)],
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    ana = {u["login"]: u for u in report["users"]}["ana"]

    assert ana["seat_status"] == "active"
    assert ana["user_revoked_date"] == ""
    assert ana["user_revoked_date_source"] == ""


@pytest.mark.asyncio
async def test_a_cancellation_does_not_move_the_unassignment_date():
    """The reported bug: a cycle-boundary cancellation overwriting the day of the removal.

    `cfb_seat_cancelled` fires when the billing cycle closes, so everybody unassigned during one
    cycle shares its day. Letting it win made the column say "end of cycle" for whoever happened
    to generate the event and "day unassigned" for everyone else.
    """
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1)],
        audit_events=[
            revocation_event(login="bo", ts=1_780_100_000_000),  # 2026-05-30, unassigned
            revocation_event(
                login="bo", action="copilot.cfb_seat_cancelled", ts=1_780_600_000_000
            ),  # 2026-06-04, the cycle closing
        ],
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    bo = {u["login"]: u for u in report["users"]}["bo"]

    assert bo["user_revoked_date"] == "2026-05-30"
    assert bo["user_revoked_date_source"] == "copilot.cfb_seat_assignment_unassigned"


@pytest.mark.asyncio
async def test_a_cancellation_with_no_unassignment_dates_nothing():
    """The cost of one honest source, stated so nobody restores the fallback by accident.

    A blank date beside a status that knows the licence has gone is this tool's usual posture:
    an absent date is reportable, a date meaning something different per user is not.
    """
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1)],
        audit_events=[
            revocation_event(
                login="bo", action="copilot.cfb_seat_cancelled", ts=1_780_100_000_000
            )
        ],
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    bo = {u["login"]: u for u in report["users"]}["bo"]

    assert bo["seat_status"] == "revoked"
    assert bo["user_revoked_date"] == ""
    assert bo["user_revoked_date_source"] == ""

    # The action was never queried, so the cancellation above never reached the roster at all.
    queried = [url for _method, url in api.calls if "audit-log" in url]
    assert not any("cfb_seat_cancelled" in url for url in queried)


@pytest.mark.asyncio
async def test_the_removal_date_is_read_from_created_at():
    """The field an administrator sees on the event is the one the column reports."""
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1)],
        audit_events=[
            revocation_event(
                login="bo",
                ts=1_780_600_000_000,  # @timestamp: 2026-06-04
                created_at=1_780_100_000_000,  # created_at: 2026-05-30
            )
        ],
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    bo = {u["login"]: u for u in report["users"]}["bo"]

    assert bo["user_revoked_date"] == "2026-05-30"


@pytest.mark.asyncio
async def test_the_latest_unassignment_wins():
    """Unassigned, granted again, unassigned again: the seat ended on the second one.

    The later day is taken by comparison rather than from the tail of the list, because the
    events are ordered by `@timestamp` while the day comes from `created_at`.
    """
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1)],
        audit_events=[
            # Ordered so the newer removal is read first, which the sort by `@timestamp`
            # cannot correct: only the `created_at` days disagree.
            revocation_event(login="bo", ts=1_780_000_000_000, created_at=1_780_600_000_000),
            revocation_event(login="bo", ts=1_780_100_000_000, created_at=1_780_100_000_000),
        ],
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    bo = {u["login"]: u for u in report["users"]}["bo"]

    assert bo["user_revoked_date"] == "2026-06-04"


@pytest.mark.asyncio
async def test_a_renamed_login_still_matches_its_seat_removal():
    """The numeric ID is what joins them; the handle in the export is the stale one."""
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1)],
        audit_events=[
            rename_event(old_login="bo", new_login="bo-emu", user_id=2),
            # The removal names the handle bo now wears, which no export ever carried.
            revocation_event(login="bo-emu", user_id=2, ts=1_780_100_000_000),
        ],
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    renamed = {u["login"]: u for u in report["users"]}["bo-emu"]

    # The licence export embedded "bo"; the ledger carries it forward as an alias, which is
    # what lets a removal naming only the new handle still find this record.
    assert "bo" in renamed["aliases"]
    assert renamed["user_revoked_date"] == "2026-05-30"


@pytest.mark.asyncio
async def test_unreadable_seat_removals_degrade_to_a_warning():
    """A refused scope leaves the date blank and says so, rather than failing the run."""
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1)],
        audit_action_status={action: 403 for action in audit_log.SEAT_REVOCATION_ACTIONS},
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    bo = {u["login"]: u for u in report["users"]}["bo"]

    assert bo["seat_status"] == "revoked"
    assert bo["user_revoked_date"] == ""
    assert any("seat removal" in warning for warning in result.roster.warnings)
    assert "seat_revocations" not in result.roster.sources


def test_a_deprovision_with_no_usable_date_falls_through_to_the_seat():
    """A blocked precedence would be worse than a lower-confidence date."""
    assert agg._revoked_date("deprovisioned", None, "revoked", "2026-06-04", "x") == (
        "2026-06-04",
        "x",
    )
    # ... but a live seat is still not something a stale removal may date.
    assert agg._revoked_date("deprovisioned", None, "active", "2026-06-04", "x") == ("", "")


@pytest.mark.asyncio
async def test_seat_removals_are_not_read_when_nothing_could_be_revoked():
    """A paginated read is not worth issuing when no seat can read as revoked."""
    api = FakeGitHub(rows_for=usage_rows, license_rows_for=licence_rows, seats=[seat("ana", 1)])
    # Without the live seat roster, absence from it cannot revoke anything, and no licence
    # row carries a cancellation date either.
    await collect(
        BASE.merge(seat_roster=False), "acme", *WINDOW, mode="range", transport=api.transport()
    )

    queried = [url for _method, url in api.calls if "audit-log" in url]
    assert queried, "the identity actions should still have been read"
    for action in audit_log.SEAT_REVOCATION_ACTIONS:
        assert not any(action in url for url in queried), action


# ------------------------------------------------------- where a licence came from
#
# One column has to say whether a seat was granted by an organisation or by an
# enterprise team. The organisation that was *billed* answers first; only when
# there is none does the enterprise team evidence get a turn, in decreasing order
# of how directly it ties the licence to the team.


def seat_event(*, login: str, user_id: int, team: str = "", ts: int = 1_780_000_000_000):
    """A ``copilot.cfb_seat_added`` entry, with or without a granting team."""
    event = {
        "@timestamp": ts,
        "created_at": ts,
        "action": "copilot.cfb_seat_added",
        "actor": "acme_admin",
        "user": login,
        "user_id": user_id,
        "owner": "acme",
        "owner_type": "Business",
    }
    if team:
        event["seat_assignment"] = {
            "assigning_entity_type": "EnterpriseTeam",
            "assigning_entity_name": team,
        }
    return event


def team_seat(login: str, user_id: int, *, team: str, **extra):
    """A seat granted through an enterprise team rather than an organisation."""
    payload = seat(login, user_id, **extra)
    payload["organization"] = None
    payload["assigning_team"] = {
        "id": 90,
        "name": team,
        "slug": f"ent:{team.lower()}",
        "type": "enterprise",
        "enterprise_id": 3,
    }
    return payload


@pytest.mark.asyncio
async def test_the_organisation_billed_for_the_seat_is_the_licence_source():
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats=[seat("ana", 1)],
        enterprise_teams={"ent:platform": [{"login": "ana", "id": 1}]},
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    ana = next(u for u in report["users"] if u["login"] == "ana")

    # Ana is in an enterprise team too, but an organisation was billed for her seat.
    assert ana["license_source"] == "acme"
    assert ana["license_source_type"] == "organization"
    assert ana["license_source_origin"] == "granting_org"
    assert ana["enterprise_teams"] == ["platform"]


@pytest.mark.asyncio
async def test_the_local_team_list_answers_when_no_organisation_granted_the_seat():
    api = FakeGitHub(
        rows_for=lambda _s, _e: [],
        license_rows_for=lambda _s, _e: [],
        seats=[team_seat("bo", 2, team="Payments")],
        enterprise_teams={"ent:platform": [{"login": "bo", "id": 2}]},
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    bo = next(u for u in report["users"] if u["login"] == "bo")

    # The enterprise's own list outranks the team the seat happens to name.
    assert bo["license_source"] == "platform"
    assert bo["license_source_origin"] == "team_list"
    assert bo["license_source_type"] == "enterprise_team"
    assert bo["enterprise_teams"] == ["platform", "Payments"]


@pytest.mark.asyncio
async def test_the_seats_own_team_answers_when_the_list_does_not_know_the_person():
    api = FakeGitHub(
        rows_for=lambda _s, _e: [],
        license_rows_for=lambda _s, _e: [],
        seats=[team_seat("bo", 2, team="Payments")],
        enterprise_teams={"ent:platform": [{"login": "someone-else", "id": 9}]},
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    bo = next(u for u in report["users"] if u["login"] == "bo")

    assert bo["license_source"] == "Payments"
    assert bo["license_source_origin"] == "assigning_team"


@pytest.mark.asyncio
async def test_a_seat_added_audit_event_is_the_last_resort():
    seatless = team_seat("bo", 2, team="Payments")
    seatless.pop("assigning_team")

    api = FakeGitHub(
        rows_for=lambda _s, _e: [],
        license_rows_for=lambda _s, _e: [],
        seats=[seatless],
        enterprise_teams={},
        audit_events=[seat_event(login="bo", user_id=2, team="Payments")],
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    bo = next(u for u in report["users"] if u["login"] == "bo")

    assert bo["license_source"] == "Payments"
    assert bo["license_source_origin"] == "audit_log"
    assert "seat_assignments" in result.roster.sources


@pytest.mark.asyncio
async def test_a_renamed_login_still_matches_the_team_list():
    """The list knows the handle the person has since left; the numeric ID bridges it."""
    hashed = "aa2bbd3898b8910656bb0eaadd1c25_acme"
    seatless = team_seat(hashed, 2, team="Payments")
    seatless.pop("assigning_team")

    api = FakeGitHub(
        rows_for=lambda _s, _e: [],
        license_rows_for=lambda _s, _e: [],
        seats=[seatless],
        enterprise_teams={"ent:platform": [{"login": "bo", "id": 2}]},
        audit_events=[rename_event(old_login="bo", new_login=hashed, user_id=2)],
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    person = next(u for u in report["users"] if u["user_id"] == 2)

    assert person["license_source"] == "platform"
    assert person["license_source_origin"] == "team_list"


@pytest.mark.asyncio
async def test_nothing_is_invented_when_no_source_can_say():
    seatless = team_seat("bo", 2, team="Payments")
    seatless.pop("assigning_team")

    api = FakeGitHub(
        rows_for=lambda _s, _e: [],
        license_rows_for=lambda _s, _e: [],
        seats=[seatless],
        enterprise_teams={},
        audit_events=[seat_event(login="bo", user_id=2)],
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    bo = next(u for u in report["users"] if u["login"] == "bo")

    assert bo["license_source"] == ""
    assert bo["license_source_type"] == ""
    assert bo["license_source_origin"] == ""
    assert report["totals"]["license_source_counts"][""] == 1


@pytest.mark.asyncio
async def test_a_refused_team_list_warns_instead_of_failing():
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=lambda _s, _e: [],
        seats=[team_seat("bo", 2, team="Payments")],
        enterprise_teams_status=403,
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())

    assert result.roster is not None
    assert any("enterprise team list could not be read" in w for w in result.roster.warnings)
    report = agg.user_report(result.rows, result.schema, result.roster)
    bo = next(u for u in report["users"] if u["login"] == "bo")
    # The seat still names its own team, so the column is not empty.
    assert bo["license_source"] == "Payments"


@pytest.mark.asyncio
async def test_usage_without_a_licence_has_no_licence_source():
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=lambda _s, _e: [],
        seats=[],
        enterprise_teams={"ent:platform": [{"login": "ana", "id": 1}]},
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    ana = next(u for u in report["users"] if u["login"] == "ana")

    assert ana["licensed"] is False
    assert ana["license_source"] == ""


def test_assigned_by_names_the_kind_of_thing_not_just_the_name():
    """"Payments" alone cannot say whether it is an organisation or an enterprise team."""
    assert agg.assigned_by("acme-eng", "organization") == "org:acme-eng"
    assert agg.assigned_by("Payments", "enterprise_team") == "ent_team:Payments"
    # Several teams: each one is prefixed, so every value in the field parses alike.
    assert agg.assigned_by("platform; Payments", "enterprise_team") == (
        "ent_team:platform; ent_team:Payments"
    )
    # Nothing could say, so the column stays empty rather than carrying a bare prefix.
    assert agg.assigned_by("", "") == ""
    assert agg.assigned_by("acme", "") == ""
    assert agg.assigned_by(None, "organization") == ""


@pytest.mark.asyncio
async def test_the_users_csv_carries_one_assigned_by_column():
    seatless = team_seat("dee", 4, team="Payments")
    seatless.pop("assigning_team")

    api = FakeGitHub(
        rows_for=usage_rows,
        # Only ana's seat was billed to an organisation; bo's came through a team.
        license_rows_for=lambda s, e: [
            row for row in licence_rows(s, e) if row["username"] == "ana"
        ],
        seats=[seat("ana", 1), team_seat("bo", 2, team="Payments"), seatless],
        enterprise_teams={"ent:platform": [{"login": "cy", "id": 3}]},
    )
    result = await collect(BASE, "acme", *WINDOW, mode="range", transport=api.transport())
    report = agg.user_report(result.rows, result.schema, result.roster)
    csv_text = agg.users_to_csv(report)

    header = csv_text.splitlines()[0].split(",")
    assert "assigned_by" in header
    # The three underlying fields are still in the JSON, but the CSV carries one column.
    assert "license_source" not in header
    assert "license_source_type" not in header
    assert "license_source_origin" not in header

    by_login = {u["login"]: u for u in report["users"]}
    assert by_login["ana"]["assigned_by"] == "org:acme"
    assert by_login["bo"]["assigned_by"] == "ent_team:Payments"
    assert by_login["dee"]["assigned_by"] == ""

    rows = {line.split(",")[1]: line for line in csv_text.splitlines()[1:]}
    assert "org:acme" in rows["ana"]
    assert "ent_team:Payments" in rows["bo"]
