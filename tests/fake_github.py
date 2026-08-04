"""A fake GitHub usage-report API backed by httpx.MockTransport."""

from __future__ import annotations

import gzip
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx


@dataclass
class FakeGitHub:
    """Mimics create/list/get usage report exports plus artifact downloads."""

    rows_for: Callable[[str, str], list[dict[str, Any]]]
    polls_before_ready: int = 1
    fmt: str = "csv"  # csv | json | jsonl
    gzip_payload: bool = False
    rate_limit_hits: int = 0
    fail_ranges: set[str] = field(default_factory=set)
    remaining: int = 5000

    # roster sources
    seats: list[dict[str, Any]] = field(default_factory=list)
    consumed_licenses: list[dict[str, Any]] = field(default_factory=list)
    audit_events: list[dict[str, Any]] = field(default_factory=list)
    license_rows_for: Callable[[str, str], list[dict[str, Any]]] | None = None
    seats_status: int = 200
    audit_status: int = 200
    # Enterprise teams, keyed by slug: {"ent:platform": [{"login": "a", "id": 1}]}.
    enterprise_teams: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    enterprise_teams_status: int = 200
    # Cap the page size the audit log serves, so cursor pagination can be exercised
    # without generating a hundred events.
    audit_page_size: int | None = None
    # Per-action overrides, so a token allowed to read one category but not another
    # can be simulated.
    audit_action_status: dict[str, int] = field(default_factory=dict)

    exports: dict[str, dict[str, Any]] = field(default_factory=dict)
    polls: dict[str, int] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    created: int = 0
    downloads: int = 0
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
            if export.get("report_type") == "detailed":
                source = self.license_rows_for or (lambda _s, _e: [])
                rows = source(export["start_date"], export["end_date"])
            else:
                rows = self.rows_for(export["start_date"], export["end_date"])
            return httpx.Response(200, content=self._serialise(rows))

        if path.endswith("/copilot/billing/seats") and request.method == "GET":
            if self.seats_status != 200:
                return httpx.Response(
                    self.seats_status, headers=self._headers(), json={"message": "Forbidden"}
                )
            page = int(request.url.params.get("page", 1))
            per_page = int(request.url.params.get("per_page", 100))
            window = self.seats[(page - 1) * per_page : page * per_page]
            return httpx.Response(
                200,
                headers=self._headers(),
                json={"total_seats": len(self.seats), "seats": window},
            )

        if "/teams" in path and request.method == "GET":
            if self.enterprise_teams_status != 200:
                return httpx.Response(
                    self.enterprise_teams_status,
                    headers=self._headers(),
                    json={"message": "Forbidden"},
                )
            page = int(request.url.params.get("page", 1))
            per_page = int(request.url.params.get("per_page", 100))
            if path.endswith("/memberships"):
                slug = path.rsplit("/teams/", 1)[-1].rsplit("/memberships", 1)[0]
                members = self.enterprise_teams.get(slug, [])
                window = members[(page - 1) * per_page : page * per_page]
                return httpx.Response(200, headers=self._headers(), json=window)
            teams = [
                {
                    "id": index,
                    "name": slug.split(":", 1)[-1],
                    "slug": slug,
                    "url": f"https://api.github.com/enterprises/acme/teams/{slug}",
                }
                for index, slug in enumerate(sorted(self.enterprise_teams), start=1)
            ]
            window = teams[(page - 1) * per_page : page * per_page]
            return httpx.Response(200, headers=self._headers(), json=window)

        if path.endswith("/consumed-licenses") and request.method == "GET":
            page = int(request.url.params.get("page", 1))
            per_page = int(request.url.params.get("per_page", 100))
            window = self.consumed_licenses[(page - 1) * per_page : page * per_page]
            return httpx.Response(
                200,
                headers=self._headers(),
                json={
                    "total_seats_consumed": len(self.consumed_licenses),
                    "total_seats_purchased": len(self.consumed_licenses),
                    "users": window,
                },
            )

        if path.endswith("/audit-log") and request.method == "GET":
            phrase = request.url.params.get("phrase", "")
            action = ""
            for token in phrase.split():
                if token.startswith("action:"):
                    action = token.split(":", 1)[1]
            status = self.audit_action_status.get(action, self.audit_status)
            if status != 200:
                return httpx.Response(
                    status, headers=self._headers(), json={"message": "Forbidden"}
                )
            matching = [
                event
                for event in self.audit_events
                if not action or event.get("action") == action
            ]
            per_page = int(request.url.params.get("per_page", 100))
            if self.audit_page_size:
                per_page = min(per_page, self.audit_page_size)
            after = int(request.url.params.get("after", 0))
            window = matching[after : after + per_page]
            headers = self._headers()
            if after + per_page < len(matching):
                # The real cursor URL carries the original query, so echo the whole URL.
                nxt = request.url.copy_set_param("after", after + per_page)
                headers["link"] = f'<{nxt}>; rel="next"'
            return httpx.Response(200, headers=headers, json=window)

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

        return httpx.Response(404, headers=self._headers(), json={"message": "Not Found"})
