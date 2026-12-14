"""Bazaar discovery metadata (manifest-hygiene pass, 2026-10-21).

Covers: the discovery manifest served at BOTH /.well-known/x402 and
/.well-known/x402.json with identical content; x402 v1 ``outputSchema``
inside paymentRequirements; x402 v2 ``extensions.bazaar`` on 402
challenges; and the additive-only guarantee (legacy challenge fields and
free-tier behavior unchanged).

Format references (verified against primary sources 2026-10-21): the x402
Python SDK (x402/extensions/bazaar — ``declare_discovery_extension`` /
``declare_mcp_discovery_extension`` in resource_service.py, types.py, and
the "V1 Support" extractor contract) and CDP docs "Get discovered
(Bazaar)".
"""

from decimal import Decimal

import jsonschema
import pytest
from fastapi.testclient import TestClient

from price_tracker import affiliate as affiliate_mod
from price_tracker import bestprice as bestprice_mod
from price_tracker import price as price_mod
from price_tracker import x402 as x402_mod
from price_tracker.rest_app import create_app

from .test_payments import _mock_facilitator, _x_payment_header

PAY_TO = "0xAbC1230000000000000000000000000000000000"
PRODUCT_URL = "https://ioconnex.dev/demo/product"


@pytest.fixture(autouse=True)
def _isolated_billing_db(monkeypatch, tmp_path):
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "billing.db"))


def _enable(monkeypatch, **over):
    env = {
        "X402_ENABLED": "true",
        "X402_PAY_TO": PAY_TO,
        "X402_FACILITATOR_URL": "https://x402.test/facilitator",
        "FREE_TIER_ENABLED": "false",
    }
    env.update(over)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def _validate_bazaar(extension):
    """The extension's info block must validate against its own schema."""
    jsonschema.validate(extension["info"], extension["schema"])
    assert extension["schema"]["required"] == ["input"]


# ------------------------------------------------------------- manifest


def test_manifest_served_at_both_paths_identically():
    xc = TestClient(create_app())
    bare = xc.get("/.well-known/x402")
    dotted = xc.get("/.well-known/x402.json")
    assert bare.status_code == dotted.status_code == 200
    assert bare.json() == dotted.json()
    tools = bare.json()["tools"]
    assert tools["check_price"]["price_usdc"] == "0.008"
    assert tools["check_price"]["rest_path"] == "/price"
    assert tools["make_affiliate_link"]["rest_path"] == "/affiliate"


# ------------------------------------------------------- v1 outputSchema


def test_requirements_carry_output_schema_for_rest_routes():
    req = x402_mod.build_payment_requirements(
        Decimal("0.008"),
        "https://prices.ioconnex.dev/price",
        x402_mod.TOOL_DESCRIPTIONS["check_price"],
        PAY_TO,
    )
    schema = req["outputSchema"]
    assert schema["input"]["type"] == "http"
    assert schema["input"]["method"] == "POST"
    assert schema["input"]["discoverable"] is True
    assert schema["input"]["bodyFields"] == {"url": PRODUCT_URL}
    assert "price" in schema["output"]["required"]


def test_requirements_carry_output_schema_for_mcp_tool_call():
    # No explicit tool: the description prefix identifies it.
    req = x402_mod.build_payment_requirements(
        Decimal("0.005"),
        "https://prices.ioconnex.dev/mcp",
        x402_mod.TOOL_DESCRIPTIONS["make_affiliate_link"],
        PAY_TO,
    )
    body = req["outputSchema"]["input"]["bodyFields"]
    assert body["method"] == "tools/call"
    assert body["params"]["name"] == "make_affiliate_link"
    assert body["params"]["arguments"]["tag"] == "mytag-20"
    assert req["outputSchema"]["output"] == {"type": "string"}


def test_no_output_schema_for_uncatalogued_resources():
    req = x402_mod.build_payment_requirements(
        Decimal("0.01"), "https://prices.ioconnex.dev/other", "/other", PAY_TO
    )
    assert "outputSchema" not in req


# ------------------------------------------------------ v2 extensions


def test_extensions_bazaar_http_and_mcp_forms_validate():
    http_ext = x402_mod._bazaar_extension("https://prices.ioconnex.dev/affiliate", "")
    _validate_bazaar(http_ext)
    assert http_ext["info"]["input"]["type"] == "http"
    assert http_ext["info"]["input"]["method"] == "POST"
    assert http_ext["info"]["input"]["body"]["tag"] == "mytag-20"

    mcp_ext = x402_mod._bazaar_extension(
        "https://prices.ioconnex.dev/mcp", "", tool_name="check_price"
    )
    _validate_bazaar(mcp_ext)
    # MCP resources are declared in the HTTP input form (type:"mcp" left
    # CDP's validator no HTTP method to check — "input type is not http"
    # — and no /paid/mcp resource ever cataloged despite settled
    # payments; doc-convert live-verified 2026-11-21). The declared body
    # is the JSON-RPC tools/call envelope the route actually accepts.
    assert mcp_ext["info"]["input"]["type"] == "http"
    assert mcp_ext["info"]["input"]["method"] == "POST"
    assert mcp_ext["info"]["input"]["bodyType"] == "json"
    body = mcp_ext["info"]["input"]["body"]
    assert body["jsonrpc"] == "2.0"
    assert body["method"] == "tools/call"
    assert body["params"]["name"] == "check_price"
    assert body["params"]["arguments"] == {"url": PRODUCT_URL}
    # The schema's arguments block is the tool's own input schema.
    schema_args = mcp_ext["schema"]["properties"]["input"]["properties"]["body"]["properties"][
        "params"
    ]["properties"]["arguments"]
    assert schema_args["required"] == ["url"]


def test_challenge_carries_extensions_for_rest_route(monkeypatch):
    _enable(monkeypatch)
    xc = TestClient(create_app())
    resp = xc.post("/price", json={"url": PRODUCT_URL})
    assert resp.status_code == 402
    body = resp.json()
    # v2 challenge fields (accepts[] array, CAIP-2 network).
    assert body["error"] == "payment_required"
    assert body["accepts"][0]["payTo"] == PAY_TO
    assert body["accepts"][0]["amount"] == "8000"
    assert body["paymentRequirements"]["outputSchema"]["input"]["method"] == "POST"
    # New additive block.
    bazaar = body["extensions"]["bazaar"]
    _validate_bazaar(bazaar)
    assert bazaar["info"]["input"]["type"] == "http"
    assert bazaar["info"]["input"]["body"] == {"url": PRODUCT_URL}


def test_challenge_carries_extensions_for_mcp_tool_call(monkeypatch):
    _enable(monkeypatch)
    xc = TestClient(create_app())
    resp = xc.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "make_affiliate_link",
                "arguments": {"url": PRODUCT_URL, "tag": "mytag-20"},
            },
        },
    )
    assert resp.status_code == 402
    bazaar = resp.json()["extensions"]["bazaar"]
    _validate_bazaar(bazaar)
    assert bazaar["info"]["input"]["type"] == "http"
    assert bazaar["info"]["input"]["method"] == "POST"
    assert bazaar["info"]["input"]["body"]["params"]["name"] == "make_affiliate_link"


def test_challenge_without_resource_has_no_extensions():
    requirements = {
        "maxAmountRequired": "8000",
        "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        "network": "base",
        "payTo": PAY_TO,
        "scheme": "exact",
    }
    content = x402_mod.challenge_content("payment_required", requirements)
    assert "extensions" not in content


def test_free_tier_behavior_unchanged(monkeypatch):
    _enable(monkeypatch, FREE_TIER_ENABLED="true")
    monkeypatch.setattr(
        price_mod,
        "check_price",
        lambda url: price_mod.PriceInfo(
            price=42.0, currency="USD", title="T", availability=None, source="test"
        ),
    )
    xc = TestClient(create_app())
    resp = xc.post("/price", json={"url": PRODUCT_URL})
    assert resp.status_code == 200
    assert resp.json()["price"] == 42.0


# --------------------------------------- per-tool paid MCP aliases (2026-12-04)
#
# Regression: /paid/mcp/<tool> aliases were missing from the price and
# bazaar maps, so their 402s charged the generic fallback price with no
# extensions.bazaar — CDP discovery never credited settled tools/call
# payments against these catalog resources (attribution gap).

_ALIAS_CASES = [
    ("check_price", "8000", {"url": PRODUCT_URL}),
    ("make_affiliate_link", "5000", {"url": PRODUCT_URL, "tag": "mytag-20"}),
    ("find_best_price", "30000", {"query": "widget"}),
]


def _decode_payment_required(resp):
    import base64
    import json

    raw = resp.headers["payment-required"]
    return json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))


@pytest.mark.parametrize("tool,amount,body", _ALIAS_CASES)
def test_paid_mcp_alias_challenge_price_and_bazaar(monkeypatch, tool, amount, body):
    _enable(monkeypatch)
    xc = TestClient(create_app())
    resp = xc.post(f"/paid/mcp/{tool}", json=body)
    assert resp.status_code == 402
    challenge = _decode_payment_required(resp)
    assert challenge["resource"]["url"].endswith(f"/paid/mcp/{tool}")
    assert challenge["accepts"][0]["amount"] == amount
    bazaar = challenge["extensions"]["bazaar"]
    _validate_bazaar(bazaar)
    assert bazaar["info"]["input"]["type"] == "http"
    assert bazaar["info"]["input"]["method"] == "POST"
    assert bazaar["info"]["input"]["body"]["method"] == "tools/call"
    assert bazaar["info"]["input"]["body"]["params"]["name"] == tool
    # Body carries the same extension + v1 outputSchema envelope.
    assert resp.json()["extensions"]["bazaar"]["info"]["input"]["body"]["params"]["name"] == tool
    envelope = resp.json()["paymentRequirements"]["outputSchema"]["input"]["bodyFields"]
    assert envelope["method"] == "tools/call"
    assert envelope["params"]["name"] == tool


@pytest.mark.parametrize("tool,amount,body", _ALIAS_CASES)
def test_paid_mcp_alias_get_probe_gets_challenge(monkeypatch, tool, amount, body):
    # Directory indexers probe unpaid; a GET must answer the 402 challenge
    # (with bazaar metadata), not fall through to the router.
    _enable(monkeypatch)
    xc = TestClient(create_app())
    resp = xc.get(f"/paid/mcp/{tool}")
    assert resp.status_code == 402
    challenge = _decode_payment_required(resp)
    assert challenge["accepts"][0]["amount"] == amount
    assert challenge["extensions"]["bazaar"]["info"]["input"]["type"] == "http"
    assert challenge["extensions"]["bazaar"]["info"]["input"]["body"]["params"]["name"] == tool


def test_paid_mcp_alias_requirements_carry_output_schema():
    req = x402_mod.build_payment_requirements(
        Decimal("0.03"),
        "https://prices.ioconnex.dev/paid/mcp/find_best_price",
        x402_mod.TOOL_DESCRIPTIONS["find_best_price"],
        PAY_TO,
    )
    body = req["outputSchema"]["input"]["bodyFields"]
    assert body["method"] == "tools/call"
    assert body["params"]["name"] == "find_best_price"


def test_paid_mcp_unknown_tool_not_challenged(monkeypatch):
    # REST-alias round (2026-12-04): an unknown /paid/* path has no
    # route behind it, so it must never be challenged — a payer would
    # settle into a 404. It passes through and the router answers 404.
    _enable(monkeypatch)
    xc = TestClient(create_app())
    resp = xc.post("/paid/mcp/not_a_tool", json={})
    assert resp.status_code == 404


def test_manifest_resources_include_mcp_alias_resources():
    # Alias-mount round (2026-12-04): the per-tool /paid/mcp/<tool> URLs
    # are servable MCP endpoints now, so the manifest lists them as MCP
    # resources (previously excluded as unservable catalog aliases).
    body = x402_mod.build_discovery_manifest()
    by_path = {r["path"]: r for r in body["resources"]}
    assert by_path["/paid/price"]["type"] == "http"
    assert by_path["/paid/best-price"]["type"] == "http"
    for tool, price in (
        ("check_price", "0.008"),
        ("make_affiliate_link", "0.005"),
        ("find_best_price", "0.03"),
    ):
        entry = by_path[f"/paid/mcp/{tool}"]
        assert entry["type"] == "mcp"
        assert entry["tool"] == tool
        assert entry["price_usdc"] == price
    assert not any(
        r["type"] == "http" and r["path"].startswith("/paid/mcp/") for r in body["resources"]
    )


# --------------------------------------- per-tool alias mounts (2026-12-04)
#
# The price/bazaar fix above made the alias 402s correct, but no route
# served /paid/mcp/<tool>: a paid request settled, then 404'd. The
# mounts (mcp_server.TOOL_SERVERS) close that gap — a paid tools/call
# now executes the tool on its single-tool endpoint.

_ALIAS_CALL_CASES = [
    ("check_price", "8000", {"url": PRODUCT_URL}, "42.0"),
    ("make_affiliate_link", "5000", {"url": PRODUCT_URL, "tag": "mytag-20"}, "tag=mytag-20"),
    ("find_best_price", "30000", {"query": "widget"}, "stubbed"),
]


def _mcp_sse_result(resp):
    """Parse the JSON payload of the first SSE data event (streamable HTTP)."""
    import json

    assert resp.status_code == 200, resp.text
    if "application/json" in resp.headers["content-type"]:
        return resp.json()
    assert "text/event-stream" in resp.headers["content-type"]
    if "application/json" in resp.headers["content-type"]:
        return resp.json()
    for line in resp.text.splitlines():
        if line.startswith("data: "):
            return json.loads(line[len("data: ") :])
    raise AssertionError(f"no data event in MCP response: {resp.text!r}")


def _tools_call(tool, arguments):
    return {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }


def _stub_tool_backends(monkeypatch):
    monkeypatch.setattr(
        price_mod,
        "check_price",
        lambda url: price_mod.PriceInfo(
            price=42.0, currency="USD", title="T", availability=None, source="test"
        ),
    )
    monkeypatch.setattr(
        bestprice_mod, "find_best_price", lambda **kw: {"verdict": "stubbed", "offers": []}
    )


@pytest.mark.parametrize("tool,amount,arguments,expected_text", _ALIAS_CALL_CASES)
def test_paid_mcp_alias_serves_tool_call(monkeypatch, tool, amount, arguments, expected_text):
    # Settle-then-404 regression: a verified payment must EXECUTE the
    # tool on the single-tool mount and return its output, not 404.
    _enable(monkeypatch)
    _mock_facilitator(monkeypatch)
    _stub_tool_backends(monkeypatch)
    with TestClient(create_app()) as xc:
        resp = xc.post(
            f"/paid/mcp/{tool}",
            json=_tools_call(tool, arguments),
            headers=_x_payment_header(value=amount),
        )
    result = _mcp_sse_result(resp)["result"]
    assert result["isError"] is False
    text = "".join(c["text"] for c in result["content"] if c.get("type") == "text")
    assert expected_text in text


def test_paid_mcp_alias_trailing_slash_serves(monkeypatch):
    # The Mount serves the slash form too; it must price by the path
    # tool (not the generic fallback) so a canonical payment serves.
    _enable(monkeypatch)
    _mock_facilitator(monkeypatch)
    _stub_tool_backends(monkeypatch)
    with TestClient(create_app()) as xc:
        resp = xc.post(
            "/paid/mcp/check_price/",
            json=_tools_call("check_price", {"url": PRODUCT_URL}),
            headers=_x_payment_header(value="8000"),
        )
    assert _mcp_sse_result(resp)["result"]["isError"] is False


def test_paid_mcp_alias_discovery_stays_free(monkeypatch):
    # The mount is a real MCP endpoint: initialize / tools/list must
    # work pre-payment (as on /mcp) so a client can handshake, while
    # tools/call still challenges (covered above).
    _enable(monkeypatch)
    with TestClient(create_app()) as xc:
        init = xc.post(
            "/paid/mcp/check_price",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "0"},
                },
            },
        )
        assert _mcp_sse_result(init)["result"]["serverInfo"]["name"] == (
            "price-tracker-mcp-check_price"
        )
        listing = xc.post(
            "/paid/mcp/check_price",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        tools = _mcp_sse_result(listing)["result"]["tools"]
        assert [t["name"] for t in tools] == ["check_price"]


def test_paid_mcp_alias_wrong_tool_isolated(monkeypatch):
    # Single-tool isolation: the check_price mount does not serve
    # make_affiliate_link, even paid at the mount's own price.
    _enable(monkeypatch)
    _mock_facilitator(monkeypatch)
    _stub_tool_backends(monkeypatch)
    with TestClient(create_app()) as xc:
        resp = xc.post(
            "/paid/mcp/check_price",
            json=_tools_call("make_affiliate_link", {"url": PRODUCT_URL, "tag": "mytag-20"}),
            headers=_x_payment_header(value="8000"),
        )
    result = _mcp_sse_result(resp)["result"]
    assert result["isError"] is True
    assert "Unknown tool" in result["content"][0]["text"]


def test_per_tool_sets_stay_in_sync():
    # The per-tool URL set, the mounted servers, the price map, and the
    # bazaar table must name exactly the same tools — drift between
    # them is what produced the attribution gap and settle-then-404.
    from price_tracker.mcp_server import TOOL_SERVERS

    assert set(x402_mod.PER_TOOL_MCP_TOOLS) == set(TOOL_SERVERS)
    assert set(x402_mod.PER_TOOL_MCP_TOOLS) == set(x402_mod.TOOL_PRICE_DEFAULTS)
    assert set(x402_mod.PER_TOOL_MCP_TOOLS) == set(x402_mod._BAZAAR_TOOLS)
    for tool in x402_mod.PER_TOOL_MCP_TOOLS:
        assert x402_mod.REST_TOOL_MAP[f"/paid/mcp/{tool}"] == tool
        assert x402_mod._per_tool_name(f"/paid/mcp/{tool}") == tool
        assert x402_mod._per_tool_name(f"/paid/mcp/{tool}/") == tool
    assert x402_mod._per_tool_name("/paid/mcp/not_a_tool") is None
    assert x402_mod._per_tool_name("/mcp") is None


# --------------------------------------- always-paid REST aliases (2026-12-04)
#
# Regression: the 2026-10-24 paid-route batch added /paid/price and
# /paid/best-price but missed /paid/affiliate. The cataloged alias was
# absent from REST_TOOL_MAP, so its 402 charged the generic fallback
# instead of make_affiliate_link's canonical $0.005 — and no route
# served it, so a paid request settled, then 404'd. Both halves are
# fixed together.

_REST_BODIES = {
    "check_price": {"url": PRODUCT_URL},
    "make_affiliate_link": {"url": PRODUCT_URL, "tag": "mytag-20"},
    "find_best_price": {"upc": "887276925174"},
}


def _atomic(price_usdc: Decimal) -> str:
    return str(int(price_usdc * 1_000_000))


def test_paid_affiliate_challenge_price_and_bazaar(monkeypatch):
    _enable(monkeypatch)
    xc = TestClient(create_app())
    resp = xc.post("/paid/affiliate", json=_REST_BODIES["make_affiliate_link"])
    assert resp.status_code == 402
    challenge = _decode_payment_required(resp)
    assert challenge["resource"]["url"].endswith("/paid/affiliate")
    assert challenge["accepts"][0]["amount"] == "5000"
    bazaar = challenge["extensions"]["bazaar"]
    _validate_bazaar(bazaar)
    assert bazaar["info"]["input"]["type"] == "http"
    assert bazaar["info"]["input"]["method"] == "POST"
    assert bazaar["info"]["input"]["body"]["tag"] == "mytag-20"
    # Body carries the same extension + v1 outputSchema envelope.
    assert resp.json()["extensions"]["bazaar"]["info"]["input"]["type"] == "http"
    assert resp.json()["paymentRequirements"]["outputSchema"]["input"]["method"] == "POST"


def test_paid_affiliate_serves_after_payment(monkeypatch):
    # Settle-then-404 regression: a verified payment at the canonical
    # amount must EXECUTE make_affiliate_link, not 404.
    _enable(monkeypatch)
    _mock_facilitator(monkeypatch)
    with TestClient(create_app()) as xc:
        resp = xc.post(
            "/paid/affiliate",
            json=_REST_BODIES["make_affiliate_link"],
            headers=_x_payment_header(value="5000"),
        )
    assert resp.status_code == 200, resp.text
    assert "mytag-20" in resp.json()["url"]


def test_every_rest_route_prices_from_the_map(monkeypatch):
    # No REST route may fall through to the generic fallback price:
    # every served POST path outside /mcp and the per-tool mounts is
    # in REST_TOOL_MAP, every map key is served, and each unpaid
    # challenge charges its tool's canonical amount with bazaar.
    app = create_app()
    post_paths = {
        route.path for route in app.routes if "POST" in (getattr(route, "methods", None) or set())
    }
    per_tool = {f"/paid/mcp/{tool}" for tool in x402_mod.PER_TOOL_MCP_TOOLS}
    rest_paths = post_paths - {"/mcp"} - per_tool
    assert rest_paths == set(x402_mod.REST_TOOL_MAP) - per_tool
    assert set(x402_mod.REST_TOOL_MAP) <= post_paths

    _enable(monkeypatch)
    xc = TestClient(app)
    for path, tool in sorted(x402_mod.REST_TOOL_MAP.items()):
        if path in per_tool:
            continue  # MCP-alias challenges covered above
        resp = xc.post(path, json=_REST_BODIES[tool])
        assert resp.status_code == 402, path
        challenge = _decode_payment_required(resp)
        assert challenge["accepts"][0]["amount"] == _atomic(x402_mod.TOOL_PRICE_DEFAULTS[tool]), (
            path
        )
        _validate_bazaar(challenge["extensions"]["bazaar"])


def test_unknown_paths_are_never_challenged(monkeypatch):
    # Unknown paths (incl. /paid/* misses and the aggregate
    # /paid/mcp) have no route behind them: never challenged, so no
    # payer can settle into a 404. The router answers 404 directly.
    _enable(monkeypatch)
    xc = TestClient(create_app())
    for path in ("/paid", "/paid/mcp", "/paid/nope", "/paid/affiliate/extra", "/nope", "/a/b"):
        resp = xc.post(path, json={})
        assert resp.status_code == 404, path


# --------------------------------- EXTENSION-RESPONSES logging (2026-12-06)
#
# CDP reports Bazaar discovery outcomes ONLY in the facilitator's
# EXTENSION-RESPONSES header. The type:"mcp" declaration rejection was
# invisible in Search/Prices logs for weeks because nothing read it;
# _log_extension_responses (mirrored from doc-convert) closes that gap.


def _resp_with_extension_header(payload):
    import base64
    import json

    import httpx

    headers = {}
    if payload is not None:
        headers["extension-responses"] = base64.b64encode(json.dumps(payload).encode()).decode()
    return httpx.Response(200, headers=headers)


def test_log_extension_responses_rejected(caplog):
    resp = _resp_with_extension_header(
        {"bazaar": {"status": "rejected", "rejectedReason": "input type is not http"}}
    )
    with caplog.at_level("WARNING", logger="price_tracker.x402"):
        x402_mod._log_extension_responses(resp, "/settle")
    assert "bazaar discovery REJECTED" in caplog.text
    assert "input type is not http" in caplog.text


def test_log_extension_responses_success(caplog):
    resp = _resp_with_extension_header({"bazaar": {"status": "success"}})
    with caplog.at_level("WARNING", logger="price_tracker.x402"):
        x402_mod._log_extension_responses(resp, "/verify")
    assert "bazaar discovery status=success" in caplog.text


def test_log_extension_responses_missing_or_garbage_never_raises(caplog):
    import httpx

    x402_mod._log_extension_responses(httpx.Response(200), "/settle")
    garbage = httpx.Response(200, headers={"extension-responses": "!!!not-base64!!!"})
    with caplog.at_level("WARNING", logger="price_tracker.x402"):
        x402_mod._log_extension_responses(garbage, "/settle")
    assert "unparseable EXTENSION-RESPONSES header" in caplog.text


# --------------------------------- PayAPI canary example inputs (2026-12-14)
#
# Regression: bazaar example inputs are executed verbatim by PayAPI's
# canary checker after payment settles. The examples pointed at
# https://www.example.com/product, which 404s, so the paid check_price
# call returned 422 and the listing was rejected. Every example input
# must therefore target the live demo product page, and executing it
# must succeed: check_price extracts the demo price from its JSON-LD
# Product/offers block, and make_affiliate_link tags the demo URL.


def _demo_product_html(availability="https://schema.org/InStock"):
    """Local fixture mirroring the demo page's JSON-LD structure.

    No Open Graph price tags and no price selectors: extraction can
    only succeed via the JSON-LD Product/offers block, exactly as on
    https://ioconnex.dev/demo/product. No network is touched.
    """
    return f"""<!DOCTYPE html>
<html><head><title>Demo Product</title>
<script type="application/ld+json">
{{"@context": "https://schema.org", "@type": "Product",
  "name": "Demo Product",
  "offers": {{"@type": "Offer", "price": "49.99",
              "priceCurrency": "USD", "availability": "{availability}"}}}}
</script></head><body><h1>Demo Product</h1></body></html>"""


def test_bazaar_example_inputs_point_at_demo_product():
    import json

    assert x402_mod._PRODUCT_URL == PRODUCT_URL
    # The metadata tables themselves: MCP example_args + REST body_example.
    assert x402_mod._BAZAAR_TOOLS["check_price"]["example_args"] == {"url": PRODUCT_URL}
    assert x402_mod._BAZAAR_TOOLS["make_affiliate_link"]["example_args"]["url"] == PRODUCT_URL
    assert x402_mod._BAZAAR_ROUTES["/price"]["body_example"] == {"url": PRODUCT_URL}
    assert x402_mod._BAZAAR_ROUTES["/affiliate"]["body_example"]["url"] == PRODUCT_URL
    # No placeholder host survives anywhere in the discovery metadata.
    tables = json.dumps([x402_mod._BAZAAR_TOOLS, x402_mod._BAZAAR_ROUTES])
    assert "example.com" not in tables

    # Every surface a canary can read the example from: v2 extension
    # (REST, paid REST alias, MCP) and v1 outputSchema bodyFields.
    for resource in ("https://prices.ioconnex.dev/price", "https://prices.ioconnex.dev/paid/price"):
        ext = x402_mod._bazaar_extension(resource, "")
        _validate_bazaar(ext)
        assert ext["info"]["input"]["body"] == {"url": PRODUCT_URL}
    mcp_ext = x402_mod._bazaar_extension(
        "https://prices.ioconnex.dev/mcp", "", tool_name="check_price"
    )
    _validate_bazaar(mcp_ext)
    assert mcp_ext["info"]["input"]["body"]["params"]["arguments"] == {"url": PRODUCT_URL}
    v1 = x402_mod._bazaar_output_schema("https://prices.ioconnex.dev/price", "")
    assert v1["input"]["bodyFields"] == {"url": PRODUCT_URL}


def test_bazaar_affiliate_example_is_executable():
    expected = f"{PRODUCT_URL}?tag=mytag-20"
    tool = x402_mod._BAZAAR_TOOLS["make_affiliate_link"]
    assert tool["output_example"] == expected
    assert affiliate_mod.make_affiliate_link(**tool["example_args"]) == expected
    route = x402_mod._BAZAAR_ROUTES["/affiliate"]
    assert route["output_example"] == {"url": expected}
    assert affiliate_mod.make_affiliate_link(**route["body_example"]) == expected


@pytest.mark.parametrize("availability", ["InStock", "https://schema.org/InStock"])
def test_demo_product_fixture_extracts_price_from_json_ld(availability):
    info = price_mod.extract_price(_demo_product_html(availability))
    assert info.price == pytest.approx(49.99)
    assert info.currency == "USD"
    assert info.availability == "InStock"
    assert info.source == "json-ld"
    # The advertised output example matches what executing the example
    # input against the demo page returns.
    output_example = x402_mod._BAZAAR_TOOLS["check_price"]["output_example"]
    assert output_example["price"] == info.price
    assert output_example["currency"] == info.currency
    assert output_example["availability"] == info.availability
    assert output_example["source"] == info.source


def test_check_price_example_input_executes_against_demo_fixture(monkeypatch):
    # End to end with the network mocked out: the exact URL from the
    # bazaar example inputs fetches the demo page and extracts 49.99.
    fetched = []

    def fake_fetch(url, timeout=20):
        fetched.append(url)
        return _demo_product_html()

    monkeypatch.setattr(price_mod, "fetch_html", fake_fetch)
    for example in (
        x402_mod._BAZAAR_TOOLS["check_price"]["example_args"],
        x402_mod._BAZAAR_ROUTES["/price"]["body_example"],
    ):
        info = price_mod.check_price(example["url"])
        assert info.price == pytest.approx(49.99)
        assert info.currency == "USD"
    assert fetched == [PRODUCT_URL, PRODUCT_URL]
