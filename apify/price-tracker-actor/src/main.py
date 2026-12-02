"""Price Tracker Actor: cross-retailer price checks, comparisons, affiliate links.

Thin wrapper over the IOConnex Price Tracker API. Each input item runs
one operation:

- ``check_price``: read one product page's current price
  (event ``product-checked``, $0.004).
- ``best_price``: compare a product across retailers and name a best
  offer only on a high-confidence match (event
  ``best-price-comparison``, $0.025).
- ``affiliate_link``: build a tagged affiliate URL
  (event ``affiliate-link``, $0.005).

Charging discipline: an event is charged only after the backend serves
the item successfully. Error and skipped rows are never charged. When
the run's charge budget (``ACTOR_MAX_TOTAL_CHARGE_USD``) is exhausted,
remaining items are skipped without backend calls. Prices above are
the Store list prices; the platform applies plan-tier discounts.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime

from apify import Actor

from . import rows
from .backend import BackendClient, BackendError

DEFAULT_BASE_URL = "https://price-tracker-mcp.onrender.com"
INTERNAL_KEY_ENV = "IOCONNEX_INTERNAL_KEY"
BASE_URL_ENV = "IOCONNEX_API_BASE_URL"

MAX_ITEMS_PER_RUN = 100
CONCURRENCY = 4

EVENTS = {
    "check_price": "product-checked",
    "best_price": "best-price-comparison",
    "affiliate_link": "affiliate-link",
}
MODES = tuple(EVENTS)
CONDITIONS = ("new", "used", "refurbished", "any")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _validate_item(item: object) -> tuple[str, dict] | tuple[None, str]:
    """Validate one input item.

    Returns ``(mode, backend_payload)`` on success or ``(None, message)``
    describing the input problem (reported as an uncharged error row).
    """
    if not isinstance(item, dict):
        return None, "Item must be an object with a mode and its fields."
    mode = item.get("mode")
    if mode not in MODES:
        return None, f"mode must be one of {', '.join(MODES)}."

    if mode == "check_price":
        url = item.get("url")
        if not _is_http_url(url):
            return None, "check_price requires url: an http(s) product page URL."
        return mode, {"url": url}

    if mode == "best_price":
        query = _clean_str(item.get("query"))
        url = _clean_str(item.get("url"))
        upc = _clean_str(item.get("upc"))
        if not (query or url or upc):
            return None, "best_price requires at least one of query, url, or upc."
        if url and not _is_http_url(url):
            return None, "best_price url must be an http(s) product page URL."
        condition = _clean_str(item.get("condition")) or "new"
        if condition not in CONDITIONS:
            return None, f"condition must be one of {', '.join(CONDITIONS)}."
        max_results = item.get("maxResults", 10)
        if not isinstance(max_results, int) or isinstance(max_results, bool):
            return None, "maxResults must be an integer between 1 and 50."
        max_results = max(1, min(50, max_results))
        return mode, {
            "query": query,
            "url": url,
            "upc": upc,
            "condition": condition,
            "country": _clean_str(item.get("country")) or "US",
            "max_results": max_results,
            "path": "direct",
        }

    # affiliate_link
    url = item.get("url")
    tag = _clean_str(item.get("tag"))
    if not _is_http_url(url):
        return None, "affiliate_link requires url: an http(s) product page URL."
    if not tag:
        return None, "affiliate_link requires tag: your affiliate tag."
    return mode, {"url": url, "tag": tag, "program": _clean_str(item.get("program")) or "amazon"}


def _clean_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _is_http_url(value: object) -> bool:
    return isinstance(value, str) and value.startswith(("http://", "https://"))


async def _call_backend(client: BackendClient, mode: str, payload: dict) -> dict:
    if mode == "check_price":
        return await client.check_price(payload["url"])
    if mode == "best_price":
        return await client.best_price(payload)
    return await client.affiliate_link(payload["url"], payload["tag"], payload["program"])


def _build_row(
    mode: str, index: int, item: dict, result: dict, checked_at: str, charged_event: str | None
) -> dict:
    if mode == "check_price":
        return rows.check_price_row(index, item, result, checked_at, charged_event)
    if mode == "best_price":
        return rows.best_price_row(index, item, result, checked_at, charged_event)
    return rows.affiliate_row(index, item, result, checked_at, charged_event)


class _RunContext:
    """Shared per-run state for item workers."""

    def __init__(self, client: BackendClient, charging, pay_per_event: bool) -> None:  # noqa: ANN001
        self.client = client
        self.charging = charging
        self.pay_per_event = pay_per_event
        self.run_tag = uuid.uuid4().hex[:12]
        self.charge_lock = asyncio.Lock()
        self.stop = asyncio.Event()
        self.counts = {"ok": 0, "error": 0, "skipped": 0}


async def _process_item(index: int, item: object, ctx: _RunContext) -> None:
    checked_at = _now_iso()
    raw_mode = item.get("mode") if isinstance(item, dict) else None
    mode_label = raw_mode if isinstance(raw_mode, str) else "unknown"

    mode, payload_or_message = _validate_item(item)
    if mode is None:
        await Actor.push_data(
            rows.error_row(index, mode_label, checked_at, "invalid_input", payload_or_message)
        )
        ctx.counts["error"] += 1
        return

    event = EVENTS[mode]
    if ctx.pay_per_event and (
        ctx.stop.is_set() or ctx.charging.is_event_charge_limit_reached(event)
    ):
        await Actor.push_data(rows.skipped_row(index, mode, checked_at, "charge_limit_reached"))
        ctx.counts["skipped"] += 1
        return

    try:
        result = await _call_backend(ctx.client, mode, payload_or_message)
    except BackendError as exc:
        Actor.log.warning("Item %d (%s) failed: %s", index, mode, exc.code)
        await Actor.push_data(rows.error_row(index, mode, checked_at, exc.code, exc.message))
        ctx.counts["error"] += 1
        return

    charged_event = None
    if ctx.pay_per_event:
        async with ctx.charge_lock:
            charge_result = await ctx.charging.charge(
                event,
                count=1,
                idempotency_key=f"{ctx.run_tag}:{index}:{event}",
            )
            if charge_result.charged_count >= 1:
                charged_event = event
            if charge_result.event_charge_limit_reached:
                ctx.stop.set()

    await Actor.push_data(_build_row(mode, index, item, result, checked_at, charged_event))
    ctx.counts["ok"] += 1


async def _run() -> None:
    actor_input = await Actor.get_input()
    items = actor_input.get("items") if isinstance(actor_input, dict) else None
    if not isinstance(items, list) or not items:
        await Actor.fail(
            status_message="Input must contain items: a non-empty array of operations."
        )
        return

    internal_key = os.environ.get(INTERNAL_KEY_ENV, "").strip()
    if not internal_key:
        await Actor.fail(
            status_message=(
                f"{INTERNAL_KEY_ENV} env var is not set. "
                "Set it as a secret environment variable on the Actor."
            )
        )
        return
    base_url = os.environ.get(BASE_URL_ENV, "").strip() or DEFAULT_BASE_URL

    charging = Actor.get_charging_manager()
    pricing = charging.get_pricing_info()
    pay_per_event = bool(pricing.is_pay_per_event)
    if pay_per_event:
        missing = [event for event in EVENTS.values() if event not in pricing.per_event_prices]
        if missing:
            await Actor.fail(
                status_message=(
                    "Pay-per-event pricing is misconfigured: missing events "
                    f"{', '.join(missing)}. Configure them in the Actor's "
                    "monetization settings before running."
                )
            )
            return

    overflow = items[MAX_ITEMS_PER_RUN:]
    items = items[:MAX_ITEMS_PER_RUN]
    if overflow:
        Actor.log.warning(
            "Input has %d items over the per-run cap of %d; they will be skipped.",
            len(overflow),
            MAX_ITEMS_PER_RUN,
        )

    async with BackendClient(base_url, internal_key) as client:
        ctx = _RunContext(client, charging, pay_per_event)
        semaphore = asyncio.Semaphore(CONCURRENCY)

        async def worker(index: int, item: object) -> None:
            async with semaphore:
                await _process_item(index, item, ctx)

        await asyncio.gather(*(worker(i, item) for i, item in enumerate(items)))

        for offset, item in enumerate(overflow):
            index = MAX_ITEMS_PER_RUN + offset
            raw_mode = item.get("mode") if isinstance(item, dict) else None
            mode_label = raw_mode if isinstance(raw_mode, str) else "unknown"
            await Actor.push_data(rows.skipped_row(index, mode_label, _now_iso(), "per_run_cap"))
            ctx.counts["skipped"] += 1

    total = charging.calculate_total_charged_amount() if pay_per_event else None
    Actor.log.info(
        "Run finished: %d ok, %d errors, %d skipped%s.",
        ctx.counts["ok"],
        ctx.counts["error"],
        ctx.counts["skipped"],
        f", ${total} charged" if total is not None else "",
    )
    await Actor.set_status_message(
        f"Processed {sum(ctx.counts.values())} items: "
        f"{ctx.counts['ok']} ok, {ctx.counts['error']} errors, {ctx.counts['skipped']} skipped."
    )


async def main() -> None:
    """Actor entry point."""
    async with Actor:
        await _run()
