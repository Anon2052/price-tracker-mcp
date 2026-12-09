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
