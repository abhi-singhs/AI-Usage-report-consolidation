"""Thin async GitHub REST client wired through the shared rate limiter."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Mapping

import httpx

from .config import API_VERSION, Settings
from .logging_setup import get_logger
from .ratelimit import RateLimiter

RETRY_STATUS = {408, 429, 500, 502, 503, 504}

log = get_logger(__name__)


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
        401: "Authentication failed. Check GITHUB_TOKEN is set and not expired.",
        403: (
            "Forbidden. The token must belong to an enterprise admin or billing manager "
            "(classic PAT scope: manage_billing:enterprise)."
        ),
        404: (
            "Not found. Check the enterprise slug (the value in the URL at "
            "github.com/enterprises/<slug>) and that billing usage reports are enabled."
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
            log.debug(
                "http request",
                step="http_request",
                method=method,
                url=url,
                kind=kind,
                attempt=attempt,
                params=dict(params) if params else None,
            )
            started = time.perf_counter()
            try:
                response = await self._client.request(
                    method, url, json=json, params=params, headers=self._headers()
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                elapsed = round((time.perf_counter() - started) * 1000, 1)
                if attempt > self.settings.max_retries:
                    log.error(
                        "http request gave up after a network error",
                        step="http_error",
                        method=method,
                        url=url,
                        attempt=attempt,
                        ms=elapsed,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    raise GitHubError(f"Network error for {url}: {exc}", url=url) from exc
                log.warning(
                    "http network error, retrying",
                    step="http_retry",
                    method=method,
                    url=url,
                    attempt=attempt,
                    ms=elapsed,
                    error=f"{type(exc).__name__}: {exc}",
                )
                await self.limiter.backoff(attempt, f"network error: {type(exc).__name__}")
                continue

            elapsed = round((time.perf_counter() - started) * 1000, 1)
            self.limiter.observe(response.headers)
            log.debug(
                "http response",
                step="http_response",
                method=method,
                url=url,
                status=response.status_code,
                ms=elapsed,
                bytes=len(response.content),
                rate_limit_remaining=self.limiter.state.remaining,
            )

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
                    log.error(
                        "http rate limited, retry budget exhausted",
                        step="http_error",
                        method=method,
                        url=url,
                        status=response.status_code,
                        attempt=attempt,
                    )
                    raise GitHubError(
                        _friendly(response.status_code, url, body),
                        status=response.status_code,
                        url=url,
                    )
                delay = retry_after if retry_after is not None else self.limiter.backoff_delay(attempt)
                log.warning(
                    "http rate limited, pausing",
                    step="http_rate_limited",
                    method=method,
                    url=url,
                    status=response.status_code,
                    attempt=attempt,
                    seconds=round(delay, 1),
                )
                await self.limiter.pause(delay, "secondary rate limit")
                continue

            if response.status_code in RETRY_STATUS and attempt <= self.settings.max_retries:
                log.warning(
                    "http error, retrying",
                    step="http_retry",
                    method=method,
                    url=url,
                    status=response.status_code,
                    attempt=attempt,
                )
                await self.limiter.backoff(attempt, f"HTTP {response.status_code}")
                continue

            log.error(
                "http request failed",
                step="http_error",
                method=method,
                url=url,
                status=response.status_code,
                attempt=attempt,
                body=body[:400],
            )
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
            log.debug(
                "artifact download",
                step="download_request",
                url=url,
                attempt=attempt,
                authenticated=used_auth,
            )
            started = time.perf_counter()
            try:
                response = await self._client.get(url, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt > self.settings.max_retries:
                    log.error(
                        "artifact download gave up",
                        step="download_error",
                        url=url,
                        attempt=attempt,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                    raise GitHubError(f"Download failed for {url}: {exc}", url=url) from exc
                log.warning(
                    "artifact download network error, retrying",
                    step="download_retry",
                    url=url,
                    attempt=attempt,
                    error=f"{type(exc).__name__}: {exc}",
                )
                await self.limiter.backoff(attempt, f"download error: {type(exc).__name__}")
                continue

            elapsed = round((time.perf_counter() - started) * 1000, 1)
            if response.status_code < 400:
                log.info(
                    "artifact downloaded",
                    step="download_ok",
                    url=url,
                    status=response.status_code,
                    bytes=len(response.content),
                    ms=elapsed,
                    authenticated=used_auth,
                )
                return response.content

            if response.status_code in (401, 403) and not used_auth:
                log.debug(
                    "artifact download rejected anonymously, retrying with auth",
                    step="download_retry",
                    url=url,
                    status=response.status_code,
                )
                used_auth = True
                continue

            if response.status_code in RETRY_STATUS and attempt <= self.settings.max_retries:
                log.warning(
                    "artifact download error, retrying",
                    step="download_retry",
                    url=url,
                    status=response.status_code,
                    attempt=attempt,
                )
                await self.limiter.backoff(attempt, f"download HTTP {response.status_code}")
                continue

            log.error(
                "artifact download failed",
                step="download_error",
                url=url,
                status=response.status_code,
                attempt=attempt,
            )
            raise GitHubError(
                _friendly(response.status_code, url, response.text),
                status=response.status_code,
                url=url,
            )


async def check_token(settings: Settings) -> dict[str, Any]:
    """Validate the token and report the core rate limit budget."""
    if not settings.token:
        log.warning("token check skipped", step="token_check", reason="no token configured")
        return {"ok": False, "reason": "no token configured"}
    limiter = RateLimiter(max_concurrency=1, request_min_interval=0.0, create_min_interval=0.0)
    async with GitHubClient(settings, limiter) as client:
        try:
            data = await client.get_json("/rate_limit")
        except GitHubError as exc:
            log.error("token check failed", step="token_check", status=exc.status, error=str(exc))
            return {"ok": False, "reason": str(exc), "status": exc.status}
        core = (data.get("resources") or {}).get("core", {})
        log.info(
            "token check ok",
            step="token_check",
            limit=core.get("limit"),
            remaining=core.get("remaining"),
        )
        return {
            "ok": True,
            "limit": core.get("limit"),
            "remaining": core.get("remaining"),
            "reset": core.get("reset"),
        }


__all__ = ["GitHubClient", "GitHubError", "check_token", "asyncio"]
