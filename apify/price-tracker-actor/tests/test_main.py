"""End-to-end tests for the Actor run loop (fake SDK + mock backend)."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import fake_apify
import pytest
from src.backend import BackendClient

from src import main


def _run_actor(monkeypatch, mock_transport):
    monkeypatch.setattr(
        main,
        "BackendClient",
        lambda base_url, key: BackendClient(base_url, key, transport=mock_transport),
    )
    asyncio.run(main.main())


def _rows_by_index(actor):
    return {row["item_index"]: row for row in actor.pushed_rows}


def test_mixed_batch_charges_only_successes(fake_actor, monkeypatch, mock_transport, backend_calls):
    fake_actor.input_value = {
        "items": [
            {"mode": "check_price", "url": "https://www.bestbuy.com/site/x"},
            {"mode": "best_price", "query": "Sony WH-1000XM5"},
            {"mode": "affiliate_link", "url": "https://www.amazon.com/dp/B0X", "tag": "t-20"},
            {"mode": "check_price"},  # invalid: no url
            {"mode": "bogus_mode", "url": "https://example.com/"},
        ]
    }
    _run_actor(monkeypatch, mock_transport)

    rows = _rows_by_index(fake_actor)
    assert rows[0]["status"] == "ok"
    assert rows[0]["charged_event"] == "product-checked"
    assert rows[0]["price"] == 249.99
    assert rows[1]["status"] == "ok"
    assert rows[1]["charged_event"] == "best-price-comparison"
    assert rows[1]["best_retailer"] == "Best Buy"
    assert rows[2]["status"] == "ok"
    assert rows[2]["charged_event"] == "affiliate-link"
    assert rows[3]["status"] == "error"
    assert rows[3]["error_code"] == "invalid_input"
    assert rows[3]["charged_event"] is None
    assert rows[4]["status"] == "error"
    assert rows[4]["error_code"] == "invalid_input"

    charging = fake_actor.charging_manager
    charged_events = [c["event_name"] for c in charging.charge_calls]
    assert sorted(charged_events) == ["affiliate-link", "best-price-comparison", "product-checked"]
    keys = [c["idempotency_key"] for c in charging.charge_calls]
    assert len(set(keys)) == 3
    assert charging.total_charged == Decimal("0.034")
    assert len(backend_calls) == 3  # invalid items never reach the backend
    assert fake_actor.status_messages


def test_backend_error_row_uncharged(fake_actor, monkeypatch):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422, json={"error": "price_not_found", "message": "no price found on page"}
        )

    fake_actor.input_value = {"items": [{"mode": "check_price", "url": "https://example.com/"}]}
    _run_actor(monkeypatch, httpx.MockTransport(handler))

    rows = _rows_by_index(fake_actor)
    assert rows[0]["status"] == "error"
    assert rows[0]["error_code"] == "price_not_found"
    assert rows[0]["charged_event"] is None
    assert fake_actor.charging_manager.charge_calls == []


def test_per_run_cap_skips_overflow(fake_actor, monkeypatch, mock_transport, backend_calls):
    fake_actor.input_value = {
        "items": [
            {"mode": "affiliate_link", "url": "https://www.amazon.com/dp/B0X", "tag": "t-20"}
            for _ in range(main.MAX_ITEMS_PER_RUN + 5)
        ]
    }
    _run_actor(monkeypatch, mock_transport)

    rows = _rows_by_index(fake_actor)
    assert len(rows) == main.MAX_ITEMS_PER_RUN + 5
    skipped = [r for r in rows.values() if r["status"] == "skipped"]
    assert len(skipped) == 5
    assert all(r["skip_reason"] == "per_run_cap" for r in skipped)
    assert len(backend_calls) == main.MAX_ITEMS_PER_RUN


def test_charge_budget_stops_backend_calls(fake_actor, monkeypatch, mock_transport, backend_calls):
    # Budget covers exactly two product-checked events ($0.004 each).
    fake_actor.charging_manager = fake_apify.FakeChargingManager(
        pay_per_event=True,
        per_event_prices={
            "product-checked": Decimal("0.004"),
            "best-price-comparison": Decimal("0.025"),
            "affiliate-link": Decimal("0.005"),
        },
        max_total_charge_usd=Decimal("0.008"),
    )
    fake_actor.input_value = {
        "items": [
            {"mode": "check_price", "url": "https://www.bestbuy.com/site/x"} for _ in range(6)
        ]
    }
    _run_actor(monkeypatch, mock_transport)

    rows = _rows_by_index(fake_actor)
    ok = [r for r in rows.values() if r["status"] == "ok"]
    skipped = [r for r in rows.values() if r["status"] == "skipped"]
    charged = [r for r in ok if r["charged_event"] == "product-checked"]
    assert len(charged) == 2
    assert all(r["skip_reason"] == "charge_limit_reached" for r in skipped)
    # Backend work is bounded: at most the 2 charged items plus in-flight
    # items that passed the pre-check concurrently (CONCURRENCY bound).
    assert len(backend_calls) <= 2 + main.CONCURRENCY
    assert len(backend_calls) < 6


def test_non_ppe_run_processes_without_charging(fake_actor, monkeypatch, mock_transport):
    fake_actor.charging_manager = fake_apify.FakeChargingManager(pay_per_event=False)
    fake_actor.input_value = {
        "items": [{"mode": "check_price", "url": "https://www.bestbuy.com/site/x"}]
    }
    _run_actor(monkeypatch, mock_transport)
    rows = _rows_by_index(fake_actor)
    assert rows[0]["status"] == "ok"
    assert rows[0]["charged_event"] is None


def test_missing_internal_key_fails_fast(fake_actor, monkeypatch, mock_transport, backend_calls):
    monkeypatch.delenv("IOCONNEX_INTERNAL_KEY", raising=False)
    fake_actor.input_value = {"items": [{"mode": "check_price", "url": "https://example.com/"}]}
    with pytest.raises(fake_apify.FakeActorFail):
        _run_actor(monkeypatch, mock_transport)
    assert backend_calls == []
    assert "IOCONNEX_INTERNAL_KEY" in fake_actor.fail_calls[0]["status_message"]


def test_empty_items_fails(fake_actor, monkeypatch, mock_transport):
    fake_actor.input_value = {"items": []}
    with pytest.raises(fake_apify.FakeActorFail):
        _run_actor(monkeypatch, mock_transport)


def test_misconfigured_pricing_events_fail_closed(fake_actor, monkeypatch, mock_transport):
    fake_actor.charging_manager = fake_apify.FakeChargingManager(
        pay_per_event=True,
        per_event_prices={"product-checked": Decimal("0.004")},  # two events missing
    )
    fake_actor.input_value = {"items": [{"mode": "check_price", "url": "https://example.com/"}]}
    with pytest.raises(fake_apify.FakeActorFail):
        _run_actor(monkeypatch, mock_transport)
    assert "best-price-comparison" in fake_actor.fail_calls[0]["status_message"]


def test_best_price_validation(fake_actor, monkeypatch, mock_transport, backend_calls):
    fake_actor.input_value = {
        "items": [
            {"mode": "best_price"},  # no query/url/upc
            {"mode": "best_price", "query": "w", "condition": "minty"},
            {"mode": "best_price", "upc": "012345678905"},
        ]
    }
    _run_actor(monkeypatch, mock_transport)
    rows = _rows_by_index(fake_actor)
    assert rows[0]["error_code"] == "invalid_input"
    assert rows[1]["error_code"] == "invalid_input"
    assert rows[2]["status"] == "ok"
    assert len(backend_calls) == 1
    import json

    payload = json.loads(backend_calls[0].content)
    assert payload["upc"] == "012345678905"
    assert payload["condition"] == "new"
    assert payload["max_results"] == 10
