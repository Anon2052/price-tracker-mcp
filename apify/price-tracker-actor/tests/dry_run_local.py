"""Local dry-run: Actor entrypoint against the real Price Tracker service.

Prerequisites (operator):
  1. Start the service with the bypass armed, e.g.:
       X402_ENABLED=true X402_PAY_TO=0x0000000000000000000000000000000000000001 \
       X402_FACILITATOR_URL=https://x402.test/facilitator FREE_TIER_ENABLED=0 \
       IOCONNEX_INTERNAL_KEY=dry-run-internal-key-0123456789abcdef0123456789 \
       ADMIN_KEY=dry-run-admin BILLING_DB_PATH=/tmp/dry-run-billing.db \
       uvicorn price_tracker.rest_app:app --port 8791
  2. Run: python tests/dry_run_local.py

Uses the fake SDK (tests/fake_apify.py) with pay-per-event simulation;
the backend calls, bypass auth, retries, row building, and charging
decisions are the real code paths. Rows + charges print as JSON and
land in /tmp/apify-dry-run-rows.json.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import types
from decimal import Decimal
from pathlib import Path

ACTOR_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ACTOR_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fake_apify  # noqa: E402

_fake_module = types.ModuleType("apify")
_fake_module.Actor = fake_apify.Actor
sys.modules["apify"] = _fake_module

DRY_RUN_KEY = "dry-run-internal-key-0123456789abcdef0123456789"


def main() -> int:
    os.environ["IOCONNEX_INTERNAL_KEY"] = DRY_RUN_KEY
    os.environ.setdefault("IOCONNEX_API_BASE_URL", "http://127.0.0.1:8791")

    actor = fake_apify.Actor
    actor.reset()
    actor.charging_manager = fake_apify.FakeChargingManager(
        pay_per_event=True,
        per_event_prices={
            "product-checked": Decimal("0.004"),
            "best-price-comparison": Decimal("0.025"),
            "affiliate-link": Decimal("0.005"),
        },
        max_total_charge_usd=Decimal("1.00"),
    )
    actor.input_value = {
        "items": [
            {"mode": "affiliate_link", "url": "https://www.amazon.com/dp/B0X", "tag": "t-20"},
            {"mode": "best_price", "query": "Sony WH-1000XM5 wireless headphones"},
            {"mode": "check_price", "url": "https://example.com/"},
            {"mode": "check_price"},  # invalid on purpose
            {"mode": "best_price", "upc": "012345678905"},
        ]
    }

    from src import main as actor_main

    asyncio.run(actor_main.main())

    rows = sorted(actor.pushed_rows, key=lambda r: r["item_index"])
    report = {
        "rows": rows,
        "charges": actor.charging_manager.charge_calls,
        "total_charged_usd": str(actor.charging_manager.total_charged),
        "status_messages": actor.status_messages,
    }
    Path("/tmp/apify-dry-run-rows.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))

    # Expectations for the seam proof.
    by_index = {r["item_index"]: r for r in rows}
    assert by_index[0]["status"] == "ok", by_index[0]
    assert by_index[0]["charged_event"] == "affiliate-link"
    assert by_index[1]["status"] == "ok", by_index[1]
    assert by_index[1]["charged_event"] == "best-price-comparison"
    assert by_index[3]["status"] == "error"
    assert by_index[3]["error_code"] == "invalid_input"
    assert by_index[3]["charged_event"] is None
    blob = json.dumps(rows)
    assert "127.0.0.1" not in blob and "onrender.com" not in blob
    assert DRY_RUN_KEY not in blob
    print("\nDRY-RUN ASSERTIONS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
