"""Read enterprise audit log events to explain what happened to a user.

The billing usage report says who spent credits, and the Copilot seats API says
who holds a licence. Neither says *when* somebody was suspended, who suspended
them, or what their username was once GitHub obfuscated it.

``GET /enterprises/{enterprise}/audit-log`` answers all three. Every relevant
event carries ``user`` - the **real GitHub username** - alongside
``scim_user_id``, which is the same opaque GUID the usage report leaves behind
for a suspended or deleted Enterprise Managed User. That makes the audit log the
one source that can bridge a GUID back to a username even after the SCIM record
itself is gone (``404``), and the only one that dates the suspension precisely.

Three actions are queried, one search phrase each:

``external_identity.deprovision``
    An external identity was deprovisioned, suspending the linked GitHub user.
``external_identity.provision``
    An external identity was (re)provisioned, so the user is active again.
``business.remove_member``
    A member was removed from the enterprise outright.

See: https://docs.github.com/en/enterprise-cloud@latest/rest/enterprise-admin/audit-log
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

from .github_client import GitHubClient, GitHubError

ACTION_DEPROVISION = "external_identity.deprovision"
ACTION_PROVISION = "external_identity.provision"
ACTION_REMOVE_MEMBER = "business.remove_member"

# Ordered so the suspension signal is fetched first: if the token cannot read the
# audit log at all, we find out before spending calls on the rest.
ACTIONS: tuple[str, ...] = (ACTION_DEPROVISION, ACTION_PROVISION, ACTION_REMOVE_MEMBER)

AUDIT_STATE_ACTIVE = "active"
AUDIT_STATE_SUSPENDED = "suspended"
AUDIT_STATE_REMOVED = "removed"

# What each action tells us about the account, applied newest-last.
_ACTION_STATE = {
    ACTION_DEPROVISION: AUDIT_STATE_SUSPENDED,
    ACTION_PROVISION: AUDIT_STATE_ACTIVE,
    ACTION_REMOVE_MEMBER: AUDIT_STATE_REMOVED,
}

PER_PAGE = 100
DEFAULT_MAX_PAGES = 10


def audit_log_path(enterprise: str) -> str:
    return f"/enterprises/{enterprise}/audit-log"


def to_iso(value: Any) -> str | None:
    """Normalise an audit timestamp to ISO-8601 UTC.

    Audit events date themselves in epoch **milliseconds**; ISO strings are
    accepted too so a streamed or re-imported event still parses.
    """
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        # Anything this large has to be milliseconds - epoch seconds would be
        # some time in the year 33658.
        if seconds > 1e11:
            seconds /= 1000.0
        try:
            return (
                datetime.fromtimestamp(seconds, tz=timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    return text or None


def date_of(value: Any) -> str | None:
    """The date part of an audit timestamp, which is what reports show."""
    iso = to_iso(value)
    return iso[:10] if iso else None


@dataclass
class AuditEvent:
    """One audit log entry, reduced to the fields that identify a person."""

    action: str
    login: str | None = None
    user_id: Any = None
    scim_user_id: str | None = None
    actor: str | None = None
    timestamp: str | None = None

    @property
    def date(self) -> str | None:
        return self.timestamp[:10] if self.timestamp else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "login": self.login,
            "user_id": self.user_id,
            "scim_user_id": self.scim_user_id,
            "actor": self.actor,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "AuditEvent":
        return cls(
            action=str(payload.get("action") or ""),
            login=payload.get("login"),
            user_id=payload.get("user_id"),
            scim_user_id=payload.get("scim_user_id"),
            actor=payload.get("actor"),
            timestamp=payload.get("timestamp"),
        )


def parse_event(payload: Any) -> AuditEvent | None:
    """Normalise one raw audit entry; ``None`` when it names nobody."""
    if not isinstance(payload, dict):
        return None
    action = str(payload.get("action") or "").strip()
    if not action:
        return None

    # ``user`` is the account the action was performed *on*; ``actor`` is who did
    # it. Some payloads spell the target ``target_login`` instead.
    login = payload.get("user") or payload.get("target_login") or payload.get("old_user")
    login = str(login).strip() if login else None
    scim_user_id = payload.get("scim_user_id")
    scim_user_id = str(scim_user_id).strip().lower() if scim_user_id else None
    if not login and scim_user_id is None and payload.get("user_id") is None:
        return None

    actor = payload.get("actor")
    return AuditEvent(
        action=action,
        login=login or None,
        user_id=payload.get("user_id"),
        scim_user_id=scim_user_id or None,
        actor=str(actor).strip() if actor else None,
        timestamp=to_iso(payload.get("@timestamp") or payload.get("created_at")),
    )


@dataclass
class UserAudit:
    """Everything the audit log knows about one person, newest event wins."""

    login: str | None = None
    user_id: Any = None
    scim_user_id: str | None = None
    events: list[AuditEvent] = field(default_factory=list)

    def add(self, event: AuditEvent) -> None:
        self.events.append(event)
        self.events.sort(key=lambda e: e.timestamp or "")
        if event.login and not self.login:
            self.login = event.login
        if event.scim_user_id and not self.scim_user_id:
            self.scim_user_id = event.scim_user_id
        if event.user_id is not None and self.user_id is None:
            self.user_id = event.user_id

    def _latest(self, *actions: str, as_of: date | None = None) -> AuditEvent | None:
        """The newest matching event, ignoring anything after ``as_of``.

        Bounding by date is what lets a report for May describe May: somebody
        suspended in July was still perfectly active back then, and saying
        otherwise would backdate a suspension into months it never touched.
        """
        limit = as_of.isoformat() if as_of else None
        for event in reversed(self.events):
            if event.action not in actions:
                continue
            if limit and (event.date or "") > limit:
                continue
            return event
        return None

    @property
    def last_event(self) -> AuditEvent | None:
        return self.events[-1] if self.events else None

    def state_at(self, as_of: date | None = None) -> str | None:
        """Account state as of ``as_of``; ``None`` when nothing had happened yet."""
        limit = as_of.isoformat() if as_of else None
        for event in reversed(self.events):
            state = _ACTION_STATE.get(event.action)
            if state is None:
                continue
            if limit and (event.date or "") > limit:
                continue
            return state
        return None

    @property
    def state(self) -> str:
        """Account state implied by the newest state-changing event, ever."""
        return self.state_at() or AUDIT_STATE_ACTIVE

    def suspended_at(self, as_of: date | None = None) -> str | None:
        event = self._latest(ACTION_DEPROVISION, as_of=as_of)
        return event.date if event else None

    def suspended_by(self, as_of: date | None = None) -> str | None:
        event = self._latest(ACTION_DEPROVISION, as_of=as_of)
        return event.actor if event else None

    def reinstated_at(self, as_of: date | None = None) -> str | None:
        """When a suspension was lifted - only meaningful after one."""
        event = self._latest(ACTION_PROVISION, as_of=as_of)
        if event is None:
            return None
        suspended = self._latest(ACTION_DEPROVISION, as_of=as_of)
        if suspended is None or (event.timestamp or "") <= (suspended.timestamp or ""):
            return None
        return event.date

    def removed_at(self, as_of: date | None = None) -> str | None:
        event = self._latest(ACTION_REMOVE_MEMBER, as_of=as_of)
        return event.date if event else None

    def removed_by(self, as_of: date | None = None) -> str | None:
        event = self._latest(ACTION_REMOVE_MEMBER, as_of=as_of)
        return event.actor if event else None

    def revoked_date(self, as_of: date | None = None) -> str | None:
        """The date access went away, whichever way, as of ``as_of``."""
        if self.state_at(as_of) in (None, AUDIT_STATE_ACTIVE):
            return None
        return self.removed_at(as_of) or self.suspended_at(as_of)

    def as_dict(self) -> dict[str, Any]:
        return {
            "login": self.login,
            "user_id": self.user_id,
            "scim_user_id": self.scim_user_id,
            "events": [e.as_dict() for e in self.events],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "UserAudit":
        record = cls(
            login=payload.get("login"),
            user_id=payload.get("user_id"),
            scim_user_id=payload.get("scim_user_id"),
        )
        for raw in payload.get("events") or []:
            if isinstance(raw, dict):
                record.events.append(AuditEvent.from_dict(raw))
        record.events.sort(key=lambda e: e.timestamp or "")
        return record


@dataclass
class AuditLog:
    """Audit history for the enterprise, indexed the ways callers need it.

    Like the seats and SCIM lookups this is best-effort: a token that cannot read
    the audit log leaves ``error`` set and every column blank, never a failed run.
    """

    users: dict[str, UserAudit] = field(default_factory=dict)
    event_count: int = 0
    error: str | None = None
    truncated: list[str] = field(default_factory=list)

    # -- indexing ------------------------------------------------------

    def _record_for(self, event: AuditEvent) -> UserAudit:
        """Find or create the record this event belongs to.

        The same person arrives keyed differently across actions - a GUID on an
        external identity event, a login on an enterprise removal - so records
        are looked up by every key an event carries and merged when an event
        links two of them.
        """
        keys = self.keys_for(
            login=event.login, guid=event.scim_user_id, user_id=event.user_id
        )
        found: list[UserAudit] = []
        for key in keys:
            stored = self.users.get(key)
            if stored is not None and all(stored is not seen for seen in found):
                found.append(stored)

        record = found[0] if found else UserAudit()
        stale = found[1:]
        for other in stale:
            record.events.extend(other.events)
            record.login = record.login or other.login
            record.scim_user_id = record.scim_user_id or other.scim_user_id
            if record.user_id is None:
                record.user_id = other.user_id

        if stale:
            # Every key that pointed at a record we just absorbed has to follow it.
            for key, mapped in list(self.users.items()):
                if any(mapped is other for other in stale):
                    self.users[key] = record

        record.add(event)
        for key in self.keys_for(
            login=record.login, guid=record.scim_user_id, user_id=record.user_id
        ) + keys:
            self.users[key] = record
        return record

    @staticmethod
    def keys_for(
        *, login: Any = None, guid: Any = None, user_id: Any = None
    ) -> list[str]:
        """Every index key an identity could be found under, most specific first."""
        keys: list[str] = []
        if guid:
            keys.append(f"scim:{str(guid).strip().lower()}")
        if login:
            text = str(login).strip().lower()
            if text:
                keys.append(f"login:{text}")
        if user_id is not None and str(user_id).strip():
            keys.append(f"id:{user_id}")
        return keys

    def add_event(self, event: AuditEvent) -> None:
        self.event_count += 1
        self._record_for(event)

    def find(self, *, login: Any = None, guid: Any = None, user_id: Any = None) -> UserAudit | None:
        for key in self.keys_for(login=login, guid=guid, user_id=user_id):
            record = self.users.get(key)
            if record is not None:
                return record
        return None

    def login_for_guid(self, guid: Any) -> str | None:
        """The real username behind an obfuscated GUID, if the audit log saw it."""
        record = self.find(guid=guid)
        return record.login if record is not None else None

    # -- reporting -----------------------------------------------------

    @property
    def records(self) -> list[UserAudit]:
        """Distinct user records, de-duplicated across index keys."""
        seen: dict[int, UserAudit] = {}
        for record in self.users.values():
            seen.setdefault(id(record), record)
        return list(seen.values())

    def summary(self) -> dict[str, Any]:
        records = self.records
        return {
            "events": self.event_count,
            "users": len(records),
            "suspended": sum(1 for r in records if r.state == AUDIT_STATE_SUSPENDED),
            "removed": sum(1 for r in records if r.state == AUDIT_STATE_REMOVED),
            "logins_recovered": sum(1 for r in records if r.scim_user_id and r.login),
            "truncated": list(self.truncated),
            "error": self.error,
        }

    # -- persistence ---------------------------------------------------

    def as_dict(self) -> dict[str, Any]:
        return {
            "records": [r.as_dict() for r in self.records],
            "event_count": self.event_count,
            "error": self.error,
            "truncated": list(self.truncated),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any] | None) -> "AuditLog":
        """Rebuild a log by replaying its events, not just its canonical keys.

        A record is indexed under *every* key its events carried, which can be
        more than the one login/GUID/id triple it settled on - a reprovisioned
        user changes GUID, a renamed one changes login. Replaying reconstructs
        those alternate keys, so a job reloaded from disk resolves exactly the
        users the original run did.
        """
        payload = payload or {}
        log = cls(
            error=payload.get("error"),
            truncated=list(payload.get("truncated") or []),
        )
        for raw in payload.get("records") or []:
            if not isinstance(raw, dict):
                continue
            stored = UserAudit.from_dict(raw)
            if not stored.events:
                for key in cls.keys_for(
                    login=stored.login, guid=stored.scim_user_id, user_id=stored.user_id
                ):
                    log.users.setdefault(key, stored)
                continue

            record = None
            for event in stored.events:
                record = log._record_for(event)
            if record is None:
                continue

            # Keep whichever identity the original run settled on - replay order
            # is by timestamp, which need not match the order events arrived in.
            record.login = stored.login or record.login
            record.scim_user_id = stored.scim_user_id or record.scim_user_id
            if stored.user_id is not None:
                record.user_id = stored.user_id
            for key in cls.keys_for(
                login=record.login, guid=record.scim_user_id, user_id=record.user_id
            ):
                log.users[key] = record

        count = payload.get("event_count")
        log.event_count = (
            int(count)
            if isinstance(count, (int, float)) and not isinstance(count, bool)
            else sum(len(r.events) for r in log.records)
        )
        return log


def build_phrase(action: str, since: str | None = None) -> str:
    """An audit log search phrase for one action, optionally date-bounded."""
    phrase = f"action:{action}"
    if since:
        phrase = f"{phrase} created:>={since}"
    return phrase


async def fetch_audit_log(
    client: GitHubClient,
    enterprise: str,
    *,
    since: str | None = None,
    actions: Sequence[str] = ACTIONS,
    max_pages: int = DEFAULT_MAX_PAGES,
    on_progress: Callable[[str, int], None] | None = None,
) -> AuditLog:
    """Page through the audit log for each action of interest.

    A permission failure on the very first request stops everything: the audit
    log endpoints only accept a **classic** PAT with ``read:audit_log``, so if
    one action is unreadable they all are, and retrying would only burn budget.
    """
    log = AuditLog()

    for action in actions:
        page = 1
        while page <= max(1, max_pages):
            try:
                payload = await client.get_json(
                    audit_log_path(enterprise),
                    params={
                        "phrase": build_phrase(action, since),
                        "include": "web",
                        "order": "asc",
                        "per_page": PER_PAGE,
                        "page": page,
                    },
                )
            except GitHubError as exc:
                if not log.event_count:
                    log.error = str(exc)
                    return log
                log.error = f"stopped during {action}: {exc}"
                return log

            entries = payload if isinstance(payload, list) else []
            for raw in entries:
                event = parse_event(raw)
                if event is not None:
                    log.add_event(event)

            if on_progress:
                on_progress(action, log.event_count)

            if len(entries) < PER_PAGE:
                break
            page += 1
        else:
            # Ran out of pages with a full last page - there is more history than
            # we asked for, and the caller should know the picture is partial.
            log.truncated.append(action)

    return log


def collect_audit(rows: Iterable[Any]) -> AuditLog:
    """Build an :class:`AuditLog` from already-fetched raw entries (tests, imports)."""
    log = AuditLog()
    for raw in rows:
        event = parse_event(raw)
        if event is not None:
            log.add_event(event)
    return log


__all__ = [
    "ACTIONS",
    "ACTION_DEPROVISION",
    "ACTION_PROVISION",
    "ACTION_REMOVE_MEMBER",
    "AUDIT_STATE_ACTIVE",
    "AUDIT_STATE_REMOVED",
    "AUDIT_STATE_SUSPENDED",
    "AuditEvent",
    "AuditLog",
    "UserAudit",
    "audit_log_path",
    "build_phrase",
    "collect_audit",
    "date_of",
    "fetch_audit_log",
    "parse_event",
    "to_iso",
]
