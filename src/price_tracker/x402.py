"""x402 (USDC on Base; opt-in Solana leg) metering middleware with real facilitator verification.

Per-call micropayments are verified against an x402 facilitator (EIP-3009
authorization, ``"exact"`` scheme, USDC on Base mainnet). Challenges are
emitted as true x402 v2 (PAYMENT-REQUIRED header, accepts[] array,
resource object — x402-foundation/x402 SDK shape); payments are accepted
via PAYMENT-SIGNATURE (v2) or X-Payment (v1 or v2), and — when
MPP_ENABLED is set — MPP evm charge credentials (Authorization: Payment,
"authorization" type) settle through the same facilitator. Flow per paid
request:

    payment credential (base64 JSON payload) -> decode -> local sanity checks
    -> anti-replay -> POST {facilitator}/verify -> serve -> POST {facilitator}/settle

Payments are OFF by default: the middleware is a no-op unless
``x402_effective_enabled()`` (``X402_ENABLED=true`` AND ``X402_PAY_TO`` AND
``X402_FACILITATOR_URL`` all set). If the flag is on but config is incomplete,
the middleware logs an ERROR at startup and stays disabled (fail closed).
Network failure talking to the facilitator -> 503, never a free serve.

IMPORTANT: the default ``X402_FACILITATOR_URL`` (``https://x402.org/facilitator``)
is **Base Sepolia testnet only — NOT mainnet**. For real USDC on Base mainnet,
set ``X402_FACILITATOR_URL=https://api.cdp.coinbase.com/platform/v2/x402`` with
``CDP_API_KEY_ID``/``CDP_API_KEY_SECRET``. The exact CDP claim set in the minted
JWT needs a live smoke test with Scott's keys before mainnet enablement.

Stripe subscriber keys (see ``billing.py``) bypass per-call charges when valid.

Free tier: when x402 is on, anonymous callers (no subscriber key, no
X-Payment) draw from a monthly free credit bucket keyed by client IP
(``FREE_MONTHLY_CREDITS``, default 50 — Scott's call; kill switch
``FREE_TIER_ENABLED``). Same credit math as subscribers (``price_to_credits``
on the single per-tool price map). Exhaustion -> HTTP 402
``free_tier_exhausted`` — 429 stays exclusive to the subscriber cap. Abuse
backstop is the existing 60/min per-IP rate limit; IP rotation is an
accepted v1 limitation (see PR body).

Every served call on a metered path is rolled into the ``usage_daily``
analytics aggregates (see ``billing.record_usage_rollup``): date, tool,
plan_type (free|subscriber|x402) — no PII, no IPs.
"""

from __future__ import annotations

import base64
import binascii
import copy
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import billing

log = logging.getLogger("price_tracker.x402")

# Circle's canonical USDC contract on Base (6 decimals).
USDC_BASE_ADDRESS = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USDC_DECIMALS = 6
SCHEME = "exact"
NETWORK = "base"
X402_VERSION = 1
# x402 v2 (payment batch 2026-12-02): challenges are emitted in the true v2
# shape of the x402-foundation/x402 SDK (PaymentRequired: x402Version 2,
# resource object, accepts[] array) and v2 payments are accepted via the
# PAYMENT-SIGNATURE header. v1 payments keep working unchanged.
X402_V2_VERSION = 2
SUPPORTED_X402_VERSIONS = (X402_VERSION, X402_V2_VERSION)
MAX_TIMEOUT_SECONDS = 300
# PayAPI retest fix (2026-12-03): stock x402 exact clients do not set
# validAfter=now — v2 clients use 0 and v1 clients backdate ~600s — so the
# authorization sanity bound applies to the REMAINING lifetime
# (validBefore - now), never the total window. The skew allowance covers
# client clock drift + transit; the replay-claim TTL must always cover the
# longest remaining lifetime we accept.
CLOCK_SKEW_ALLOWANCE_SECONDS = 120
REPLAY_CLAIM_TTL_SECONDS = MAX_TIMEOUT_SECONDS + 180
# CAIP-2 network ids used by v2 PaymentRequirements.accepted entries.
NETWORK_CAIP2 = "eip155:8453"
BASE_CHAIN_ID = 8453
# MPP (Machine Payments Protocol, evm charge intent) constants. The
# Permit2 address is the canonical deployment the MPP evm spec requires in
# methodDetails even though this server only accepts the "authorization"
# credential type (USDC implements EIP-3009).
PERMIT2_ADDRESS = "0x000000000022D473030F116dDEE9F6B43aC78BA3"
MPP_METHOD = "evm"
MPP_INTENT = "charge"
MPP_CHALLENGE_TTL_SECONDS = MAX_TIMEOUT_SECONDS
MPP_CREDENTIAL_TYPES = ("authorization",)
FACILITATOR_TIMEOUT_SECONDS = 15.0

# Default facilitator: Base Sepolia testnet ONLY. See module docstring.
DEFAULT_FACILITATOR_URL = "https://x402.org/facilitator"
CDP_FACILITATOR_URL = "https://api.cdp.coinbase.com/platform/v2/x402"

# Solana leg (opt-in via X402_NETWORKS). SOLANA_NETWORK is the x402 v1
# plain network name (SOLANA_PORT_PLAN §2); the CAIP-2 form
# (solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp) is a v2 identifier. Plan open
# question 1 — confirm the exact string against CDP /supported — stays
# open until the devnet round-trip (§4d); "solana" is the plan default.
SOLANA_MAINNET = "solana"
SOLANA_DEVNET = "solana-devnet"
SOLANA_NETWORKS = (SOLANA_MAINNET, SOLANA_DEVNET)
# Card 45 session 3 (Dec 1, 2026) resolved plan Q1 against CDP /supported:
# v1 exact-SVM networks are "solana" (mainnet) and "solana-devnet" (devnet).
# The knob defaults to mainnet; a devnet deployment sets
# X402_SOLANA_NETWORK=solana-devnet AND names it in X402_NETWORKS.
# Any other value fails the leg closed in leg_config_problems().
SOLANA_NETWORK = (
    os.environ.get("X402_SOLANA_NETWORK", SOLANA_MAINNET).strip().lower() or SOLANA_MAINNET
)
# CAIP-2 forms of the Solana network ids, as carried by v2 payloads'
# ``accepted.network`` (genesis-hash suffixes). SOLANA_CAIP2 tracks the
# knobbed network so a devnet deployment issues/accepts devnet terms.
SOLANA_CAIP2_MAINNET = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
SOLANA_CAIP2_DEVNET = "solana:EtWTRABZaYq6iMfeYKouRu166VU2xqa1"
SOLANA_CAIP2 = SOLANA_CAIP2_DEVNET if SOLANA_NETWORK == SOLANA_DEVNET else SOLANA_CAIP2_MAINNET
# Circle's canonical USDC SPL mint on Solana mainnet (6 decimals).
USDC_SOLANA_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
# Circle's USDC SPL mint on Solana devnet (6 decimals).
USDC_SOLANA_DEVNET_MINT = "4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU"
# Arbitrum + Polygon legs (Card 57, spec 2026-12-05). Both settle the
# same EIP-3009 exact scheme as Base through the shared CDP facilitator;
# CDP offers no v1 kinds for these chains, so they are v2-only legs
# (v1 payloads asserting them are rejected locally, never forwarded).
# Assets are Circle native USDC (bridged USDC.e excluded by the asset
# pin); EIP-712 domains verified on-chain Dec 5, 2026: name "USD Coin",
# version "2" on both chains — identical extra to Base.
ARBITRUM_NETWORK = "arbitrum"
POLYGON_NETWORK = "polygon"
ARBITRUM_CAIP2 = "eip155:42161"
POLYGON_CAIP2 = "eip155:137"
ARBITRUM_CHAIN_ID = 42161
POLYGON_CHAIN_ID = 137
USDC_ARBITRUM_ADDRESS = "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"
USDC_POLYGON_ADDRESS = "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"
# Testnet legs (test-env only; never named in a production
# X402_NETWORKS). CDP lists no testnet kinds for these chains, so the
# pre-mainnet proof runs against the UVD free testnet facilitator.
ARBITRUM_SEPOLIA_NETWORK = "arbitrum-sepolia"
POLYGON_AMOY_NETWORK = "polygon-amoy"
ARBITRUM_SEPOLIA_CAIP2 = "eip155:421614"
POLYGON_AMOY_CAIP2 = "eip155:80002"
ARBITRUM_SEPOLIA_CHAIN_ID = 421614
POLYGON_AMOY_CHAIN_ID = 80002
USDC_ARBITRUM_SEPOLIA_ADDRESS = "0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d"
USDC_POLYGON_AMOY_ADDRESS = "0x41E94Eb019C0762f9Bfcf9Fb1E58725BfB0e7582"
TESTNET_NETWORKS = (ARBITRUM_SEPOLIA_NETWORK, POLYGON_AMOY_NETWORK)

# Static per-EVM-leg table: chain id, CAIP-2 id, native USDC asset,
# v1 capability (whether the facilitator settles v1 envelopes on the
# leg), and the human name used in challenge copy. Base keeps its
# dedicated constants above; this table is the single source the
# generic EVM paths (sanity gate, replay scoping, CAIP-2 labeling,
# challenge split) read for every EVM leg.
EVM_LEGS: dict[str, dict] = {
    NETWORK: {
        "chain_id": BASE_CHAIN_ID,
        "caip2": NETWORK_CAIP2,
        "asset": USDC_BASE_ADDRESS,
        "v1_capable": True,
        "display": "Base",
    },
    ARBITRUM_NETWORK: {
        "chain_id": ARBITRUM_CHAIN_ID,
        "caip2": ARBITRUM_CAIP2,
        "asset": USDC_ARBITRUM_ADDRESS,
        "v1_capable": False,
        "display": "Arbitrum",
    },
    POLYGON_NETWORK: {
        "chain_id": POLYGON_CHAIN_ID,
        "caip2": POLYGON_CAIP2,
        "asset": USDC_POLYGON_ADDRESS,
        "v1_capable": False,
        "display": "Polygon",
    },
    ARBITRUM_SEPOLIA_NETWORK: {
        "chain_id": ARBITRUM_SEPOLIA_CHAIN_ID,
        "caip2": ARBITRUM_SEPOLIA_CAIP2,
        "asset": USDC_ARBITRUM_SEPOLIA_ADDRESS,
        "v1_capable": False,
        "display": "Arbitrum Sepolia",
    },
    POLYGON_AMOY_NETWORK: {
        "chain_id": POLYGON_AMOY_CHAIN_ID,
        "caip2": POLYGON_AMOY_CAIP2,
        "asset": USDC_POLYGON_AMOY_ADDRESS,
        "v1_capable": False,
        "display": "Polygon Amoy",
        # Amoy testnet USDC's EIP-712 domain name is "USDC", not
        # "USD Coin" (verified on-chain Dec 5, 2026: name() = "USDC",
        # DOMAIN_SEPARATOR reconstructs with version "2").
        "domain_name": "USDC",
    },
}
EVM_NETWORKS = tuple(EVM_LEGS)

KNOWN_NETWORKS = (NETWORK, SOLANA_NETWORK, ARBITRUM_NETWORK, POLYGON_NETWORK, *TESTNET_NETWORKS)

# Paths that never require payment (health checks, docs, legal pages).
# Prefix matching covers subpaths, e.g. "/legal" covers /legal/terms, and
# "/.well-known" covers the x402 discovery manifest (/.well-known/x402.json),
# which must stay reachable for directory scans even when x402 is enabled.
EXEMPT_PREFIXES = (
    # Landing page: the matcher is exact-or-prefix+"/", so "/" exempts ONLY
    # the bare root path — it does not widen to any other route.
    "/",
    "/health",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/favicon.ico",
    "/legal",
    "/support",
    "/demo-walkthrough.mp4",
    "/.well-known",
)

# JSON-RPC methods that stay free (discovery must work for directory scans).
JSONRPC_DISCOVERY_METHODS = {
    "initialize",
    "tools/list",
    "prompts/list",
    "resources/list",
    "resources/templates/list",
    "ping",
}

# Always-paid route prefix (2026-10-24 paid-route batch): POSTs under this
# prefix NEVER draw from the monthly free-credit bucket — without a valid
# X-Payment they fall through to the 402 challenge. Directory checkers
# (PayAPI preflight) and router dispatch (Agent402) must see a 402 to
# price a route, and the free tier answers them 200 instead. Normal
# routes keep the free tier unchanged; only /paid/* aliases skip it.
PAID_ROUTE_PREFIX = "/paid/"

# REST path -> tool name for per-tool pricing.
REST_TOOL_MAP = {
    "/price": "check_price",
    "/affiliate": "make_affiliate_link",
    "/best-price": "find_best_price",
    # Always-paid alias: same tool as /price, never free-tiered.
    "/paid/price": "check_price",
    "/paid/best-price": "find_best_price",
    # Always-paid alias for /affiliate (REST-alias round, 2026-12-04):
    # the 2026-10-24 paid-route batch added /paid/price and
    # /paid/best-price but missed affiliate, so /paid/affiliate fell
    # through to the generic fallback price — and with no route
    # registered it settled, then 404'd. Both halves are fixed
    # together (this entry + the route in rest_app).
    "/paid/affiliate": "make_affiliate_link",
    # Per-tool paid MCP aliases (Bazaar catalog resources): the path fixes
    # the tool, so pricing and discovery metadata key off it — without
    # these entries the aliases fell through to the generic fallback
    # price with no bazaar metadata, and CDP discovery never credited
    # settled tools/call payments against them (diagnosed 2026-12-04).
    "/paid/mcp/check_price": "check_price",
    "/paid/mcp/make_affiliate_link": "make_affiliate_link",
    "/paid/mcp/find_best_price": "find_best_price",
}

# Proposed per-tool price defaults in USDC. Pricing is a business decision —
# these are baked-in defaults, overridable per tool via X402_PRICE_<NAME>_USDC.
# Flagged for Scott's call in the PR.
TOOL_PRICE_DEFAULTS = {
    "check_price": Decimal("0.008"),
    "make_affiliate_link": Decimal("0.005"),
    # v2 multi-source comparison: $0.03/call per the tapped spec
    # (price-tracker-v2-spec.md section 4, Scott's call 2026-10-31).
    "find_best_price": Decimal("0.03"),
}

TOOL_DESCRIPTIONS = {
    "check_price": "check_price: check the current price of a product page",
    "make_affiliate_link": "make_affiliate_link: build an affiliate tracking link",
    "find_best_price": "find_best_price: compare prices across reputable stores",
}

#: MCP tools with their own per-tool paid URL (2026-12-04 alias-mount
#: round). rest_app mounts a single-tool MCP app at each /paid/mcp/<tool>
#: (see mcp_server.TOOL_SERVERS), so the path is authoritative for pricing
#: and discovery metadata — an empty-body probe still resolves the tool
#: and its price, and the 402 challenge precedes any body validation.
#: Before the mounts existed these URLs challenged correctly but a paid
#: request 404'd (settle-then-404). Mirrors doc-convert-mcp (2026-11-21).
PER_TOOL_MCP_TOOLS = frozenset({"check_price", "make_affiliate_link", "find_best_price"})

_PER_TOOL_PATH_RE = re.compile(r"^/paid/mcp/([a-z0-9_]+)/?$")


def _per_tool_name(path: str) -> str | None:
    """Tool name for a per-tool MCP URL (``/paid/mcp/<tool>``), else None.

    The optional trailing slash matters: the Mount serves both forms, so
    both must price by the path tool — otherwise the slash form falls
    through to the generic fallback price and a correctly-paid request
    bounces as underpriced.
    """
    match = _PER_TOOL_PATH_RE.match(path)
    if match and match.group(1) in PER_TOOL_MCP_TOOLS:
        return match.group(1)
    return None


DEFAULT_PRICE_USDC = Decimal("0.008")


# --------------------------------------------------------------------------
# Configuration


def _env_flag(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


def x402_enabled() -> bool:
    """Raw X402_ENABLED flag (not the effective state)."""
    return _env_flag("X402_ENABLED")


def x402_pay_to() -> str:
    return os.environ.get("X402_PAY_TO", "").strip()


def x402_pay_to_solana() -> str:
    return os.environ.get("X402_PAY_TO_SOLANA", "").strip()


def x402_pay_to_evm(network: str) -> str:
    """Pay-to for an EVM leg: per-chain override, else shared X402_PAY_TO.

    EVM addresses are chain-agnostic, so one payTo receives native USDC
    on every EVM leg; X402_PAY_TO_<CHAIN> exists only for future
    treasury separation and is unset at launch (Card 57 spec §5).
    """
    override = os.environ.get(f"X402_PAY_TO_{network.upper().replace('-', '_')}", "").strip()
    return override or x402_pay_to()


def x402_facilitator_url() -> str:
    return os.environ.get("X402_FACILITATOR_URL", DEFAULT_FACILITATOR_URL).strip()


def solana_facilitator_url() -> str:
    """Facilitator for the Solana leg: dedicated override, else the shared one."""
    return os.environ.get("X402_FACILITATOR_URL_SOLANA", "").strip() or x402_facilitator_url()


def x402_asset_solana() -> str:
    default = USDC_SOLANA_DEVNET_MINT if SOLANA_NETWORK == SOLANA_DEVNET else USDC_SOLANA_MINT
    return os.environ.get("X402_ASSET_SOLANA", default).strip() or default


def requested_networks() -> list[str]:
    """Networks named by X402_NETWORKS. Unset = ["base"] (today's behavior)."""
    raw = os.environ.get("X402_NETWORKS", "").strip()
    if not raw:
        return [NETWORK]
    names = [part.strip().lower() for part in raw.split(",") if part.strip()]
    return names or [NETWORK]


# Cached facilitator Solana fee payer, filled lazily by
# resolve_solana_fee_payer() from GET {facilitator}/supported (plan §3b).
_solana_fee_payer_cache: str | None = None


def solana_fee_payer() -> str | None:
    """The facilitator's Solana fee-payer key: X402_SOLANA_FEE_PAYER env
    override, else the /supported-discovered value. None = unresolved."""
    override = os.environ.get("X402_SOLANA_FEE_PAYER", "").strip()
    if override:
        return override
    return _solana_fee_payer_cache


def x402_effective_enabled() -> bool:
    """True only when the flag is on AND the config is VALID.

    Flag on but config incomplete/invalid -> treated as disabled (fail
    closed), with the specific problems logged.
    """
    if not x402_enabled():
        return False
    problems = x402_config_problems()
    if problems:
        for problem in problems:
            log.error(
                "x402 misconfigured: %s — x402 DISABLED (fail closed).",
                problem,
            )
        return False
    return True


def mpp_enabled_flag() -> bool:
    """The operator's MPP switch: MPP_ENABLED (default off)."""
    return _env_flag("MPP_ENABLED")


def mpp_effective_enabled() -> bool:
    """True only when MPP-evm acceptance is validly configured.

    MPP settles the same EIP-3009 USDC-on-Base authorization as the x402
    Base leg, so it requires x402 effective-enabled AND a valid Base leg.
    Fail closed: flag on but Base leg invalid = MPP off, ERROR logged.
    """
    if not mpp_enabled_flag():
        return False
    if not x402_effective_enabled():
        log.error("MPP_ENABLED set but x402 not effective-enabled — MPP DISABLED (fail closed).")
        return False
    if NETWORK not in valid_networks():
        log.error("MPP_ENABLED set but the Base leg is invalid — MPP DISABLED (fail closed).")
        return False
    return True


_PAY_TO_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def _https_url_problem(label: str, url: str) -> str | None:
    if not url:
        return f"{label} is empty"
    try:
        parts = urllib.parse.urlparse(url)
    except ValueError:
        parts = None
    if parts is None or parts.scheme != "https" or not parts.hostname:
        return (
            f"{label}={url!r} must be an https URL "
            "(http would leak facilitator credentials in cleartext)"
        )
    return None


def leg_config_problems(network: str) -> list[str]:
    """Config problems for ONE network leg. Empty list = leg is servable."""
    problems: list[str] = []
    if network in EVM_LEGS:
        pay_to = x402_pay_to_evm(network)
        if not pay_to:
            problems.append("X402_PAY_TO is empty")
        elif not _PAY_TO_RE.match(pay_to):
            problems.append(f"X402_PAY_TO={pay_to!r} is not a valid 0x Ethereum address")
        problem = _https_url_problem("X402_FACILITATOR_URL", x402_facilitator_url())
        if problem:
            problems.append(problem)
    elif network == SOLANA_NETWORK:
        if SOLANA_NETWORK not in SOLANA_NETWORKS:
            problems.append(
                f"X402_SOLANA_NETWORK={SOLANA_NETWORK!r} must be "
                f"{SOLANA_MAINNET!r} or {SOLANA_DEVNET!r}"
            )
        pay_to = x402_pay_to_solana()
        if not pay_to:
            problems.append("X402_PAY_TO_SOLANA is empty")
        elif not _BASE58_RE.match(pay_to):
            problems.append(f"X402_PAY_TO_SOLANA={pay_to!r} is not a valid base58 Solana address")
        override = os.environ.get("X402_FACILITATOR_URL_SOLANA", "").strip()
        if override:
            problem = _https_url_problem("X402_FACILITATOR_URL_SOLANA", override)
            if problem:
                problems.append(problem)
    else:
        problems.append(f"unknown x402 network {network!r} in X402_NETWORKS")
    return problems


def valid_networks() -> list[str]:
    """Requested networks whose leg config is complete.

    Per-leg fail-closed (plan §4b.5): a leg with incomplete config is
    dropped with an ERROR log; the remaining legs keep working.
    """
    valid: list[str] = []
    for name in requested_networks():
        problems = leg_config_problems(name)
        if problems:
            for problem in problems:
                log.error("x402 %s leg dropped: %s", name, problem)
        else:
            valid.append(name)
    return valid


def x402_config_problems() -> list[str]:
    """Fail-closed config validation (M-5). Empty list = safe to enable.

    A typo'd X402_PAY_TO would otherwise verify-and-settle real USDC to a
    dead address (service delivered, revenue burned, no error ever raised),
    and an http:// facilitator URL would send facilitator credentials in
    cleartext. Validation is per-leg: one bad leg disables x402 entirely
    only when NO valid leg remains (in which case every leg's problems are
    surfaced so the operator sees exactly what to fix).
    """
    problems: list[str] = []
    if not x402_enabled():
        return problems  # disabled by flag: nothing to validate
    if not valid_networks():
        for name in requested_networks():
            problems.extend(leg_config_problems(name))
        if not problems:
            problems.append("no x402 network legs configured")
    return problems


def network_configs() -> dict[str, dict]:
    """Per-network config table for every currently servable leg (§4b.1)."""
    configs: dict[str, dict] = {}
    for name in valid_networks():
        if name in EVM_LEGS:
            leg = EVM_LEGS[name]
            configs[name] = {
                "network_id": name,
                "asset": leg["asset"],
                "pay_to": x402_pay_to_evm(name),
                "decimals": USDC_DECIMALS,
                "extra": {"name": leg.get("domain_name", "USD Coin"), "version": "2"},
                "chain_id": leg["chain_id"],
                "v1_capable": leg["v1_capable"],
            }
        elif name == SOLANA_NETWORK:
            fee_payer = solana_fee_payer()
            if not fee_payer:
                # §4b.5: without a fee payer the client cannot build the
                # transaction — the leg is unservable, drop it loudly.
                log.error(
                    "x402 solana leg dropped: fee payer unresolved (set "
                    "X402_SOLANA_FEE_PAYER or make the facilitator "
                    "/supported endpoint reachable)"
                )
                continue
            configs[name] = {
                "network_id": SOLANA_NETWORK,
                "asset": x402_asset_solana(),
                "pay_to": x402_pay_to_solana(),
                "decimals": USDC_DECIMALS,
                "extra": {"feePayer": fee_payer},
                "chain_id": None,
                "v1_capable": True,
            }
    return configs


def _parse_price(raw: str | None, name: str, default: Decimal) -> Decimal:
    if raw is None or raw.strip() == "":
        return default
    try:
        value = Decimal(raw.strip())
    except InvalidOperation:
        log.warning("Invalid %s=%r; falling back to %s (never zero)", name, raw, default)
        return default
    if value < 0:
        log.warning("Negative %s=%r; falling back to %s (never zero)", name, raw, default)
        return default
    return value


def _tool_env_name(tool: str) -> str:
    cleaned = "".join(c if c.isalnum() else "_" for c in tool.upper())
    return f"X402_PRICE_{cleaned}_USDC"


def tool_price_usdc(tool: str) -> Decimal:
    """Resolved USDC price for a tool: env override -> baked-in default."""
    default = TOOL_PRICE_DEFAULTS.get(tool, DEFAULT_PRICE_USDC)
    return _parse_price(os.environ.get(_tool_env_name(tool)), _tool_env_name(tool), default)


def default_price_usdc() -> Decimal:
    return _parse_price(os.environ.get("X402_PRICE_USDC"), "X402_PRICE_USDC", DEFAULT_PRICE_USDC)


def usdc_to_atomic(price: Decimal) -> int:
    """USDC decimal -> atomic units (6 decimals). Exact for Decimal input."""
    return int(price * (10**USDC_DECIMALS))


# Fair-use credit unit: 1 credit = $0.01 of x402 list price. Credit cost per
# call = round(price_usd / 0.01, 1): $0.025 -> 2.5, $0.01 -> 1.0, $0.005 -> 0.5.
CREDIT_USD = Decimal("0.01")


def price_to_credits(price: Decimal) -> float:
    """x402 list price -> fair-use credit cost for one call.

    Single source of truth: the price comes from ``tool_price_usdc`` (the
    same per-tool price map the x402 middleware charges from) — this function
    only converts it. Env price overrides (``X402_PRICE_<NAME>_USDC``) flow
    through automatically.
    """
    return float(round(price / CREDIT_USD, 1))


# --------------------------------------------------------------------------
# Discovery manifest (/.well-known/x402.json)

# Canonical public origin for absolute discovery URLs. x402-conformance
# P10 checks that /.well-known/x402 lists the paid URL itself (absolute,
# on this host) — path-only entries are invisible to it. Hardcoded to the
# canonical host rather than derived from the request Host header, so a
# spoofed/aliased Host can never make the manifest list off-host URLs.
PUBLIC_BASE_URL = "https://prices.ioconnex.dev"


def build_discovery_manifest() -> dict:
    """Public x402 discovery manifest.

    HONESTY CONTRACT: x402 is implemented but DISABLED until the business
    entity / Stripe go-live, so this manifest NEVER claims payments are live.
    ``x402_status`` is ``"implemented_but_disabled"`` whenever
    ``x402_effective_enabled()`` is False; it only reads otherwise once the
    flag + recipient + facilitator are all configured and charges can
    actually be verified. Every price is derived from ``TOOL_PRICE_DEFAULTS``
    via ``tool_price_usdc()`` — there is deliberately NO duplicated price
    table here. ``pay_to`` is the live ``X402_PAY_TO`` value or None (never
    an invented address).
    """
    live = x402_effective_enabled()
    tools: dict[str, dict] = {}
    for tool in TOOL_PRICE_DEFAULTS:
        rest_path = next((p for p, t in REST_TOOL_MAP.items() if t == tool), None)
        tools[tool] = {
            "price_usdc": str(tool_price_usdc(tool)),
            "rest_path": rest_path,
            "url": f"{PUBLIC_BASE_URL}{rest_path}" if rest_path else None,
            "description": TOOL_DESCRIPTIONS.get(tool, tool),
        }
    # One entry per REST path in REST_TOOL_MAP (the /paid/* aliases ride
    # along — they are real servable paths). Prices come from
    # tool_price_usdc(), never a duplicated price table. The per-tool
    # /paid/mcp/<tool> URLs are listed as MCP resources (2026-12-04
    # alias-mount round): single-tool MCP apps now serve them, so they
    # are real paid endpoints — previously excluded as unservable
    # catalog aliases, which stopped being true when the mounts landed.
    resources = [
        {
            "type": "http",
            "path": rest_path,
            "url": f"{PUBLIC_BASE_URL}{rest_path}",
            "method": "POST",
            "tool": tool,
            "price_usdc": str(tool_price_usdc(tool)),
        }
        for rest_path, tool in REST_TOOL_MAP.items()
        if not rest_path.startswith("/paid/mcp/")
    ] + [
        {
            "type": "mcp",
            "path": f"/paid/mcp/{tool}",
            "url": f"{PUBLIC_BASE_URL}/paid/mcp/{tool}",
            "method": "POST",
            "tool": tool,
            "price_usdc": str(tool_price_usdc(tool)),
        }
        for tool in sorted(PER_TOOL_MCP_TOOLS)
    ]
    networks: list[dict] = []
    for name in requested_networks():
        if name in EVM_LEGS:
            networks.append(
                {
                    "network": name,
                    "asset": "USDC",
                    "asset_contract": EVM_LEGS[name]["asset"],
                    "asset_decimals": USDC_DECIMALS,
                    "pay_to": x402_pay_to_evm(name) or None,
                    "x402_versions": [1, 2] if EVM_LEGS[name]["v1_capable"] else [2],
                }
            )
        elif name == SOLANA_NETWORK:
            networks.append(
                {
                    "network": SOLANA_NETWORK,
                    "asset": "USDC",
                    "asset_contract": x402_asset_solana(),
                    "asset_decimals": USDC_DECIMALS,
                    "pay_to": x402_pay_to_solana() or None,
                    "x402_versions": [1, 2],
                }
            )
    return {
        "x402_status": "accepting_payments" if live else "implemented_but_disabled",
        "status_note": (
            "x402 payments are enabled: per-call USDC micropayments on Base "
            "are verified against the configured facilitator."
            if live
            else "x402 payments go live after business entity setup; currently disabled."
        ),
        "service": "price-tracker-mcp",
        "version": X402_V2_VERSION,
        # Challenges are emitted as true x402 v2 (PAYMENT-REQUIRED header);
        # v1 payments via X-Payment remain accepted.
        "x402_versions": list(SUPPORTED_X402_VERSIONS),
        "payment_headers": ["PAYMENT-SIGNATURE", "X-Payment"],
        "mpp": {
            "enabled": mpp_effective_enabled(),
            "methods": [MPP_METHOD],
            "intents": [MPP_INTENT],
            "credential_types": list(MPP_CREDENTIAL_TYPES),
            "challenge_header": "WWW-Authenticate: Payment",
            "credential_header": "Authorization: Payment",
        },
        "payment": {
            "scheme": SCHEME,
            "network": NETWORK,
            "asset": "USDC",
            "asset_address": USDC_BASE_ADDRESS,
            "asset_decimals": USDC_DECIMALS,
            "pay_to": x402_pay_to() or None,
        },
        "networks": networks,
        "tools": tools,
        "resources": resources,
        "legal": {
            "terms": "/legal/terms",
            "privacy": "/legal/privacy",
            "refunds": "/legal/refunds",
        },
    }


# --------------------------------------------------------------------------
# Bazaar discovery metadata (x402 v1 outputSchema + v2 extensions.bazaar).
# --------------------------------------------------------------------------
# Two cataloging surfaces fed by the single set of tables below:
#
# * x402 v1 (the protocol these servers speak): the facilitator's bazaar
#   extractor reads discovery metadata from ``outputSchema`` INSIDE each
#   paymentRequirements object — ``input`` must carry ``type: "http"`` and
#   the HTTP ``method``; for body endpoints the example request body rides
#   in ``bodyFields`` (reference: x402 Python SDK, x402/extensions/bazaar —
#   "V1 Support" — and the v1 facilitator extractor contract).
# * x402 v2: the same metadata as a top-level ``extensions.bazaar`` block on
#   the 402 body, emitted in the facilitator-facing form the SDK's
#   ``declare_discovery_extension`` / ``declare_mcp_discovery_extension``
#   produce after resource-server enrichment (``info.input`` carries the
#   real method and validates against the sibling JSON Schema; reference:
#   the same SDK's resource_service.py / types.py, mirrored field-for-field
#   below).
#
# Purely additive: existing x402 clients ignore both keys, and no existing
# field changes value.

_BAZAAR_SCHEMA_URL = "https://json-schema.org/draft/2020-12/schema"

_PRICE_INFO_SCHEMA = {
    "type": "object",
    "properties": {
        "price": {"type": "number"},
        "currency": {"type": "string"},
        "title": {"type": ["string", "null"]},
        "availability": {"type": ["string", "null"]},
        "source": {"type": "string"},
    },
    "required": ["price", "currency", "source"],
}

_PRICE_INFO_EXAMPLE = {
    # Matches the demo product page the example inputs below point at
    # (_PRODUCT_URL), so executing an example returns this output.
    "price": 49.99,
    "currency": "USD",
    "title": "Example product",
    "availability": "InStock",
    "source": "json-ld",
}

_BEST_PRICE_SCHEMA = {
    "type": "object",
    "properties": {
        "identity": {"type": "object"},
        "condition": {"type": "string"},
        "country": {"type": "string"},
        "verdict": {
            "type": "string",
            "enum": ["best_offer", "best_found_total_unverified", "no_confident_match"],
        },
        "best_offer": {"type": ["object", "null"]},
        "best_found": {"type": ["object", "null"]},
        "offers": {"type": "array", "items": {"type": "object"}},
        "source_status": {"type": "object"},
        "fetched_at": {"type": "string"},
    },
    "required": ["identity", "verdict", "offers", "source_status"],
}

_BEST_PRICE_EXAMPLE = {
    "identity": {
        "kind": "upc",
        "upc": "887276925174",
        "brand": "samsung",
        "mpn": None,
        "title": None,
        "source_url": None,
    },
    "condition": "new",
    "country": "US",
    "verdict": "best_found_total_unverified",
    "best_offer": None,
    "best_found": {
        "retailer": "Best Buy",
        "seller": "Best Buy",
        "price": 1049.99,
        "currency": "USD",
        "shipping": None,
        "total_if_known": None,
        "availability": "in_stock",
        "condition": "new",
        "url": "https://ioconnex.dev/demo/product",
        "source_api": "bestbuy_products_api",
        "fetched_at": "2026-10-31T00:00:00Z",
        "match_confidence": 1.0,
        "title": "Samsung Galaxy S25 Ultra 256GB",
        "variant_mismatch": False,
    },
    "offers": [],
    "source_status": {"bestbuy": {"status": "ok", "offers": 1, "filtered_out": 0}},
    "fetched_at": "2026-10-31T00:00:00Z",
    "cache": {"hit": False},
    "notes": [],
}

#: Example product URL carried by every bazaar example input below.
#: Directory canary checkers (PayAPI) execute these examples verbatim
#: after paying, so this MUST be a live, fetchable product page whose
#: price check_price can extract — the previous placeholder-host example
#: 404'd, the paid call returned 422, and the listing was rejected even
#: though payment settled. The demo page serves JSON-LD Product/offers
#: (price 49.99 USD, InStock), matching _PRICE_INFO_EXAMPLE above.
_PRODUCT_URL = "https://ioconnex.dev/demo/product"

#: Per-tool discovery metadata for the MCP surface. ``input_schema`` mirrors
#: the FastMCP-generated argument schema of each tool in mcp_server.py;
#: ``output_schema`` / ``output_example`` describe the tool's return value.
_BAZAAR_TOOLS: dict[str, dict] = {
    "check_price": {
        "description": (
            "Check the current price of one specific product page. Reads "
            "only that page's own listed price; it does not search other "
            "stores or compare offers — use find_best_price for that."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
        "example_args": {"url": _PRODUCT_URL},
        "output_schema": _PRICE_INFO_SCHEMA,
        "output_example": _PRICE_INFO_EXAMPLE,
    },
    "make_affiliate_link": {
        "description": (
            "Build an affiliate tracking link for a product URL: applies "
            "your affiliate tag so purchases are attributed to you, and "
            "returns the tagged URL. Does not look up prices."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "tag": {"type": "string"},
                "program": {"type": "string", "default": "amazon"},
            },
            "required": ["url", "tag"],
        },
        "example_args": {"url": _PRODUCT_URL, "tag": "mytag-20", "program": "amazon"},
        "output_schema": {"type": "string"},
        "output_example": f"{_PRODUCT_URL}?tag=mytag-20",
    },
    "find_best_price": {
        "description": (
            "Find the best price for one product across reputable stores "
            "(official retailer APIs + direct stores). Ranked offers with "
            "evidence; a winner is named only on a high-confidence match "
            "with a known delivered total."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "url": {"type": "string", "default": ""},
                "upc": {"type": "string", "default": ""},
                "condition": {"type": "string", "default": "new"},
                "country": {"type": "string", "default": "US"},
                "max_results": {"type": "integer", "default": 10},
            },
            "required": [],
        },
        "example_args": {"upc": "887276925174"},
        "output_schema": _BEST_PRICE_SCHEMA,
        "output_example": _BEST_PRICE_EXAMPLE,
    },
}

#: Per-route discovery metadata for the REST surface. Body examples and body
#: schemas mirror the pydantic request models in rest_app.py; output shapes
#: mirror the route handlers' return values.
_BAZAAR_ROUTES: dict[str, dict] = {
    "/price": {
        "tool": "check_price",
        "body_type": "json",
        "body_example": {"url": _PRODUCT_URL},
        "body_schema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
        "output_schema": _PRICE_INFO_SCHEMA,
        "output_example": _PRICE_INFO_EXAMPLE,
    },
    "/affiliate": {
        "tool": "make_affiliate_link",
        "body_type": "json",
        "body_example": {"url": _PRODUCT_URL, "tag": "mytag-20", "program": "amazon"},
        "body_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "tag": {"type": "string"},
                "program": {"type": "string"},
            },
            "required": ["url", "tag"],
        },
        "output_schema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
        "output_example": {"url": f"{_PRODUCT_URL}?tag=mytag-20"},
    },
    "/best-price": {
        "tool": "find_best_price",
        "body_type": "json",
        "body_example": {"upc": "887276925174"},
        "body_schema": {
            "type": "object",
            "properties": {
                "query": {"type": ["string", "null"]},
                "url": {"type": ["string", "null"]},
                "upc": {"type": ["string", "null"]},
                "condition": {"type": "string"},
                "country": {"type": "string"},
                "max_results": {"type": "integer"},
            },
            "required": [],
        },
        "output_schema": _BEST_PRICE_SCHEMA,
        "output_example": _BEST_PRICE_EXAMPLE,
    },
}


def _bazaar_target(
    resource: str, description: str, tool_name: str | None
) -> tuple[str, dict, str] | None:
    """Resolve a requirements resource to its bazaar metadata table entry.

    Returns ``(kind, meta, tool_name)`` — kind ``"rest"`` (meta from
    ``_BAZAAR_ROUTES``) or ``"mcp"`` (meta from ``_BAZAAR_TOOLS``) — or
    None when the resource is not a catalogable endpoint. For /mcp the
    tool comes from the explicit argument or, failing that, from the
    requirements description (``TOOL_DESCRIPTIONS`` values are prefixed
    with the tool name).
    """
    path = urllib.parse.urlsplit(resource).path or resource
    # Paid aliases carry the same tool as their main route; strip the
    # /paid/ prefix so /paid/* 402s get the same bazaar metadata
    # (PayAPI retest 2026-12-03: /paid/* challenges omitted it).
    if path.startswith("/paid/"):
        path = "/" + path[len("/paid/") :]
    route = _BAZAAR_ROUTES.get(path)
    if route is not None:
        return "rest", route, route["tool"]
    if path.startswith("/mcp/"):
        # Per-tool paid alias (/paid/mcp/<tool>, /paid/ stripped above):
        # the path segment is authoritative — an empty-body directory
        # probe still resolves the tool, so the challenge carries the
        # same bazaar metadata as the tools/call challenge.
        segment = path[len("/mcp/") :].split("/", 1)[0]
        if segment in _BAZAAR_TOOLS:
            return "mcp", _BAZAAR_TOOLS[segment], segment
    if path == "/mcp" or path.startswith("/mcp/"):
        if tool_name not in _BAZAAR_TOOLS:
            tool_name = next(
                (name for name in _BAZAAR_TOOLS if description.startswith(f"{name}:")),
                None,
            )
        if tool_name in _BAZAAR_TOOLS:
            return "mcp", _BAZAAR_TOOLS[tool_name], str(tool_name)
    return None


def _bazaar_output_schema(
    resource: str, description: str, tool_name: str | None = None
) -> dict | None:
    """x402 v1 ``outputSchema`` for one resource (None = not catalogable).

    For MCP tools/call resources the endpoint is HTTP, so the input is the
    http form whose ``bodyFields`` carry the JSON-RPC envelope example —
    exactly what the v1 bazaar extractor turns into a catalog entry.
    """
    target = _bazaar_target(resource, description, tool_name)
    if target is None:
        return None
    kind, meta, name = target
    if kind == "rest":
        body: dict = copy.deepcopy(meta["body_example"])
    else:
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": copy.deepcopy(meta["example_args"])},
        }
    return {
        "input": {
            "type": "http",
            "method": "POST",
            "discoverable": True,
            "bodyType": meta.get("body_type", "json"),
            "bodyFields": body,
        },
        "output": copy.deepcopy(meta["output_schema"]),
    }


def _bazaar_extension(resource: str, description: str, tool_name: str | None = None) -> dict | None:
    """x402 v2 ``extensions.bazaar`` block for one resource (None = skip).

    Mirrors the x402 SDK's declare functions' output in its served
    (post-enrichment) state: ``info.input`` carries the real HTTP method /
    tool name and validates against the sibling ``schema``.
    """
    target = _bazaar_target(resource, description, tool_name)
    if target is None:
        return None
    kind, meta, name = target
    if kind == "rest":
        info_input: dict = {
            "type": "http",
            "method": "POST",
            "bodyType": meta["body_type"],
            "body": copy.deepcopy(meta["body_example"]),
        }
        input_schema_block: dict = {
            "type": "object",
            "properties": {
                "type": {"type": "string", "const": "http"},
                "method": {"type": "string", "enum": ["POST", "PUT", "PATCH"]},
                "bodyType": {"type": "string", "enum": ["json", "form-data", "text"]},
                "body": copy.deepcopy(meta["body_schema"]),
            },
            "required": ["type", "method", "bodyType", "body"],
            "additionalProperties": False,
        }
        output_example_schema: dict = {"type": "object"}
    else:
        # Per-tool MCP resources are declared in the HTTP input form —
        # the same shape as the REST routes that DO catalog. The earlier
        # type:"mcp" declaration left CDP's validator no HTTP method to
        # check ("bazaar.info.input.method: Skipped: input type is not
        # http", verified against the live challenges 2026-11-21 on
        # doc-convert) and no /paid/mcp resource has ever cataloged
        # despite settled payments. The declared body is the JSON-RPC
        # tools/call envelope the route actually accepts — identical to
        # the v1 outputSchema bodyFields.
        info_input = {
            "type": "http",
            "method": "POST",
            "bodyType": meta.get("body_type", "json"),
            "body": {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": name,
                    "arguments": copy.deepcopy(meta["example_args"]),
                },
            },
        }
        input_schema_block = {
            "type": "object",
            "properties": {
                "type": {"type": "string", "const": "http"},
                "method": {"type": "string", "enum": ["POST", "PUT", "PATCH"]},
                "bodyType": {"type": "string", "enum": ["json", "form-data", "text"]},
                "body": {
                    "type": "object",
                    "properties": {
                        "jsonrpc": {"type": "string", "const": "2.0"},
                        "id": {"type": "integer"},
                        "method": {"type": "string", "const": "tools/call"},
                        "params": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "const": name},
                                "arguments": copy.deepcopy(meta["input_schema"]),
                            },
                            "required": ["name", "arguments"],
                        },
                    },
                    "required": ["jsonrpc", "method", "params"],
                },
            },
            "required": ["type", "method", "bodyType", "body"],
            "additionalProperties": False,
        }
        output_example_schema = {}
    return {
        "info": {
            "input": info_input,
            "output": {"type": "json", "example": copy.deepcopy(meta["output_example"])},
        },
        "schema": {
            "$schema": _BAZAAR_SCHEMA_URL,
            "type": "object",
            "properties": {
                "input": input_schema_block,
                "output": {
                    "type": "object",
                    "properties": {
                        "type": {"type": "string"},
                        "example": output_example_schema,
                    },
                    "required": ["type"],
                },
            },
            "required": ["input"],
        },
    }


def _bazaar_extension_for_requirements(requirements: dict) -> dict | None:
    """``extensions.bazaar`` for a challenge built from these requirements.

    The tool name for /mcp challenges is recovered from the tools/call
    envelope the requirements builder embedded in ``outputSchema`` — the
    requirements dict is the single carrier, so every challenge variant
    (payment_required / payment_invalid / free_tier_exhausted) is covered
    without threading new parameters through the response helpers.
    """
    tool_name: str | None = None
    output_schema = requirements.get("outputSchema")
    if isinstance(output_schema, dict):
        body = (output_schema.get("input") or {}).get("bodyFields")
        if isinstance(body, dict):
            params = body.get("params")
            if isinstance(params, dict) and isinstance(params.get("name"), str):
                tool_name = params["name"]
    return _bazaar_extension(
        requirements.get("resource", ""),
        requirements.get("description", ""),
        tool_name,
    )


# --------------------------------------------------------------------------
# paymentRequirements (built server-side from env, never client-asserted)


def _requirements_for_config(
    config: dict,
    price: Decimal,
    resource: str,
    description: str,
    tool: str | None = None,
) -> dict:
    requirements = {
        "scheme": SCHEME,
        "network": config["network_id"],
        "maxAmountRequired": str(usdc_to_atomic(price)),
        "resource": resource,
        "description": description,
        "payTo": config["pay_to"],
        "maxTimeoutSeconds": MAX_TIMEOUT_SECONDS,
        "asset": config["asset"],
        # CDP facilitator schema-validates v1 requirements: mimeType is
        # REQUIRED (400 without it, verified live 2026-10-20); extra carries
        # the USDC EIP-712 domain on Base / the fee payer on Solana.
        "mimeType": "application/json",
        "extra": dict(config["extra"]),
    }
    # Bazaar discovery metadata (additive; see the bazaar block above).
    output_schema = _bazaar_output_schema(resource, description, tool)
    if output_schema is not None:
        requirements["outputSchema"] = output_schema
    return requirements


def _base_config() -> dict:
    """The Base leg's config, built from env whether or not it is servable."""
    return {
        "network_id": NETWORK,
        "asset": USDC_BASE_ADDRESS,
        "pay_to": x402_pay_to() or "<set X402_PAY_TO>",
        "decimals": USDC_DECIMALS,
        "extra": {"name": "USD Coin", "version": "2"},
        "chain_id": BASE_CHAIN_ID,
        "v1_capable": True,
    }


def _chain_id_for(network: str) -> int | None:
    """EVM chain id for an internal network name (None for Solana)."""
    leg = EVM_LEGS.get(network)
    return leg["chain_id"] if leg else None


def _v1_capable(network: str) -> bool:
    """Whether the facilitator settles v1 envelopes on this leg.

    Base and Solana settle v1+v2 via CDP; Arbitrum/Polygon (and their
    testnets) are v2-only — CDP lists no v1 kinds for those chains.
    Unknown networks fail closed as not v1-capable.
    """
    if network == SOLANA_NETWORK:
        return True
    leg = EVM_LEGS.get(network)
    return bool(leg and leg["v1_capable"])


def build_payment_requirements(
    price: Decimal,
    resource: str,
    description: str,
    pay_to: str,
    tool: str | None = None,
) -> dict:
    """Server-side payment requirements for the x402 v1 exact scheme (Base leg)."""
    config = _base_config()
    config["pay_to"] = pay_to or "<set X402_PAY_TO>"
    return _requirements_for_config(config, price, resource, description, tool)


def build_requirements_list(
    price: Decimal,
    resource: str,
    description: str,
    tool: str | None = None,
) -> list[dict]:
    """One requirements entry per servable network leg (plan §4b.2)."""
    return [
        _requirements_for_config(config, price, resource, description, tool)
        for config in network_configs().values()
    ]


# --------------------------------------------------------------------------
# X-Payment decoding + local sanity checks


def decode_x_payment(raw: str) -> dict | None:
    """Decode the X-Payment header: base64 -> JSON payment payload (v1 or v2)."""
    try:
        padded = raw.strip() + "=" * (-len(raw.strip()) % 4)
        payload = json.loads(base64.b64decode(padded, validate=True))
    except (ValueError, binascii.Error):
        return None
    return payload if isinstance(payload, dict) else None


def decode_payment_signature(raw: str) -> dict | None:
    """Decode the x402 v2 PAYMENT-SIGNATURE header: base64 -> JSON payload.

    Same contract as decode_x_payment: None on any malformation. The
    foundation SDK encodes with standard base64 (validate=True); the
    URL-safe alphabet is tolerated as a fallback.
    """
    padded = raw.strip() + "=" * (-len(raw.strip()) % 4)
    try:
        payload = json.loads(base64.b64decode(padded, validate=True))
    except (ValueError, binascii.Error):
        try:
            payload = json.loads(base64.urlsafe_b64decode(padded))
        except (ValueError, binascii.Error):
            return None
    return payload if isinstance(payload, dict) else None


# ---------------------------------------------------------------------------
# Envelope normalization (x402 v1 + v2).
#
# v1 payloads carry ``scheme``/``network`` at the top level; v2 payloads
# (foundation SDK PaymentPayload) carry them inside ``accepted`` (the
# PaymentRequirements the client selected). These helpers read either
# placement so the sanity checks, network selection, and replay keys treat
# both envelopes uniformly. Internal network names stay "base"/"solana";
# CAIP-2 ids from v2 payloads map back to them.
# ---------------------------------------------------------------------------


def _payload_accepted(payment: dict) -> dict | None:
    accepted = payment.get("accepted")
    return accepted if isinstance(accepted, dict) else None


def _payload_scheme(payment: dict) -> str | None:
    scheme = payment.get("scheme")
    if isinstance(scheme, str) and scheme:
        return scheme
    accepted = _payload_accepted(payment)
    if accepted is not None:
        scheme = accepted.get("scheme")
        if isinstance(scheme, str) and scheme:
            return scheme
    return None


def _payload_network_raw(payment: dict) -> str | None:
    network = payment.get("network")
    if isinstance(network, str) and network:
        return network
    accepted = _payload_accepted(payment)
    if accepted is not None:
        network = accepted.get("network")
        if isinstance(network, str) and network:
            return network
    return None


def _internal_network(raw_network: str | None) -> str | None:
    """Map a payload network id (plain or CAIP-2) to the internal name."""
    if raw_network == SOLANA_NETWORK or raw_network == SOLANA_CAIP2:
        return SOLANA_NETWORK
    for name, leg in EVM_LEGS.items():
        if raw_network == name or raw_network == leg["caip2"]:
            return name
    return None


def _payload_version(payment: dict) -> int | None:
    version = payment.get("x402Version")
    return version if isinstance(version, int) else None


def _v2_accepted_terms_problem(payment: dict, requirements: dict) -> str | None:
    """Validate a v2 payload's ``accepted`` terms against our requirements.

    A v2 client asserts the terms it accepted; they must match the terms
    we issued (scheme, network leg, amount, payTo, asset) or the payment
    is for different terms than this resource's price. Returns a problem
    string or None.
    """
    accepted = _payload_accepted(payment)
    if accepted is None:
        return "missing accepted terms"
    if accepted.get("scheme") != SCHEME:
        return f'unsupported scheme (want "{SCHEME}")'
    if _internal_network(accepted.get("network")) != requirements.get("network"):
        return f'unsupported network (want "{requirements.get("network")}")'
    try:
        amount = int(str(accepted.get("amount", "")))
    except (TypeError, ValueError):
        return "malformed accepted amount"
    if amount != int(str(requirements.get("maxAmountRequired", "0"))):
        return "accepted amount mismatch"
    if str(accepted.get("payTo", "")).lower() != str(requirements.get("payTo", "")).lower():
        return "accepted payTo mismatch"
    if str(accepted.get("asset", "")).lower() != str(requirements.get("asset", "")).lower():
        return "accepted asset mismatch"
    return None


def sanity_check_failure(payment: dict, requirements: dict) -> str | None:
    """Local pre-checks before calling the facilitator.

    Returns an invalidReason string when the payload fails, else None.
    Fail closed: any malformed field -> failure. Accepts x402 v1 and v2
    envelopes (scheme/network read from the top level or ``accepted``).
    """
    try:
        version = _payload_version(payment)
        if version not in SUPPORTED_X402_VERSIONS:
            return f"unsupported x402Version (want {X402_VERSION} or {X402_V2_VERSION})"
        if not _v1_capable(requirements["network"]) and version != X402_V2_VERSION:
            # v2-only leg (Arbitrum/Polygon): CDP settles no v1 kinds there,
            # so reject locally — never forward a v1 payload to the
            # facilitator for a leg it cannot settle (Card 57 condition 3).
            return "network requires x402 v2"
        if version == X402_V2_VERSION:
            problem = _v2_accepted_terms_problem(payment, requirements)
            if problem:
                return problem
        if _payload_scheme(payment) != SCHEME:
            return f'unsupported scheme (want "{SCHEME}")'
        if _internal_network(_payload_network_raw(payment)) != requirements["network"]:
            return f'unsupported network (want "{requirements["network"]}")'
        inner = payment.get("payload")
        if not isinstance(inner, dict):
            return "missing payload object"
        auth = inner.get("authorization")
        if not isinstance(auth, dict):
            return "missing payload.authorization object"
        pay_to = str(requirements.get("payTo", ""))
        if not pay_to or str(auth.get("to", "")).lower() != pay_to.lower():
            return "authorization 'to' does not match payTo"
        value = int(str(auth.get("value", "0")))
        required = int(str(requirements.get("maxAmountRequired", "0")))
        if value < required:
            return f"insufficient value: {value} < {required} atomic units"
        now = int(time.time())
        valid_after = int(str(auth.get("validAfter", "0")))
        valid_before = int(str(auth.get("validBefore", "0")))
        if not (valid_after <= now < valid_before):
            return "authorization outside validAfter/validBefore window"
        # M-1 (revised 2026-12-03, PayAPI retest): bound the authorization's
        # REMAINING lifetime so the replay-claim TTL always covers it. A
        # total-window bound (validBefore - validAfter) rejects every stock
        # client — v2 sets validAfter=0, v1 backdates ~600s — while the replay
        # risk lives only in the remaining window: without a bound a payer
        # could submit an authorization valid for days while the claim evicts
        # after REPLAY_CLAIM_TTL_SECONDS, enabling pay-once/replay-for-free
        # (the facilitator only rejects the spent nonce at /settle, which
        # happens AFTER the response is served).
        remaining = valid_before - now
        if remaining > MAX_TIMEOUT_SECONDS + CLOCK_SKEW_ALLOWANCE_SECONDS:
            return "authorization validity window exceeds maximum"
        if not str(inner.get("signature", "")).startswith("0x"):
            return "missing signature"
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        return f"malformed payment payload: {exc}"
    return None


def sanity_check_solana_failure(payment: dict, requirements: dict) -> str | None:
    """Local sanity checks for a Solana x402 payload (plan §3b).

    Deliberately light: the payload carries a partially-signed transaction,
    not EIP-3009 fields, and deserializing it locally would need a Solana
    codec (new dependency — deferred hardening follow-up). Recipient and
    amount validation is the facilitator's job here, same trust anchor as
    on Base; what we check locally is shape only.
    """
    version = _payload_version(payment)
    if version not in SUPPORTED_X402_VERSIONS:
        return f"unsupported x402Version (want {X402_VERSION} or {X402_V2_VERSION})"
    if version == X402_V2_VERSION:
        problem = _v2_accepted_terms_problem(payment, requirements)
        if problem:
            return problem
    if _payload_scheme(payment) != SCHEME:
        return f'unsupported scheme (want "{SCHEME}")'
    if _internal_network(_payload_network_raw(payment)) != requirements.get("network"):
        return f'unsupported network (want "{requirements.get("network")}")'
    inner = payment.get("payload")
    if not isinstance(inner, dict):
        return "missing payload object"
    transaction = inner.get("transaction")
    if not isinstance(transaction, str) or not transaction.strip():
        return "missing transaction"
    try:
        # Standard base64 per spec; tolerate the URL-safe alphabet too.
        raw = base64.b64decode(transaction.strip(), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        return "invalid transaction encoding"
    if not raw:
        return "invalid transaction encoding"
    return None


def sanity_check_for_network(payment: dict, requirements: dict) -> str | None:
    """Dispatch the local sanity checks on the requirements' network."""
    if requirements.get("network") == SOLANA_NETWORK:
        return sanity_check_solana_failure(payment, requirements)
    return sanity_check_failure(payment, requirements)


def replay_keys_for(payment: dict, requirements: dict) -> list[str]:
    """Anti-replay claim keys for a payment, across ALL envelopes.

    EVM payments claim BOTH the signature AND the (signer, EIP-3009 nonce)
    pair. The pair key is what makes replay cross-envelope-proof: the same
    authorization presented via X-Payment (v1), PAYMENT-SIGNATURE (v2), or
    an MPP credential carries the same signature and the same nonce, so
    either key collides on the second presentation. The MPP evm spec names
    (signer, nonce) as its replay token for the authorization credential
    type; claiming it for every EVM envelope keeps one rule for all three.
    Solana claims the base64 transaction string itself (spec §3b), with a
    "solana:" prefix keeping the shared claim table collision-free.
    """
    inner = payment["payload"]
    if requirements.get("network") == SOLANA_NETWORK:
        return ["solana:" + inner["transaction"]]
    keys = [inner["signature"]]
    auth = inner.get("authorization") or {}
    signer = auth.get("from")
    nonce = auth.get("nonce")
    if isinstance(signer, str) and signer and isinstance(nonce, str) and nonce:
        # Chain-scoped: EIP-3009 nonces are per-contract, so the same
        # (signer, nonce) pair is legitimately reusable across EVM legs
        # and must not false-collide. Same-chain cross-envelope
        # collision (v1/v2/MPP on Base) is preserved.
        keys.append(
            f"evm3009:{_chain_id_for(requirements['network'])}:{signer.lower()}:{nonce.lower()}"
        )
    return keys


def replay_key_for(payment: dict, requirements: dict) -> str:
    """The primary anti-replay claim key (first of replay_keys_for)."""
    return replay_keys_for(payment, requirements)[0]


def claim_replay_keys(keys: list[str]) -> bool:
    """Claim every replay key; True when any was already claimed (replay).

    Claims are sequential and each is atomic; a duplicate verdict on any
    key rejects the payment even if an earlier key in the list was newly
    claimed by this call (the authorization is spent either way — the
    facilitator would reject its nonce at settle).
    """
    duplicate = False
    for key in keys:
        if check_replay(key):
            duplicate = True
    return duplicate


# --------------------------------------------------------------------------
# Anti-replay: atomic claims in the billing DB (M-1), in-memory fallback.


_seen_signatures: dict[str, float] = {}
_seen_lock = threading.Lock()


def check_replay(signature: str) -> bool:
    """True if this signature was already used (replay). Records new ones.

    M-1: claims persist in the billing SQLite DB — they survive restarts and
    are shared across workers, closing the in-memory cache's gaps. The claim
    is atomic (INSERT PRIMARY KEY), so concurrent duplicates across the
    facilitator-verify gap collapse to a single serve. Falls back to the
    in-memory dict when the DB is unreachable (availability first; still
    correct within this process).
    """
    try:
        return billing.claim_x402_signature(signature, time.time() + REPLAY_CLAIM_TTL_SECONDS)
    except Exception:  # noqa: BLE001 — DB failure must not break payments
        log.warning("x402 replay-claim DB unavailable; using in-memory fallback")
    now = time.time()
    with _seen_lock:
        expired = [s for s, ts in _seen_signatures.items() if now - ts > REPLAY_CLAIM_TTL_SECONDS]
        for s in expired:
            del _seen_signatures[s]
        if signature in _seen_signatures:
            return True
        _seen_signatures[signature] = now
        return False


def _reset_replay_cache() -> None:  # for tests
    with _seen_lock:
        _seen_signatures.clear()
    try:
        billing.init_db()
        with sqlite3.connect(billing.db_path()) as conn:
            conn.execute("DELETE FROM x402_seen_signatures")
            conn.commit()
    except Exception:  # noqa: BLE001 — test helper; DB absence is fine
        pass


# --------------------------------------------------------------------------
# CDP JWT minting (Coinbase CDP facilitator auth)


def _b64url_nopad(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _load_ed25519_key(secret: str) -> ed25519.Ed25519PrivateKey:
    """Load an Ed25519 private key from PEM, base64, or hex.

    Accepts a PEM-encoded PKCS#8 private-key block, or the raw key
    material (32-byte seed or 64-byte private key) encoded as base64
    (standard or urlsafe) or hex.
    """
    s = secret.strip()
    if "BEGIN" in s:
        key = serialization.load_pem_private_key(s.encode("utf-8"), password=None)
        if not isinstance(key, ed25519.Ed25519PrivateKey):
            raise ValueError("PEM key is not an Ed25519 private key")
        return key
    # Raw key material: 32-byte seed or 64-byte private key, as base64
    # (standard or urlsafe) or hex. Length-checked: a string that decodes to
    # the wrong length under one encoding is retried under the others.
    raw: bytes | None = None
    decoders = (
        lambda v: base64.b64decode(v + "=" * (-len(v) % 4), validate=True),
        lambda v: base64.urlsafe_b64decode(v + "=" * (-len(v) % 4)),
    )
    for decoder in decoders:
        try:
            candidate = decoder(s)
        except (ValueError, binascii.Error):
            continue
        if len(candidate) in (32, 64):
            raw = candidate
            break
    if raw is None:
        try:
            candidate = bytes.fromhex(s)
        except ValueError:
            candidate = b""
        if len(candidate) in (32, 64):
            raw = candidate
    if raw is None:
        raise ValueError(
            "CDP secret must be a PEM block or base64/hex Ed25519 key material "
            "(32-byte seed or 64-byte private key)"
        )
    return ed25519.Ed25519PrivateKey.from_private_bytes(raw[:32])


def mint_cdp_jwt(
    key_id: str, key_secret: str, now: int | None = None, uris: list[str] | None = None
) -> str:
    """Mint a short-lived EdDSA JWT for the Coinbase CDP facilitator API.

    Header: ``{"alg": "EdDSA", "typ": "JWT", "kid": key_id, "nonce": <hex>}``.
    Claims: ``{"sub": key_id, "iss": "coinbase-cloud", "nbf": now-30,
    "exp": now+120}``.

    NOTE: the exact CDP claim set needs a live smoke test with Scott's keys
    before mainnet enablement.
    """
    key = _load_ed25519_key(key_secret)
    ts = now if now is not None else int(time.time())
    header = {"alg": "EdDSA", "typ": "JWT", "kid": key_id, "nonce": secrets.token_hex(16)}
    claims = {"sub": key_id, "iss": "coinbase-cloud", "nbf": ts - 30, "exp": ts + 120}
    if uris:
        claims["uris"] = list(uris)
    signing_input = (
        _b64url_nopad(json.dumps(header, separators=(",", ":")).encode())
        + "."
        + _b64url_nopad(json.dumps(claims, separators=(",", ":")).encode())
    ).encode("ascii")
    signature = key.sign(signing_input)
    return signing_input.decode("ascii") + "." + _b64url_nopad(signature)


def _facilitator_headers(base_url: str | None = None, include_supported: bool = False) -> dict:
    """Auth headers for the facilitator, per env config (pluggable).

    CDP JWTs are scoped (``uris`` claim) to the facilitator base actually
    being called, so the Solana leg's dedicated URL gets its own scope.
    """
    api_key = os.environ.get("X402_FACILITATOR_API_KEY", "").strip()
    if api_key:
        return {"X-API-Key": api_key}
    key_id = os.environ.get("CDP_API_KEY_ID", "").strip()
    key_secret = os.environ.get("CDP_API_KEY_SECRET", "").strip()
    if key_id and key_secret:
        base = (base_url or x402_facilitator_url()).split("://", 1)[-1].rstrip("/")
        uris = [f"POST {base}/verify", f"POST {base}/settle"]
        if include_supported:
            # CDP scopes tokens per endpoint: verify/settle tokens 401 on
            # GET /supported (Card 45 session 3, F3).
            uris.append(f"GET {base}/supported")
        return {"Authorization": f"Bearer {mint_cdp_jwt(key_id, key_secret, uris=uris)}"}
    return {}


# --------------------------------------------------------------------------
# Facilitator client (x402 v1 "exact" scheme)


class FacilitatorUnavailable(Exception):
    """The facilitator could not be reached or answered badly. Fail closed."""


def _facilitator_base(requirements: dict | None = None) -> str:
    """Per-network facilitator routing (plan §4b.4): the Solana leg uses
    X402_FACILITATOR_URL_SOLANA when set, else the shared facilitator."""
    if requirements is not None and requirements.get("network") == SOLANA_NETWORK:
        return solana_facilitator_url().rstrip("/")
    return x402_facilitator_url().rstrip("/")


async def resolve_solana_fee_payer() -> str | None:
    """Best-effort feePayer discovery from GET {facilitator}/supported (§3b).

    Cached on success. Any failure returns None (the Solana leg then drops
    with an ERROR log) — discovery must never crash a request.
    """
    global _solana_fee_payer_cache
    known = solana_fee_payer()
    if known:
        return known
    url = solana_facilitator_url().rstrip("/") + "/supported"
    try:
        async with httpx.AsyncClient(timeout=FACILITATOR_TIMEOUT_SECONDS) as client:
            resp = await client.get(
                url,
                headers=_facilitator_headers(solana_facilitator_url(), include_supported=True),
            )
        data = resp.json()
    except Exception:
        log.warning("x402 solana fee payer discovery failed: %s unreachable", url)
        return None
    kinds = data.get("kinds") if isinstance(data, dict) else None
    if isinstance(kinds, list):
        for kind in kinds:
            if not isinstance(kind, dict):
                continue
            if kind.get("scheme") != SCHEME:
                continue
            network = str(kind.get("network", ""))
            if not network.startswith(SOLANA_NETWORK):
                continue
            extra = kind.get("extra") or {}
            fee_payer = extra.get("feePayer")
            if isinstance(fee_payer, str) and fee_payer:
                _solana_fee_payer_cache = fee_payer
                return fee_payer
    log.warning("x402 facilitator /supported lists no Solana fee payer")
    return None


def _network_caip2(network: str) -> str:
    """CAIP-2 form of an internal network name, for v2 accepts entries."""
    if network == SOLANA_NETWORK:
        return SOLANA_CAIP2
    leg = EVM_LEGS.get(network)
    if leg is not None:
        return leg["caip2"]
    return NETWORK_CAIP2


def v2_accepts_entry(requirements: dict) -> dict:
    """One x402 v2 PaymentRequirements entry (foundation SDK shape).

    v2 renames the v1 fields: ``amount`` (not maxAmountRequired), CAIP-2
    ``network``, ``asset`` = contract/mint address, plus maxTimeoutSeconds
    and the v1 ``extra`` passthrough (name/version on EVM, feePayer on
    Solana).
    """
    return {
        "scheme": requirements["scheme"],
        "network": _network_caip2(requirements["network"]),
        "amount": requirements["maxAmountRequired"],
        "asset": requirements["asset"],
        "payTo": requirements["payTo"],
        "maxTimeoutSeconds": requirements.get("maxTimeoutSeconds", MAX_TIMEOUT_SECONDS),
        "extra": requirements.get("extra") or {},
    }


def _https_url(url: str) -> str:
    """Canonicalize a resource URL to https (v2 resource identity)."""
    if url.startswith("http://"):
        return "https://" + url[len("http://") :]
    return url


def _resource_info(requirements: dict) -> dict:
    """The v2 ResourceInfo object for these requirements."""
    return {
        "url": _https_url(str(requirements.get("resource") or "")),
        "description": requirements.get("description") or "",
        "mimeType": "application/json",
    }


def _enrich_v2_payload(payment_payload: dict, requirements: dict) -> dict:
    """Return a v2 payload with resource/accepted/extensions.bazaar filled.

    The CDP Bazaar cataloger reads discovery metadata from the v2 payload's
    ``extensions.bazaar`` + ``resource`` at settlement; clients that omit
    them (or omit ``accepted``) still settle, but their settlements would
    not refresh the catalog. Fill ONLY what the client omitted — client
    values are never overwritten.
    """
    enriched = dict(payment_payload)
    if not isinstance(enriched.get("resource"), dict):
        enriched["resource"] = _resource_info(requirements)
    if not isinstance(enriched.get("accepted"), dict):
        enriched["accepted"] = v2_accepts_entry(requirements)
    extensions = enriched.get("extensions")
    extensions = dict(extensions) if isinstance(extensions, dict) else {}
    if "bazaar" not in extensions:
        extension = _bazaar_extension_for_requirements(requirements)
        if extension is not None:
            extensions["bazaar"] = extension
    if extensions:
        enriched["extensions"] = extensions
    return enriched


def _log_extension_responses(resp: httpx.Response, operation: str) -> None:
    """Surface the CDP facilitator's EXTENSION-RESPONSES header.

    CDP reports Bazaar discovery outcomes ONLY in this header (base64 JSON;
    the ``bazaar`` key carries status success / processing / rejected plus
    ``rejectedReason``) — never in the JSON body. Logging it turns every
    verify/settle into a cataloging diagnostic. Never raises: diagnostics
    must never break a payment.
    """
    try:
        raw = resp.headers.get("extension-responses")
        if not raw:
            return
        try:
            decoded = json.loads(base64.b64decode(raw))
        except Exception:  # noqa: BLE001 — diagnostics must never break payments
            log.warning("x402 %s: unparseable EXTENSION-RESPONSES header", operation)
            return
        bazaar = decoded.get("bazaar") if isinstance(decoded, dict) else None
        if isinstance(bazaar, dict):
            # WARNING on purpose, not INFO: production runs plain
            # ``uvicorn <pkg>.rest_app:app`` with no log config, so app
            # INFO never reaches the log stream (root stays at WARNING
            # with only the last-resort handler). Discovery verdicts are
            # the canary's evidence — they must be visible in Render logs.
            if bazaar.get("status") == "rejected":
                log.warning(
                    "x402 %s: bazaar discovery REJECTED: %s",
                    operation,
                    bazaar.get("rejectedReason"),
                )
            else:
                log.warning("x402 %s: bazaar discovery status=%s", operation, bazaar.get("status"))
    except Exception:  # noqa: BLE001 — belt and braces: never raise into payments
        log.warning("x402 %s: EXTENSION-RESPONSES logging failed", operation, exc_info=True)


def _facilitator_body(payment_payload: dict, requirements: dict) -> dict:
    """Shape the facilitator /verify + /settle request body by envelope.

    v1 payloads forward unchanged (v1 requirements, v1 envelope). v2
    payloads forward as true v2: x402Version 2, v2-shaped requirements,
    and the payload enriched with resource/accepted/extensions.bazaar so
    the settlement carries the metadata the Bazaar cataloger reads.
    """
    if _payload_version(payment_payload) == X402_V2_VERSION:
        return {
            "x402Version": X402_V2_VERSION,
            "paymentPayload": _enrich_v2_payload(payment_payload, requirements),
            "paymentRequirements": v2_accepts_entry(requirements),
        }
    return {
        "x402Version": X402_VERSION,
        "paymentPayload": payment_payload,
        "paymentRequirements": requirements,
    }


async def facilitator_verify(
    payment_payload: dict, requirements: dict
) -> tuple[bool, str | None, str | None]:
    """POST {facilitator}/verify. Returns (is_valid, invalid_reason, payer)."""
    body = _facilitator_body(payment_payload, requirements)
    base = _facilitator_base(requirements)
    try:
        async with httpx.AsyncClient(timeout=FACILITATOR_TIMEOUT_SECONDS) as client:
            resp = await client.post(
                f"{base}/verify", json=body, headers=_facilitator_headers(base)
            )
    except (httpx.HTTPError, OSError) as exc:
        raise FacilitatorUnavailable(str(exc)) from exc
    _log_extension_responses(resp, "/verify")
    if resp.status_code >= 500:
        raise FacilitatorUnavailable(f"facilitator HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise FacilitatorUnavailable("facilitator returned non-JSON") from exc
    if not isinstance(data, dict):
        raise FacilitatorUnavailable("facilitator returned non-object JSON")
    return (
        bool(data.get("isValid")),
        data.get("invalidReason"),
        data.get("payer"),
    )


async def facilitator_settle(payment_payload: dict, requirements: dict) -> dict:
    """POST {facilitator}/settle. Returns the raw response dict (normalized)."""
    body = _facilitator_body(payment_payload, requirements)
    base = _facilitator_base(requirements)
    try:
        async with httpx.AsyncClient(timeout=FACILITATOR_TIMEOUT_SECONDS) as client:
            resp = await client.post(
                f"{base}/settle", json=body, headers=_facilitator_headers(base)
            )
    except (httpx.HTTPError, OSError) as exc:
        raise FacilitatorUnavailable(str(exc)) from exc
    _log_extension_responses(resp, "/settle")
    try:
        data = resp.json()
    except ValueError as exc:
        raise FacilitatorUnavailable("facilitator returned non-JSON") from exc
    if not isinstance(data, dict):
        data = {}
    # Accept any of the tx-hash field spellings the facilitator may use.
    tx_hash = (
        data.get("transaction")
        or data.get("txHash")
        or data.get("transactionHash")
        or data.get("hash")
    )
    return {
        "success": bool(data.get("success")),
        "transaction": tx_hash,
        "network": data.get("network"),
        "payer": data.get("payer"),
        "errorReason": data.get("errorReason"),
    }


def payment_response_header(settle_result: dict, requirements: dict) -> str:
    """The x402 v2 PAYMENT-RESPONSE header value for a settled payment.

    Standard base64 of the foundation SDK SettleResponse shape
    {success, transaction, network (CAIP-2), payer?}.
    """
    body: dict = {
        "success": True,
        "transaction": settle_result.get("transaction") or "",
        "network": _network_caip2(requirements["network"]),
    }
    payer = settle_result.get("payer")
    if isinstance(payer, str) and payer:
        body["payer"] = payer
    return base64.b64encode(json.dumps(body).encode()).decode()


# ---------------------------------------------------------------------------
# MPP (Machine Payments Protocol) — evm charge intent, authorization type.
#
# Specs: draft-httpauth-payment-01 (core) + draft-evm-charge-00 (evm
# method). The challenge rides in a ``WWW-Authenticate: Payment`` header
# alongside the canonical x402 402 body; the credential returns in
# ``Authorization: Payment <base64url JSON>``. Only the "authorization"
# credential type is accepted: it carries the same EIP-3009 USDC-on-Base
# authorization the x402 path settles, so verification and settlement reuse
# the CDP facilitator (the same trust anchor as x402) — signature
# recovery, balance, submission, and Transfer-log checks are the
# facilitator's, exactly as on the x402 path. "permit2"/"transaction"/
# "hash" credentials would need settlement infrastructure this server
# deliberately does not run, so they are not advertised or accepted.
#
# Challenge binding is stateful (the core spec allows implementation-
# defined mechanisms, including server-side storage): every issued
# challenge is stored with its full parameter set, and a credential must
# echo it exactly. No HMAC secret is needed, so MPP adds no new secret
# env. Challenges live MPP_CHALLENGE_TTL_SECONDS (300s, matching the
# replay-claim TTL) and are consumed on first successful verification.
# ---------------------------------------------------------------------------

_KECCAK_RC = (
    0x0000000000000001,
    0x0000000000008082,
    0x800000000000808A,
    0x8000000080008000,
    0x000000000000808B,
    0x0000000080000001,
    0x8000000080008081,
    0x8000000000008009,
    0x000000000000008A,
    0x0000000000000088,
    0x0000000080008009,
    0x000000008000000A,
    0x000000008000808B,
    0x800000000000008B,
    0x8000000000008089,
    0x8000000000008003,
    0x8000000000008002,
    0x8000000000000080,
    0x000000000000800A,
    0x800000008000000A,
    0x8000000080008081,
    0x8000000000008080,
    0x0000000080000001,
    0x8000000080008008,
)
# Rotation offsets r[x][y], lane index x + 5*y.
_KECCAK_RHO = (
    (0, 36, 3, 41, 18),
    (1, 44, 10, 45, 2),
    (62, 6, 43, 15, 61),
    (28, 55, 25, 21, 56),
    (27, 20, 39, 8, 14),
)
_MASK64 = (1 << 64) - 1


def _keccak_f1600(state: list[int]) -> None:
    """One Keccak-f[1600] permutation (24 rounds), in place."""

    def rot(value: int, shift: int) -> int:
        if shift == 0:
            return value
        return ((value << shift) | (value >> (64 - shift))) & _MASK64

    for rc in _KECCAK_RC:
        # Theta
        c = [
            state[x] ^ state[x + 5] ^ state[x + 10] ^ state[x + 15] ^ state[x + 20]
            for x in range(5)
        ]
        d = [c[(x - 1) % 5] ^ rot(c[(x + 1) % 5], 1) for x in range(5)]
        for x in range(5):
            for y in range(5):
                state[x + 5 * y] ^= d[x]
        # Rho + Pi
        b = [0] * 25
        for x in range(5):
            for y in range(5):
                b[y + 5 * ((2 * x + 3 * y) % 5)] = rot(state[x + 5 * y], _KECCAK_RHO[x][y])
        # Chi
        for x in range(5):
            for y in range(5):
                state[x + 5 * y] = b[x + 5 * y] ^ (
                    (~b[((x + 1) % 5) + 5 * y] & _MASK64) & b[((x + 2) % 5) + 5 * y]
                )
        # Iota
        state[0] ^= rc


def _keccak256(data: bytes) -> bytes:
    """Keccak-256 (original Keccak padding, NOT FIPS SHA3-256).

    Hand-rolled because no Keccak implementation is available in the
    pinned dependency set (hashlib.sha3_256 is FIPS SHA-3, a different
    padding and different digests) and the MPP evm spec binds the EIP-3009
    nonce to keccak256(challenge.id || challenge.realm). The MPP spec
    requires this check, so it cannot be skipped; ~40 lines with test
    vectors beats a new dependency for one hash.
    """
    rate = 136  # 1088-bit rate for Keccak-256
    state = [0] * 25
    # Multi-rate padding pad10*1 with the Keccak 0x01 domain suffix.
    padded = bytearray(data)
    padded.append(0x01)
    while len(padded) % rate != 0:
        padded.append(0x00)
    padded[-1] |= 0x80
    for offset in range(0, len(padded), rate):
        block = padded[offset : offset + rate]
        for lane in range(rate // 8):
            state[lane] ^= int.from_bytes(block[lane * 8 : lane * 8 + 8], "little")
        _keccak_f1600(state)
    digest = bytearray()
    while len(digest) < 32:
        for lane in range(rate // 8):
            digest += state[lane].to_bytes(8, "little")
            if len(digest) >= 32:
                break
        if len(digest) < 32:
            _keccak_f1600(state)
    return bytes(digest[:32])


def _jcs_dumps(obj: dict) -> str:
    """JSON Canonicalization Scheme (RFC 8785) for our request objects.

    Our MPP request values are strings, small integers, and nested
    dicts/lists with ASCII keys, for which sorted-keys compact JSON is
    byte-identical to full JCS (key order by UTF-16 code units equals
    ASCII order; no floats, no non-ASCII). Keep values in that class.
    """
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _rfc3339(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_rfc3339(value: str) -> float | None:
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return parsed.timestamp()


def _auth_param(value: str) -> str:
    """Quote an HTTP auth-param value (quoted-string, RFC 9110)."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


# In-memory fallback for MPP challenge bindings when the billing DB is
# unreachable (mirrors the replay-cache fallback: availability first,
# still correct within this process).
_mpp_challenges_memory: dict[str, dict] = {}
_mpp_challenges_lock = threading.Lock()


def _store_mpp_challenge(record: dict) -> None:
    try:
        billing.store_mpp_challenge(record)
        return
    except Exception:  # noqa: BLE001 — DB failure must not break payments
        log.warning("MPP challenge-store DB unavailable; using in-memory fallback")
    now = time.time()
    with _mpp_challenges_lock:
        for cid, existing in list(_mpp_challenges_memory.items()):
            if existing["expires_at"] <= now:
                del _mpp_challenges_memory[cid]
        _mpp_challenges_memory[record["id"]] = record


def _get_mpp_challenge(challenge_id: str) -> dict | None:
    try:
        return billing.get_mpp_challenge(challenge_id)
    except Exception:  # noqa: BLE001 — DB failure must not break payments
        log.warning("MPP challenge-store DB unavailable; using in-memory fallback")
    with _mpp_challenges_lock:
        return _mpp_challenges_memory.get(challenge_id)


def _consume_mpp_challenge(challenge_id: str) -> None:
    try:
        billing.consume_mpp_challenge(challenge_id)
        return
    except Exception:  # noqa: BLE001 — DB failure must not break payments
        log.warning("MPP challenge-store DB unavailable; using in-memory fallback")
    with _mpp_challenges_lock:
        _mpp_challenges_memory.pop(challenge_id, None)


def mpp_request_object(requirements: dict) -> dict:
    """The MPP evm charge ``request`` object for these requirements."""
    return {
        "amount": requirements["maxAmountRequired"],
        "currency": requirements["asset"],
        "recipient": requirements["payTo"],
        "description": requirements.get("description") or "",
        "methodDetails": {
            "chainId": BASE_CHAIN_ID,
            "permit2Address": PERMIT2_ADDRESS,
            "credentialTypes": list(MPP_CREDENTIAL_TYPES),
            "decimals": USDC_DECIMALS,
        },
    }


def mpp_challenge_header(requirements: dict, now: float | None = None) -> str:
    """Build (and store the binding for) a WWW-Authenticate: Payment value."""
    now = now if now is not None else time.time()
    resource = _resource_info(requirements)
    realm = urllib.parse.urlparse(resource["url"]).hostname or resource["url"]
    request_b64 = _b64url_nopad(_jcs_dumps(mpp_request_object(requirements)).encode())
    expires_at = now + MPP_CHALLENGE_TTL_SECONDS
    expires = _rfc3339(expires_at)
    challenge_id = secrets.token_urlsafe(32)
    _store_mpp_challenge(
        {
            "id": challenge_id,
            "realm": realm,
            "method": MPP_METHOD,
            "intent": MPP_INTENT,
            "request_b64": request_b64,
            "expires": expires,
            "expires_at": expires_at,
            "resource": resource["url"],
            "amount": requirements["maxAmountRequired"],
            "recipient": requirements["payTo"],
            "currency": requirements["asset"],
            "chain_id": BASE_CHAIN_ID,
        }
    )
    description = requirements.get("description") or ""
    return (
        f"Payment id={_auth_param(challenge_id)}, realm={_auth_param(realm)}, "
        f"method={_auth_param(MPP_METHOD)}, intent={_auth_param(MPP_INTENT)}, "
        f"expires={_auth_param(expires)}, description={_auth_param(description)}, "
        f"request={_auth_param(request_b64)}"
    )


def _is_payment_authorization(raw: str) -> bool:
    """True when an Authorization header carries the MPP Payment scheme."""
    parts = raw.strip().split(None, 1)
    return len(parts) == 2 and parts[0].lower() == "payment"


def decode_mpp_credential(raw: str) -> dict:
    """Decode an ``Authorization: Payment ...`` credential.

    Raises ValueError on any malformation. Returns the credential dict
    with ``challenge`` and ``payload`` objects (shape-checked here; the
    binding/terms checks live in verify_mpp_credential).
    """
    parts = raw.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "payment":
        raise ValueError("Authorization is not a Payment credential")
    token = parts[1].strip()
    try:
        padded = token + "=" * (-len(token) % 4)
        data = base64.urlsafe_b64decode(padded)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"MPP credential is not valid base64url: {exc}") from exc
    try:
        credential = json.loads(data)
    except json.JSONDecodeError as exc:
        raise ValueError(f"MPP credential is not valid JSON: {exc}") from exc
    if not isinstance(credential, dict):
        raise ValueError("MPP credential must be a JSON object")
    if not isinstance(credential.get("challenge"), dict):
        raise ValueError("MPP credential missing challenge")
    if not isinstance(credential.get("payload"), dict):
        raise ValueError("MPP credential missing payload")
    return credential


def verify_mpp_credential(
    credential: dict, requirements: dict, now: float | None = None
) -> tuple[dict | None, str | None]:
    """Verify an MPP credential against its stored challenge + our terms.

    Returns (payload, None) on success — payload is the x402 v2-shaped
    payment payload the facilitator path consumes — or (None, reason).
    Implements the MPP evm spec's server-side MUSTs that are local:
    challenge binding + echo match, expiry, terms match (recipient,
    exact amount, currency, chainId), authorization nonce bound to
    keccak256(challenge.id || challenge.realm), validity window. The
    remaining MUSTs (signature recovery, balance, submission, receipt,
    Transfer log) are delegated to the facilitator, the same trust
    anchor as the x402 path. The challenge is NOT consumed here; the
    caller consumes it when the replay claim lands.
    """
    now = now if now is not None else time.time()
    challenge = credential["challenge"]
    challenge_id = challenge.get("id")
    if not isinstance(challenge_id, str) or not challenge_id:
        return None, "MPP challenge id missing"
    record = _get_mpp_challenge(challenge_id)
    if record is None:
        return None, "unknown MPP challenge"
    # Binding: the echoed challenge must match what we issued, exactly.
    if (
        challenge.get("realm") != record["realm"]
        or challenge.get("method") != record["method"]
        or challenge.get("intent") != record["intent"]
        or challenge.get("request") != record["request_b64"]
        or challenge.get("expires") != record["expires"]
    ):
        return None, "MPP challenge echo mismatch"
    if now >= float(record["expires_at"]):
        return None, "MPP challenge expired"
    # Terms: the stored challenge must still describe THIS request's price
    # (a challenge minted for a cheaper resource must not pay for this one).
    if (
        str(record["amount"]) != str(requirements["maxAmountRequired"])
        or str(record["recipient"]).lower() != requirements["payTo"].lower()
        or str(record["currency"]).lower() != requirements["asset"].lower()
        or int(record["chain_id"]) != BASE_CHAIN_ID
    ):
        return None, "MPP challenge terms mismatch"
    payload = credential["payload"]
    if payload.get("type") != "authorization":
        return None, "unsupported MPP credential type"
    if str(payload.get("to", "")).lower() != str(record["recipient"]).lower():
        return None, "authorization recipient mismatch"
    try:
        value = int(str(payload.get("value", "")))
        valid_after = int(str(payload.get("validAfter", "")))
        valid_before = int(str(payload.get("validBefore", "")))
    except (TypeError, ValueError):
        return None, "invalid authorization fields"
    # MPP charge is exact-amount: value MUST equal the requested amount.
    if value != int(str(record["amount"])):
        return None, "authorization value mismatch"
    if not (valid_after <= now < valid_before):
        return None, "authorization outside validity window"
    # The authorization must die with the challenge. This also bounds the
    # replay-claim coverage: expires <= issued+300 <= claim_time+300, so
    # the 300s claim TTL always outlives the authorization (M-1), even
    # though MPP clients set validAfter to "0".
    if valid_before > float(record["expires_at"]):
        return None, "authorization validity exceeds challenge expiry"
    nonce = payload.get("nonce")
    expected_nonce = "0x" + _keccak256((challenge_id + record["realm"]).encode()).hex()
    if not isinstance(nonce, str) or nonce.lower() != expected_nonce:
        return None, "MPP nonce mismatch"
    signature = payload.get("signature")
    if not isinstance(signature, str) or not signature.startswith("0x") or len(signature) != 132:
        return None, "missing signature"
    try:
        bytes.fromhex(signature[2:])
    except ValueError:
        return None, "missing signature"
    signer = payload.get("from")
    if not isinstance(signer, str) or not signer:
        return None, "missing authorization signer"
    internal: dict = {
        "x402Version": X402_V2_VERSION,
        "resource": _resource_info(requirements),
        "accepted": v2_accepts_entry(requirements),
        "payload": {
            "signature": signature,
            "authorization": {
                "from": signer,
                "to": payload["to"],
                "value": str(value),
                "validAfter": str(valid_after),
                "validBefore": str(valid_before),
                "nonce": nonce,
            },
        },
    }
    extension = _bazaar_extension_for_requirements(requirements)
    if extension is not None:
        internal["extensions"] = {"bazaar": extension}
    return internal, None


def mpp_receipt_header(challenge_id: str, tx_hash: str, now: float | None = None) -> str:
    """The MPP Payment-Receipt header value for a settled MPP payment."""
    receipt = {
        "method": MPP_METHOD,
        "challengeId": challenge_id,
        "reference": tx_hash,
        "status": "success",
        "timestamp": _rfc3339(now if now is not None else time.time()),
        "chainId": BASE_CHAIN_ID,
    }
    return _b64url_nopad(json.dumps(receipt).encode())


# --------------------------------------------------------------------------
# 402 responses


# ---------------------------------------------------------------------------
# Canonical 402 challenge body.
# ---------------------------------------------------------------------------
# This exact shape is shared by all IOConnex MCP servers (search-mcp,
# doc-convert-mcp, price-tracker-mcp): a true x402 v2 PaymentRequired
# (x402Version 2, resource object, accepts[] array of v2 entries) with the
# v1 ``paymentRequirements`` retained alongside for v1 clients, the same
# ``error`` codes, and ``reason`` on every payment rejection. The v2
# ``accepts`` entries are derived from the v1 ``paymentRequirements`` so
# the two can never drift apart.

CHALLENGE_MESSAGE = (
    "This endpoint requires an x402 USDC micropayment on Base. "
    "Send a PAYMENT-SIGNATURE header (x402 v2) or an X-Payment header "
    "(x402 v1) with a base64-encoded signed EIP-3009 authorization "
    "('exact' scheme)."
)

CHALLENGE_MESSAGE_SOLANA = (
    "This endpoint requires an x402 USDC micropayment on Solana. "
    "Send a PAYMENT-SIGNATURE header (x402 v2) or an X-Payment header "
    "(x402 v1) with a base64-encoded 'exact' scheme payment: a "
    "partially-signed transaction with ComputeBudget SetComputeUnitLimit "
    "+ SetComputeUnitPrice instructions followed by a TransferChecked "
    "instruction (3-6 instructions total)."
)

CHALLENGE_MESSAGE_MULTI = (
    "This endpoint requires an x402 USDC micropayment (Base or Solana). "
    "Send a PAYMENT-SIGNATURE header (x402 v2) or an X-Payment header "
    "(x402 v1) with a base64-encoded 'exact' scheme payment for one of "
    "the accepted networks."
)


def _network_display(network: str) -> str:
    """Human network name for challenge copy."""
    if network == SOLANA_NETWORK:
        return "Solana"
    leg = EVM_LEGS.get(network)
    return leg["display"] if leg else network


def _challenge_message(entries: list[dict]) -> str:
    """Default challenge copy for these requirements entries.

    Single-leg Base/Solana challenges keep their historical copy
    byte-identical; multi-leg copy names the accepted networks
    dynamically (Card 57 delta 8). With Base+Solana configured the
    dynamic text reproduces CHALLENGE_MESSAGE_MULTI exactly.
    """
    if len(entries) == 1:
        network = entries[0].get("network")
        if network == SOLANA_NETWORK:
            return CHALLENGE_MESSAGE_SOLANA
        if network == NETWORK:
            return CHALLENGE_MESSAGE
        return (
            f"This endpoint requires an x402 USDC micropayment on "
            f"{_network_display(str(network))}. Send a PAYMENT-SIGNATURE "
            "header (x402 v2) with a base64-encoded signed EIP-3009 "
            "authorization ('exact' scheme)."
        )
    names = [_network_display(str(entry.get("network"))) for entry in entries]
    joined = " or ".join(names) if len(names) == 2 else ", ".join(names[:-1]) + f" or {names[-1]}"
    return (
        f"This endpoint requires an x402 USDC micropayment ({joined}). "
        "Send a PAYMENT-SIGNATURE header (x402 v2) or an X-Payment header "
        "(x402 v1) with a base64-encoded 'exact' scheme payment for one of "
        "the accepted networks."
    )


FACILITATOR_DOWN_MESSAGE = "Payment verification is temporarily unavailable; try again."


def challenge_content(
    error: str,
    requirements: dict | list[dict],
    reason: str | None = None,
    message: str | None = None,
) -> dict:
    """Build the canonical 402 body for an x402 payment rejection.

    The body is a true x402 v2 PaymentRequired (x402-foundation/x402 SDK
    shape): ``x402Version`` 2, a ``resource`` object, and ``accepts`` as
    an ARRAY of v2 PaymentRequirements entries. The v1
    ``paymentRequirements`` block is retained alongside so v1 clients keep
    working unchanged. ``error`` is one of ``payment_required`` /
    ``payment_invalid`` / ``duplicate_payment`` (or a repo-specific 402
    code like ``free_tier_exhausted``); ``reason`` carries the detail when
    known; ``message`` overrides the default challenge text.

    ``requirements`` is a single requirements dict or a list of
    per-network dicts; ``accepts`` carries one v2 entry per network.
    """
    if isinstance(requirements, list):
        entries = requirements
        multi = len(entries) > 1
    else:
        entries = [requirements]
        multi = False
    default_message = _challenge_message(entries)
    # The v1 block lists only legs the facilitator settles in v1
    # (Base/Solana); v2-only legs (Arbitrum/Polygon) must never be
    # offered to v1 clients, who would build payments CDP cannot
    # settle. With only v1-capable legs configured this is exactly
    # the pre-Card-57 body.
    v1_entries = [entry for entry in entries if _v1_capable(str(entry.get("network")))]
    content: dict = {
        "error": error,
        "message": message or default_message,
        "x402Version": X402_V2_VERSION,
        "resource": _resource_info(entries[0]),
        "accepts": [v2_accepts_entry(entry) for entry in entries],
        # v1 clients need this to build a valid payment.
        "paymentRequirements": v1_entries if multi else (v1_entries[0] if v1_entries else []),
    }
    # Bazaar discovery metadata (additive; one block describes the
    # resource — identical across network legs).
    extension = _bazaar_extension_for_requirements(entries[0])
    if extension is not None:
        content["extensions"] = {"bazaar": extension}
    if reason:
        content["reason"] = reason
    return content


def challenge_headers(content: dict, requirements: dict | list[dict]) -> dict[str, str]:
    """Headers for a 402 challenge response.

    PAYMENT-REQUIRED carries the base64-encoded v2 PaymentRequired (the
    foundation SDK's encodePaymentRequiredHeader: standard base64) — the
    header strict v2 checkers decode. WWW-Authenticate: x402 names the
    scheme for generic HTTP clients. The MPP Payment challenge is
    appended separately by _challenge_response (a second
    WWW-Authenticate value) when MPP is effective-enabled.
    """
    required = {
        "x402Version": X402_V2_VERSION,
        "resource": content["resource"],
        "accepts": content["accepts"],
    }
    if "extensions" in content:
        required["extensions"] = content["extensions"]
    if content.get("reason"):
        required["error"] = content["reason"]
    return {
        "PAYMENT-REQUIRED": base64.b64encode(json.dumps(required).encode()).decode(),
        "WWW-Authenticate": "x402",
    }


def _base_requirements(requirements: dict | list[dict]) -> dict | None:
    """The Base-leg requirements from a dict-or-list, for the MPP challenge."""
    entries = requirements if isinstance(requirements, list) else [requirements]
    for entry in entries:
        if entry.get("network") == NETWORK:
            return entry
    return None


def _challenge_response(content: dict, requirements: dict | list[dict]) -> JSONResponse:
    """A 402 JSONResponse with v2 headers (+ MPP challenge when enabled)."""
    response = JSONResponse(
        status_code=402,
        content=content,
        headers=challenge_headers(content, requirements),
    )
    if mpp_effective_enabled():
        base = _base_requirements(requirements)
        if base is not None:
            # Second WWW-Authenticate value: the MPP Payment challenge,
            # alongside (never replacing) the x402 challenge.
            response.headers.append("www-authenticate", mpp_challenge_header(base))
    return response


def _is_mcp_path(path: str) -> bool:
    return (
        path == "/mcp"
        or path.startswith("/mcp/")
        or path == "/paid/mcp"
        or path.startswith("/paid/mcp/")
    )


def _error_response(path: str, status_code: int, content: dict) -> JSONResponse:
    """REST error shape on REST paths; JSON-RPC envelope on /mcp.

    The 402 payment challenges deliberately keep the x402 wire shape on
    every path (the x402 protocol and the CDP Bazaar catalog depend on
    it); only the non-payment 429/503 errors are enveloped for MCP.
    """
    if _is_mcp_path(path):
        code = -32000 if status_code == 429 else -32603
        data = {k: v for k, v in content.items() if k != "message"}
        error: dict = {"code": code, "message": content.get("message", "Error")}
        if data:
            error["data"] = data
        return JSONResponse(
            status_code=status_code,
            content={"jsonrpc": "2.0", "id": None, "error": error},
        )
    return JSONResponse(status_code=status_code, content=content)


def payment_required_response(
    requirements: dict | list[dict], reason: str | None = None
) -> JSONResponse:
    return _challenge_response(
        challenge_content("payment_required", requirements, reason), requirements
    )


def payment_invalid_response(
    requirements: dict | list[dict], code: str, reason: str
) -> JSONResponse:
    return _challenge_response(challenge_content(code, requirements, reason), requirements)


def free_tier_exhausted_response(usage: dict, requirements: dict | list[dict]) -> JSONResponse:
    """HTTP 402 when the monthly free credit bucket is exhausted.

    Deliberately 402, NOT 429: 429 stays exclusive to the subscriber
    fair-use cap (``subscriber_monthly_cap_exceeded``). The body carries the
    same canonical x402 payment challenge so the caller can pay per call
    immediately, plus the free-tier usage fields.
    """
    content = challenge_content(
        "free_tier_exhausted",
        requirements,
        message=(
            f"Free tier exhausted: {usage['credits_used']} of {usage['free_limit']} "
            f"free credits used this month (resets {usage['reset_at']}). "
            "Pay per call with x402 or subscribe for $9/mo ($10 of calls included)."
        ),
    )
    content.update(
        {
            "credits_used": usage["credits_used"],
            "free_limit": usage["free_limit"],
            "resets_at": usage["reset_at"],
        }
    )
    return _challenge_response(content, requirements)


def subscriber_limit_response(usage: dict, path: str = "") -> JSONResponse:
    """HTTP 429 for a subscriber key that exceeded its monthly fair-use cap.

    Never silently serves: the body carries the credit cap, the current
    credit usage, the reset date (first of next month, UTC), and the x402
    per-call fallback so the subscriber can keep working right now.
    """
    return _error_response(
        path,
        429,
        {
            "error": "subscriber_monthly_cap_exceeded",
            "message": (
                f"Monthly fair-use credit cap reached: {usage['credits_used']} of "
                f"{usage['credit_limit']} credits used. Your allowance resets "
                f"on {usage['reset_at']}. You can keep using this endpoint "
                "right now by paying per call with x402 — resend the request "
                "without X-Subscriber-Key and include a signed PAYMENT-SIGNATURE "
                "(v2) or X-Payment (v1) header."
            ),
            "credits_used": usage["credits_used"],
            "credit_limit": usage["credit_limit"],
            "resets_at": usage["reset_at"],
        },
    )


# --------------------------------------------------------------------------
# Price resolution


def _default_price(description: str) -> tuple[Decimal, str]:
    return default_price_usdc(), description


async def _resolve_price(request: Request) -> tuple[Decimal, str] | None:
    """Resolve the USDC price + description for this request.

    Returns None for paths that are exempt from payment (discovery).
    Unparseable bodies fall back to the default price, never a 500.
    """
    path = request.url.path
    path_tool = _per_tool_name(path)
    if path_tool is not None:
        # Per-tool URL: the path fixes the tool and its price, whatever
        # the body carries (empty-body probes included). Discovery
        # methods on POST bodies still resolve free so initialize /
        # tools/list work pre-payment, as on /mcp — the single-tool
        # mount behind this URL is a real MCP endpoint now, and a
        # client must be able to handshake before it can pay.
        if request.method == "POST":
            try:
                body = json.loads(await request.body())
            except (ValueError, UnicodeDecodeError):
                body = None
            rpc_method = body.get("method") if isinstance(body, dict) else None
            if rpc_method in JSONRPC_DISCOVERY_METHODS or (
                isinstance(rpc_method, str) and rpc_method.startswith("notifications/")
            ):
                return None  # discovery stays free
        return tool_price_usdc(path_tool), TOOL_DESCRIPTIONS[path_tool]
    if path.startswith("/mcp") and request.method == "POST":
        try:
            body = json.loads(await request.body())
        except (ValueError, UnicodeDecodeError):
            return _default_price("mcp request")
        if not isinstance(body, dict):
            return _default_price("mcp request")
        method = body.get("method")
        if method in JSONRPC_DISCOVERY_METHODS or (
            isinstance(method, str) and method.startswith("notifications/")
        ):
            return None  # discovery stays free
        if method == "tools/call":
            params = body.get("params")
            tool = params.get("name") if isinstance(params, dict) else None
            if isinstance(tool, str) and tool in TOOL_PRICE_DEFAULTS:
                return tool_price_usdc(tool), TOOL_DESCRIPTIONS[tool]
            return _default_price(f"mcp tools/call {tool!r}")
        return _default_price(f"mcp {method}")
    tool = REST_TOOL_MAP.get(path)
    if tool is not None:
        return tool_price_usdc(tool), TOOL_DESCRIPTIONS[tool]
    if path.startswith("/billing"):
        # Billing flow has its own enablement logic; never x402-gated.
        return None
    if path == "/paid" or path.startswith(PAID_ROUTE_PREFIX):
        # Unknown /paid/* path (aggregate /paid/mcp, unknown tool,
        # trailing-slash forms, ...): no route serves it, so it must
        # never be challenged — a payer would settle into a 404
        # (settle-then-404 class, REST-alias round 2026-12-04). The
        # middleware challenges only known paid paths (REST_TOOL_MAP
        # + per-tool aliases, resolved above); anything else under
        # /paid/ passes through and the router answers 404. Mirrored
        # in _classify_request.
        return None
    # Any other unknown path is likewise unservable (every served
    # POST route is in REST_TOOL_MAP, proven by
    # test_every_rest_route_prices_from_the_map): never challenged,
    # so no payer can settle into a 404. The generic fallback price
    # now applies only inside /mcp handling above, where the MCP
    # layer itself serves the response. Mirrored in
    # _classify_request.
    return None


# --------------------------------------------------------------------------
# Free tier + usage analytics helpers


# Cloudflare edge IP ranges, hardcoded 2026-10-01 from
# https://www.cloudflare.com/ips-v4 and https://www.cloudflare.com/ips-v6.
# Single source of truth: rest_app imports these (x402 must not import
# rest_app — the dependency runs the other way). Refresh these if Cloudflare
# publishes an update; stale ranges would silently disable the
# CF-Connecting-IP fast path below (failing safe to the peer, no hole).
_CLOUDFLARE_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        # IPv4
        "173.245.48.0/20",
        "103.21.244.0/22",
        "103.22.200.0/22",
        "103.31.4.0/22",
        "141.101.64.0/18",
        "108.162.192.0/18",
        "190.93.240.0/20",
        "188.114.96.0/20",
        "197.234.240.0/22",
        "198.41.128.0/17",
        "162.158.0.0/15",
        "104.16.0.0/13",
        "104.24.0.0/14",
        "172.64.0.0/13",
        "131.0.72.0/22",
        # IPv6
        "2400:cb00::/32",
        "2606:4700::/32",
        "2803:f800::/32",
        "2405:b500::/32",
        "2405:8100::/32",
        "2a06:98c0::/29",
        "2c0f:f248::/32",
    )
)


def _peer_is_cloudflare(peer: str) -> bool:
    """True when the direct TCP peer is a Cloudflare edge IP."""
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(addr in net for net in _CLOUDFLARE_NETWORKS)


def client_ip(request: Request) -> str:
    """Client IP for the monthly free credit bucket, proxy-aware (M-3).

    Render terminates TLS at its proxy and appends the original client
    address to ``X-Forwarded-For``; the first entry is trusted ONLY when the
    direct TCP peer is a non-global address (i.e. we really are behind the
    proxy). A client connecting directly always has a global peer address, so
    a spoofed XFF from a direct connection is ignored — and the bucket can no
    longer be reset at will by rotating the header. An unparseable peer (the
    TestClient's ``"testclient"``) means a test harness, where XFF is trusted
    as before. Falls back to the socket peer when the header is absent (local
    dev / tests). The bucket stores only the SHA-256 of this value, never the
    raw IP.

    When the domain is proxied through Cloudflare, the direct TCP peer is a
    Cloudflare edge IP and ``CF-Connecting-IP`` carries the real client
    address — it is trusted ONLY for verifiably Cloudflare peers, so spoofing
    from any other peer is impossible. Without the header we fall back to the
    peer (never XFF: Cloudflare appends to XFF, so its first entry is
    client-spoofable).
    """
    peer = request.client.host if request.client else ""
    if _peer_is_cloudflare(peer):
        # Proxied through Cloudflare: CF-Connecting-IP carries the real
        # client IP. Honored ONLY when the TCP peer is verifiably a
        # Cloudflare edge IP.
        cf_ip = request.headers.get("cf-connecting-ip", "").strip()
        if cf_ip:
            try:
                ipaddress.ip_address(cf_ip)
                return cf_ip
            except ValueError:
                pass  # garbage header: fall through to existing logic
    xff = request.headers.get("x-forwarded-for", "")
    try:
        behind_proxy = not ipaddress.ip_address(peer).is_global
    except ValueError:
        behind_proxy = True  # test harness (e.g. TestClient): no real peer
    if behind_proxy and xff:
        first = xff.split(",")[0].strip()
        if first:
            try:
                ipaddress.ip_address(first)
                return first
            except ValueError:
                pass  # garbage XFF value: fall through to the peer
    return peer or "unknown"


async def _classify_request(request: Request) -> dict:
    """Classify a request for metering + usage analytics.

    Mirrors ``_resolve_price`` for pricing (same price map, same exemptions)
    and adds a stable ``tool`` label for the analytics rollups. ``/billing``
    paths never reach here (dispatch skips them before metering).

    Returns ``{"priced": True, "price", "description", "tool"}`` for metered
    calls or ``{"priced": False, "tool"}`` for free discovery calls (counted
    in analytics as free/0).
    """
    path = request.url.path
    path_tool = _per_tool_name(path)
    if path_tool is not None:
        # Per-tool URL: path-authoritative pricing (mirrors
        # _resolve_price). Discovery methods stay free so the
        # single-tool mount can handshake pre-payment.
        if request.method == "POST":
            try:
                body = json.loads(await request.body())
            except (ValueError, UnicodeDecodeError):
                body = None
            rpc_method = body.get("method") if isinstance(body, dict) else None
            if rpc_method in JSONRPC_DISCOVERY_METHODS or (
                isinstance(rpc_method, str) and rpc_method.startswith("notifications/")
            ):
                return {"priced": False, "tool": "mcp_discovery"}
        return {
            "priced": True,
            "price": tool_price_usdc(path_tool),
            "description": TOOL_DESCRIPTIONS[path_tool],
            "tool": path_tool,
        }
    if path.startswith("/mcp") and request.method == "POST":
        try:
            body = json.loads(await request.body())
        except (ValueError, UnicodeDecodeError):
            body = None
        if not isinstance(body, dict):
            price, description = _default_price("mcp request")
            return {
                "priced": True,
                "price": price,
                "description": description,
                "tool": "mcp_request",
            }
        method = body.get("method")
        if method in JSONRPC_DISCOVERY_METHODS or (
            isinstance(method, str) and method.startswith("notifications/")
        ):
            return {"priced": False, "tool": "mcp_discovery"}
        if method == "tools/call":
            params = body.get("params")
            tool = params.get("name") if isinstance(params, dict) else None
            if isinstance(tool, str) and tool in TOOL_PRICE_DEFAULTS:
                return {
                    "priced": True,
                    "price": tool_price_usdc(tool),
                    "description": TOOL_DESCRIPTIONS[tool],
                    "tool": tool,
                }
            price, description = _default_price(f"mcp tools/call {tool!r}")
            return {
                "priced": True,
                "price": price,
                "description": description,
                "tool": "mcp_tools/call",
            }
        price, description = _default_price(f"mcp {method}")
        label = f"mcp:{method}" if isinstance(method, str) else "mcp_request"
        return {"priced": True, "price": price, "description": description, "tool": label}
    tool = REST_TOOL_MAP.get(path)
    if tool is not None:
        return {
            "priced": True,
            "price": tool_price_usdc(tool),
            "description": TOOL_DESCRIPTIONS[tool],
            "tool": tool,
        }
    if path == "/paid" or path.startswith(PAID_ROUTE_PREFIX):
        # Unknown /paid/* path: unservable, never challenged (mirrors
        # _resolve_price) — counted as free/0 like discovery probes.
        return {"priced": False, "tool": "paid_unknown"}
    # Any other unknown path: likewise unservable, never challenged
    # (mirrors _resolve_price) — counted as free/0.
    return {"priced": False, "tool": "rest_unknown"}


def _safe_record(tool: str, plan_type: str, credits: float) -> None:
    """Roll one served call into usage analytics. Never breaks serving.

    Analytics is best-effort observability: a DB hiccup is logged and the
    request still serves.
    """
    try:
        billing.record_usage_rollup(tool, plan_type, credits)
    except Exception:  # noqa: BLE001
        log.warning("usage analytics record failed", exc_info=True)


# --------------------------------------------------------------------------
# Middleware


class X402PaymentMiddleware(BaseHTTPMiddleware):
    """Metering: subscriber key -> x402 per-call -> monthly free bucket.

    Order per request (all at this one hook point, REST + MCP alike):
      1. valid ``X-Subscriber-Key`` -> subscriber path (monthly credit cap,
         429 ``subscriber_monthly_cap_exceeded`` — untouched by the free tier);
      2. ``X-Payment`` present -> x402 verify/settle flow (exempt from every
         cap, including the free bucket);
      3. else -> monthly free credit bucket keyed by client IP (402
         ``free_tier_exhausted`` when spent; ``FREE_TIER_ENABLED=false``
         skips straight to the x402 402 challenge);
      4. exempt/discovery paths serve free; ``/billing/*`` is never
         metered and never counted.

    Every served call on a metered path is rolled into ``usage_daily``
    (free/subscriber/x402), best-effort — analytics never breaks serving.
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if any(path == p or path.startswith(p + "/") for p in EXEMPT_PREFIXES):
            return await call_next(request)
        if path.startswith("/billing"):
            # Billing/admin flow has its own enablement logic: never
            # x402-gated, never free-tiered, never counted in analytics.
            return await call_next(request)
        if path.startswith("/mcp") and request.method == "GET":
            # MCP discovery/info GETs stay free; counted as free/0.
            _safe_record("mcp_discovery", "free", 0.0)
            return await call_next(request)
        if not x402_effective_enabled():
            # Payments off: everything serves; counted as free/0.
            classified = await _classify_request(request)
            _safe_record(classified["tool"], "free", 0.0)
            return await call_next(request)

        # Stripe subscriber bypass: valid key -> no per-call charge, but the
        # monthly fair-use CREDIT cap still applies (see
        # billing.record_subscriber_usage). The cost of this call is derived
        # from the same per-tool price map the x402 flow charges from — no
        # duplicated price table. The cap covers every subscriber-key-
        # authenticated call (REST and MCP) because all of them pass through
        # this middleware. Invalid/expired key falls through to the normal
        # x402 flow (not an error). x402 per-call payers are never capped.
        sub_key = request.headers.get("x-subscriber-key")
        if sub_key and billing.valid_subscriber_key(sub_key):
            resolved = await _resolve_price(request)
            classified = await _classify_request(request)
            cost = price_to_credits(resolved[0]) if resolved is not None else 0.0
            usage = billing.record_subscriber_usage(sub_key, cost)
            if not usage["allowed"]:
                return subscriber_limit_response(usage, path)
            response = await call_next(request)
            _safe_record(classified["tool"], "subscriber", cost)
            return response

        classified = await _classify_request(request)
        if not classified["priced"]:
            # JSON-RPC discovery: free, counted as free/0.
            response = await call_next(request)
            _safe_record(classified["tool"], "free", 0.0)
            return response

        price, description, tool = (
            classified["price"],
            classified["description"],
            classified["tool"],
        )
        # Solana fee payer discovery is lazy (plan §3b): resolve it before
        # building the challenge so the Solana leg can be offered at all.
        if SOLANA_NETWORK in requested_networks() and not solana_fee_payer():
            await resolve_solana_fee_payer()

        requirements_list = build_requirements_list(price, str(request.url), description, tool=tool)
        if not requirements_list:
            # x402 is enabled but no leg is servable right now (e.g. the
            # Solana fee payer could not be resolved): fail closed rather
            # than serve a paid endpoint for free.
            log.error("x402 enabled but no servable network legs — failing closed")
            return _error_response(
                path,
                503,
                {
                    "error": "payment_verification_unavailable",
                    "message": FACILITATOR_DOWN_MESSAGE,
                },
            )
        # Credential resolution: X-Payment (v1/v2) -> PAYMENT-SIGNATURE
        # (v2) -> Authorization: Payment (MPP, only when effective-enabled;
        # a Payment credential while MPP is off counts as NO credential,
        # fail-closed). A non-Payment Authorization (e.g. Bearer) is not a
        # payment credential and is ignored.
        raw_x_payment = request.headers.get("x-payment")
        raw_payment_signature = request.headers.get("payment-signature")
        raw_authorization = request.headers.get("authorization", "")
        mpp_on = mpp_effective_enabled()
        raw_mpp = (
            raw_authorization if (mpp_on and _is_payment_authorization(raw_authorization)) else None
        )
        has_credential = bool(raw_x_payment or raw_payment_signature or raw_mpp)

        # Wrong-method calls to a paid REST path can never be served (the
        # routes are POST-only), so challenge with 402 here instead of
        # letting the call draw free-tier credit and die with the router's
        # 405. A caller WITH a payment credential falls through to the
        # normal flow below, where the router's 405 is the correct answer
        # for a paid-but-wrong-method call.
        if request.method != "POST" and path in REST_TOOL_MAP and not has_credential:
            return payment_required_response(requirements_list)
        requirements_by_network = {entry["network"]: entry for entry in requirements_list}
        # Single-network callers (and the no-payment challenge below) keep
        # the original single-requirements shape via the collapsing list.
        requirements = requirements_list[0]

        if has_credential:
            mpp_challenge_id: str | None = None
            if raw_mpp:
                try:
                    credential = decode_mpp_credential(raw_mpp)
                except ValueError as exc:
                    return payment_required_response(requirements_list, reason=str(exc))
                leg = requirements_by_network.get(NETWORK)
                if leg is None:
                    return payment_invalid_response(
                        requirements_list, "payment_invalid", "unsupported network"
                    )
                payment, mpp_reason = verify_mpp_credential(credential, leg)
                if mpp_reason or payment is None:
                    return payment_invalid_response(requirements, "payment_invalid", mpp_reason)
                requirements = leg
                mpp_challenge_id = credential["challenge"]["id"]
            else:
                if raw_x_payment:
                    payment = decode_x_payment(raw_x_payment)
                    if payment is None:
                        return payment_required_response(
                            requirements_list,
                            reason="X-Payment header is not valid base64-encoded JSON",
                        )
                else:
                    payment = decode_payment_signature(raw_payment_signature or "")
                    if payment is None:
                        return payment_required_response(
                            requirements_list,
                            reason="PAYMENT-SIGNATURE header is not valid base64-encoded JSON",
                        )
                    if _payload_version(payment) != X402_V2_VERSION:
                        return payment_required_response(
                            requirements_list,
                            reason="PAYMENT-SIGNATURE requires x402Version 2",
                        )
                # Select the requirements for the network the client actually
                # paid on (plan §4b.4); an unknown network is rejected outright.
                # v2 payloads assert the network inside ``accepted`` (CAIP-2);
                # _internal_network maps both placements to the internal name.
                raw_network = _payload_network_raw(payment)
                network = _internal_network(raw_network)
                leg = requirements_by_network.get(network) if network else None
                if leg is None and raw_network is None:
                    # No network asserted: fall back to the Base requirements
                    # so the EVM sanity checks report the mismatch, as before.
                    leg = requirements_by_network.get(NETWORK)
                if leg is None and len(requirements_list) == 1:
                    # Single-network configs keep their exact pre-port behavior:
                    # the one servable leg's sanity checks report the mismatch
                    # (e.g. 'unsupported network (want "base")'), as before.
                    leg = requirements_list[0]
                if leg is None:
                    return payment_invalid_response(
                        requirements_list, "payment_invalid", "unsupported network"
                    )
                requirements = leg
                failure = sanity_check_for_network(payment, requirements)
                if failure is not None:
                    return payment_invalid_response(requirements, "payment_invalid", failure)
            if claim_replay_keys(replay_keys_for(payment, requirements)):
                return payment_invalid_response(
                    requirements_list,
                    "duplicate_payment",
                    "this payment signature was already used",
                )
            if mpp_challenge_id is not None:
                # The challenge is spent with the replay claim: a facilitator
                # rejection from here needs a fresh challenge (the 402 below
                # carries one), never a reuse of this binding.
                _consume_mpp_challenge(mpp_challenge_id)
            try:
                is_valid, invalid_reason, payer = await facilitator_verify(payment, requirements)
            except FacilitatorUnavailable:
                # Fail closed: never serve paid content without verification.
                return _error_response(
                    path,
                    503,
                    {
                        "error": "payment_verification_unavailable",
                        "message": FACILITATOR_DOWN_MESSAGE,
                    },
                )
            if not is_valid:
                return payment_invalid_response(
                    requirements,
                    "payment_invalid",
                    invalid_reason or "facilitator rejected the payment",
                )

            response = await call_next(request)

            # Settle after serving. A settle failure is logged loudly (money may be
            # lost) but never fails the already-served request.
            atomic = requirements["maxAmountRequired"]
            try:
                result = await facilitator_settle(payment, requirements)
            except FacilitatorUnavailable as exc:
                log.error(
                    "x402 SETTLE FAILED (facilitator unreachable): %s — "
                    "payer=%s amount_atomic=%s — payment may be unclaimed",
                    exc,
                    payer,
                    atomic,
                )
            else:
                if result["success"]:
                    log.info(
                        "x402 settled: tx=%s payer=%s amount_atomic=%s",
                        result["transaction"],
                        result["payer"] or payer,
                        atomic,
                    )
                    # Receipts ride only on a successful settle: MPP
                    # payments get Payment-Receipt, x402 v2 payments
                    # PAYMENT-RESPONSE. v1 behavior is unchanged.
                    if mpp_challenge_id is not None:
                        response.headers["Payment-Receipt"] = mpp_receipt_header(
                            mpp_challenge_id, result["transaction"] or ""
                        )
                    elif _payload_version(payment) == X402_V2_VERSION:
                        response.headers["PAYMENT-RESPONSE"] = payment_response_header(
                            result, requirements
                        )
                else:
                    log.error(
                        "x402 SETTLE FAILED: error=%s payer=%s amount_atomic=%s — "
                        "payment may be unclaimed",
                        result["errorReason"],
                        result["payer"] or payer,
                        atomic,
                    )
            # x402 payers are recorded at list price: the credits that WOULD
            # have been charged.
            _safe_record(tool, "x402", price_to_credits(price))
            return response

        # No payment credential: the monthly free bucket. Denied/exhausted calls never
        # consume credits; the deduction happens here, before serving, exactly
        # like the subscriber cap.
        # Always-paid aliases never draw from the free bucket: without
        # a valid payment they fall through to the 402 challenge
        # below, so directory checkers and router dispatch see a price.
        if billing.free_tier_enabled() and not path.startswith(PAID_ROUTE_PREFIX):
            cost = price_to_credits(price)
            usage = billing.record_free_tier_usage(client_ip(request), cost)
            if not usage["allowed"]:
                return free_tier_exhausted_response(usage, requirements_list)
            response = await call_next(request)
            _safe_record(tool, "free", cost)
            return response

        # Free tier killed: straight to the x402 402 challenge.
        return payment_required_response(requirements_list)


# --------------------------------------------------------------------------
# Startup


def warn_if_payments_live() -> None:
    if x402_enabled() and not x402_effective_enabled():
        log.error(
            "X402_ENABLED=true but X402_PAY_TO / X402_FACILITATOR_URL incomplete — "
            "x402 DISABLED (fail closed). Set the missing config or flip the flag off."
        )
    elif x402_effective_enabled():
        servable = valid_networks()
        if NETWORK in servable:
            log.warning(
                "X402 payments LIVE — real USDC charges on Base. "
                "Confirm AZ LLC is formed before the first dollar arrives."
            )
        for evm_name in (ARBITRUM_NETWORK, POLYGON_NETWORK, *TESTNET_NETWORKS):
            if evm_name in servable:
                if evm_name in TESTNET_NETWORKS:
                    log.warning(
                        "X402 %s leg LIVE on TESTNET — test USDC only, no real charges.",
                        _network_display(evm_name),
                    )
                else:
                    log.warning(
                        "X402 payments LIVE — real USDC charges on %s. "
                        "Confirm AZ LLC is formed before the first dollar arrives.",
                        _network_display(evm_name),
                    )
        if SOLANA_NETWORK in servable:
            if solana_facilitator_url() == DEFAULT_FACILITATOR_URL:
                log.warning(
                    "X402 Solana leg LIVE against %s — that default facilitator is "
                    "Base Sepolia only; Solana needs the CDP facilitator + keys.",
                    DEFAULT_FACILITATOR_URL,
                )
            else:
                if SOLANA_NETWORK == SOLANA_DEVNET:
                    log.warning("X402 Solana leg LIVE on DEVNET — test USDC only, no real charges.")
                else:
                    log.warning(
                        "X402 payments LIVE — real USDC charges on Solana. "
                        "Confirm AZ LLC is formed before the first dollar arrives."
                    )
    if mpp_enabled_flag() and not mpp_effective_enabled():
        log.error(
            "MPP_ENABLED=true but the x402 Base leg is not valid — MPP-evm "
            "acceptance DISABLED (fail closed)."
        )
    if mpp_effective_enabled():
        log.warning(
            "MPP-evm acceptance LIVE — Authorization: Payment credentials "
            "accepted for Base USDC charges alongside x402."
        )
    if billing.stripe_flag_on() and not billing.stripe_effective_enabled():
        log.error(
            "STRIPE_ENABLED=true but STRIPE_SECRET_KEY / STRIPE_WEBHOOK_SECRET / "
            "STRIPE_PRICE_ID incomplete — Stripe DISABLED (fail closed)."
        )
    elif billing.stripe_effective_enabled():
        log.warning("Stripe billing LIVE — checkout and webhook endpoints active.")


# Backwards compatibility for the old stub API (kept for tests/imports).
def verify_payment_stub(payment: dict, price: Decimal, pay_to: str) -> bool:  # noqa: ANN001, ANN202
    """Deprecated stub — replaced by facilitator-backed verification."""
    log.warning("verify_payment_stub is deprecated; use facilitator_verify instead")
    return False


def warn_if_stub_enabled() -> None:  # noqa: ANN202
    """Deprecated — replaced by warn_if_payments_live."""
    warn_if_payments_live()


# Re-export for tests without importing the private name.
__all__ = [
    "X402PaymentMiddleware",
    "warn_if_payments_live",
    "x402_effective_enabled",
    "x402_enabled",
    "x402_pay_to",
    "x402_facilitator_url",
    "tool_price_usdc",
    "default_price_usdc",
    "usdc_to_atomic",
    "build_payment_requirements",
    "build_requirements_list",
    "decode_x_payment",
    "sanity_check_failure",
    "sanity_check_solana_failure",
    "sanity_check_for_network",
    "replay_key_for",
    "resolve_solana_fee_payer",
    "network_configs",
    "valid_networks",
    "requested_networks",
    "x402_pay_to_solana",
    "solana_facilitator_url",
    "check_replay",
    "mint_cdp_jwt",
    "facilitator_verify",
    "facilitator_settle",
    "FacilitatorUnavailable",
    "payment_required_response",
    "payment_invalid_response",
    "subscriber_limit_response",
    "free_tier_exhausted_response",
    "client_ip",
    "price_to_credits",
    "build_discovery_manifest",
    "USDC_BASE_ADDRESS",
    "TOOL_PRICE_DEFAULTS",
]
