"""Which enterprise team a person belongs to, held locally as the source of truth.

A Copilot seat can be granted through an organisation or through an *enterprise team*, and
the report has to say which. The organisation is already carried by the seat and by the
licence export; the enterprise team is not, so it is assembled here from two endpoints::

    GET /enterprises/{ent}/teams                          every team in the enterprise
    GET /enterprises/{ent}/teams/{team}/memberships       every member of one team

Both need a **classic** PAT with ``read:enterprise`` and reject fine-grained tokens, which
is a different credential from the billing permission the rest of the tool runs on. A
refusal therefore has to read as a missing answer, never as a failed run.

The result is cached at ``out/identity/enterprise-teams-<enterprise>.json`` and reused
without calling the API again: membership changes far more slowly than usage does, and one
team-listing pass costs a request per team. :func:`load_or_fetch` only reaches for the API
when no snapshot exists, or when a refresh is asked for explicitly.

GitHub prefixes every enterprise team slug with ``ent:``, which is the marker that tells an
enterprise team apart from an organisation team elsewhere in this codebase.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .config import IDENTITY_DIR
from .github_client import GitHubClient, GitHubError
from .logging_setup import get_logger

log = get_logger(__name__)

PER_PAGE = 100
MAX_PAGES = 200

# Enterprise team slugs are namespaced by GitHub, e.g. "ent:platform-engineering".
ENTERPRISE_TEAM_SLUG_PREFIX = "ent:"


def _key(value: Any) -> str:
    return str(value or "").strip().lower()


@dataclass
class EnterpriseTeams:
    """Enterprise team membership for one enterprise, however it was obtained.

    ``origin`` is ``"cache"``, ``"api"`` or ``"none"``. It is reported rather than hidden
    because a cached snapshot is trusted indefinitely, and a reader deserves to know that
    the membership they are looking at was captured at ``captured_at`` and not just now.
    """

    teams: list[dict[str, Any]] = field(default_factory=list)
    members_by_user_id: dict[int, list[str]] = field(default_factory=dict)
    members_by_login: dict[str, list[str]] = field(default_factory=dict)
    captured_at: str = ""
    origin: str = "none"
    path: str | None = None
    error: str = ""

    def __bool__(self) -> bool:
        return bool(self.members_by_user_id or self.members_by_login)

    @property
    def member_count(self) -> int:
        """People in the map. The two indexes describe the same people, so the larger
        one is the count; they only differ when a member arrived without one identifier."""
        return max(len(self.members_by_login), len(self.members_by_user_id))

    def teams_for(self, user_id: Any = None, *logins: Any) -> list[str]:
        """Team names for a person, matched by numeric ID first and then by handle.

        The numeric ID is the only identifier that survives a rename, so it is asked
        first; the logins are the record's current handle and its known aliases, which is
        what covers a person the team list knows under a handle they have since left.
        """
        try:
            numeric = int(user_id) if user_id not in (None, "") else None
        except (TypeError, ValueError):
            numeric = None
        if numeric is not None:
            found = self.members_by_user_id.get(numeric)
            if found:
                return list(found)
        for login in logins:
            found = self.members_by_login.get(_key(login))
            if found:
                return list(found)
        return []

    def as_dict(self) -> dict[str, Any]:
        return {
            "enterprise_teams": len(self.teams),
            "members": self.member_count,
            "captured_at": self.captured_at,
            "origin": self.origin,
            "path": self.path,
            "error": self.error,
        }


def _team_name(team: Mapping[str, Any]) -> str:
    """The most human label for a team: its name, else its slug without the prefix."""
    name = str(team.get("name") or "").strip()
    if name:
        return name
    slug = str(team.get("slug") or "").strip()
    if slug.lower().startswith(ENTERPRISE_TEAM_SLUG_PREFIX):
        slug = slug[len(ENTERPRISE_TEAM_SLUG_PREFIX) :]
    return slug


def _strip_team_prefix(value: str) -> str:
    text = value.strip()
    if text.lower().startswith(ENTERPRISE_TEAM_SLUG_PREFIX):
        return text[len(ENTERPRISE_TEAM_SLUG_PREFIX) :].strip()
    return text


def _is_enterprise_marker(value: Any) -> bool:
    """True for the values GitHub uses to say "this is an enterprise team"."""
    marker = _key(value).replace("_", "").replace(" ", "")
    return marker in ("enterprise", "enterpriseteam")


def is_enterprise_team(team: Any) -> bool:
    """True when a team payload describes an *enterprise* team, not an organisation one.

    A Copilot seat's ``assigning_team`` can be either. The two are told apart by the
    ``type``/``access_source`` discriminators the API sets, and failing those by the
    ``ent:`` slug prefix GitHub gives every enterprise team.
    """
    if not isinstance(team, Mapping):
        return False
    if _is_enterprise_marker(team.get("type")):
        return True
    if _is_enterprise_marker(team.get("access_source")):
        return True
    if team.get("enterprise_id") not in (None, ""):
        return True
    return _key(team.get("slug")).startswith(ENTERPRISE_TEAM_SLUG_PREFIX)


def team_name_if_enterprise(team: Any) -> str:
    """The team's name when it is an enterprise team, else ``""``."""
    if not is_enterprise_team(team):
        return ""
    return _team_name(team)


# Keys a seat-grant audit event may hang the granting team off, matched on the tail of the
# name so "assigning_entity_name" answers to "entity_name". The payload is documented only
# as "seat_assignment", so the reader matches on shape rather than on one fixed spelling.
_TEAM_KEY_HINTS = ("enterprise_team", "assigning_team", "team", "assigning_entity", "entity")
_NAME_KEY_HINTS = ("name", "team_name", "slug", "team_slug", "entity_name", "display_name")


def _matches(key: Any, hints: Sequence[str]) -> bool:
    text = _key(key)
    return any(text == hint or text.endswith(f"_{hint}") for hint in hints)


def team_from_seat_event(event: Any) -> str:
    """The enterprise team a ``copilot.cfb_seat_added`` event granted the seat through.

    The event's ``seat_assignment`` section is the only record of *how* a seat was granted
    once the assignment itself has moved on, but its shape is not contractual: it arrives
    as a nested object, as a JSON string, or flattened onto the event. So the reader walks
    whatever it is given, keeps only values that look like an enterprise team - the
    ``ent:`` slug prefix, or an explicit enterprise type beside the name - and returns
    ``""`` rather than guessing when nothing qualifies. Attributing a licence to the wrong
    team is worse than leaving the column blank.
    """
    if not isinstance(event, Mapping):
        return ""

    candidates: list[Any] = [event.get("seat_assignment")]
    candidates.extend(value for key, value in event.items() if _matches(key, _TEAM_KEY_HINTS))

    for candidate in candidates:
        found = _team_from_payload(candidate)
        if found:
            return found
    return ""


def _team_from_payload(payload: Any, depth: int = 0) -> str:
    """Dig an enterprise team name out of one seat-assignment fragment."""
    if payload is None or payload == "" or depth > 4:
        return ""

    if isinstance(payload, str):
        text = payload.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                return _team_from_payload(json.loads(text), depth + 1)
            except json.JSONDecodeError:
                return ""
        # A bare "ent:platform" slug names an enterprise team on its own.
        if text.lower().startswith(ENTERPRISE_TEAM_SLUG_PREFIX):
            return _strip_team_prefix(text)
        return ""

    if isinstance(payload, (list, tuple)):
        for item in payload:
            found = _team_from_payload(item, depth + 1)
            if found:
                return found
        return ""

    if not isinstance(payload, Mapping):
        return ""

    # A team object sitting right here, with its own type discriminator.
    direct = team_name_if_enterprise(payload)
    if direct:
        return direct

    # Otherwise the team may be named beside an "enterprise team" type marker, in which
    # case the name lives in a sibling field rather than in a nested team object.
    if _mentions_enterprise_team(payload):
        for hint in _NAME_KEY_HINTS:
            for key, value in payload.items():
                if _matches(key, (hint,)) and isinstance(value, str) and value.strip():
                    return _strip_team_prefix(value)

    for key, value in payload.items():
        if _matches(key, _TEAM_KEY_HINTS) or _key(key) == "seat_assignment":
            found = _team_from_payload(value, depth + 1)
            if found:
                return found
    return ""


def _mentions_enterprise_team(payload: Mapping[str, Any]) -> bool:
    """True when a fragment says, in any of its type-ish fields, "enterprise team"."""
    for key, value in payload.items():
        if not isinstance(value, str):
            continue
        if "type" in _key(key) and _is_enterprise_marker(value):
            return True
        if _key(value).startswith(ENTERPRISE_TEAM_SLUG_PREFIX):
            return True
    return False


# --------------------------------------------------------------------------
# API fetchers
# --------------------------------------------------------------------------


async def _paginate(client: GitHubClient, path: str) -> list[dict[str, Any]]:
    """Walk a page-numbered collection endpoint until it runs dry."""
    items: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        data = await client.get_json(path, params={"per_page": PER_PAGE, "page": page})
        if isinstance(data, list):
            batch = [item for item in data if isinstance(item, dict)]
        elif isinstance(data, Mapping):
            found = data.get("teams") or data.get("members") or data.get("users") or []
            batch = [item for item in found if isinstance(item, dict)]
        else:
            batch = []
        items.extend(batch)
        if len(batch) < PER_PAGE:
            break
    return items


async def fetch_teams(client: GitHubClient, enterprise: str) -> list[dict[str, Any]]:
    """List every enterprise team."""
    return await _paginate(client, f"/enterprises/{enterprise}/teams")


async def fetch_team_members(
    client: GitHubClient, enterprise: str, team_slug: str
) -> list[dict[str, Any]]:
    """List every member of one enterprise team."""
    return await _paginate(client, f"/enterprises/{enterprise}/teams/{team_slug}/memberships")


async def fetch(client: GitHubClient, enterprise: str) -> EnterpriseTeams:
    """Build the membership map from the API, one request per team plus one for the list.

    A team whose membership cannot be read is skipped with a warning rather than aborting
    the pass: a partial map still answers the question for everybody else.
    """
    teams = await fetch_teams(client, enterprise)
    result = EnterpriseTeams(origin="api", captured_at=_now_iso())

    for team in teams:
        slug = str(team.get("slug") or "").strip()
        name = _team_name(team)
        if not slug or not name:
            continue
        try:
            members = await fetch_team_members(client, enterprise, slug)
        except GitHubError as exc:
            log.warning(
                "enterprise team membership unavailable",
                step="enterprise_teams",
                team=slug,
                error=str(exc),
            )
            continue

        result.teams.append(
            {
                "id": team.get("id"),
                "name": name,
                "slug": slug,
                "members": [
                    {"login": member.get("login"), "id": member.get("id")}
                    for member in members
                    if member.get("login") or member.get("id") not in (None, "")
                ],
            }
        )
        for member in members:
            _index_member(result, name, member.get("login"), member.get("id"))

    log.info(
        "enterprise teams read",
        step="enterprise_teams",
        enterprise=enterprise,
        teams=len(result.teams),
        members=result.member_count,
    )
    return result


def _index_member(result: EnterpriseTeams, team_name: str, login: Any, user_id: Any) -> None:
    handle = _key(login)
    if handle:
        names = result.members_by_login.setdefault(handle, [])
        if team_name not in names:
            names.append(team_name)
    try:
        numeric = int(user_id) if user_id not in (None, "") else None
    except (TypeError, ValueError):
        numeric = None
    if numeric is not None:
        names = result.members_by_user_id.setdefault(numeric, [])
        if team_name not in names:
            names.append(team_name)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# local snapshot
# --------------------------------------------------------------------------


def path_for(enterprise: str, directory: Path | None = None) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", enterprise or "default")
    return (directory or IDENTITY_DIR) / f"enterprise-teams-{safe}.json"


def load_cached(enterprise: str, directory: Path | None = None) -> EnterpriseTeams | None:
    """Read the local team list, or ``None`` when there isn't a usable one."""
    path = path_for(enterprise, directory)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        log.warning(
            "enterprise team snapshot unreadable",
            step="enterprise_teams",
            path=str(path),
            error=f"{type(exc).__name__}: {exc}",
        )
        return None

    result = EnterpriseTeams(
        captured_at=str(payload.get("captured_at") or ""),
        origin="cache",
        path=str(path),
    )
    for team in payload.get("teams") or []:
        if not isinstance(team, Mapping):
            continue
        name = _team_name(team)
        if not name:
            continue
        result.teams.append(dict(team))
        for member in team.get("members") or []:
            if isinstance(member, Mapping):
                _index_member(result, name, member.get("login"), member.get("id"))
    return result


def save(result: EnterpriseTeams, enterprise: str, directory: Path | None = None) -> str | None:
    """Persist the team list so the next run needs no API call."""
    path = path_for(enterprise, directory)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "enterprise": enterprise,
                    "captured_at": result.captured_at or _now_iso(),
                    "teams": result.teams,
                },
                indent=1,
                default=str,
            )
        )
    except OSError as exc:
        log.warning(
            "enterprise team snapshot could not be written",
            step="enterprise_teams",
            path=str(path),
            error=f"{type(exc).__name__}: {exc}",
        )
        return None
    return str(path)


async def load_or_fetch(
    client: GitHubClient,
    enterprise: str,
    *,
    refresh: bool = False,
    directory: Path | None = None,
) -> EnterpriseTeams:
    """The local team list, fetching it only when there is no cached copy to trust.

    Never raises: a refusal, which is what a fine-grained token or a missing
    ``read:enterprise`` scope produces, comes back as an empty result carrying ``error``
    so the caller can turn it into a user-visible warning.
    """
    if not refresh:
        cached = load_cached(enterprise, directory)
        if cached is not None:
            log.info(
                "enterprise teams loaded from cache",
                step="enterprise_teams",
                enterprise=enterprise,
                teams=len(cached.teams),
                members=cached.member_count,
                captured_at=cached.captured_at,
            )
            return cached

    try:
        result = await fetch(client, enterprise)
    except GitHubError as exc:
        log.warning(
            "enterprise teams unavailable",
            step="enterprise_teams",
            enterprise=enterprise,
            error=str(exc),
        )
        stale = load_cached(enterprise, directory) if refresh else None
        if stale is not None:
            stale.error = str(exc)
            return stale
        return EnterpriseTeams(origin="none", error=str(exc))

    result.path = save(result, enterprise, directory)
    return result


__all__ = [
    "ENTERPRISE_TEAM_SLUG_PREFIX",
    "EnterpriseTeams",
    "fetch",
    "fetch_team_members",
    "fetch_teams",
    "is_enterprise_team",
    "load_cached",
    "load_or_fetch",
    "path_for",
    "save",
    "team_from_seat_event",
    "team_name_if_enterprise",
]
