"""Resolve obfuscated EMU logins back to real identities via the enterprise SCIM API.

When an Enterprise Managed User is suspended or deleted, GitHub obfuscates their
handle, so the billing usage report carries an opaque SCIM GUID where a login
used to be. That breaks consolidation across periods: the same person appears as
a login one month and a GUID the next.

Each distinct GUID is looked up once with
``GET /scim/v2/enterprises/{enterprise}/Users/{scim_user_id}`` and cached in
memory and on disk, so a multi-month range or a repeat run costs nothing extra.

See: https://docs.github.com/en/enterprise-cloud@latest/rest/enterprise-admin/scim
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

from .config import SCIM_CACHE_DIR, Settings, ensure_dirs
from .github_client import GitHubClient, GitHubError

# A bare RFC 4122 UUID, which is the shape GitHub leaves behind in place of a
# login. Anchored so that logins merely *containing* a UUID are left alone.
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)

# Obfuscated handles are sometimes surfaced with a marker in front of the UUID.
_PREFIXES = ("user-", "user_", "ghost-", "ghost_", "removed-", "removed_", "scim-", "scim_")

ACCOUNT_STATE_PROVISIONED = "provisioned"
ACCOUNT_STATE_SUSPENDED = "suspended"
ACCOUNT_STATE_DELETED = "deleted"
ACCOUNT_STATE_UNKNOWN = "unknown"


def guid_of(value: Any) -> str | None:
    """Return the bare GUID in ``value``, or ``None`` if it is not GUID-shaped."""
    text = str(value or "").strip()
    if not text:
        return None
    lowered = text.lower()
    for prefix in _PREFIXES:
        if lowered.startswith(prefix):
            text = text[len(prefix) :]
            break
    return text.lower() if _UUID_RE.match(text) else None


def looks_like_guid(value: Any) -> bool:
    """True when a user value is an obfuscated GUID rather than a login."""
    return guid_of(value) is not None


@dataclass
class ScimUser:
    """What SCIM knows about one enterprise member."""

    guid: str
    found: bool = False
    scim_id: str | None = None
    user_name: str | None = None
    display_name: str | None = None
    external_id: str | None = None
    email: str | None = None
    active: bool | None = None
    last_modified: str | None = None

    @property
    def account_state(self) -> str:
        if not self.found:
            return ACCOUNT_STATE_DELETED
        if self.active is False:
            return ACCOUNT_STATE_SUSPENDED
        if self.active is True:
            return ACCOUNT_STATE_PROVISIONED
        return ACCOUNT_STATE_UNKNOWN

    @property
    def login(self) -> str:
        """Best available human-readable identifier, falling back to the GUID."""
        return self.user_name or self.display_name or self.email or self.guid

    def as_dict(self) -> dict[str, Any]:
        return {
            "guid": self.guid,
            "found": self.found,
            "scim_id": self.scim_id,
            "user_name": self.user_name,
            "display_name": self.display_name,
            "external_id": self.external_id,
            "email": self.email,
            "active": self.active,
            "last_modified": self.last_modified,
            "account_state": self.account_state,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ScimUser":
        return cls(
            guid=str(payload.get("guid", "")),
            found=bool(payload.get("found")),
            scim_id=payload.get("scim_id"),
            user_name=payload.get("user_name"),
            display_name=payload.get("display_name"),
            external_id=payload.get("external_id"),
            email=payload.get("email"),
            active=payload.get("active"),
            last_modified=payload.get("last_modified"),
        )


def _primary_email(emails: Any) -> str | None:
    if not isinstance(emails, list):
        return None
    values = [e for e in emails if isinstance(e, dict) and e.get("value")]
    for entry in values:
        if entry.get("primary"):
            return str(entry["value"])
    return str(values[0]["value"]) if values else None


def parse_scim_user(guid: str, payload: Any) -> ScimUser:
    """Normalise a SCIM ``User`` resource into a :class:`ScimUser`."""
    if not isinstance(payload, dict):
        return ScimUser(guid=guid)
    name = payload.get("name") if isinstance(payload.get("name"), dict) else {}
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    active = payload.get("active")
    return ScimUser(
        guid=guid,
        found=True,
        scim_id=str(payload.get("id")) if payload.get("id") is not None else None,
        user_name=payload.get("userName") or None,
        display_name=payload.get("displayName") or (name or {}).get("formatted") or None,
        external_id=payload.get("externalId") or None,
        email=_primary_email(payload.get("emails")),
        active=bool(active) if isinstance(active, bool) else None,
        last_modified=meta.get("lastModified") or None,
    )


def scim_path(enterprise: str, guid: str) -> str:
    return f"/scim/v2/enterprises/{enterprise}/Users/{guid}"


@dataclass
class ScimResolver:
    """Looks up GUIDs one at a time, caching every answer."""

    settings: Settings
    enterprise: str
    lookups: int = 0
    cache_hits: int = 0
    disabled_reason: str | None = None
    users: dict[str, ScimUser] = field(default_factory=dict)

    # -- disk cache ----------------------------------------------------

    def _cache_path(self, guid: str):
        digest = hashlib.sha256(
            f"{self.settings.api_url}|{self.enterprise}|{guid}".encode()
        ).hexdigest()[:32]
        return SCIM_CACHE_DIR / f"{digest}.json"

    def _cache_read(self, guid: str) -> ScimUser | None:
        """Read a cached lookup, ignoring entries older than the TTL.

        Unlike report rows - which are immutable history - ``active`` and
        ``lastModified`` are live state, so a stale entry would keep reporting
        somebody as provisioned long after they were suspended.
        """
        ttl = self.settings.scim_cache_ttl
        if not self.settings.cache_enabled or ttl <= 0:
            return None
        path = self._cache_path(guid)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("user"), dict):
            return None
        fetched_at = payload.get("fetched_at")
        if not isinstance(fetched_at, (int, float)) or time.time() - fetched_at > ttl:
            return None
        try:
            return ScimUser.from_dict(payload["user"])
        except TypeError:
            return None

    def _cache_write(self, user: ScimUser) -> None:
        if not self.settings.cache_enabled or self.settings.scim_cache_ttl <= 0:
            return
        ensure_dirs()
        try:
            self._cache_path(user.guid).write_text(
                json.dumps({"fetched_at": time.time(), "user": user.as_dict()})
            )
        except OSError:
            pass

    # -- lookups -------------------------------------------------------

    async def resolve(self, client: GitHubClient, guid: str) -> ScimUser | None:
        """Resolve one GUID. ``None`` means resolution is unavailable entirely."""
        guid = guid.lower()
        if guid in self.users:
            return self.users[guid]
        if self.disabled_reason:
            return None

        cached = self._cache_read(guid)
        if cached is not None:
            self.cache_hits += 1
            self.users[guid] = cached
            return cached

        try:
            payload = await client.get_json(scim_path(self.enterprise, guid))
        except GitHubError as exc:
            if exc.status == 404:
                user = ScimUser(guid=guid, found=False)
                self.lookups += 1
                self.users[guid] = user
                self._cache_write(user)
                return user
            # 401/403 mean the token cannot read SCIM at all, and anything else
            # repeated per GUID would just burn the rate limit budget - stop.
            self.disabled_reason = str(exc)
            return None

        user = parse_scim_user(guid, payload)
        self.lookups += 1
        self.users[guid] = user
        self._cache_write(user)
        return user

    async def resolve_all(
        self, client: GitHubClient, guids: Iterable[str], *, on_progress=None
    ) -> dict[str, ScimUser]:
        """Resolve every GUID, stopping early if SCIM turns out to be unreadable."""
        out: dict[str, ScimUser] = {}
        for guid in guids:
            user = await self.resolve(client, guid)
            if user is None:
                break
            out[user.guid] = user
            if on_progress:
                on_progress(user)
        return out

    def summary(self) -> dict[str, Any]:
        resolved = [u for u in self.users.values() if u.found]
        return {
            "guids": len(self.users),
            "resolved": len(resolved),
            "missing": len(self.users) - len(resolved),
            "lookups": self.lookups,
            "cache_hits": self.cache_hits,
            "disabled_reason": self.disabled_reason,
        }


def collect_guids(values: Iterable[Any]) -> list[str]:
    """Distinct GUIDs from a stream of user values, in first-seen order."""
    seen: dict[str, None] = {}
    for value in values:
        guid = guid_of(value)
        if guid is not None and guid not in seen:
            seen[guid] = None
    return list(seen)


__all__ = [
    "ACCOUNT_STATE_DELETED",
    "ACCOUNT_STATE_PROVISIONED",
    "ACCOUNT_STATE_SUSPENDED",
    "ACCOUNT_STATE_UNKNOWN",
    "ScimResolver",
    "ScimUser",
    "collect_guids",
    "guid_of",
    "looks_like_guid",
    "parse_scim_user",
    "scim_path",
]
