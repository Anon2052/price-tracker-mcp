"""Error-hint coverage: every tool error names the problem + a Hint:.

MCPize scores "Error Hints" per tool (2026-12-09 rescan: 0/15 on the
search tools; same error shapes here). These tests pin the fix:
validation failures, unknown tools, and domain errors all return
isError results whose text says what was wrong, the valid values,
and the next step.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from price_tracker.rest_app import create_app

HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("X402_ENABLED", "false")
    with TestClient(create_app()) as c:
        yield c


def _call(client, tool: str, arguments: dict) -> dict:
    r = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers=HEADERS,
    )
    assert r.status_code == 200
    return r.json()


def _error_text(body: dict) -> str:
    result = body["result"]
    assert result["isError"] is True
    return result["content"][0]["text"]


def test_missing_url_error_carries_hint(client):
    text = _error_text(_call(client, "check_price", {}))
    assert "url" in text and "required" in text
    assert "Hint:" in text
    assert "pydantic.dev" not in text


def test_check_price_non_http_error_carries_hint(client):
    text = _error_text(_call(client, "check_price", {"url": "ftp://example.com/p"}))
    assert "only http(s)" in text
    assert "Hint:" in text
    assert "Error calling tool" not in text


def test_find_best_price_no_input_error_carries_hint(client):
    text = _error_text(_call(client, "find_best_price", {}))
    assert "provide one of: query, url, or upc" in text
    assert "Hint:" in text
    assert "Samsung Galaxy" in text  # example call


def test_find_best_price_invalid_upc_error_is_precise(client):
    text = _error_text(_call(client, "find_best_price", {"upc": "abc123"}))
    assert "invalid UPC/GTIN/EAN" in text
    assert "Hint:" in text
    assert "8, 12, 13, or 14 digits" in text


def test_find_best_price_bad_condition_error_lists_values(client):
    text = _error_text(_call(client, "find_best_price", {"query": "widget", "condition": "banana"}))
    assert "condition" in text
    assert "Hint:" in text
    assert "refurbished" in text


def test_find_best_price_bad_path_error_lists_values(client):
    text = _error_text(_call(client, "find_best_price", {"query": "widget", "path": "sideways"}))
    assert "path" in text
    assert "Hint:" in text
    assert "broker" in text


def test_find_best_price_max_results_range_error_carries_hint(client):
    text = _error_text(_call(client, "find_best_price", {"query": "widget", "max_results": 999}))
    assert "max_results" in text
    assert "Hint:" in text


def test_affiliate_bad_tag_error_carries_hint(client):
    text = _error_text(
        _call(
            client,
            "make_affiliate_link",
            {"url": "https://www.amazon.com/dp/B0EXAMPLE", "tag": "bad tag!"},
        )
    )
    assert "tag" in text
    assert "Hint:" in text
    assert "mytag-20" in text


def test_affiliate_bad_program_error_carries_hint(client):
    text = _error_text(
        _call(
            client,
            "make_affiliate_link",
            {
                "url": "https://www.amazon.com/dp/B0EXAMPLE",
                "tag": "mytag-20",
                "program": "bad program!",
            },
        )
    )
    assert "program" in text
    assert "Hint:" in text


def test_unknown_tool_error_lists_available_tools(client):
    text = _error_text(_call(client, "no_such_tool_xyz", {}))
    assert "Unknown tool" in text
    for name in ("check_price", "find_best_price", "make_affiliate_link"):
        assert name in text
    assert "Hint:" in text


def test_tool_schemas_declare_bounds_enums_and_examples(client):
    r = client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=HEADERS
    )
    tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    props = tools["find_best_price"]["inputSchema"]["properties"]
    assert props["condition"]["enum"] == ["new", "used", "refurbished", "any"]
    assert props["path"]["enum"] == ["direct", "broker"]
    assert props["max_results"]["minimum"] == 1
    assert props["max_results"]["maximum"] == 50
    tag = tools["make_affiliate_link"]["inputSchema"]["properties"]["tag"]
    assert tag["pattern"] == "^[A-Za-z0-9_-]{1,64}$"
    for tool in tools.values():
        for prop in tool["inputSchema"]["properties"].values():
            assert prop.get("examples"), f"{tool['name']} property lacks examples"


def test_tool_descriptions_document_errors(client):
    r = client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, headers=HEADERS
    )
    tools = {t["name"]: t for t in r.json()["result"]["tools"]}
    for tool in tools.values():
        assert "Errors:" in tool["description"]
        assert "Example:" in tool["description"]


# --- Transport-level JSON-RPC errors (below FastMCP) ----------------------
# Live probing (2026-12-09) showed the MCP SDK rejects these shapes
# before ErrorHintsMiddleware runs: bare -32602 "Invalid request
# parameters", bare -32601 "Method not found", and raw validation
# dumps for malformed envelopes. _McpEnvelopeMiddleware rewrites
# exactly those shapes with a Hint: + example, preserving HTTP status,
# JSON-RPC id, and error code.


def _transport_error(r, *, status: int, code: int, req_id) -> dict:
    assert r.status_code == status, r.text
    assert r.headers["content-type"].startswith("application/json")
    body = r.json()
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == req_id
    error = body["error"]
    assert error["code"] == code
    message = error["message"]
    assert "Hint:" in message
    assert "pydantic.dev" not in message
    assert "pydantic.dev" not in r.text
    data = error["data"]
    assert isinstance(data, dict)
    assert data["hint"] in message
    assert "example" in data
    return body


def _post(client, payload, path: str = "/mcp"):
    return client.post(path, json=payload, headers=HEADERS)


@pytest.mark.parametrize("arguments", [[], "oops", 5])
def test_transport_non_object_arguments_hinted_with_tool_example(client, arguments):
    r = _post(
        client,
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "find_best_price", "arguments": arguments},
        },
    )
    body = _transport_error(r, status=200, code=-32602, req_id=7)
    message = body["error"]["message"]
    assert message.startswith("Invalid request parameters. Hint:")
    assert "'arguments' must be a JSON object" in message
    assert "Example:" in message
    assert "Samsung Galaxy" in message
    assert body["error"]["data"]["example"] == {
        "name": "find_best_price",
        "arguments": {"query": "Samsung Galaxy S25 Ultra 256GB", "condition": "new"},
    }


def test_transport_non_object_arguments_uses_named_tool_usage(client):
    r = _post(
        client,
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "make_affiliate_link", "arguments": []},
        },
    )
    body = _transport_error(r, status=200, code=-32602, req_id=7)
    assert "mytag-20" in body["error"]["message"]
    assert body["error"]["data"]["example"]["name"] == "make_affiliate_link"


@pytest.mark.parametrize(
    "params",
    [{"arguments": {}}, {"name": None, "arguments": {}}, {"name": 123, "arguments": {}}],
)
def test_transport_missing_or_invalid_tool_name_lists_tools(client, params):
    r = _post(client, {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params})
    body = _transport_error(r, status=200, code=-32602, req_id=7)
    message = body["error"]["message"]
    for name in ("check_price", "find_best_price", "make_affiliate_link"):
        assert name in message
    assert "Example:" in message


@pytest.mark.parametrize(
    "payload",
    [
        {"jsonrpc": "2.0", "id": 8, "method": "tools/call"},
        {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": None},
    ],
)
def test_transport_missing_params_shows_params_shape(client, payload):
    body = _transport_error(_post(client, payload), status=200, code=-32602, req_id=8)
    message = body["error"]["message"]
    assert '"name"' in message and '"arguments"' in message
    assert "Example:" in message


def test_transport_array_params_is_envelope_error(client):
    r = _post(client, {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": []})
    body = _transport_error(r, status=400, code=-32602, req_id=None)
    message = body["error"]["message"]
    assert message.startswith(
        "Invalid request: the body must be a single JSON-RPC 2.0 request object. Hint:"
    )
    assert "batch arrays are not accepted" in message
    assert body["error"]["data"]["example"]["method"] == "tools/call"


def test_transport_batch_body_is_envelope_error(client):
    r = _post(
        client,
        [
            {"jsonrpc": "2.0", "id": 10, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 11, "method": "foo/bar"},
        ],
    )
    body = _transport_error(r, status=400, code=-32602, req_id=None)
    assert "batch arrays are not accepted" in body["error"]["message"]


@pytest.mark.parametrize("content", [b'"hello"', b"null", b"123"])
def test_transport_non_object_body_is_envelope_error(client, content):
    r = client.post(
        "/mcp", content=content, headers={**HEADERS, "Content-Type": "application/json"}
    )
    body = _transport_error(r, status=400, code=-32602, req_id=None)
    assert body["error"]["message"].startswith("Invalid request: the body must be a single")


@pytest.mark.parametrize(
    "payload",
    [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    ],
)
def test_transport_initialize_without_params_hinted(client, payload):
    body = _transport_error(_post(client, payload), status=200, code=-32602, req_id=1)
    message = body["error"]["message"]
    assert "protocolVersion" in message
    assert "capabilities" in message
    assert "clientInfo" in message
    assert "Example:" in message
    example = body["error"]["data"]["example"]
    assert example["clientInfo"] == {"name": "my-client", "version": "1.0.0"}
    # The example params are copy-paste valid against this server.
    r = _post(client, {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": example})
    assert r.status_code == 200
    assert "result" in r.json()


def test_transport_unknown_method_lists_supported_methods(client):
    r = _post(client, {"jsonrpc": "2.0", "id": 9, "method": "bogus/method"})
    body = _transport_error(r, status=200, code=-32601, req_id=9)
    message = body["error"]["message"]
    assert message.startswith("Method not found. Hint:")
    for method in ("initialize", "tools/list", "tools/call", "resources/read", "prompts/get"):
        assert method in message
    assert "Example:" in message


def test_transport_other_method_bad_params_generic_hint(client):
    r = _post(client, {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {}})
    body = _transport_error(r, status=200, code=-32602, req_id=4)
    assert "resources/read" in body["error"]["message"]
    assert "Example:" in body["error"]["message"]


def test_transport_hint_applies_on_per_tool_mount(client):
    r = _post(
        client,
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "check_price", "arguments": []},
        },
        path="/paid/mcp/check_price",
    )
    body = _transport_error(r, status=200, code=-32602, req_id=7)
    assert "Example:" in body["error"]["message"]
    assert body["error"]["data"]["example"] == {
        "name": "check_price",
        "arguments": {"url": "https://www.example-store.com/product/123"},
    }


def test_transport_rewrite_leaves_success_and_tool_errors_untouched(client):
    r = _post(client, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert r.status_code == 200
    body = r.json()
    assert "error" not in body
    assert "tools" in body["result"]
    # Tool isError results keep their existing hinted shape (no
    # JSON-RPC error object is added).
    r = _post(
        client,
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "find_best_price", "arguments": {}},
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert "error" not in body
    assert body["result"]["isError"] is True
    assert "Hint:" in body["result"]["content"][0]["text"]


def test_transport_rewrite_leaves_parse_errors_and_notifications_untouched(client):
    r = client.post(
        "/mcp",
        content=b"this is not json{{{",
        headers={**HEADERS, "Content-Type": "application/json"},
    )
    assert r.status_code == 400
    body = r.json()
    assert body["error"]["code"] == -32700
    assert body["error"]["message"].startswith("Parse error")
    assert "data" not in body["error"]
    r = _post(client, {"jsonrpc": "2.0", "method": "foo/bar"})
    assert r.status_code == 202


def test_transport_rewrite_never_touches_payment_responses():
    """402 / PAYMENT-REQUIRED responses pass through byte-identical."""
    import asyncio
    import json as _json

    from price_tracker.rest_app import _McpEnvelopeMiddleware

    challenge = _json.dumps(
        {"error": {"code": -32602, "message": "Invalid request parameters"}}
    ).encode()

    async def downstream(scope, receive, send):
        await receive()
        await send(
            {
                "type": "http.response.start",
                "status": 402,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(challenge)).encode()),
                    (b"payment-required", b"dGVzdA=="),
                ],
            }
        )
        await send({"type": "http.response.body", "body": challenge})

    sent: list[dict] = []

    async def receive():
        return {
            "type": "http.request",
            "body": b'{"jsonrpc":"2.0","id":7,"method":"tools/call",'
            b'"params":{"name":"find_best_price","arguments":[]}}',
        }

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": []}
    asyncio.run(_McpEnvelopeMiddleware(downstream)(scope, receive, send))
    assert sent[0]["status"] == 402
    assert (b"payment-required", b"dGVzdA==") in sent[0]["headers"]
    assert sent[1]["body"] == challenge


# --- Structured error form + plain corrective phrasing (rubric round 3) ---
# Error results carry the same guidance as machine-readable
# structuredContent, validation problems read as "must be ..." fix
# instructions with a valid example, and prompts/resources not-found
# errors are hinted like every other error surface.


def _structured_error(body: dict) -> dict:
    result = body["result"]
    assert result["isError"] is True
    return result["structuredContent"]["error"]


def test_missing_url_error_has_structured_form(client):
    body = _call(client, "check_price", {})
    err = _structured_error(body)
    assert err["code"] == "invalid_arguments"
    assert err["tool"] == "check_price"
    assert "url" in err["message"]
    assert "Hint:" in err["message"]
    assert err["hint"]
    assert err["example"]["arguments"] == {"url": "https://www.example-store.com/product/123"}
    assert err["problems"][0]["argument"] == "url"


def test_validation_text_uses_plain_corrective_phrasing(client):
    text = _error_text(_call(client, "check_price", {}))
    assert "'url' must be a public http(s) URL" in text
    assert "Valid example:" in text
    text = _error_text(_call(client, "find_best_price", {"query": "widget", "condition": "banana"}))
    assert "'condition' must be one of:" in text
    assert '"new"' in text and '"refurbished"' in text and '"any"' in text
    assert "Valid example:" in text
    text = _error_text(_call(client, "find_best_price", {"query": "widget", "max_results": "five"}))
    assert "'max_results' must be an integer between 1 and 50" in text
    assert "Valid example: 10" in text
    assert "unable to parse" not in text  # no raw validator wording
    text = _error_text(
        _call(
            client,
            "make_affiliate_link",
            {"url": "https://www.amazon.com/dp/B0EXAMPLE", "tag": "bad tag!"},
        )
    )
    assert "'tag' must be 1-64 characters" in text


def test_multi_problem_error_lists_each_argument(client):
    body = _call(
        client, "find_best_price", {"query": "widget", "condition": "banana", "max_results": "x"}
    )
    err = _structured_error(body)
    assert {p["argument"] for p in err["problems"]} == {"condition", "max_results"}
    text = _error_text(body)
    assert "'condition' must be" in text and "'max_results' must be" in text


def test_domain_error_has_structured_form(client):
    body = _call(client, "check_price", {"url": "ftp://example.com/p"})
    err = _structured_error(body)
    assert err["code"] == "tool_error"
    assert "only http(s)" in err["message"]
    assert "http" in err["hint"]
    assert err["example"]["arguments"] == {"url": "https://www.example-store.com/product/123"}


def test_unknown_tool_error_has_structured_form(client):
    body = _call(client, "no_such_tool", {})
    err = _structured_error(body)
    assert err["code"] == "unknown_tool"
    for name in ("check_price", "find_best_price", "make_affiliate_link"):
        assert name in err["hint"]


def test_prompts_get_unknown_prompt_hinted(client):
    r = _post(
        client,
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "prompts/get",
            "params": {"name": "nope", "arguments": {}},
        },
    )
    assert r.status_code == 200
    err = r.json()["error"]
    assert err["code"] == -32602
    assert "Unknown prompt" in err["message"]
    assert "Hint:" in err["message"]
    assert "prompts/list" in err["data"]["hint"]


def test_resources_read_not_found_hinted(client):
    r = _post(
        client,
        {"jsonrpc": "2.0", "id": 7, "method": "resources/read", "params": {"uri": "file:///nope"}},
    )
    assert r.status_code == 200
    err = r.json()["error"]
    assert err["code"] == -32602
    assert "Hint:" in err["message"]
    assert err["data"]["uri"] == "file:///nope"  # SDK context preserved
    assert err["data"]["example"] == {"uri": "skill://price-tracker-mcp/SKILL.md"}
