"""FastMCP server: price checking + affiliate link tools over streamable HTTP."""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import SERVER_VERSION
from . import affiliate as _affiliate
from . import bestprice as _bestprice
from . import price as _price
from .errors import ErrorHintsMiddleware
from .skills import (
    SKILL_MD,
    SKILL_MIME,
    SKILL_NAME,
    SKILL_URI,
    SkillsExtension,
    skill_frontmatter,
)

mcp = FastMCP(
    "price-tracker-mcp",
    version=SERVER_VERSION,
    instructions=(
        "Price tracking tools. "
        "check_price: product page URL -> {price, currency, title, availability, source}. "
        "find_best_price: product query, product URL, or UPC/GTIN -> ranked offers "
        "across reputable stores with per-offer evidence; a best_offer verdict is "
        "named only on a high-confidence match with a known delivered total. "
        "make_affiliate_link: product URL + tag -> URL with affiliate tracking applied. "
        "Private/loopback hosts are rejected. "
        "Tool errors return isError results whose text names the problem "
        "and carries a Hint: with the valid call shape and an example. "
        f"Skill: {SKILL_URI} (usage instructions for these tools; "
        "SEP-2640: enumerate via skills/list, fetch one via skills/get)."
    ),
    middleware=[ErrorHintsMiddleware(("check_price", "find_best_price", "make_affiliate_link"))],
)


@mcp.tool(
    name="check_price",
    title="Check Product Price",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=True
    ),
)
def check_price(
    url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=4096,
            examples=["https://www.example-store.com/product/123"],
        ),
    ],
) -> dict:
    """Check the current price of one specific product page.

    Use when you already have the URL of a single product page and want
    that page's own listed price. This reads only that page — it does not
    search other stores or compare offers. To find the lowest price for a
    product across stores (from a product name, a page URL, or a UPC),
    use find_best_price instead.

    Example: {"url": "https://www.example-store.com/product/123"}

    Errors: a non-http(s) URL, a non-public host, an HTTP error
    status, or a page with no machine-readable price returns an
    isError result naming the failure. Every error text carries a
    Hint: with the valid call shape and the next step to try.

    Args:
        url: The http(s) product page URL (public host with a
            hostname). Private/loopback hosts are rejected.
    """
    try:
        return asdict(_price.check_price(url))
    except _price.PriceError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="find_best_price",
    title="Find Best Price Across Stores",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=True
    ),
)
def find_best_price(
    query: Annotated[
        str,
        Field(max_length=500, examples=["Samsung Galaxy S25 Ultra 256GB"]),
    ] = "",
    url: Annotated[
        str,
        Field(
            max_length=4096,
            examples=["https://www.example-store.com/product/123"],
        ),
    ] = "",
    upc: Annotated[
        str,
        Field(max_length=32, examples=["887276123456"]),
    ] = "",
    condition: Annotated[
        Literal["new", "used", "refurbished", "any"],
        Field(examples=["new"]),
    ] = "new",
    country: Annotated[
        str,
        Field(min_length=2, max_length=3, examples=["US"]),
    ] = "US",
    max_results: Annotated[
        int,
        Field(ge=1, le=50, examples=[10]),
    ] = 10,
    path: Annotated[
        Literal["direct", "broker"],
        Field(examples=["direct"]),
    ] = "direct",
) -> dict:
    """Find the best price for one product across reputable stores.

    Provide ONE of: a product query ("Samsung Galaxy S25 Ultra 256GB"), a
    product page URL (identity is read from the page), or a UPC / GTIN / EAN.
    Returns a ranked offer list with evidence per offer. ``best_offer`` is
    set only when the winner is a high-confidence product match with a known
    delivered total; otherwise ``verdict`` explains the abstention
    (``best_found_total_unverified`` or ``no_confident_match``).

    Example: {"query": "Samsung Galaxy S25 Ultra 256GB", "condition": "new"}

    Errors: providing none of query/url/upc, an invalid UPC (not 8,
    12, 13, or 14 digits), an unknown condition or path value, or an
    unreadable product URL returns an isError result naming the
    failure. Every error text carries a Hint: with the valid values
    and the next step to try.

    Args:
        query: Free-text product description.
        url: Product page URL (http(s); private/loopback hosts rejected).
        upc: UPC / GTIN / EAN digits.
        condition: 'new' (default), 'used', 'refurbished', or 'any'. Used and
            refurbished offers never mix into the new-price ranking.
        country: Market to search (default 'US'; Tier A sources are US APIs).
        max_results: Maximum offers to return (default 10, max 50).
        path: Customer's choice (broker layer): 'direct' (default) returns
            plain retailer links and IOConnex earns only the lookup fee;
            'broker' affiliate-tags the winning offer's link when IOConnex
            is enrolled in that retailer's program, disclosed in
            ``take_disclosure``. Ranking and prices are identical either
            way, and the lookup costs the same in both paths.
    """
    try:
        return _bestprice.find_best_price(
            query=query or None,
            url=url or None,
            upc=upc or None,
            condition=condition,
            country=country,
            max_results=max_results,
            path=path,
        )
    except _bestprice.BestPriceError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(
    name="make_affiliate_link",
    title="Build Affiliate Link",
    annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
def make_affiliate_link(
    url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=4096,
            examples=["https://www.amazon.com/dp/B0EXAMPLE"],
        ),
    ],
    tag: Annotated[
        str,
        Field(pattern=r"^[A-Za-z0-9_-]{1,64}$", examples=["mytag-20"]),
    ],
    program: Annotated[
        str,
        Field(min_length=1, max_length=64, examples=["amazon"]),
    ] = "amazon",
) -> str:
    """Build an affiliate tracking link for a product URL.

    Applies your affiliate tag to the URL so purchases made through the
    link are attributed to you, and returns the tagged URL as a string.
    It does not look up prices — use check_price for one page's price or
    find_best_price to compare prices across stores.

    Example: {"url": "https://www.amazon.com/dp/B0EXAMPLE", "tag": "mytag-20"}

    Errors: a non-http(s) URL, a tag outside 1-64 chars of
    letters/digits/dash/underscore, or an unknown program value
    returns an isError result naming the failure. Every error text
    carries a Hint: with the valid call shape and an example.

    Args:
        url: The http(s) product page URL (with a hostname).
        tag: Your affiliate tag (letters/digits/dash/underscore, max 64 chars).
        program: 'amazon' (sets the tag parameter) or a custom query parameter name.
    """
    try:
        return _affiliate.make_affiliate_link(url, tag, program=program)
    except _affiliate.AffiliateError as exc:
        raise ToolError(str(exc)) from exc


@mcp.resource(
    SKILL_URI,
    mime_type=SKILL_MIME,
    name=SKILL_NAME,
    description=skill_frontmatter()["description"],
)
def skill_readme() -> str:
    """SEP-2640 skill payload: usage instructions for this server's tools."""
    return SKILL_MD


# SEP-2640 skills extension: skills/list + skills/get (+ capability declaration).
mcp.add_extension(SkillsExtension())


# --- Per-tool servers (2026-12-04 alias-mount round) ------------------------
# Each cataloged tool is ALSO registered on its own single-tool FastMCP
# server so rest_app can mount it at /paid/mcp/<tool>. The Bazaar indexer
# catalogs a resource per URL, so every tool gets its own paid URL whose
# endpoint serves exactly that one tool. Registrations reuse the SAME
# function objects and the SAME name/title/annotations as the aggregate
# server above — the tool objects are identical, only the server (and
# therefore the mount URL) differs. Without these mounts the alias URLs
# challenged correctly (2026-12-04 price/bazaar fix) but a paid request
# fell through the router to a 404 — settle-then-404. Mirrors the
# doc-convert-mcp per-tool pattern (2026-11-21).


def _single_tool_server(tool_name: str, title: str, annotations, fn) -> FastMCP:  # noqa: ANN001, ANN202
    srv = FastMCP(
        f"price-tracker-mcp-{tool_name}",
        version=SERVER_VERSION,
        instructions=(
            f"Single-tool endpoint for the price-tracker-mcp {tool_name} tool. "
            "This server exposes exactly one tool; the full tool set lives "
            "on the aggregate price-tracker-mcp server. "
            "Tool errors return isError results whose text names the "
            "problem and carries a Hint: with the valid call shape."
        ),
        middleware=[ErrorHintsMiddleware((tool_name,))],
    )
    srv.tool(name=tool_name, title=title, annotations=annotations)(fn)
    return srv


TOOL_SERVERS: dict[str, FastMCP] = {
    "check_price": _single_tool_server(
        "check_price",
        "Check Product Price",
        ToolAnnotations(
            read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=True
        ),
        check_price,
    ),
    "find_best_price": _single_tool_server(
        "find_best_price",
        "Find Best Price Across Stores",
        ToolAnnotations(
            read_only_hint=True, destructive_hint=False, idempotent_hint=False, open_world_hint=True
        ),
        find_best_price,
    ),
    "make_affiliate_link": _single_tool_server(
        "make_affiliate_link",
        "Build Affiliate Link",
        ToolAnnotations(
            read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
        ),
        make_affiliate_link,
    ),
}
