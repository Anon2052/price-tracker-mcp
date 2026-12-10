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
5. Every tool error result also carries the same guidance as
   machine-readable ``structuredContent`` (an ``error`` object with
   code, message, hint, example, and per-argument problems), and
   validation problems are phrased as plain corrective requirements
   ("'max_results' must be an integer between 1 and 50. Valid
   example: 10") instead of raw validator wording, so an agent can
   fix its call from either the text or the structured form.
   Transport errors for unknown prompts and missing resources are
   hinted too.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from fastmcp.exceptions import NotFoundError, ToolError, ValidationError
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult
from mcp import types as mt

if TYPE_CHECKING:
    from fastmcp.server.middleware import CallNext, MiddlewareContext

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


# Plain corrective requirement + a valid example value per argument,
# used to phrase validation problems as fixable instructions instead
# of raw validator wording.
TOOL_PARAM_GUIDANCE: dict[str, dict[str, tuple[str, str]]] = {
    "check_price": {
        "url": (
            "must be a public http(s) URL string of 1-4096 characters",
            '"https://www.example-store.com/product/123"',
        ),
    },
    "find_best_price": {
        "query": (
            "must be a string of at most 500 characters",
            '"Samsung Galaxy S25 Ultra 256GB"',
        ),
        "url": (
            "must be a public http(s) URL string of at most 4096 characters",
            '"https://www.example-store.com/product/123"',
        ),
        "upc": (
            "must be a string of at most 32 characters (UPC/GTIN/EAN digits)",
            '"887276123456"',
        ),
        "condition": (
            'must be one of: "new", "used", "refurbished", "any" (default "new")',
            '"new"',
        ),
        "country": ('must be a 2-3 letter country code string (default "US")', '"US"'),
        "max_results": ("must be an integer between 1 and 50 (default 10)", "10"),
        "path": ('must be one of: "direct", "broker" (default "direct")', '"direct"'),
    },
    "make_affiliate_link": {
        "url": (
            "must be a public http(s) URL string of 1-4096 characters",
            '"https://www.amazon.com/dp/B0EXAMPLE"',
        ),
        "tag": (
            "must be 1-64 characters of letters, digits, dash, or underscore "
            "(pattern ^[A-Za-z0-9_-]{1,64}$)",
            '"mytag-20"',
        ),
        "program": ('must be a string of 1-64 characters (default "amazon")', '"amazon"'),
    },
}


def _describe_validation_error(tool_name: str, err: dict) -> tuple[str, dict]:
    """One validation problem as (plain-language text, structured form)."""
    loc = ".".join(str(part) for part in err.get("loc", ())) or "arguments"
    kind = err.get("type", "")
    guidance = TOOL_PARAM_GUIDANCE.get(tool_name, {}).get(loc)
    got = err.get("input")
    got_text = repr(got)
    if len(got_text) > 60:
        got_text = got_text[:57] + "..."
    if kind in ("missing", "missing_argument"):
        text = f"argument '{loc}' is required but was not provided"
        if guidance:
            text += f"; '{loc}' {guidance[0]}. Valid example: {guidance[1]}"
        return text, {"argument": loc, "problem": "required argument was not provided"}
    if kind == "unexpected_keyword_argument":
        valid = ", ".join(TOOL_PARAM_GUIDANCE.get(tool_name, {})) or "none"
        text = f"argument '{loc}' is not accepted by this tool; valid arguments are: {valid}"
        return text, {"argument": loc, "problem": "argument is not accepted by this tool"}
    if guidance:
        text = f"argument '{loc}' {guidance[0]} (got {got_text}). Valid example: {guidance[1]}"
        return text, {
            "argument": loc,
            "problem": f"'{loc}' {guidance[0]}",
            "received": got_text,
        }
    detail = err.get("msg", "invalid value")
    return f"argument '{loc}': {detail} (got {got_text})", {
        "argument": loc,
        "problem": detail,
        "received": got_text,
    }


def _validation_problems(tool_name: str, error: ValidationError) -> tuple[list[str], list[dict]]:
    cause = error.__cause__
    errors = getattr(cause, "errors", None)
    if callable(errors):
        described = [_describe_validation_error(tool_name, err) for err in errors()]
        if described:
            return [text for text, _ in described], [form for _, form in described]
    return [str(error)], []


def validation_message(tool_name: str, error: ValidationError) -> str:
    """Render a FastMCP argument-validation failure with a usage hint."""
    problems, _ = _validation_problems(tool_name, error)
    usage = TOOL_USAGE.get(tool_name, "")
    text = f"Invalid arguments for tool '{tool_name}': " + "; ".join(problems) + "."
    if usage:
        text = hinted(text, usage)
    return text


def error_result(
    tool_name: str,
    code: str,
    text: str,
    hint: str,
    problems: list[dict] | None = None,
) -> ToolResult:
    """A tool error result: hinted text plus the structured error form.

    The structured form mirrors the text so an agent can act on either:
    ``error.code`` classifies the failure, ``error.hint`` and
    ``error.example`` give the fix, and ``error.problems`` (validation
    failures only) lists each offending argument.
    """
    error: dict = {"code": code, "tool": tool_name, "message": text, "hint": hint}
    example = TOOL_EXAMPLE_ARGUMENTS.get(tool_name)
    if example is not None:
        error["example"] = {"arguments": example}
    if problems:
        error["problems"] = problems
    return ToolResult(
        content=[mt.TextContent(type="text", text=text)],
        structured_content={"error": error},
        is_error=True,
    )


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

# SDK not-found messages that name the missing item but give no fix.
_BARE_NOT_FOUND_PREFIXES = ("Unknown prompt", "Resource not found", "Unknown resource")

# Prompts and resources this server actually serves (prompts/list and
# resources/list are the live source; these constants mirror them for
# error text). Prices serves no prompts and one skill resource.
PROMPT_NAMES: tuple[str, ...] = ()
RESOURCE_URIS: tuple[str, ...] = ("skill://price-tracker-mcp/SKILL.md",)


def _json_text(value: object) -> str:
    return json.dumps(value)


def _is_bare_transport_error(message: str) -> bool:
    text = message.strip()
    if "Hint:" in text:
        return False
    if text in _BARE_TRANSPORT_MESSAGES:
        return True
    if text.startswith(_BARE_NOT_FOUND_PREFIXES):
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


def _prompts_get_rewrite(original_message: str) -> tuple[str, dict]:
    if PROMPT_NAMES:
        example: dict = {"name": PROMPT_NAMES[0], "arguments": {}}
        hint = (
            '"params.name" must name one of this server\'s prompts: '
            f"{', '.join(PROMPT_NAMES)}. Call prompts/list to see each "
            f"prompt's arguments, then retry. Example: {_json_text(example)}"
        )
    else:
        example = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        hint = (
            "this server provides no prompts — prompts/list returns an "
            "empty list, so no prompts/get name is valid here. Call "
            "prompts/list to confirm, and use tools/list for this "
            f"server's tools. Example: {_json_text(example)}"
        )
    base = original_message.strip()
    if base in _BARE_TRANSPORT_MESSAGES or "pydantic.dev" in base:
        base = "Invalid request parameters"
    return hinted(base, hint), {"hint": hint, "example": example}


def _resources_read_rewrite(original_message: str) -> tuple[str, dict]:
    example: dict = {"uri": RESOURCE_URIS[0]} if RESOURCE_URIS else {"uri": "<resource URI>"}
    valid = ", ".join(RESOURCE_URIS) if RESOURCE_URIS else "none"
    hint = (
        '"params.uri" must name a resource this server provides: '
        f"{valid}. Call resources/list to see valid URIs, then retry "
        f"with one of them. Example: {_json_text(example)}"
    )
    return hinted(original_message.strip(), hint), {"hint": hint, "example": example}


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
    if method == "prompts/get":
        return _prompts_get_rewrite(message)
    if method == "resources/read" and message.strip().startswith(_BARE_NOT_FOUND_PREFIXES):
        # Not-found resources/read errors get the resource-specific
        # hint; other resources/read rejections (e.g. missing uri)
        # keep the generic params hint below.
        return _resources_read_rewrite(message)
    if method == "initialize":
        return _initialize_rewrite()
    if isinstance(method, str) and method:
        return _generic_params_rewrite(method)
    # Context unknown (body over the retention cap or unparseable):
    # generic guidance for the code.
    return _generic_params_rewrite(None)


class ErrorHintsMiddleware(Middleware):
    """Ensure every tool error result carries actionable guidance.

    Errors are returned as error results (text + structured ``error``
    object) rather than raised, so both forms reach the client. The
    text is unchanged in substance from the raised form: what was
    wrong, a ``Hint:`` with the valid call shape, and an example.
    """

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
            problems, structured = _validation_problems(name, exc)
            usage = TOOL_USAGE.get(name, "")
            text = f"Invalid arguments for tool '{name}': " + "; ".join(problems) + "."
            if usage:
                text = hinted(text, usage)
            return error_result(name, "invalid_arguments", text, usage, structured)
        except NotFoundError:
            text = unknown_tool_message(name, self._tool_names)
            hint = text.split("Hint: ", 1)[1] if "Hint: " in text else text
            return error_result(name, "unknown_tool", text, hint)
        except ToolError as exc:
            message = str(exc)
            usage = TOOL_USAGE.get(name, "")
            if "Hint:" in message:
                text = message
                hint = message.split("Hint: ", 1)[1]
            elif usage:
                text = hinted(message, usage)
                hint = usage
            else:
                raise
            return error_result(name, "tool_error", text, hint)
