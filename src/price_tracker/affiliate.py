"""make_affiliate_link: append an affiliate tracking tag to a product URL.

Supported programs:
- amazon: sets the `tag` query parameter (your Associates tag, e.g. "mytag-20")
- generic: sets a custom query parameter of your choosing

Only http(s) URLs are accepted. Tags are restricted to letters, digits,
dashes, and underscores to keep the output URL safe.
"""

from __future__ import annotations

import re
import urllib.parse

from .errors import hinted

_TAG_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PARAM_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

_PROGRAM_PARAMS = {
    "amazon": "tag",
}


class AffiliateError(Exception):
    """Raised when an affiliate link cannot be built."""


def make_affiliate_link(url: str, tag: str, program: str = "amazon") -> str:
    """Return the URL with the affiliate tracking tag applied."""
    if not _TAG_RE.match(tag):
        raise AffiliateError(
            hinted(
                "tag: 1-64 chars, letters/digits/dash/underscore only",
                "pass your affiliate tag exactly as issued, e.g. 'mytag-20'",
            )
        )
    try:
        parts = urllib.parse.urlparse(url)
    except ValueError as exc:
        raise AffiliateError(
            hinted(
                f"URL: malformed ({exc})",
                "pass a complete http(s) product URL, e.g. https://www.amazon.com/dp/B0EXAMPLE",
            )
        ) from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise AffiliateError(
            hinted(
                "URL: only http(s) URLs with a hostname are allowed",
                "use an http:// or https:// product URL with a hostname, "
                "e.g. https://www.amazon.com/dp/B0EXAMPLE",
            )
        )
    program = program.lower()
    if program in _PROGRAM_PARAMS:
        param = _PROGRAM_PARAMS[program]
    elif _PARAM_RE.match(program):
        param = program
    else:
        raise AffiliateError(
            hinted(
                f"program: unknown '{program}' (use 'amazon' or a custom parameter name)",
                "pass 'amazon' for Amazon Associates links, or the exact "
                "query-parameter name your program uses (letters/digits/"
                "dot/dash/underscore, max 64 chars)",
            )
        )
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query = [(k, v) for k, v in query if k != param]
    query.append((param, tag))
    new_query = urllib.parse.urlencode(query)
    return urllib.parse.urlunparse(parts._replace(query=new_query))
