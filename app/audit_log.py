"""Reconstruct login history from the enterprise audit log.

A usage report embeds the login *as it was when the export ran*. Once GitHub rewrites
that handle - EMU deprovisioning replaces it with an opaque identifier, and ordinary
renames happen too - the report row can no longer be traced to a person.

The audit log carries the mapping directly. A single ``user.rename`` event holds both
halves plus the IdP identity::

    old_login                  Subhra-10834188_LTIMGHCE       what the report embedded
    user                       aa2bbd3898b891...._LTIMGHCE    what it became
    user_id                    238008493                      immutable anchor
    external_identity_username Subhra.10834188@example.com    the actual person

Replaying those events oldest-first through :class:`~app.identity.Ledger` rebuilds the
whole chain: every event carries ``user_id``, which is a strong key, so all of a
person's observations collapse onto one identity and the superseded handles accumulate
as aliases.

Two properties of the endpoint shape this module:

* Pagination is cursor-based through the ``Link`` header, not ``page=N``, so
  :func:`app.roster._paginate` does not apply.
* The API returns only the last three months unless the query carries an explicit
  ``created:`` bound, against a retention ceiling of 180 days. Every query therefore
  states its own lower bound rather than relying on the default.

The same endpoint answers a second, unrelated question: ``copilot.cfb_seat_added`` records
how a seat was granted, which is the last resort for attributing a licence to an enterprise
team. :func:`fetch_seat_assignment_events` reads those; the payload itself is interpreted by
:mod:`app.enterprise_teams`, which owns what an enterprise team looks like.

And a third: *when* a seat ended. ``copilot.cfb_seat_assignment_unassigned`` carries the day in
``created_at``, and it is the only evidence there is for somebody whose licence was removed
without their account ever being deprovisioned - the account events never fire for them, so
nothing else can date the removal. :func:`fetch_seat_revocation_events` reads it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Sequence

from .config import today_utc
from .github_client import GitHubClient, GitHubError
from .logging_setup import get_logger

log = get_logger(__name__)

PER_PAGE = 100
MAX_PAGES = 200

# ``user.rename`` is the only event that carries ``old_login``, and so the only one that
# maps a stale report handle forwards. The ``external_identity`` events add the IdP
# identity for people who never renamed.
AUDIT_ACTIONS: tuple[str, ...] = (
    "user.rename",
    "external_identity.provision",
    "external_identity.deprovision",
    "external_identity.update",
)

# Seat provenance, which is a different question from identity: ``cfb_seat_added`` records
# how a Copilot seat was granted, and its ``seat_assignment`` payload names the enterprise
# team when the grant came through one. Kept apart from AUDIT_ACTIONS so the identity pass
# is unaffected by whether seat provenance is wanted.
SEAT_ASSIGNMENT_ACTIONS: tuple[str, ...] = ("copilot.cfb_seat_added",)

# When a seat ended. ``cfb_seat_assignment_unassigned`` fires the moment the assignment is
# removed, which is the act being reported: an administrator took the licence away, on a day
# that is theirs alone.
#
# The ``cfb_seat_cancelled`` actions are deliberately *not* read. They fire when the billing
# cycle closes, so they date the cycle rather than the removal - everybody unassigned during one
# cycle shares a single cancellation day, and whether a person got their own date or that shared
# one came down to which events the audit log happened to emit for them. One action is what makes
# the column mean one thing for everybody. A seat cancelled with no unassignment event therefore
# shows no date at all, which is this tool's usual posture: an absent date is reportable, an
# inconsistent one is not.
#
# Kept apart from SEAT_ASSIGNMENT_ACTIONS because dating a removal and attributing a grant are
# asked for independently.
SEAT_REVOCATION_ACTIONS: tuple[str, ...] = ("copilot.cfb_seat_assignment_unassigned",)

# The enterprise audit log retains 180 days. Asking for more is harmless but pointless.
MAX_LOOKBACK_DAYS = 180
DEFAULT_LOOKBACK_DAYS = 180


@dataclass
class AuditPull:
    """Events gathered from the audit log, plus whatever could not be gathered.

    Failures are per action rather than fatal: a token may be allowed to read one
    category and not another, and a partial login history still beats none.
    """

    events: list[dict[str, Any]] = field(default_factory=list)
    actions_ok: list[str] = field(default_factory=list)
    failures: dict[str, str] = field(default_factory=dict)

    @property
    def attempted(self) -> int:
        return len(self.actions_ok) + len(self.failures)

    @property
    def all_failed(self) -> bool:
        """True when every action was attempted and every one of them failed."""
        return bool(self.failures) and not self.actions_ok

    def error_summary(self) -> str:
        if not self.failures:
            return ""
        return "; ".join(f"{action}: {error}" for action, error in sorted(self.failures.items()))


def _event_time(event: Any) -> int:
    """Sort key in epoch milliseconds, tolerating either timestamp field."""
    if not isinstance(event, dict):
        return 0
    for name in ("@timestamp", "created_at"):
        value = event.get(name)
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
    return 0


def since_date(lookback_days: int = DEFAULT_LOOKBACK_DAYS) -> str:
    """The ISO lower bound to put in a ``created:`` qualifier.

    A nonsensical window (zero or negative) falls back to the full retention period
    rather than to one day, because a silently near-empty result is far harder to
    diagnose than reading more history than asked for.
    """
    days = int(lookback_days or DEFAULT_LOOKBACK_DAYS)
    if days <= 0:
        days = DEFAULT_LOOKBACK_DAYS
    return (today_utc() - timedelta(days=min(days, MAX_LOOKBACK_DAYS))).isoformat()


async def fetch_audit_action(
    client: GitHubClient,
    enterprise: str,
    action: str,
    *,
    since: str,
    per_page: int = PER_PAGE,
) -> list[dict[str, Any]]:
    """Walk every page of one audited action, following the ``Link`` cursor."""
    events: list[dict[str, Any]] = []
    path: str | None = f"/enterprises/{enterprise}/audit-log"
    params: dict[str, Any] | None = {
        "phrase": f"action:{action} created:>={since}",
        "per_page": per_page,
    }

    for page in range(1, MAX_PAGES + 1):
        if path is None:
            break
        response = await client.request("GET", path, params=params)
        payload = response.json()
        batch = (
            [item for item in payload if isinstance(item, dict)]
            if isinstance(payload, list)
            else []
        )
        events.extend(batch)
        log.debug(
            "audit page fetched",
            step="audit_paginate",
            action=action,
            page=page,
            events=len(batch),
            total=len(events),
        )
        if not batch:
            break
        # The cursor already carries phrase and per_page, so params must not be re-sent.
        next_link = response.links.get("next") or {}
        path = next_link.get("url")
        params = None

    return events


async def fetch_audit_events(
    client: GitHubClient,
    enterprise: str,
    *,
    actions: Sequence[str] = AUDIT_ACTIONS,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
) -> AuditPull:
    """Gather identity-bearing audit events, oldest first.

    Ordering matters downstream: :meth:`app.identity.Identity.absorb` lets a later
    observation win, so replaying in chronological order leaves each person holding
    their most recent name and activation state.
    """
    since = since_date(lookback_days)
    pull = AuditPull()

    for action in actions:
        try:
            found = await fetch_audit_action(client, enterprise, action, since=since)
        except GitHubError as exc:
            pull.failures[action] = str(exc)
            log.warning(
                "audit action unavailable",
                step="audit_fetch",
                action=action,
                error=str(exc),
            )
            continue
        pull.actions_ok.append(action)
        pull.events.extend(found)
        log.debug("audit action fetched", step="audit_fetch", action=action, events=len(found))

    pull.events.sort(key=_event_time)
    log.info(
        "audit log read",
        step="audit_fetch",
        enterprise=enterprise,
        since=since,
        events=len(pull.events),
        actions_ok=",".join(pull.actions_ok) or "none",
        actions_failed=",".join(sorted(pull.failures)) or "none",
    )
    return pull


async def fetch_seat_assignment_events(
    client: GitHubClient,
    enterprise: str,
    *,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
) -> AuditPull:
    """Gather Copilot seat-grant events, oldest first.

    The last event for a person is the one that describes the seat they now hold, so
    chronological order lets a later grant overwrite an earlier one exactly as the
    identity replay does.
    """
    return await fetch_audit_events(
        client, enterprise, actions=SEAT_ASSIGNMENT_ACTIONS, lookback_days=lookback_days
    )


async def fetch_seat_revocation_events(
    client: GitHubClient,
    enterprise: str,
    *,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
) -> AuditPull:
    """Gather Copilot seat-unassignment events, oldest first.

    One action, so chronological order settles only the repeat case: a seat unassigned, granted
    again and unassigned a second time is described by its most recent removal. See
    :data:`SEAT_REVOCATION_ACTIONS` for why the cancellation events are not among them.
    """
    return await fetch_audit_events(
        client, enterprise, actions=SEAT_REVOCATION_ACTIONS, lookback_days=lookback_days
    )


__all__ = [
    "AUDIT_ACTIONS",
    "AuditPull",
    "DEFAULT_LOOKBACK_DAYS",
    "MAX_LOOKBACK_DAYS",
    "SEAT_ASSIGNMENT_ACTIONS",
    "SEAT_REVOCATION_ACTIONS",
    "fetch_audit_action",
    "fetch_audit_events",
    "fetch_seat_assignment_events",
    "fetch_seat_revocation_events",
    "since_date",
]
