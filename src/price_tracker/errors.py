"""Actionable error hints for MCP tool responses.

MCPize's health check scores "Error Hints" per tool: an error result
should tell the calling agent what was wrong, what a valid call looks
like, and what to do next — not just that the call failed. Three layers
deliver that here:

1. Domain errors (``PriceError`` / ``BestPriceError`` /
   ``AffiliateError`` / ``FetchError``) carry a ``Hint:`` suffix
   at the raise site (see ``hinted``), so the guidance is the same
   on the MCP and REST surfaces.
2. Tool functions re-raise domain errors as ``ToolError`` so the text
   reaches the client verbatim instead of behind FastMCP's generic
   "Error calling tool" prefix.
3. ``ErrorHintsMiddleware`` rewrites the errors FastMCP produces
   itself — argument-validation failures and unknown-tool calls — into
   the same shape, and appends the tool's usage hint to any tool error
   that still lacks one.
4. ``transport_error_rewrite`` covers the JSON-RPC errors the MCP SDK
   produces below FastMCP (bare "Invalid request parameters" /
   "Method not found" and raw validation dumps for malformed
   envelopes): the ASGI envelope middleware in ``rest_app`` calls it
   to attach the same kind of hint, built from the request that
   triggered the error.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from fastmcp.exceptions import NotFoundError, ToolError, ValidationError
from fastmcp.server.middleware import Middleware

if TYPE_CHECKING:
    from fastmcp.server.middleware import CallNext, MiddlewareContext
    from fastmcp.tools.base import ToolResult
    from mcp import types as mt

# One-line "what a valid call looks like" per tool, used in error text.
TOOL_USAGE: dict[str, str] = {
    "check_price": (
        'check_price takes {"url": "<public http(s) product page URL>"}. '
        'Example: {"url": "https://www.example-store.com/product/123"}. '
        "Private, loopback, and other non-public hosts are rejected."
    ),
    "find_best_price": (
        'find_best_price takes ONE of {"query": "<product name>"}, '
        '{"url": "<product page URL>"}, or {"upc": "<UPC/GTIN/EAN digits>"}, '
        'plus optional "condition" (new|used|refurbished|any), "country" '
        '(default "US"), "max_results" (integer 1-50, default 10), and '
        '"path" (direct|broker). Example: {"query": "Samsung Galaxy S25 '
        'Ultra 256GB", "condition": "new"}.'
    ),
    "make_affiliate_link": (
        'make_affiliate_link takes {"url": "<http(s) product page URL>", '
        '"tag": "<affiliate tag: 1-64 chars, letters/digits/dash/'
        'underscore>", "program": "amazon"}. Example: {"url": '
        '"https://www.amazon.com/dp/B0EXAMPLE", "tag": "mytag-20"}.'
    ),
}


def hinted(message: str, hint: str) -> str:
    """Append an actionable hint to an error message."""
    sep = " " if message.endswith(".") else ". "
    return f"{message}{sep}Hint: {hint}"


def _describe_validation_error(err: dict) -> str:
    loc = ".".join(str(part) for part in err.get("loc", ())) or "arguments"
    kind = err.get("type", "")
    if kind in ("missing", "missing_argument"):
        return f"argument '{loc}' is required but was not provided"
    if kind == "unexpected_keyword_argument":
        return f"argument '{loc}' is not accepted by this tool"
    detail = err.get("msg", "invalid value")
    got = err.get("input")
    got_text = repr(got)
    if len(got_text) > 60:
        got_text = got_text[:57] + "..."
    return f"argument '{loc}': {detail} (got {got_text})"


def validation_message(tool_name: str, error: ValidationError) -> str:
    """Render a FastMCP argument-validation failure with a usage hint."""
    cause = error.__cause__
    problems: list[str] = []
    errors = getattr(cause, "errors", None)
    if callable(errors):
        problems = [_describe_validation_error(err) for err in errors()]
    if not problems:
        problems = [str(error)]
    usage = TOOL_USAGE.get(tool_name, "")
    text = f"Invalid arguments for tool '{tool_name}': " + "; ".join(problems) + "."
    if usage:
        text = hinted(text, usage)
    return text


def unknown_tool_message(tool_name: str, available: tuple[str, ...]) -> str:
    """Render an unknown-tool call with the list of valid tools."""
    names = ", ".join(available)
    return hinted(
        f"Unknown tool: {tool_name!r}",
        f"this server provides {len(available)} tool(s): {names}. "
        "Call tools/list to see each tool's arguments, then retry with one of those names.",
    )


# --- Transport-level JSON-RPC errors (below FastMCP) -----------------------
# The MCP SDK rejects some malformed requests before FastMCP middleware
# ever runs: tools/call with non-object "arguments" or a missing/invalid
# tool "name", missing params, initialize without params, unknown
# methods, and non-object request bodies. Those come back as bare
# -32602 "Invalid request parameters" / -32601 "Method not found"
# errors, or as raw validation dumps naming an internal docs host.
# transport_error_rewrite() turns exactly those shapes into hinted
# errors; everything else (successes, tool isError results, parse
# errors, payment challenges) is left byte-identical by the caller.

TOOL_NAMES: tuple[str, ...] = ("check_price", "find_best_price", "make_affiliate_link")

# A valid "arguments" object per tool, for structured error examples.
TOOL_EXAMPLE_ARGUMENTS: dict[str, dict] = {
    "check_price": {"url": "https://www.example-store.com/product/123"},
    "find_best_price": {"query": "Samsung Galaxy S25 Ultra 256GB", "condition": "new"},
    "make_affiliate_link": {"url": "https://www.amazon.com/dp/B0EXAMPLE", "tag": "mytag-20"},
}

SUPPORTED_METHODS: tuple[str, ...] = (
    "initialize",
    "ping",
    "tools/list",
    "tools/call",
    "resources/list",
    "resources/read",
    "resources/templates/list",
    "prompts/list",
    "prompts/get",
    "logging/setLevel",
    "notifications/*",
)

_INITIALIZE_EXAMPLE_PARAMS: dict = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "my-client", "version": "1.0.0"},
}

_EXAMPLE_CALL_PARAMS: dict = {
    "name": "find_best_price",
    "arguments": {"query": "Samsung Galaxy S25 Ultra 256GB"},
}

_EXAMPLE_REQUEST: dict = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": _EXAMPLE_CALL_PARAMS,
}

_BARE_TRANSPORT_MESSAGES = ("Invalid request parameters", "Method not found")


def _json_text(value: object) -> str:
    return json.dumps(value)


def _is_bare_transport_error(message: str) -> bool:
    text = message.strip()
    if "Hint:" in text:
        return False
    if text in _BARE_TRANSPORT_MESSAGES:
        return True
    return text.startswith("Validation error:") or "pydantic.dev" in text


def _request_context(request_body: bytes | None) -> dict | None:
    """Parse the request body for hint context; None when unknown.

    ``request_body`` is None when the caller could not retain it (over
    the context cap), and an unparseable body also yields None — the
    generic hint then applies. A parsed body returns a dict with the
    envelope facts the hint builder needs.
    """
    if request_body is None:
        return None
    try:
        parsed = json.loads(request_body)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict):
        return {"is_object": False}
    params = parsed.get("params")
    return {
        "is_object": True,
        "method": parsed.get("method"),
        "params_present": "params" in parsed,
        "params": params,
    }


def _is_envelope_failure(context: dict) -> bool:
    """True when the body is not a single JSON-RPC request object.

    Covers non-object bodies (batch arrays, bare strings/numbers/null),
    objects without a usable method, and params that are present but
    not an object (null params stay method-specific: the SDK accepts
    the envelope and rejects the params per-method).
    """
    if not context["is_object"]:
        return True
    method = context["method"]
    if not isinstance(method, str) or not method:
        return True
    params = context["params"]
    return context["params_present"] and params is not None and not isinstance(params, dict)


def _envelope_rewrite() -> tuple[str, dict]:
    hint = (
        "send one JSON-RPC 2.0 request object per POST, with "
        '"jsonrpc": "2.0", an "id", a "method", and "params" as a JSON '
        "object when the method takes parameters; batch arrays are not "
        f"accepted. Example: {_json_text(_EXAMPLE_REQUEST)}"
    )
    message = hinted("Invalid request: the body must be a single JSON-RPC 2.0 request object", hint)
    return message, {"hint": hint, "example": _EXAMPLE_REQUEST}


def _unknown_method_rewrite() -> tuple[str, dict]:
    methods = ", ".join(SUPPORTED_METHODS)
    example = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    hint = (
        f"supported methods are {methods} (notifications carry no id and "
        f"get no response). Example: {_json_text(example)}"
    )
    return hinted("Method not found", hint), {"hint": hint, "example": example}


def _tools_call_rewrite(context: dict | None) -> tuple[str, dict]:
    tools = ", ".join(TOOL_NAMES)
    params = context["params"] if context is not None else None
    if not isinstance(params, dict):
        hint = (
            'tools/call params must be a JSON object like {"name": "<tool '
            f'name>", "arguments": {{...}}}}. Valid tools: {tools}. '
            f"Example: {_json_text(_EXAMPLE_CALL_PARAMS)}"
        )
        return hinted("Invalid request parameters", hint), {
            "hint": hint,
            "example": _EXAMPLE_CALL_PARAMS,
        }
    name = params.get("name")
    if not isinstance(name, str) or not name:
        hint = (
            'tools/call params must include "name" as one of the valid '
            f'tools ({tools}) plus "arguments" as a JSON object. '
            f"Example: {_json_text(_EXAMPLE_CALL_PARAMS)}"
        )
        return hinted("Invalid request parameters", hint), {
            "hint": hint,
            "example": _EXAMPLE_CALL_PARAMS,
        }
    if name in TOOL_USAGE:
        hint = TOOL_USAGE[name]
        arguments = params.get("arguments")
        if "arguments" in params and arguments is not None and not isinstance(arguments, dict):
            hint = f"'arguments' must be a JSON object. {hint}"
        example = {"name": name, "arguments": TOOL_EXAMPLE_ARGUMENTS[name]}
        return hinted("Invalid request parameters", hint), {"hint": hint, "example": example}
    hint = (
        f"unknown tool {name!r}; valid tools are {tools}. Call tools/list "
        f"to see each tool's arguments. Example: {_json_text(_EXAMPLE_CALL_PARAMS)}"
    )
    return hinted("Invalid request parameters", hint), {
        "hint": hint,
        "example": _EXAMPLE_CALL_PARAMS,
    }


def _initialize_rewrite() -> tuple[str, dict]:
    hint = (
        'initialize params must be a JSON object with "protocolVersion" '
        '(string), "capabilities" (object), and "clientInfo" '
        f'({{"name": ..., "version": ...}}). Example: {_json_text(_INITIALIZE_EXAMPLE_PARAMS)}'
    )
    return hinted("Invalid request parameters", hint), {
        "hint": hint,
        "example": _INITIALIZE_EXAMPLE_PARAMS,
    }


def _generic_params_rewrite(method: str | None) -> tuple[str, dict]:
    subject = f'params for "{method}"' if method else "params"
    hint = (
        f"{subject} must be a JSON object matching that "
        "method's schema; send params as an object (not an array, "
        "string, or number), or omit params if the method takes none. "
        f"Example: {_json_text(_EXAMPLE_REQUEST)}"
    )
    return hinted("Invalid request parameters", hint), {"hint": hint, "example": _EXAMPLE_REQUEST}


def transport_error_rewrite(
    request_body: bytes | None, code: int, message: str
) -> tuple[str, dict] | None:
    """Hinted replacement for a bare transport JSON-RPC error, or None.

    Returns ``(new_message, data)`` only for -32601/-32602 errors whose
    message is bare or a raw validation dump; any other error returns
    None and must be passed through untouched. The caller preserves the
    HTTP status, JSON-RPC id, and error code exactly. ``request_body``
    may be None (context unknown), in which case a generic hint for
    the code applies.
    """
    if code not in (-32601, -32602) or not _is_bare_transport_error(message):
        return None
    context = _request_context(request_body)
    if context is not None and _is_envelope_failure(context):
        return _envelope_rewrite()
    if code == -32601:
        return _unknown_method_rewrite()
    method = context["method"] if context is not None else None
    if method == "tools/call":
        return _tools_call_rewrite(context)
    if method == "initialize":
        return _initialize_rewrite()
    if isinstance(method, str) and method:
        return _generic_params_rewrite(method)
    # Context unknown (body over the retention cap or unparseable):
    # generic guidance for the code.
    return _generic_params_rewrite(None)


class ErrorHintsMiddleware(Middleware):
    """Ensure every tool error result carries actionable guidance."""

    def __init__(self, tool_names: tuple[str, ...]) -> None:
        self._tool_names = tool_names

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        name = context.message.name
        try:
            return await call_next(context)
        except ValidationError as exc:
            raise ToolError(validation_message(name, exc)) from exc
        except NotFoundError as exc:
            raise ToolError(unknown_tool_message(name, self._tool_names)) from exc
        except ToolError as exc:
            message = str(exc)
            usage = TOOL_USAGE.get(name)
            if usage and "Hint:" not in message:
                raise ToolError(hinted(message, usage)) from exc
            raise
