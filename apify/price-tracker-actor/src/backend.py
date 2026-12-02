"""HTTP client for the IOConnex Price Tracker backend (Render service).

The Actor is a thin wrapper: all price logic lives in the backend. Calls
authenticate with the internal service key (``X-IOConnex-Internal-Key``),
which the backend accepts in place of an x402 payment for its own
channels. The key comes from the Actor's secret env var and is never
logged or written to output rows.

Retry policy: bounded retries (default 2) on 429 / 5xx / transport
errors with exponential backoff, honoring ``Retry-After`` up to a cap.
4xx validation errors are never retried. Error messages returned to
callers are sanitized: they never contain the backend base URL or the
key (httpx exception strings embed request URLs, so transport failures
are mapped to generic messages).
"""

from __future__ import annotations

import asyncio
import random

import httpx

INTERNAL_KEY_HEADER = "X-IOConnex-Internal-Key"

DEFAULT_TIMEOUT_SECONDS = 60.0
_CONNECT_TIMEOUT_SECONDS = 10.0
_MAX_RETRY_AFTER_SECONDS = 30.0
_BACKOFF_BASE_SECONDS = 1.0


class BackendError(Exception):
    """A backend call failed in a way the Actor reports as an error row.

    ``code`` is a stable machine-readable label for the dataset row;
    ``message`` is safe to show users (no URLs, no key material).
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class BackendClient:
    """Async client for the three Price Tracker REST operations."""

    def __init__(
        self,
        base_url: str,
        internal_key: str,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._max_retries = max_retries
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers={INTERNAL_KEY_HEADER: internal_key},
            timeout=httpx.Timeout(timeout_seconds, connect=_CONNECT_TIMEOUT_SECONDS),
            transport=transport,
        )

    async def __aenter__(self) -> BackendClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def check_price(self, url: str) -> dict:
        """POST /price -> {price, currency, title, availability, source}."""
        return await self._post("/price", {"url": url})

    async def best_price(self, payload: dict) -> dict:
        """POST /best-price -> verdict + ranked offers (see backend docs)."""
        return await self._post("/best-price", payload)

    async def affiliate_link(self, url: str, tag: str, program: str) -> dict:
        """POST /affiliate -> {url} with the affiliate tag applied."""
        return await self._post("/affiliate", {"url": url, "tag": tag, "program": program})

    async def _post(self, path: str, payload: dict) -> dict:
        last_error: BackendError | None = None
        for attempt in range(self._max_retries + 1):
            try:
                response = await self._client.post(path, json=payload)
            except httpx.TimeoutException:
                last_error = BackendError(
                    "backend_timeout", "The price service timed out. Try again later."
                )
            except httpx.TransportError:
                last_error = BackendError(
                    "backend_unreachable",
                    "The price service could not be reached. Try again later.",
                )
            else:
                if response.status_code == 200:
                    return self._parse_body(response)
                error = self._error_for(response)
                if not self._is_retryable(response.status_code):
                    raise error
                last_error = error
                retry_after = self._retry_after_seconds(response)
                if attempt < self._max_retries:
                    await asyncio.sleep(retry_after)
                    continue
                raise last_error
            if attempt < self._max_retries:
                await asyncio.sleep(self._backoff_seconds(attempt))
        assert last_error is not None  # noqa: S101 - loop always sets it
        raise last_error

    @staticmethod
    def _parse_body(response: httpx.Response) -> dict:
        try:
            body = response.json()
        except ValueError as exc:
            raise BackendError(
                "bad_backend_response", "The price service returned an unreadable response."
            ) from exc
        if not isinstance(body, dict):
            raise BackendError(
                "bad_backend_response", "The price service returned an unreadable response."
            )
        return body

    @staticmethod
    def _is_retryable(status_code: int) -> bool:
        return status_code == 429 or status_code >= 500

    def _error_for(self, response: httpx.Response) -> BackendError:
        status = response.status_code
        backend_code, backend_message = self._backend_error_fields(response)
        if status == 422:
            # Domain errors (price_not_found, best_price_failed,
            # bad_affiliate_link): the backend message is user-safe.
            return BackendError(backend_code or "backend_rejected", backend_message)
        if status in (401, 402, 403):
            # Payment/auth rejection means the internal key is missing or
            # mismatched on one side — an operator misconfiguration, not
            # a user error. Surface it distinctly; still an error row.
            return BackendError(
                "backend_auth_failed",
                "The price service rejected the Actor's credentials. "
                "This is an operator configuration issue; please retry later.",
            )
        if status == 429:
            return BackendError(
                "backend_rate_limited",
                "The price service is rate limiting requests. Try again in a minute.",
            )
        if status >= 500:
            return BackendError(
                "backend_unavailable",
                "The price service is temporarily unavailable. Try again later.",
            )
        return BackendError(
            backend_code or "backend_error",
            backend_message or "The price service rejected the request.",
        )

    @staticmethod
    def _backend_error_fields(response: httpx.Response) -> tuple[str, str]:
        try:
            body = response.json()
        except ValueError:
            return "", ""
        if not isinstance(body, dict):
            return "", ""
        code = body.get("error")
        message = body.get("message")
        return (
            code if isinstance(code, str) else "",
            message if isinstance(message, str) else "",
        )

    def _retry_after_seconds(self, response: httpx.Response) -> float:
        raw = response.headers.get("retry-after", "").strip()
        if raw.isdigit():
            return min(float(raw), _MAX_RETRY_AFTER_SECONDS)
        return self._backoff_seconds(0)

    @staticmethod
    def _backoff_seconds(attempt: int) -> float:
        return _BACKOFF_BASE_SECONDS * (2**attempt) + random.uniform(0, 0.25)  # noqa: S311
