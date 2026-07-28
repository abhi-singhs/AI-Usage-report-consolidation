"""A fake GitHub usage-report API backed by httpx.MockTransport."""

from __future__ import annotations

import gzip
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

import httpx


@dataclass
class FakeGitHub:
    """Mimics create/list/get usage report exports plus artifact downloads.

    Also serves the Copilot seats and enterprise SCIM endpoints the consolidated
    export depends on, so the whole join can be exercised offline.
    """

    rows_for: Callable[[str, str], list[dict[str, Any]]]
    polls_before_ready: int = 1
    fmt: str = "csv"  # csv | json | jsonl
    gzip_payload: bool = False
    rate_limit_hits: int = 0
    fail_ranges: set[str] = field(default_factory=set)
    remaining: int = 5000

    # Copilot seats: a list of raw seat payloads, or a status code to fail with.
    seats: list[dict[str, Any]] = field(default_factory=list)
    seats_status: int | None = None
    # SCIM users keyed by scim_user_id; a missing id yields 404.
    scim_users: dict[str, dict[str, Any]] = field(default_factory=dict)
    scim_status: int | None = None
    # Audit log entries, returned filtered by the `action:` search phrase.
    audit_events: list[dict[str, Any]] = field(default_factory=list)
    audit_status: int | None = None

    exports: dict[str, dict[str, Any]] = field(default_factory=dict)
    polls: dict[str, int] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    created: int = 0
    downloads: int = 0
    seat_pages: int = 0
    scim_lookups: list[str] = field(default_factory=list)
    audit_phrases: list[str] = field(default_factory=list)
    _limit_hits: int = 0

    # -- helpers -------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        self.remaining = max(0, self.remaining - 1)
        return {
            "x-ratelimit-limit": "5000",
            "x-ratelimit-remaining": str(self.remaining),
            "x-ratelimit-reset": str(int(time.time()) + 3600),
            "x-ratelimit-resource": "core",
        }

    def _serialise(self, rows: list[dict[str, Any]]) -> bytes:
        if self.fmt == "json":
            body = json.dumps(rows).encode()
        elif self.fmt == "jsonl":
            body = "\n".join(json.dumps(r) for r in rows).encode()
        else:
            headers = list({k: None for row in rows for k in row})
            lines = [",".join(headers)]
            for row in rows:
                lines.append(",".join(str(row.get(h, "")) for h in headers))
            body = "\n".join(lines).encode()
        return gzip.compress(body) if self.gzip_payload else body

    # -- transport -----------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, str(request.url)))

        if path.startswith("/artifact/"):
            self.downloads += 1
            report_id = path.split("/")[-1]
            export = self.exports[report_id]
            rows = self.rows_for(export["start_date"], export["end_date"])
            return httpx.Response(200, content=self._serialise(rows))

        if self._limit_hits < self.rate_limit_hits and request.method == "POST":
            self._limit_hits += 1
            return httpx.Response(
                403,
                headers={**self._headers(), "retry-after": "0"},
                json={"message": "You have exceeded a secondary rate limit"},
            )

        if path.endswith("/settings/billing/reports") and request.method == "POST":
            body = json.loads(request.content)
            key = f"{body['start_date']}..{body['end_date']}"
            self.created += 1
            report_id = str(uuid.uuid4())
            status = "failed" if key in self.fail_ranges else "processing"
            self.exports[report_id] = {
                "id": report_id,
                "report_type": body["report_type"],
                "start_date": body["start_date"],
                "end_date": body["end_date"],
                "status": status,
                "download_urls": [],
                "created_at": "2026-07-01T00:00:00Z",
            }
            self.polls[report_id] = 0
            return httpx.Response(202, headers=self._headers(), json=self.exports[report_id])

        if path.endswith("/settings/billing/reports") and request.method == "GET":
            return httpx.Response(
                200,
                headers=self._headers(),
                json={"usage_report_exports": list(self.exports.values())},
            )

        if "/settings/billing/reports/" in path and request.method == "GET":
            report_id = path.rsplit("/", 1)[-1]
            export = self.exports.get(report_id)
            if export is None:
                return httpx.Response(404, headers=self._headers(), json={"message": "Not Found"})
            if export["status"] == "processing":
                self.polls[report_id] += 1
                if self.polls[report_id] >= self.polls_before_ready:
                    export["status"] = "completed"
                    export["download_urls"] = [f"https://blob.example/artifact/{report_id}"]
            return httpx.Response(200, headers=self._headers(), json=export)

        if path == "/rate_limit":
            return httpx.Response(
                200,
                headers=self._headers(),
                json={"resources": {"core": {"limit": 5000, "remaining": self.remaining}}},
            )

        if path.endswith("/copilot/billing/seats") and request.method == "GET":
            if self.seats_status:
                return httpx.Response(
                    self.seats_status, headers=self._headers(), json={"message": "Forbidden"}
                )
            self.seat_pages += 1
            params = request.url.params
            per_page = int(params.get("per_page", 100) or 100)
            page = int(params.get("page", 1) or 1)
            window = self.seats[(page - 1) * per_page : page * per_page]
            return httpx.Response(
                200,
                headers=self._headers(),
                json={"total_seats": len(self.seats), "seats": window},
            )

        if path.endswith("/audit-log") and request.method == "GET":
            params = request.url.params
            phrase = params.get("phrase", "") or ""
            self.audit_phrases.append(phrase)
            if self.audit_status:
                return httpx.Response(
                    self.audit_status, headers=self._headers(), json={"message": "Forbidden"}
                )
            action = ""
            for token in phrase.split():
                if token.startswith("action:"):
                    action = token[len("action:") :]
            matching = [e for e in self.audit_events if not action or e.get("action") == action]
            per_page = int(params.get("per_page", 100) or 100)
            page = int(params.get("page", 1) or 1)
            return httpx.Response(
                200,
                headers=self._headers(),
                json=matching[(page - 1) * per_page : page * per_page],
            )

        if "/scim/v2/enterprises/" in path and "/Users/" in path and request.method == "GET":
            scim_id = path.rsplit("/", 1)[-1]
            self.scim_lookups.append(scim_id)
            if self.scim_status:
                return httpx.Response(
                    self.scim_status, headers=self._headers(), json={"message": "Forbidden"}
                )
            user = self.scim_users.get(scim_id)
            if user is None:
                return httpx.Response(404, headers=self._headers(), json={"message": "Not Found"})
            return httpx.Response(200, headers=self._headers(), json=user)

        return httpx.Response(404, headers=self._headers(), json={"message": "Not Found"})


def scim_user(
    scim_id: str,
    user_name: str,
    *,
    active: bool = True,
    display_name: str | None = None,
    external_id: str = "E0001",
    email: str | None = None,
    last_modified: str = "2026-06-30T12:00:00Z",
) -> dict[str, Any]:
    """A SCIM ``User`` resource shaped like GitHub's."""
    return {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
        "id": scim_id,
        "externalId": external_id,
        "userName": user_name,
        "displayName": display_name or user_name,
        "active": active,
        "emails": [
            {"value": email or (user_name if "@" in user_name else f"{user_name}@example.com"),
             "primary": True}
        ],
        "meta": {"resourceType": "User", "lastModified": last_modified},
    }


def audit_event(
    action: str,
    *,
    user: str | None = None,
    user_id: int | None = None,
    scim_user_id: str | None = None,
    actor: str = "admin-octocat",
    timestamp: str = "2026-06-15T09:30:00Z",
) -> dict[str, Any]:
    """An enterprise audit log entry shaped like the audit log API's."""
    epoch_ms = int(
        datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ")
        .replace(tzinfo=timezone.utc)
        .timestamp()
        * 1000
    )
    payload: dict[str, Any] = {
        "@timestamp": epoch_ms,
        "created_at": epoch_ms,
        "_document_id": uuid.uuid4().hex,
        "action": action,
        "actor": actor,
        "actor_id": 999,
        "business": "acme",
        "operation_type": "modify",
    }
    if user is not None:
        payload["user"] = user
    if user_id is not None:
        payload["user_id"] = user_id
    if scim_user_id is not None:
        payload["scim_user_id"] = scim_user_id
    return payload


def seat(
    login: str,
    user_id: int,
    *,
    created_at: str = "2026-01-15T10:00:00Z",
    plan_type: str = "business",
    last_activity_at: str | None = "2026-07-02T09:00:00Z",
    pending_cancellation_date: str | None = None,
    team: str | None = None,
    organization: str | None = "acme-eng",
) -> dict[str, Any]:
    """A Copilot seat payload shaped like the enterprise seats API."""
    return {
        "created_at": created_at,
        "updated_at": created_at,
        "pending_cancellation_date": pending_cancellation_date,
        "last_activity_at": last_activity_at,
        "last_activity_editor": "vscode",
        "plan_type": plan_type,
        "assignee": {"login": login, "id": user_id, "type": "User"},
        "assigning_team": {"name": team, "slug": team} if team else None,
        "organization": {"login": organization} if organization else None,
    }
