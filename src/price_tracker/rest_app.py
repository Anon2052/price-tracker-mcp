"""Combined ASGI app: REST API + FastMCP (streamable HTTP) + /health.

Run with:  uvicorn price_tracker.rest_app:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import collections
import ipaddress
import json
import logging
import os
import threading
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from starlette.responses import FileResponse, Response
from starlette.routing import Route

from . import __version__
from . import affiliate as _affiliate
from . import bestprice as _bestprice
from . import price as _price
from . import x402 as x402_mod
from .affiliate import AffiliateError
from .bestprice import BestPriceError
from .billing import router as billing_router
from .billing import stripe_effective_enabled
from .errors import transport_error_rewrite
from .legal_docs import LANDING_PAGE, PRIVACY_POLICY, REFUND_POLICY, SUPPORT_PAGE, TERMS_OF_SERVICE
from .mcp_server import TOOL_SERVERS, mcp
from .price import PriceError
from .x402 import (
    X402PaymentMiddleware,
    _peer_is_cloudflare,
    warn_if_payments_live,
    x402_effective_enabled,
)

log = logging.getLogger("price_tracker")

DEFAULT_RATE_LIMIT = os.environ.get("RATE_LIMIT", "60/minute")

# --- MCP transport security (MCPize B-grade fix, 2026-12-08) ---------------
# The MCP streamable-HTTP spec requires servers to validate the Origin
# header (DNS-rebinding defense). FastMCP only enforces Host/Origin checks
# when host_origin_protection is enabled with allowlists; without them the
# checks are disabled. Defaults cover every host this service is
# legitimately reached by (canonical CF hostname, the Render hostname
# that stale directory listings still point at, and local dev/test
# hosts). Absent Origin always passes (server-side MCP clients send
# none); a present Origin must match the allowlist. Both lists are
# env-overridable (comma-separated) so a new checker/client origin can
# be admitted without a code change.
_DEFAULT_MCP_ALLOWED_HOSTS = (
    "prices.ioconnex.dev",
    "price-tracker-mcp.onrender.com",
    "localhost:*",
    "127.0.0.1:*",
    "testserver",
)
_DEFAULT_MCP_ALLOWED_ORIGINS = (
    "https://ioconnex.dev",
    "https://prices.ioconnex.dev",
    "http://localhost:*",
    "https://localhost:*",
    "http://127.0.0.1:*",
    "https://127.0.0.1:*",
)


def _env_list(name: str, default: tuple[str, ...]) -> list[str]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return list(default)
    return [item.strip() for item in raw.split(",") if item.strip()]


def mcp_allowed_hosts() -> list[str]:
    return _env_list("MCP_ALLOWED_HOSTS", _DEFAULT_MCP_ALLOWED_HOSTS)


def mcp_allowed_origins() -> list[str]:
    return _env_list("MCP_ALLOWED_ORIGINS", _DEFAULT_MCP_ALLOWED_ORIGINS)


def jsonrpc_error_response(
    status_code: int, code: int, message: str, data: dict | None = None
) -> JSONResponse:
    """JSON-RPC 2.0 error envelope for errors raised on the /mcp surface.

    Middleware errors (rate limit, payment-layer 429/503) must speak
    JSON-RPC on /mcp or spec-strict clients and conformance checkers
    score them as malformed. REST paths keep their REST error shapes.
    """
    error: dict = {"code": code, "message": message}
    if data:
        error["data"] = data
    return JSONResponse(
        status_code=status_code,
        content={"jsonrpc": "2.0", "id": None, "error": error},
    )


# Cloudflare edge ranges + peer check are the single source of truth in x402
# (x402 must not import rest_app — the dependency runs the other way).


def _client_ip_from_scope(scope) -> str:  # noqa: ANN001, ANN202
    """Proxy-aware client IP for rate limiting (M-3).

    The X-Forwarded-For first entry is trusted ONLY when the direct TCP peer
    is a non-global address (i.e. we are behind Render's load balancer or
    another proxy). A client connecting directly always has a global peer
    address, so a spoofed XFF from a direct connection is ignored.

    When the direct TCP peer is a Cloudflare edge IP (the domain is proxied
    through Cloudflare), CF-Connecting-IP is trusted instead — spoof-proof,
    because the header is honored only for verifiably Cloudflare peers.
    """
    headers = {
        k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])
    }
    client = scope.get("client")
    peer = client[0] if client else ""
    if _peer_is_cloudflare(peer):
        # Proxied through Cloudflare: CF-Connecting-IP carries the real
        # client IP. The header is honored ONLY when the TCP peer is
        # verifiably a Cloudflare edge IP, so spoofing from any other
        # peer is impossible.
        cf_ip = headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            try:
                ipaddress.ip_address(cf_ip)
                return cf_ip
            except ValueError:
                pass  # garbage header: fall through to existing logic
    try:
        behind_proxy = not ipaddress.ip_address(peer).is_global
    except ValueError:
        behind_proxy = False
    if behind_proxy:
        first = headers.get("x-forwarded-for", "").split(",")[0].strip()
        if first:
            try:
                ipaddress.ip_address(first)
                return first
            except ValueError:
                pass  # garbage XFF value: fall through to the peer
    return peer or "unknown"


def _rate_limit_key(request: Request) -> str:
    """slowapi key_func: one bucket per real client IP (M-3)."""
    return _client_ip_from_scope(request.scope)


def _mcp_scope_key(scope) -> str:  # noqa: ANN001, ANN202
    """Key func for the MCP rate-limit wrapper (takes the raw ASGI scope)."""
    return _client_ip_from_scope(scope)


def _parse_per_minute(limit: str) -> int:
    """Parse a slowapi-style limit string ('60/minute') to requests/minute."""
    try:
        count_raw, _, per = limit.strip().partition("/")
        count = int(count_raw)
        factor = {"second": 60, "minute": 1, "hour": 1 / 60, "day": 1 / 1440}.get(
            (per or "minute").strip().lower()
        )
        if factor is None or count <= 0:
            raise ValueError
        return max(1, int(count * factor))
    except (ValueError, AttributeError):
        log.warning("Unparseable RATE_LIMIT=%r; MCP limit defaulting to 60/minute", limit)
        return 60


class _HstsMiddleware:
    """Strict-Transport-Security on every HTTP response.

    Pure-ASGI and registered outermost (last ``add_middleware`` call), so
    402 challenges, 429s, and error responses carry it too — not just
    successful routes. No ``includeSubDomains``: this host must not
    dictate policy for sibling ioconnex.dev subdomains. Sent
    unconditionally (browsers ignore HSTS over plain HTTP) so the header
    survives proxy scheme translation; an existing header is never
    duplicated or overwritten.
    """

    def __init__(self, app) -> None:  # noqa: ANN001, ANN204
        self._app = app

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001, ANN202
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        async def send_with_hsts(message) -> None:  # noqa: ANN001, ANN202
            if message.get("type") == "http.response.start":
                headers = message.setdefault("headers", [])
                if not any(k.lower() == b"strict-transport-security" for k, _ in headers):
                    headers.append((b"strict-transport-security", b"max-age=31536000"))
            await send(message)

        await self._app(scope, receive, send_with_hsts)


class _McpRateLimitMiddleware:
    """Per-IP sliding-window rate limiter for the mounted MCP sub-app (H-5).

    SlowAPI's default_limits cannot see through a Starlette Mount (a Mount
    has no ``endpoint`` attribute, so SlowAPI's middleware exempts it),
    which left /mcp/* completely unthrottled. This pure-ASGI wrapper applies
    the same per-minute budget around the MCP app, covering both the /mcp/*
    mount and the bare-/mcp route.
    """

    def __init__(self, app, per_minute: int, key_func) -> None:  # noqa: ANN001, ANN204
        self._app = app
        self._per_minute = per_minute
        self._key_func = key_func
        self._hits: dict[str, collections.deque[float]] = {}
        self._lock = threading.Lock()

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001, ANN202
        if scope.get("type") == "http":
            key = self._key_func(scope)
            now = time.monotonic()
            cutoff = now - 60.0
            with self._lock:
                dq = self._hits.get(key)
                if dq is None:
                    dq = self._hits[key] = collections.deque()
                while dq and dq[0] <= cutoff:
                    dq.popleft()
                over = len(dq) >= self._per_minute
                if not over:
                    dq.append(now)
                if len(self._hits) > 20000:  # memory hygiene
                    self._hits = {k: v for k, v in self._hits.items() if v}
            if over:
                resp = jsonrpc_error_response(
                    429,
                    -32000,
                    "Rate limited: too many requests, slow down.",
                    data={"reason": "rate_limited", "retry_after_seconds": 60},
                )
                resp.headers["Retry-After"] = "60"
                await resp(scope, receive, send)
                return
        await self._app(scope, receive, send)


class PriceRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2048)


class BestPriceRequest(BaseModel):
    query: str | None = Field(default=None, max_length=500)
    url: str | None = Field(default=None, max_length=2048)
    upc: str | None = Field(default=None, max_length=32)
    condition: str = Field(default="new", max_length=16)
    country: str = Field(default="US", max_length=8)
    max_results: int = Field(default=10, ge=1, le=50)
    # Broker layer: "direct" (default, plain links) | "broker" (winning
    # offer's link affiliate-tagged when enrolled, disclosed in the
    # response). Validated in find_best_price, not here, so a bad value
    # maps to the route's 422 best_price_failed like other bad inputs.
    path: str = Field(default="direct", max_length=16)


class AffiliateRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
    tag: str = Field(min_length=1, max_length=64)
    program: str = Field(default="amazon", min_length=1, max_length=64)


# Transport-level rejects that FastMCP/Starlette emit as text/plain on the
# MCP surface (MCPize rescan 2026-12-08: "does not return proper JSON-RPC
# error format" persisted after the middleware-envelope fix because these
# originate inside the MCP sub-app, below our middleware). Map each to a
# JSON-RPC error code; HTTP status and headers (e.g. Allow on 405) are
# preserved, only the body becomes an envelope.
_MCP_PLAINTEXT_ERROR_CODES = {
    400: -32600,  # Invalid Request (e.g. bad Content-Type)
    403: -32600,  # Invalid Request (forbidden Origin)
    404: -32601,  # Method not found (unknown sub-path under the mount)
    405: -32600,  # Invalid Request (GET/HEAD on a POST-only endpoint)
    421: -32600,  # Invalid Request (misdirected Host)
}
_MCP_PLAINTEXT_ERROR_MESSAGES = {
    400: "Invalid request",
    403: "Forbidden",
    404: "Method not found",
    405: "Method not allowed",
    421: "Misdirected request",
}


# Transport-level JSON-RPC errors from the MCP SDK below FastMCP
# (MCPize Error Hints rescan 2026-12-09: tool errors hinted, transport
# errors bare). POST request bodies are tee'd up to the context cap so
# a bare -32601/-32602 response can be rewritten with a hint built
# from the request that triggered it; JSON responses are buffered up
# to the response cap for the same check. Past either cap the traffic
# streams untouched (an over-cap request simply yields the generic
# hint). 402/payment responses, successes, tool isError results,
# -32700 parse errors, and 202 notifications are never rewritten.
_MCP_REQUEST_CONTEXT_CAP = 256 * 1024
_MCP_RESPONSE_BUFFER_CAP = 512 * 1024


def _hinted_transport_body(body: bytes, request_body: bytes | None) -> bytes | None:
    """Rewrite a bare transport JSON-RPC error body, or None to keep it.

    Only JSON-RPC error objects with code -32601/-32602 qualify, and
    only when ``transport_error_rewrite`` recognizes the bare shape;
    the HTTP status, JSON-RPC id, and error code are preserved by the
    caller / payload copy respectively.
    """
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if not isinstance(error, dict):
        return None
    code = error.get("code")
    message = error.get("message")
    if code not in (-32601, -32602) or not isinstance(message, str):
        return None
    rewrite = transport_error_rewrite(request_body, code, message)
    if rewrite is None:
        return None
    new_message, data = rewrite
    if isinstance(error.get("data"), str) and error["data"]:
        data["method"] = error["data"]
    elif isinstance(error.get("data"), dict):
        # Keep structured context the SDK attached (e.g. the
        # missing resource URI) alongside the hint/example.
        for key, value in error["data"].items():
            data.setdefault(key, value)
    new_error = dict(error)
    new_error["message"] = new_message
    new_error["data"] = data
    new_payload = dict(payload)
    new_payload["error"] = new_error
    return json.dumps(new_payload, separators=(",", ":")).encode()


class _McpEnvelopeMiddleware:
    """Rewrite plain-text transport errors on the MCP surface as envelopes.

    Successful and JSON-RPC responses pass through untouched (streaming
    included); only small text/plain error bodies for the statuses above
    are buffered and replaced with a JSON-RPC 2.0 error envelope. POST
    JSON responses are additionally buffered (bounded) so bare
    transport-level -32601/-32602 errors from the MCP SDK can be
    rewritten with an actionable hint (see ``_hinted_transport_body``);
    anything that does not match that narrow shape is replayed
    byte-identical.
    """

    def __init__(self, app) -> None:  # noqa: ANN001, ANN204
        self._app = app

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001, ANN202
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return
        is_post = scope.get("method") == "POST"
        # Tee the request body for hint context: chunks are retained up
        # to the cap and every message is replayed downstream unchanged.
        # Over the cap the context is dropped (generic hint applies).
        request_chunks: list[bytes] = []
        request_size = 0
        request_overflow = False

        async def _receive():  # noqa: ANN202
            nonlocal request_size, request_overflow
            message = await receive()
            if is_post and message["type"] == "http.request" and not request_overflow:
                chunk = message.get("body", b"")
                if request_size + len(chunk) > _MCP_REQUEST_CONTEXT_CAP:
                    request_overflow = True
                    request_chunks.clear()
                else:
                    request_chunks.append(chunk)
                    request_size += len(chunk)
            return message

        start: dict = {}
        chunks: list[bytes] = []
        # mode: "passthrough" (start already sent), "plaintext" (buffer
        # for the envelope rewrite), "json" (buffer for the hint check).
        mode = "passthrough"
        json_messages: list[dict] = []
        json_size = 0

        async def _flush_json() -> None:
            await send(start)
            for buffered in json_messages:
                await send(buffered)
            json_messages.clear()

        async def _send(message):  # noqa: ANN001, ANN202
            nonlocal mode, json_size
            if message["type"] == "http.response.start":
                headers = {
                    k.decode("latin-1").lower(): v.decode("latin-1")
                    for k, v in message.get("headers", [])
                }
                ctype = headers.get("content-type", "")
                if message["status"] in _MCP_PLAINTEXT_ERROR_CODES and not ctype.startswith(
                    "application/json"
                ):
                    mode = "plaintext"
                    start.update(message)
                    return
                if (
                    is_post
                    and message["status"] != 402
                    and message["status"] != 202
                    and "payment-required" not in headers
                    and ctype.startswith("application/json")
                ):
                    mode = "json"
                    start.update(message)
                    return
                await send(message)
                return
            if mode == "plaintext" and message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if message.get("more_body"):
                    return
                status = start["status"]
                text = b"".join(chunks).decode("utf-8", "replace").strip()
                resp = jsonrpc_error_response(
                    status,
                    _MCP_PLAINTEXT_ERROR_CODES[status],
                    text or _MCP_PLAINTEXT_ERROR_MESSAGES[status],
                )
                # Preserve non-body headers from the original response
                # (Allow on 405, etc.); JSONResponse supplies its own
                # content-type/content-length.
                for k, v in start.get("headers", []):
                    name = k.decode("latin-1").lower()
                    if name not in ("content-type", "content-length"):
                        resp.headers[name] = v.decode("latin-1")
                await resp(scope, _receive, send)
                return
            if mode == "json" and message["type"] == "http.response.body":
                json_size += len(message.get("body", b""))
                if json_size > _MCP_RESPONSE_BUFFER_CAP:
                    # Over the cap: flush what was buffered and stream
                    # the rest untouched.
                    mode = "passthrough"
                    await _flush_json()
                    await send(message)
                    return
                json_messages.append(message)
                if message.get("more_body"):
                    return
                mode = "passthrough"
                body = b"".join(m.get("body", b"") for m in json_messages)
                request_body = None if request_overflow else b"".join(request_chunks)
                rewritten = _hinted_transport_body(body, request_body)
                if rewritten is None:
                    await _flush_json()
                    return
                json_messages.clear()
                # Preserve the status and every header except the body
                # length, which now describes the rewritten body.
                new_start = dict(start)
                new_start["headers"] = [
                    (k, v)
                    for k, v in start.get("headers", [])
                    if k.decode("latin-1").lower() != "content-length"
                ] + [(b"content-length", str(len(rewritten)).encode())]
                await send(new_start)
                await send({"type": "http.response.body", "body": rewritten})
                return
            if mode == "json":
                # Trailers or other late messages: flush first so the
                # response start always precedes them.
                mode = "passthrough"
                await _flush_json()
            await send(message)

        await self._app(scope, _receive, _send)


class _BareMcpAsgi:
    """Serve the MCP ASGI app on a bare mount path (no trailing slash).

    Starlette's Mount only matches /mcp/*, so the router 307-redirects the
    bare /mcp to /mcp/ — and many MCP clients don't follow redirects. This
    endpoint serves the same ASGI app directly, mirroring the child scope a
    Mount would build (path "/" with root_path extended by the mount path).
    ``mount_path`` defaults to "/mcp" (the canonical surface); per-tool
    mounts pass their own "/paid/mcp/<tool>" path (2026-12-04).
    """

    def __init__(self, mcp_asgi, mount_path: str = "/mcp"):  # noqa: ANN001, ANN204
        self.mcp_asgi = mcp_asgi
        self.mount_path = mount_path
        # SlowAPI's middleware builds a route name from endpoint.__name__;
        # plain instances don't have one, so provide it. Per-tool mounts
        # get unique names derived from their mount path.
        if mount_path == "/mcp":
            self.__name__ = "mcp_bare_path"
        else:
            self.__name__ = "mcp_bare_path_" + mount_path.strip("/").replace("/", "_")
        self.__module__ = __name__

    async def __call__(self, scope, receive, send):  # noqa: ANN001, ANN202
        bare = dict(scope)
        bare["path"] = "/"
        bare["root_path"] = scope.get("root_path", "") + self.mount_path
        await self.mcp_asgi(bare, receive, send)


def create_app(rate_limit: str | None = None) -> FastAPI:
    # MCP sub-app first: its lifespan must be handed to the parent FastAPI app,
    # otherwise FastMCP's session task group never initializes and every
    # request 500s ("Task group is not initialized"). path="/" serves the MCP
    # endpoint at the mount root, i.e. POST /mcp (the http_app default path
    # would double it to /mcp/mcp).
    mcp_asgi = mcp.http_app(
        path="/",
        transport="streamable-http",
        stateless_http=True,
        json_response=True,
        # Stateless by design: session IDs are server-optional in the
        # MCP spec, and per-call x402 payment is stateless. Host/Origin
        # validation is the spec-required DNS-rebinding defense;
        # FastMCP defaults it OFF, so enable it explicitly.
        host_origin_protection=True,
        allowed_hosts=mcp_allowed_hosts(),
        allowed_origins=mcp_allowed_origins(),
    )
    mcp_lifespan = mcp_asgi.lifespan  # capture BEFORE wrapping (wrapper has none)
    limit = rate_limit or DEFAULT_RATE_LIMIT
    # H-5: the MCP surface gets its own per-IP rate limiter — SlowAPI's
    # default_limits cannot cover a Starlette Mount (see _McpRateLimitMiddleware).
    mcp_asgi = _McpEnvelopeMiddleware(mcp_asgi)
    mcp_asgi = _McpRateLimitMiddleware(mcp_asgi, _parse_per_minute(limit), _mcp_scope_key)

    # Per-tool MCP apps (2026-12-04 alias-mount round): one single-tool
    # FastMCP app per tool, mounted at /paid/mcp/<tool> below. Each app has
    # its own lifespan; all lifespans are composed into the parent app's.
    tool_asgis: dict[str, object] = {}
    lifespans = [mcp_lifespan]
    for tool_name, tool_srv in TOOL_SERVERS.items():
        tool_asgi = tool_srv.http_app(
            path="/",
            transport="streamable-http",
            stateless_http=True,
            json_response=True,
            host_origin_protection=True,
            allowed_hosts=mcp_allowed_hosts(),
            allowed_origins=mcp_allowed_origins(),
        )
        lifespans.append(tool_asgi.lifespan)  # capture BEFORE wrapping
        tool_asgis[tool_name] = _McpRateLimitMiddleware(
            _McpEnvelopeMiddleware(tool_asgi), _parse_per_minute(limit), _mcp_scope_key
        )

    @asynccontextmanager
    async def _combined_lifespan(app):  # noqa: ANN001, ANN202
        async with AsyncExitStack() as stack:
            for sub_lifespan in lifespans:
                await stack.enter_async_context(sub_lifespan(app))
            yield

    app = FastAPI(
        title="price-tracker-mcp",
        version=__version__,
        description=(
            "Price tracking API: check_price (SSRF-guarded) + find_best_price "
            "(multi-source comparison) + make_affiliate_link."
        ),
        lifespan=_combined_lifespan,
    )

    # x402 metering (env-gated, OFF by default) runs outermost.
    warn_if_payments_live()
    app.add_middleware(X402PaymentMiddleware)

    # M-3: proxy-aware key func — one bucket per real client IP, not one
    # shared bucket keyed on Render's load balancer.
    limiter = Limiter(key_func=_rate_limit_key)

    @app.exception_handler(RateLimitExceeded)
    async def _rate_limit_handler(request, exc):  # noqa: ANN001, ANN202
        return JSONResponse(
            status_code=429,
            content={"error": "rate_limited", "message": "Too many requests, slow down."},
        )

    @app.exception_handler(PriceError)
    async def _price_error_handler(request, exc):  # noqa: ANN001, ANN202
        return JSONResponse(
            status_code=422, content={"error": "price_not_found", "message": str(exc)}
        )

    @app.exception_handler(BestPriceError)
    async def _best_price_error_handler(request, exc):  # noqa: ANN001, ANN202
        return JSONResponse(
            status_code=422, content={"error": "best_price_failed", "message": str(exc)}
        )

    @app.exception_handler(AffiliateError)
    async def _affiliate_error_handler(request, exc):  # noqa: ANN001, ANN202
        return JSONResponse(
            status_code=422, content={"error": "bad_affiliate_link", "message": str(exc)}
        )

    app.state.limiter = limiter
    app.add_middleware(SlowAPIMiddleware)

    @app.get("/health")
    async def health():
        return {
            "status": "ok",
            "version": __version__,
            "x402": "enabled" if x402_effective_enabled() else "disabled",
            "stripe": "enabled" if stripe_effective_enabled() else "disabled",
        }

    app.include_router(billing_router)

    # Public legal documents (Stripe onboarding URLs). Filled-in legal text,
    # served verbatim — see legal_docs.py. No rate limiting and no x402 charge
    # (EXEMPT_PREFIXES): these must always be reachable.
    @app.get("/legal/terms", include_in_schema=False)
    async def legal_terms():
        return Response(content=TERMS_OF_SERVICE, media_type="text/markdown; charset=utf-8")

    @app.get("/legal/privacy", include_in_schema=False)
    async def legal_privacy():
        return Response(content=PRIVACY_POLICY, media_type="text/markdown; charset=utf-8")

    @app.get("/legal/refunds", include_in_schema=False)
    async def legal_refunds():
        return Response(content=REFUND_POLICY, media_type="text/markdown; charset=utf-8")

    # --- Public support page (directory listings' supportURL target) --------
    # Always free: "/support" is in EXEMPT_PREFIXES in x402.py.
    @app.get("/support", include_in_schema=False)
    async def support_page():
        return Response(content=SUPPORT_PAGE, media_type="text/html; charset=utf-8")

    # --- Public landing / live-demo page (ioconnex.dev links to the root) ---
    # Always free: "/" is in EXEMPT_PREFIXES in x402.py (exact-path match).
    @app.get("/", include_in_schema=False)
    async def landing_page():
        return Response(content=LANDING_PAGE, media_type="text/html; charset=utf-8")

    # --- OpenAI ChatGPT apps domain verification ----------------------------
    # The portal verifies control of this host by fetching the bare token as
    # plain text. The token is issued per plugin draft and supplied via the
    # OPENAI_APPS_CHALLENGE_TOKEN env var (set in Render once the draft
    # exists); 404 until then. The "/.well-known" prefix in EXEMPT_PREFIXES
    # keeps x402 from 402-challenging it.
    @app.get("/.well-known/openai-apps-challenge", include_in_schema=False)
    async def openai_apps_challenge():
        token = os.environ.get("OPENAI_APPS_CHALLENGE_TOKEN", "").strip()
        if not token:
            return Response(status_code=404, content="not found", media_type="text/plain")
        return Response(content=token, media_type="text/plain; charset=utf-8")

    # --- ChatGPT app review demo walkthrough video ---------------------------
    # Public, always free ("/demo-walkthrough.mp4" is in EXEMPT_PREFIXES in
    # x402.py): OpenAI reviewers fetch this URL (the plugin manifest's
    # review.demo_recording_url) during app review. The file ships inside
    # the image at /app/demo-walkthrough.mp4 (DEMO_VIDEO_PATH overrides);
    # 404 when absent so local/dev runs don't need it.
    @app.get("/demo-walkthrough.mp4", include_in_schema=False)
    async def demo_walkthrough():
        video_path = os.environ.get("DEMO_VIDEO_PATH", "/app/demo-walkthrough.mp4")
        if not os.path.isfile(video_path):
            return Response(status_code=404, content="not found", media_type="text/plain")
        return FileResponse(video_path, media_type="video/mp4", filename="demo-walkthrough.mp4")

    # --- x402 discovery manifest: public, always free -----------------------
    # No @limiter.limit on this route: discovery must never 429. The
    # "/.well-known" prefix in EXEMPT_PREFIXES keeps the x402 middleware from
    # ever 402-challenging it, even when x402 payments are effectively
    # enabled. Built at request time from build_discovery_manifest() so
    # prices always reflect the live single source of truth (TOOL_PRICE_
    # DEFAULTS + X402_PRICE_*_USDC env overrides).
    @app.get("/.well-known/x402", include_in_schema=False)
    @app.get("/.well-known/x402.json", include_in_schema=False)
    async def x402_discovery_manifest():
        return x402_mod.build_discovery_manifest()

    # --- Glama connector ownership claim: public, always free ----------------
    # HTTP challenge for glama.ai/mcp/connectors/io.github.Anon2052/price-tracker-mcp.
    # Served verbatim; no rate limiting (discovery must never 429) and the
    # "/.well-known" prefix in EXEMPT_PREFIXES keeps x402 from 402-challenging it.
    @app.get("/.well-known/glama.json", include_in_schema=False)
    async def glama_claim():
        return {
            "$schema": "https://glama.ai/mcp/schemas/connector.json",
            "claim": "glama_claim_rZE1zWvHzco25hY6XxC-qESh-btji64O",
        }

    # --- mcprush ownership claim: public, always free -----------------------
    # HTTP challenge for mcprush.com/ioconnex/price-tracker-mcp (claim filed
    # 2026-11-30). Served verbatim as plain text, one token per line; the
    # "/.well-known" prefix in EXEMPT_PREFIXES keeps x402 from
    # 402-challenging it. Keep until mcprush emails the claim decision,
    # then delete.
    @app.get("/.well-known/mcprush.com-claim.txt", include_in_schema=False)
    async def mcprush_claim():
        return Response(
            content="mcprush.com-9d93ea9e6b5ee40f22a9829a\n",
            media_type="text/plain; charset=utf-8",
        )

    # Always-paid alias (2026-10-24): same handler as /price, but the
    # middleware never free-tiers /paid/* — unpaid callers get the 402.
    @app.post("/paid/price")
    @app.post("/price")
    @limiter.limit(limit)
    async def price(request: Request, body: PriceRequest):  # noqa: ANN001, ANN202
        # H-8: check_price does blocking network I/O (fetch_html) — off the
        # event loop so one slow retailer can't starve every other request.
        return asdict(await asyncio.to_thread(_price.check_price, body.url))

    # Always-paid alias mirrors /paid/price: /paid/* never free-tiers.
    @app.post("/paid/best-price")
    @app.post("/best-price")
    @limiter.limit(limit)
    async def best_price(request: Request, body: BestPriceRequest):  # noqa: ANN001, ANN202
        # find_best_price fans out to retailer APIs (blocking I/O) — off the
        # event loop, same as check_price (H-8).
        return await asyncio.to_thread(
            _bestprice.find_best_price,
            query=body.query,
            url=body.url,
            upc=body.upc,
            condition=body.condition,
            country=body.country,
            max_results=body.max_results,
            path=body.path,
        )

    # Always-paid alias (2026-12-04): same handler as /affiliate, but
    # the middleware never free-tiers /paid/* — unpaid callers get the
    # 402. The 2026-10-24 paid-route batch added /paid/price and
    # /paid/best-price but missed affiliate, leaving this cataloged
    # alias unserved (settle-then-404).
    @app.post("/paid/affiliate")
    @app.post("/affiliate")
    @limiter.limit(limit)
    async def affiliate(request: Request, body: AffiliateRequest):  # noqa: ANN001, ANN202
        return {"url": _affiliate.make_affiliate_link(body.url, body.tag, program=body.program)}

    # MCP over streamable HTTP, mounted at /mcp (stateless: safe to mount).
    app.mount("/mcp", mcp_asgi)

    # Per-tool paid MCP URLs (2026-12-04 alias-mount round): one
    # single-tool MCP app per tool at /paid/mcp/<tool>, so a paid
    # tools/call to a cataloged alias URL actually executes the tool
    # instead of settling into a 404. The middleware prices and
    # challenges these URLs by the path tool (see x402._per_tool_name),
    # and the 402's resource URL is the per-tool URL itself, so the
    # Bazaar indexer credits settled payments against each tool's own
    # resource.
    for tool_name, tool_asgi in tool_asgis.items():
        app.mount(f"/paid/mcp/{tool_name}", tool_asgi)

    # Bare per-tool paths (no trailing slash): a Mount only matches
    # /paid/mcp/<tool>/*, so exact-match Routes serve the bare path
    # directly instead of 307-redirecting (see _BareMcpAsgi).
    for tool_name, tool_asgi in tool_asgis.items():
        app.router.routes.append(
            Route(
                f"/paid/mcp/{tool_name}",
                _BareMcpAsgi(tool_asgi, f"/paid/mcp/{tool_name}"),
                methods=["GET", "POST", "DELETE"],
                include_in_schema=False,
            )
        )

    # Bare /mcp must not 307-redirect: serve the MCP app directly (see
    # _BareMcpAsgi). Appended after the mount; the mount's regex can't match
    # the bare path, so this route handles exactly "/mcp".
    app.router.routes.append(
        Route(
            "/mcp",
            _BareMcpAsgi(mcp_asgi),
            methods=["GET", "POST", "DELETE"],
            include_in_schema=False,
        )
    )

    # HSTS outermost: last add_middleware = outermost in Starlette, so
    # every response (402/429/errors included) carries the header.
    app.add_middleware(_HstsMiddleware)

    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "price_tracker.rest_app:app",
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
    )
