"""A durable identity ledger, so a user stays traceable when their login changes.

Usage reports embed the *login as it was when the export ran*. That is not a stable
key: EMU deprovisioning rewrites a login to an opaque identifier, and ordinary renames
happen too. The stable keys are the numeric GitHub user ID, the SAML ``NameID`` and the
IdP identity behind them.

This module keeps a small on-disk ledger keyed by those stable identifiers, records
every login ever observed for each person, and resolves an arbitrary report username
back to a canonical identity. The login *history* that makes an old report row
resolvable comes from the enterprise audit log - see :mod:`app.audit_log`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .config import IDENTITY_DIR

# Logins GitHub substitutes for a real handle once an account is gone. These are the
# strings that make a usage report untraceable.
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_HEX_RE = re.compile(r"^[0-9a-f]{16,}$", re.I)
_SCIM_PREFIX_RE = re.compile(r"^(scim[-_]?|user[-_]?)?[0-9a-f-]{20,}$", re.I)
# What an EMU handle becomes once the account is deprovisioned: a long hex blob keeping
# the enterprise shortcode suffix, as in ``aa2bbd3898b8910656bb0eaadd1c25_ACME``. The
# suffix is why the plain hex patterns above miss it.
_EMU_HASH_RE = re.compile(r"^[0-9a-f]{20,}_[A-Za-z0-9._-]+$", re.I)
_PLACEHOLDER = {"ghost", "unknown", "deleted user", "n/a", "-", ""}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Which timestamp field dates an audit event, in the order they are tried. Both normally carry
# the same instant, so the order only decides what happens when one is missing or the two
# disagree.
#
# The default suits the identity replay, where any timestamp will do. Seat removals read
# ``created_at`` first instead, so the reported day is fixed to the field an administrator sees
# on the event rather than to whichever one this payload happened to include.
AUDIT_DATE_FIELDS: tuple[str, ...] = ("@timestamp", "created_at")
SEAT_REMOVAL_DATE_FIELDS: tuple[str, ...] = ("created_at", "@timestamp")


def to_iso_date(value: Any) -> str | None:
    """A plain UTC ``YYYY-MM-DD`` from whatever an audit event calls a timestamp.

    The audit log serves epoch milliseconds - as a number or as a digit string, in either
    of two fields - but has carried ISO strings before, so both are accepted here rather
    than assumed anywhere upstream. Anything unreadable returns ``None``: an absent date
    is a fact this tool is willing to report, an invented one is not.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()

    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        if not re.fullmatch(r"\d+(?:\.\d+)?", text):
            try:
                return date.fromisoformat(text[:10]).isoformat()
            except ValueError:
                pass
            try:
                return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
            except ValueError:
                return None
        number = float(text)

    # Milliseconds are what the audit log actually sends; seconds are accepted because a
    # 10-digit epoch is unambiguous and cheap to tolerate.
    seconds = number / 1000 if number >= 1e11 else number
    try:
        return datetime.fromtimestamp(seconds, timezone.utc).date().isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def audit_event_date(
    event: Mapping[str, Any], fields: Sequence[str] = AUDIT_DATE_FIELDS
) -> str | None:
    """The day an audit event happened, from whichever timestamp field it carries."""
    for name in fields:
        parsed = to_iso_date(event.get(name))
        if parsed is not None:
            return parsed
    return None


def is_opaque_login(login: Any) -> bool:
    """True when a username looks like a machine identifier rather than a handle."""
    text = str(login or "").strip()
    if text.lower() in _PLACEHOLDER:
        return True
    if _UUID_RE.match(text) or _HEX_RE.match(text) or _EMU_HASH_RE.match(text):
        return True
    # EMU shortcode suffixes (``alice_acme``) are fine; long digit-and-dash blobs are not.
    core = text.split("@")[0]
    if _SCIM_PREFIX_RE.match(core) and not re.search(r"[g-z]", core, re.I):
        return True
    return False


def _key(value: Any) -> str:
    return str(value or "").strip().lower()


# The prefixes ``Identity.key`` builds its keys from. ``id:`` is deliberately absent:
# the alias index already carries ``id:<n>`` verbatim, and stripping it would turn a
# numeric account ID into a bare string that could match somebody's login.
_KEY_PREFIXES = ("login:", "saml:", "scimid:", "scim:")


def _bare_key(text: str) -> str:
    """The identifier inside an ``Identity.key``, or ``""`` when it is not one.

    The alias index is keyed by bare identifiers, so a prefixed key has to be unwrapped
    before it can be looked up there.
    """
    lowered = _key(text)
    for prefix in _KEY_PREFIXES:
        if lowered.startswith(prefix):
            return lowered[len(prefix) :]
    return ""


def _merge_list(existing: list[str], incoming: Iterable[Any]) -> list[str]:
    seen = {_key(item) for item in existing}
    for item in incoming:
        text = str(item or "").strip()
        if text and _key(text) not in seen:
            seen.add(_key(text))
            existing.append(text)
    return existing


@dataclass
class Identity:
    """One person, however many logins they have worn."""

    user_id: int | None = None
    login: str = ""
    name: str | None = None
    saml_name_id: str | None = None
    scim_id: str | None = None
    scim_external_id: str | None = None
    emails: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    organizations: list[str] = field(default_factory=list)
    active: bool | None = None
    # The day the account was deprovisioned, ``YYYY-MM-DD``, from the audit event that set
    # ``active = False``. Qualifies that flag rather than standing on its own: it is only
    # ever set alongside a deprovision, and cleared by a later re-provision.
    deprovisioned_at: str | None = None
    sources: list[str] = field(default_factory=list)
    first_seen: str = field(default_factory=now_iso)
    last_seen: str = field(default_factory=now_iso)

    @property
    def key(self) -> str:
        """A stable primary key, best available."""
        if self.user_id is not None:
            return f"id:{self.user_id}"
        for prefix, value in (
            ("saml", self.saml_name_id),
            ("scim", self.scim_external_id),
            ("scimid", self.scim_id),
        ):
            if value:
                return f"{prefix}:{_key(value)}"
        return f"login:{_key(self.login)}"

    @property
    def display_name(self) -> str:
        """The most human label we have, never an opaque identifier."""
        if self.name:
            return self.name
        if self.login and not is_opaque_login(self.login):
            return self.login
        for alias in self.aliases:
            if not is_opaque_login(alias):
                return alias
        for candidate in (self.scim_external_id, self.saml_name_id):
            if candidate:
                return str(candidate)
        return self.login or "unknown"

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "user_id": self.user_id,
            "login": self.login,
            "display_name": self.display_name,
            "name": self.name,
            "saml_name_id": self.saml_name_id,
            "scim_id": self.scim_id,
            "scim_external_id": self.scim_external_id,
            "emails": list(self.emails),
            "aliases": list(self.aliases),
            "organizations": list(self.organizations),
            "active": self.active,
            "deprovisioned_at": self.deprovisioned_at,
            "sources": list(self.sources),
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "Identity":
        user_id = payload.get("user_id")
        return cls(
            user_id=int(user_id) if user_id not in (None, "") else None,
            login=str(payload.get("login") or ""),
            name=payload.get("name"),
            saml_name_id=payload.get("saml_name_id"),
            scim_id=payload.get("scim_id"),
            scim_external_id=payload.get("scim_external_id"),
            emails=list(payload.get("emails") or []),
            aliases=list(payload.get("aliases") or []),
            organizations=list(payload.get("organizations") or []),
            active=payload.get("active"),
            deprovisioned_at=payload.get("deprovisioned_at") or None,
            sources=list(payload.get("sources") or []),
            first_seen=str(payload.get("first_seen") or now_iso()),
            last_seen=str(payload.get("last_seen") or now_iso()),
        )

    def absorb(self, other: "Identity") -> None:
        """Fold another observation of the same person into this record."""
        if self.user_id is None and other.user_id is not None:
            self.user_id = other.user_id
        if other.login:
            if self.login and _key(other.login) != _key(self.login):
                _merge_list(self.aliases, [self.login])
            # Prefer a readable handle over an opaque one.
            if not self.login or is_opaque_login(self.login) or not is_opaque_login(other.login):
                self.login = other.login
            _merge_list(self.aliases, [other.login])
        self.name = other.name or self.name
        self.saml_name_id = other.saml_name_id or self.saml_name_id
        self.scim_id = other.scim_id or self.scim_id
        self.scim_external_id = other.scim_external_id or self.scim_external_id
        if other.active is not None:
            self.active = other.active
            # The date only means anything while the account is gone. Audit events replay
            # oldest-first, so a later re-provision clearing it is the whole point: an
            # account that came back is not in a removed state and must not carry a date.
            self.deprovisioned_at = (
                None if other.active else (other.deprovisioned_at or self.deprovisioned_at)
            )
        elif other.deprovisioned_at and not self.deprovisioned_at:
            self.deprovisioned_at = other.deprovisioned_at
        _merge_list(self.emails, other.emails)
        _merge_list(self.aliases, other.aliases)
        _merge_list(self.organizations, other.organizations)
        _merge_list(self.sources, other.sources)
        self.first_seen = min(self.first_seen, other.first_seen)
        self.last_seen = max(self.last_seen, other.last_seen)


class Ledger:
    """An append-only-ish store of identities with alias lookup."""

    def __init__(self, identities: Iterable[Identity] | None = None) -> None:
        self._by_key: dict[str, Identity] = {}
        self._index: dict[str, str] = {}
        self._ranks: dict[str, int] = {}
        # Loading goes through observe() so a ledger written before duplicates were
        # collapsed self-heals on the next read.
        for identity in identities or []:
            self.observe(identity)

    # -- lookup --------------------------------------------------------

    @staticmethod
    def _strong_keys(identity: Identity) -> list[str]:
        """Identifiers that uniquely name a person and never move between people."""
        keys: list[str] = []
        if identity.user_id is not None:
            keys.append(f"id:{identity.user_id}")
        for value in (identity.saml_name_id, identity.scim_id, identity.scim_external_id):
            if value:
                keys.append(_key(value))
        return keys

    @staticmethod
    def _weak_keys(identity: Identity) -> list[str]:
        """Lookup hints only. A login can be released and reused, and an email can be
        a shared team mailbox, so neither is ever grounds for collapsing two records."""
        keys: list[str] = []
        for value in (identity.login, *identity.aliases, *identity.emails):
            if value:
                keys.append(_key(value))
        return keys

    @staticmethod
    def _login_keys(identity: Identity) -> list[str]:
        """The handle the person answers to *now*."""
        return [_key(identity.login)] if identity.login else []

    @staticmethod
    def _history_keys(identity: Identity) -> list[str]:
        """Handles they used to answer to. Still resolvable, but a released login
        belongs to whoever holds it now, not to whoever held it first."""
        current = _key(identity.login)
        return [_key(a) for a in identity.aliases if a and _key(a) != current]

    @staticmethod
    def _email_keys(identity: Identity) -> list[str]:
        """The weakest hint of all: an address can be a shared team mailbox."""
        return [_key(e) for e in identity.emails if e]

    @classmethod
    def _weak_keys(cls, identity: Identity) -> list[str]:
        return cls._login_keys(identity) + cls._history_keys(identity) + cls._email_keys(identity)

    @classmethod
    def _alias_keys(cls, identity: Identity) -> list[str]:
        return cls._strong_keys(identity) + cls._weak_keys(identity)

    def _tiers(self):
        """Index tiers, weakest first. A later tier displaces an earlier one; within
        a tier the first claimant wins."""
        return (self._email_keys, self._history_keys, self._login_keys, self._strong_keys)

    @staticmethod
    def _conflicts(left: Identity, right: Identity) -> bool:
        """True when two records are definitively different people.

        Identifiers get re-issued but are never held by two people at once, so
        agreement outranks disagreement:

        * a numeric account ID is immutable and never reassigned, so when both records
          carry one it settles the question outright;
        * otherwise, agreeing on any strong identifier means one person whose other
          identifiers have since been re-issued;
        * records that carry strong identifiers and agree on none are different people.

        A login gets no vote at all. It is tempting to treat a shared *current* login
        as proof of sameness, since GitHub only lets one account hold a handle at a
        time - but this ledger holds history, and a departed user's record keeps its
        login claim forever, so a recycled handle looks exactly like a re-issued
        NameID. Where the evidence is genuinely ambiguous, leaving two records is the
        safe failure: a duplicate row is visible and recoverable, whereas fusing two
        people silently erases one and misattributes their credits. A later
        observation that agrees on a strong identifier will merge them properly.

        The important consequence for :meth:`_insert`: two records can only collide on
        a key by agreeing on the field that key is built from, and agreement never
        conflicts - so a key collision always means "same person" and is safe to absorb.
        """
        if left.user_id is not None and right.user_id is not None:
            return str(left.user_id) != str(right.user_id)

        disagreements = 0
        for read in (
            lambda i: i.saml_name_id,
            lambda i: i.scim_external_id,
            lambda i: i.scim_id,
        ):
            a, b = read(left), read(right)
            if a and b:
                if _key(a) == _key(b):
                    return False
                disagreements += 1
        return disagreements > 0

    def _build_index(self) -> None:
        """Point every alias at its owner, strongest claim winning."""
        index: dict[str, str] = {}
        ranks: dict[str, int] = {}
        for rank, tier in enumerate(self._tiers()):
            for key, identity in self._by_key.items():
                for alias in tier(identity):
                    if ranks.get(alias) == rank:
                        continue  # first claimant wins within a tier
                    index[alias] = key
                    ranks[alias] = rank
        self._index = index
        self._ranks = ranks

    def _reindex(self) -> None:
        """Collapse records that share a strong identifier, then rebuild the index.

        Iterative rather than recursive: a ledger where many records share an alias
        would otherwise blow the interpreter's recursion limit.
        """
        while True:
            owners: dict[str, str] = {}
            merged = False
            for key in list(self._by_key):
                identity = self._by_key.get(key)
                if identity is None:
                    continue
                for alias in self._strong_keys(identity):
                    owner_key = owners.get(alias)
                    if owner_key is None:
                        owners[alias] = key
                        continue
                    owner = self._by_key.get(owner_key)
                    if owner is None or owner is identity or self._conflicts(owner, identity):
                        continue
                    owner.absorb(identity)
                    self._by_key.pop(key, None)
                    merged = True
                    break
            if not merged:
                break
            self._normalise_keys()
        self._build_index()

    def _insert(self, identity: Identity) -> Identity:
        """Place a record at its key, absorbing whatever already sits there.

        A key collision can only happen between records that agree on the identifier
        the key is built from, so the incumbent is the same person and must be merged,
        never overwritten. Returns whichever object ended up in the store.
        """
        key = identity.key
        incumbent = self._by_key.get(key)
        if incumbent is None or incumbent is identity:
            self._by_key[key] = identity
            return identity
        if self._conflicts(incumbent, identity):
            # Unreachable given the key/_conflicts priority invariant, but losing a
            # person to a silent overwrite is not an acceptable way to find out.
            incumbent.absorb(identity)
            return incumbent
        incumbent.absorb(identity)
        return incumbent

    def _normalise_keys(self) -> None:
        """Re-key the store after an absorb may have upgraded an identity's key."""
        identities = list(self._by_key.values())
        self._by_key = {}
        for identity in identities:
            self._insert(identity)

    def resolve(self, value: Any, *, strict: bool = False) -> Identity | None:
        """Find an identity by login, alias, SCIM ID, SAML NameID, email or user ID.

        ``strict`` drops the email local-part fallback. Merging uses it, because
        ``dee@acme.com`` matching an unrelated user called ``dee`` is fine for a
        lookup but would silently fuse two people.
        """
        if value in (None, ""):
            return None
        if isinstance(value, int):
            key = self._index.get(f"id:{value}")
            return self._by_key.get(key) if key else None
        text = str(value).strip()

        # An ``Identity.key`` is itself a legitimate thing to look up: the roster and
        # the per-user join both carry seats keyed by it. The alias index is built from
        # *bare* identifiers, so a prefixed key ("login:ana", "saml:ana@acme.com") would
        # miss there and silently fall through to a weaker lookup. Answer it directly
        # from the store instead, which is exact and cannot collide across kinds.
        direct = self._by_key.get(_key(text))
        if direct is not None:
            return direct

        probes = [_key(text), f"id:{text}"]
        bare = _bare_key(text)
        if bare:
            probes.append(bare)
        if not strict:
            probes.append(_key(text.split("@")[0]))
        for probe in probes:
            key = self._index.get(probe)
            if key:
                return self._by_key.get(key)
        return None

    def all(self) -> list[Identity]:
        return list(self._by_key.values())

    def __len__(self) -> int:
        return len(self._by_key)

    # -- writing -------------------------------------------------------

    def observe(self, identity: Identity) -> Identity:
        """Merge an observation, joining it to every identity it links to.

        An observation can be the bridge between records that were minted separately
        because neither was linkable at the time (a seat with an ID but no login, a
        consumed-licence row with only a SAML NameID). All of them must collapse onto
        one survivor, or the person is reported twice.
        """
        matches: list[Identity] = []
        for probe in (
            identity.user_id,
            identity.saml_name_id,
            identity.scim_external_id,
            identity.scim_id,
            identity.login,
            *identity.aliases,
        ):
            found = self.resolve(probe, strict=True)
            if found is None or self._conflicts(found, identity):
                continue
            if any(found is match for match in matches):
                continue
            # A weak observation (say a bare login) can match two records that
            # contradict each other. It is not evidence enough to fuse them.
            if any(self._conflicts(found, match) for match in matches):
                continue
            matches.append(found)

        if not matches:
            stored = self._insert(identity)
            if stored is identity:
                self._claim(stored, stored.key)
            else:
                # _insert absorbed an incumbent, which may have moved its login into
                # history; only a rebuild gets the tier ranking right.
                self._reindex()
            return stored

        survivor = matches[0]
        losers = matches[1:]
        previous_key = survivor.key
        previous_login = _key(survivor.login)
        for other in losers:
            survivor.absorb(other)
        survivor.absorb(identity)
        renamed = _key(survivor.login) != previous_login

        if not losers and not renamed and survivor.key == previous_key:
            # The common case by far: nothing was removed, no key moved and no login
            # was freed, so the index only needs the survivor's new aliases.
            # Rebuilding here instead would make a roster pass quadratic.
            self._claim(survivor, previous_key)
            return survivor

        if losers:
            self._by_key = {
                key: value
                for key, value in self._by_key.items()
                if not any(value is loser for loser in losers)
            }
        if survivor.key != previous_key:
            self._by_key.pop(previous_key, None)
            survivor = self._insert(survivor)
        self._reindex()
        return survivor

    def _claim(self, identity: Identity, key: str) -> None:
        """Incrementally index one record, respecting the tier ranking so a live
        login displaces a stale alias but never the reverse."""
        for rank, tier in enumerate(self._tiers()):
            for alias in tier(identity):
                owner_rank = self._ranks.get(alias)
                if owner_rank is None or rank > owner_rank or self._index.get(alias) == key:
                    self._index[alias] = key
                    self._ranks[alias] = rank

    # -- persistence ---------------------------------------------------

    @classmethod
    def path_for(cls, enterprise: str, directory: Path | None = None) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", enterprise or "default")
        return (directory or IDENTITY_DIR) / f"ledger-{safe}.json"

    @classmethod
    def load(cls, enterprise: str, directory: Path | None = None) -> "Ledger":
        path = cls.path_for(enterprise, directory)
        if not path.exists():
            return cls()
        try:
            payload = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return cls()
        return cls(Identity.from_dict(item) for item in payload.get("identities", []))

    def save(self, enterprise: str, directory: Path | None = None) -> Path | None:
        path = self.path_for(enterprise, directory)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "enterprise": enterprise,
                        "updated_at": now_iso(),
                        "identities": [i.as_dict() for i in self._by_key.values()],
                    },
                    indent=1,
                )
            )
        except OSError:
            return None
        return path


# --------------------------------------------------------------------------
# adapters: turn API payloads into observations
# --------------------------------------------------------------------------


def from_seat(seat: Mapping[str, Any]) -> Identity | None:
    """Build an observation from a Copilot seat object."""
    assignee = seat.get("assignee") or {}
    if not isinstance(assignee, Mapping):
        return None
    login = str(assignee.get("login") or "").strip()
    user_id = assignee.get("id")
    if not login and user_id in (None, ""):
        return None
    organization = seat.get("organization") or {}
    org_login = organization.get("login") if isinstance(organization, Mapping) else None
    return Identity(
        user_id=int(user_id) if user_id not in (None, "") else None,
        login=login,
        name=assignee.get("name"),
        emails=[assignee["email"]] if assignee.get("email") else [],
        organizations=[org_login] if org_login else [],
        sources=["copilot_seats"],
    )


def from_consumed_license(user: Mapping[str, Any]) -> Identity | None:
    """Build an observation from a ``consumed-licenses`` user entry.

    ``github_com_saml_name_id`` is the IdP identity, which survives a login change and
    is therefore the bridge back to a person whose handle became a SCIM ID.
    """
    login = str(user.get("github_com_login") or "").strip()
    saml = user.get("github_com_saml_name_id")
    if not login and not saml:
        return None
    # ``github_com_member_roles`` entries look like "acme-org:Owner".
    orgs = [
        str(role).split(":", 1)[0].strip()
        for role in (user.get("github_com_member_roles") or [])
        if str(role).strip()
    ]
    return Identity(
        login=login,
        name=user.get("github_com_name"),
        saml_name_id=str(saml) if saml else None,
        emails=list(user.get("github_com_verified_domain_emails") or []),
        organizations=[org for org in orgs if org],
        sources=["consumed_licenses"],
    )


def from_audit_event(event: Mapping[str, Any]) -> Identity | None:
    """Build an observation from an enterprise audit log entry.

    ``user.rename`` is the valuable one: ``old_login`` is the handle a past usage report
    embedded and ``user`` is what it became, so the pair is the bridge the SCIM roster
    could never provide. The ``external_identity`` events carry the IdP identity for
    people who never renamed.

    ``scim_id`` is deliberately left unset. :func:`from_usage_login` stores the opaque
    handle it saw there, and if this adapter recorded a *different* opaque handle for the
    same person, :meth:`Ledger._conflicts` would read the mismatch as evidence of two
    different people and refuse to merge them. ``user_id`` is the stronger anchor anyway,
    and the login history below is what does the bridging.
    """
    if not isinstance(event, Mapping):
        return None

    action = str(event.get("action") or "").strip()
    login = str(event.get("user") or "").strip()
    old_login = str(event.get("old_login") or "").strip()
    user_id = event.get("user_id")
    name_id = event.get("external_identity_nameid")
    idp_username = event.get("external_identity_username")

    if not login and not old_login and user_id in (None, ""):
        return None

    # Every handle this person has worn, current one first.
    aliases = [value for value in (login, old_login) if value]

    emails = [str(idp_username)] if idp_username and "@" in str(idp_username) else []

    active: bool | None = None
    deprovisioned_at: str | None = None
    if action == "external_identity.deprovision":
        active = False
        # When the account went. The event's time of day is dropped: what a reader wants
        # from this is a day, and the report carries it as one.
        deprovisioned_at = audit_event_date(event)
    elif action == "external_identity.provision":
        active = True

    try:
        numeric_id = int(user_id) if user_id not in (None, "") else None
    except (TypeError, ValueError):
        numeric_id = None

    return Identity(
        user_id=numeric_id,
        login=login or old_login,
        saml_name_id=str(name_id) if name_id else None,
        scim_external_id=str(idp_username) if idp_username else None,
        emails=emails,
        aliases=aliases,
        active=active,
        deprovisioned_at=deprovisioned_at,
        sources=["audit_log"],
    )


def from_usage_login(login: Any) -> Identity | None:
    """Build a minimal observation from a username seen only in a usage report."""
    text = str(login or "").strip()
    if not text:
        return None
    identity = Identity(login=text, sources=["usage_report"])
    if is_opaque_login(text):
        # Keep the substituted handle in a strong field rather than only as a login, so
        # it survives as a lookup key once the audit log supplies the readable handle
        # this person renamed away from.
        identity.scim_id = text
    return identity


__all__ = [
    "AUDIT_DATE_FIELDS",
    "Identity",
    "Ledger",
    "SEAT_REMOVAL_DATE_FIELDS",
    "audit_event_date",
    "is_opaque_login",
    "from_seat",
    "from_consumed_license",
    "from_audit_event",
    "from_usage_login",
    "now_iso",
    "to_iso_date",
]
