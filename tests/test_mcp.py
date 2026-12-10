"""End-to-end MCP protocol tests via FastMCP's in-memory client."""

from __future__ import annotations

import asyncio

import pytest
from fastmcp import Client

from price_tracker import SERVER_VERSION
from price_tracker import price as price_mod
from price_tracker.mcp_server import TOOL_SERVERS, mcp


def _run(coro):
    return asyncio.run(coro)


_OG_HTML = """<html><head>
<title>Widget Pro</title>
<meta property="og:price:amount" content="79.99" />
<meta property="og:price:currency" content="USD" />
</head><body></body></html>"""


@pytest.fixture()
def stubbed_backends(monkeypatch):
    monkeypatch.setattr(price_mod, "fetch_html", lambda url, timeout=20: _OG_HTML)


def test_both_tools_registered():
    async def go():
        async with Client(mcp) as client:
            tools = await client.list_tools()
            return {t.name for t in tools}

    assert _run(go()) == {"check_price", "make_affiliate_link", "find_best_price"}


def test_server_info_version_matches_registry():
    # Registry drift regression (2026-12-04): serverInfo must report the
    # Official MCP Registry published version, pinned via SERVER_VERSION
    # on the aggregate server and every per-tool server alike.
    async def go(server):
        async with Client(server) as client:
            return client.server_info

    info = _run(go(mcp))
    assert info.name == "price-tracker-mcp"
    assert info.version == SERVER_VERSION == "4.1.4"
    for tool_name, server in TOOL_SERVERS.items():
        tool_info = _run(go(server))
        assert tool_info.name == f"price-tracker-mcp-{tool_name}"
        assert tool_info.version == SERVER_VERSION


def test_tool_servers_expose_exactly_one_tool():
    # Alias-mount round (2026-12-04): each /paid/mcp/<tool> mount serves
    # exactly its own tool — the same registration as the aggregate
    # server, nothing more.
    async def go(server):
        async with Client(server) as client:
            return {t.name: t for t in await client.list_tools()}

    aggregate = _run(go(mcp))
    assert set(TOOL_SERVERS) == {"check_price", "find_best_price", "make_affiliate_link"}
    for tool_name, server in TOOL_SERVERS.items():
        tools = _run(go(server))
        assert set(tools) == {tool_name}
        assert tools[tool_name].title == aggregate[tool_name].title
        assert tools[tool_name].description == aggregate[tool_name].description


def test_tool_descriptions_present():
    async def go():
        async with Client(mcp) as client:
            return await client.list_tools()

    for tool in _run(go()):
        assert tool.description, f"tool {tool.name} has no description"


def test_tool_titles_and_annotations():
    """Claude directory readiness: every tool exposes a human title plus
    readOnly/destructive/idempotent/openWorld annotation hints."""

    async def go():
        async with Client(mcp) as client:
            return await client.list_tools()

    tools = {t.name: t for t in _run(go())}
    expected = {
        "check_price": ("Check Product Price", True),
        "make_affiliate_link": ("Build Affiliate Link", False),
        "find_best_price": ("Find Best Price Across Stores", True),
    }
    assert set(tools) == set(expected)
    for name, (title, open_world) in expected.items():
        tool = tools[name]
        assert tool.title == title, f"{name} title"
        ann = tool.annotations
        assert ann is not None, f"{name} missing annotations"
        assert ann.read_only_hint is True, f"{name} readOnlyHint"
        assert ann.destructive_hint is False, f"{name} destructiveHint"
        # Open-world tools fetch live external state, so they are NOT
        # idempotent; closed-world tools are.
        assert ann.idempotent_hint is (not open_world), f"{name} idempotentHint"
        assert ann.open_world_hint is open_world, f"{name} openWorldHint"


def test_mcp_check_price_roundtrip(stubbed_backends):
    async def go():
        async with Client(mcp) as client:
            return await client.call_tool("check_price", {"url": "https://example.com/p"})

    result = _run(go())
    text = "".join(c.text for c in result.content if hasattr(c, "text"))
    assert "79.99" in text
    assert "USD" in text


def test_mcp_make_affiliate_link_roundtrip():
    async def go():
        async with Client(mcp) as client:
            return await client.call_tool(
                "make_affiliate_link",
                {"url": "https://www.amazon.com/dp/B0X", "tag": "mytag-20"},
            )

    result = _run(go())
    text = "".join(c.text for c in result.content if hasattr(c, "text"))
    assert "tag=mytag-20" in text
