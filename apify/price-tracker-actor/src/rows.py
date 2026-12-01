"""Dataset row builders for the Price Tracker Actor.

One row per input item. Rows carry structured fields only: no backend
URLs, no credentials, no internal diagnostics. ``charged_event`` names
the pay-per-event event charged for the row, or ``None`` when the row
was not charged (error and skipped rows are never charged).
"""

from __future__ import annotations

import urllib.parse

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_SKIPPED = "skipped"


def _base_row(index: int, mode: str, checked_at: str) -> dict:
    return {
        "item_index": index,
        "mode": mode,
        "status": STATUS_OK,
        "checked_at": checked_at,
        "charged_event": None,
    }


def _retailer_from_url(url: str) -> str | None:
    try:
        host = urllib.parse.urlparse(url).hostname
    except ValueError:
        return None
    if not host:
        return None
    return host[4:] if host.startswith("www.") else host


def check_price_row(
    index: int, item: dict, result: dict, checked_at: str, charged_event: str | None
) -> dict:
    """Row for a successful single-page price check."""
    row = _base_row(index, "check_price", checked_at)
    row.update(
        {
            "charged_event": charged_event,
            "url": item.get("url"),
            "retailer": _retailer_from_url(item.get("url") or ""),
            "product": result.get("title"),
            "price": result.get("price"),
            "currency": result.get("currency"),
            "availability": result.get("availability"),
            "extraction_source": result.get("source"),
        }
    )
    return row


def best_price_row(
    index: int, item: dict, result: dict, checked_at: str, charged_event: str | None
) -> dict:
    """Row for a cross-retailer comparison.

    Top-level convenience fields mirror the winning offer (``best_offer``
    when the backend names one, else ``best_found``); the full ranked
    comparison rides along under ``offers``. The backend's verdict
    discipline is preserved verbatim: ``best_offer`` is only set on a
    high-confidence match with a known delivered total.
    """
    row = _base_row(index, "best_price", checked_at)
    identity = result.get("identity") or {}
    winner = result.get("best_offer") or result.get("best_found") or {}
    row.update(
        {
            "charged_event": charged_event,
            "query": item.get("query"),
            "url": item.get("url"),
            "upc": item.get("upc") or identity.get("upc"),
            "product": identity.get("title"),
            "verdict": result.get("verdict"),
            "best_retailer": winner.get("retailer"),
            "best_price": winner.get("price"),
            "best_currency": winner.get("currency"),
            "best_shipping": winner.get("shipping"),
            "best_total_if_known": winner.get("total_if_known"),
            "best_availability": winner.get("availability"),
            "best_url": winner.get("url"),
            "best_offer": result.get("best_offer"),
            "best_found": result.get("best_found"),
            "offers": result.get("offers") or [],
            "identity": identity,
            "condition": result.get("condition"),
            "country": result.get("country"),
            "notes": result.get("notes") or [],
        }
    )
    return row


def affiliate_row(
    index: int, item: dict, result: dict, checked_at: str, charged_event: str | None
) -> dict:
    """Row for a generated affiliate link."""
    row = _base_row(index, "affiliate_link", checked_at)
    row.update(
        {
            "charged_event": charged_event,
            "url": item.get("url"),
            "affiliate_url": result.get("url"),
            "program": item.get("program") or "amazon",
            "tag": item.get("tag"),
        }
    )
    return row


def error_row(index: int, mode: str, checked_at: str, code: str, message: str) -> dict:
    """Row for an item that could not be served. Never charged."""
    row = _base_row(index, mode, checked_at)
    row.update(
        {
            "status": STATUS_ERROR,
            "error_code": code,
            "error_message": message,
        }
    )
    return row


def skipped_row(index: int, mode: str, checked_at: str, reason: str) -> dict:
    """Row for an item not attempted (per-run cap or charge budget)."""
    row = _base_row(index, mode, checked_at)
    row.update(
        {
            "status": STATUS_SKIPPED,
            "skip_reason": reason,
        }
    )
    return row
