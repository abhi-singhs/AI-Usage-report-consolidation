"""The licence roster, the identity ledger and the per-user join."""

from __future__ import annotations

import itertools
import sys
import time

import pytest

from app import aggregate as agg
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


def test_ledger_bridges_scim_id_to_a_saml_identity():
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
        ident.from_scim_user(
            {
                "id": "scim-123",
                "externalId": "bo@acme.com",
                "userName": "bo_acme",
                "displayName": "Bo Chen",
                "active": False,
                "emails": [{"value": "bo@acme.com", "primary": True}],
            }
        )
    )

    by_scim = ledger.resolve("scim-123")
    assert by_scim is not None
    assert by_scim.display_name == "Bo Chen"
    assert by_scim.active is False
    assert ledger.resolve("bo") is by_scim
    assert by_scim.organizations == ["acme"]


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
    assert by_login["ana"]["status"] == "licensed_active"
    assert by_login["bo"]["credits"] == 0.0
    assert by_login["bo"]["status"] == "licensed_idle"
    assert by_login["cy"]["status"] == "licensed_idle"
    assert report["totals"]["licensed"] == 3
    assert report["totals"]["licensed_idle"] == 2


@pytest.mark.asyncio
async def test_usage_from_a_removed_user_resolves_back_to_a_person():
    """A user removed mid-cycle shows up in usage under a SCIM ID, not a handle."""
    scim_id = "7f3c9d2a-1b4e-4c8a-9f6d-2e5b8c1a4d7f"

    def rows(_start: str, _end: str):
        return [
            {"date": "2026-07-01", "organization": "acme", "user": scim_id, "ai_credits": "30"}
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
        scim_users=[
            {
                "id": scim_id,
                "externalId": "dee@acme.com",
                "userName": "dee_acme",
                "displayName": "Dee Okafor",
                "active": False,
            }
        ],
    )
    result = await collect(
        BASE, "acme", "2026-07-01", "2026-07-03", mode="range", transport=api.transport()
    )

    report = agg.user_report(result.rows, result.schema, result.roster)
    orphan = next(u for u in report["users"] if u["credits"] == 30.0)

    # The opaque SCIM ID in the report is resolved back to the real person.
    assert orphan["display_name"] == "Dee Okafor"
    assert orphan["report_login"] == scim_id
    assert orphan["identity_resolved"] is True
    assert orphan["status"] == "usage_unlicensed"
    assert report["totals"]["identities_resolved"] == 1


@pytest.mark.asyncio
async def test_roster_survives_an_unavailable_seat_endpoint():
    api = FakeGitHub(
        rows_for=usage_rows,
        license_rows_for=licence_rows,
        seats_status=403,
        scim_status=404,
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
    assert lines[0].startswith("display_name,login,user_id,status,licensed,credits")
    assert len(lines) == 4  # header + ana + bo + cy
    assert any(line.startswith("bo,bo,,licensed_idle,True,0") for line in lines)


def test_user_report_without_a_roster_still_lists_usage():
    rows = usage_rows("", "")
    schema = agg.detect_schema(rows, list(rows[0]))
    report = agg.user_report(rows, schema, None)
    assert len(report["users"]) == 1
    assert report["users"][0]["status"] == "usage_unlicensed"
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

    Each observation is minted before it is linkable to the others: the licence report
    only knows a login, the consumed-licences row only a SAML NameID, and only the SCIM
    user carries both. The SCIM record is the bridge, so all three must collapse.
    """
    ledger = ident.Ledger()
    ledger.observe(ident.from_usage_login("dee_acme"))
    ledger.observe(
        ident.from_consumed_license(
            {"github_com_login": "", "github_com_saml_name_id": "dee@acme.com"}
        )
    )
    ledger.observe(
        ident.from_scim_user(
            {
                "id": "7f3c9d2a-1b4e-4c8a-9f6d-2e5b8c1a4d7f",
                "externalId": "dee@acme.com",
                "userName": "dee_acme",
                "displayName": "Dee Okafor",
            }
        )
    )

    assert len(ledger) == 1
    ledger.save("acme", tmp_path)

    reloaded = ident.Ledger.load("acme", tmp_path)
    assert len(reloaded) == 1
    by_login = reloaded.resolve("dee_acme")
    by_saml = reloaded.resolve("dee@acme.com")
    by_scim = reloaded.resolve("7f3c9d2a-1b4e-4c8a-9f6d-2e5b8c1a4d7f")
    assert by_login is by_saml is by_scim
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

    `from_consumed_license`, `from_scim_user` and `from_usage_login` never supply a
    numeric user ID, so an EMU enterprise cannot rely on it to keep people apart.
    """

    def roster_pass(ledger, *, login, name, name_id, scim_id):
        ledger.observe(ident.from_usage_login(scim_id))
        ledger.observe(
            ident.from_consumed_license(
                {"github_com_login": login, "github_com_name": name,
                 "github_com_saml_name_id": name_id}
            )
        )
        ledger.observe(
            ident.from_scim_user({"id": scim_id, "externalId": name_id,
                                  "userName": login, "displayName": name})
        )

    ledger = ident.Ledger()
    roster_pass(ledger, login="contractor", name="Ana Alvarez",
                name_id="ana@acme.com", scim_id="6b1f0e42-7c3d-4a19-9e52-8d0a3f7c1b64")
    assert len(ledger) == 1
    roster_pass(ledger, login="contractor", name="Bo Baxter",
                name_id="bo@acme.com", scim_id="c4a7d9e1-2f68-4b53-8a07-1e9d6c2b5f30")

    assert len(ledger) == 2, "a recycled handle fused two people"
    assert {i.display_name for i in ledger.all()} == {"Ana Alvarez", "Bo Baxter"}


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
    """The opaque login is a SCIM resource id, so it must match the SCIM user."""
    scim_id = "7f3c9d2a-1b4e-4c8a-9f6d-2e5b8c1a4d7f"
    ledger = ident.Ledger()
    ledger.observe(ident.from_usage_login(scim_id))
    ledger.observe(
        ident.from_consumed_license(
            {"github_com_login": "dee", "github_com_name": "Dee Okafor",
             "github_com_saml_name_id": "dee@acme.com"}
        )
    )
    ledger.observe(
        ident.from_scim_user({"id": scim_id, "externalId": "dee@acme.com",
                              "userName": "dee_acme", "displayName": "Dee Okafor"})
    )

    assert len(ledger) == 1, "the usage record was left as an orphan"
    assert ledger.resolve(scim_id).display_name == "Dee Okafor"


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
