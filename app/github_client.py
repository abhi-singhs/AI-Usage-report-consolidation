"""Thin async GitHub REST client wired through the shared rate limiter."""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Mapping

import httpx

from .config import API_VERSION, FINE_GRAINED_HELP, Settings
from .ratelimit import RateLimiter

RETRY_STATUS = {408, 429, 500, 502, 503, 504}


class GitHubError(RuntimeError):
    """An API error we do not intend to retry."""

    def __init__(self, message: str, *, status: int | None = None, url: str | None = None):
        super().__init__(message)
        self.status = status
        self.url = url

    def as_dict(self) -> dict[str, Any]:
        return {"message": str(self), "status": self.status, "url": self.url}


def _friendly(status: int, url: str, body: str) -> str:
    detail = body.strip()
    if len(detail) > 400:
        detail = detail[:400] + "..."
    hints = {
        401: (
            "Authentication failed. The token is missing, expired, or not a "
            "fine-grained token — these endpoints reject classic PATs and OAuth "
            "tokens. " + FINE_GRAINED_HELP
        ),
        403: (
            "Forbidden. Use a fine-grained token owned by the enterprise, belonging to "
            "an enterprise admin or billing manager, with the enterprise permission "
            '"Enterprise billing" (read). Classic PATs are not accepted here, whatever '
            "their scopes."
        ),
        404: (
            "Not found. Check the enterprise slug (the value in the URL at "
            "github.com/enterprises/<slug>) and that billing usage reports are enabled. "
            "A fine-grained token whose resource owner is not this enterprise also "
            "returns 404 rather than 403."
        ),
        422: "The API rejected the request parameters.",
    }
    hint = hints.get(status, "")
    parts = [f"HTTP {status} for {url}"]
    if hint:
        parts.append(hint)
    if detail:
        parts.append(detail)
    return " ".join(parts)


class GitHubClient:
    """Async client that paces itself and retries transient failures."""

    def __init__(
        self,
        settings: Settings,
        limiter: RateLimiter,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.settings = settings
        self.limiter = limiter
        self.on_event = on_event
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.http_timeout),
            transport=transport,
            follow_redirects=True,
        )

    async def __aenter__(self) -> "GitHubClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _emit(self, kind: str, **payload: Any) -> None:
        if self.on_event:
            self.on_event(kind, payload)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "ai-credit-usage-report/1.0",
        }
        if self.settings.token:
            headers["Authorization"] = f"Bearer {self.settings.token}"
        return headers

    def url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self.settings.api_url}/{path.lstrip('/')}"

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Any | None = None,
        params: Mapping[str, Any] | None = None,
        kind: str = "read",
    ) -> httpx.Response:
        """Issue a request, retrying transient failures and rate limits."""
        url = self.url(path)
        attempt = 0

        while True:
            attempt += 1
            await self.limiter.acquire(kind=kind)
            try:
                response = await self._client.request(
                    method, url, json=json, params=params, headers=self._headers()
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt > self.settings.max_retries:
                    raise GitHubError(f"Network error for {url}: {exc}", url=url) from exc
                await self.limiter.backoff(attempt, f"network error: {type(exc).__name__}")
                continue

            self.limiter.observe(response.headers)

            if response.status_code < 400:
                await self.limiter.guard_budget()
                return response

            body = response.text
            retry_after = self.limiter.retry_after(response.headers)
            is_rate_limited = response.status_code == 429 or (
                response.status_code == 403
                and (retry_after is not None or "rate limit" in body.lower())
            )

            if is_rate_limited:
                if attempt > self.settings.max_retries:
                    raise GitHubError(
                        _friendly(response.status_code, url, body),
                        status=response.status_code,
                        url=url,
                    )
                delay = retry_after if retry_after is not None else self.limiter.backoff_delay(attempt)
                await self.limiter.pause(delay, "secondary rate limit")
                continue

            if response.status_code in RETRY_STATUS and attempt <= self.settings.max_retries:
                await self.limiter.backoff(attempt, f"HTTP {response.status_code}")
                continue

            raise GitHubError(
                _friendly(response.status_code, url, body),
                status=response.status_code,
                url=url,
            )

    async def get_json(self, path: str, **kwargs: Any) -> Any:
        response = await self.request("GET", path, **kwargs)
        return response.json()

    async def post_json(self, path: str, json: Any, **kwargs: Any) -> Any:
        response = await self.request("POST", path, json=json, kind="create", **kwargs)
        if not response.content:
            return {}
        return response.json()

    async def download(self, url: str) -> bytes:
        """Fetch a report artifact.

        ``download_urls`` are normally pre-signed and reject an ``Authorization``
        header, so try anonymously first and fall back to authenticated.
        """
        attempt = 0
        used_auth = False

        while True:
            attempt += 1
            await self.limiter.acquire(kind="download")
            headers = self._headers() if used_auth else {"User-Agent": "ai-credit-usage-report/1.0"}
            try:
                response = await self._client.get(url, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt > self.settings.max_retries:
                    raise GitHubError(f"Download failed for {url}: {exc}", url=url) from exc
                await self.limiter.backoff(attempt, f"download error: {type(exc).__name__}")
                continue

            if response.status_code < 400:
                return response.content

            if response.status_code in (401, 403) and not used_auth:
                used_auth = True
                continue

            if response.status_code in RETRY_STATUS and attempt <= self.settings.max_retries:
                await self.limiter.backoff(attempt, f"download HTTP {response.status_code}")
                continue

            raise GitHubError(
                _friendly(response.status_code, url, response.text),
                status=response.status_code,
                url=url,
            )


async def check_token(
    settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any]:
    """Validate the token, classify its type and report the rate limit budget."""
    info = settings.token_info()
    base: dict[str, Any] = {"type": info.as_dict()}

    if not settings.token:
        return {**base, "ok": False, "reason": info.message or "no token configured"}

    if info.rejected and not settings.allow_unsupported_token:
        # No point spending a request: the usage-report API will refuse this token.
        return {**base, "ok": False, "usable": False, "reason": info.message}

    limiter = RateLimiter(max_concurrency=1, request_min_interval=0.0, create_min_interval=0.0)
    async with GitHubClient(settings, limiter, transport=transport) as client:
        try:
            data = await client.get_json("/rate_limit")
        except GitHubError as exc:
            return {**base, "ok": False, "reason": str(exc), "status": exc.status}
        core = (data.get("resources") or {}).get("core", {})
        return {
            **base,
            "ok": True,
            "usable": not info.rejected,
            "warning": info.message or None,
            "limit": core.get("limit"),
            "remaining": core.get("remaining"),
            "reset": core.get("reset"),
        }


__all__ = ["GitHubClient", "GitHubError", "check_token", "asyncio"]
