"""Pytest setup: install the fake ``apify`` SDK before importing src."""

from __future__ import annotations

import sys
import types
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

ACTOR_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ACTOR_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fake_apify  # noqa: E402

_fake_module = types.ModuleType("apify")
_fake_module.Actor = fake_apify.Actor
sys.modules["apify"] = _fake_module

TEST_INTERNAL_KEY = "test-internal-key-0123456789abcdef0123456789"
EVENT_PRICES = {
    "product-checked": Decimal("0.004"),
    "best-price-comparison": Decimal("0.025"),
    "affiliate-link": Decimal("0.005"),
}


@pytest.fixture()
def fake_actor(monkeypatch):
    """Reset fake Actor state and arm the internal key env var."""
    fake_apify.Actor.reset()
    fake_apify.Actor.charging_manager = fake_apify.FakeChargingManager(
        pay_per_event=True, per_event_prices=EVENT_PRICES
    )
    monkeypatch.setenv("IOCONNEX_INTERNAL_KEY", TEST_INTERNAL_KEY)
    monkeypatch.setenv("IOCONNEX_API_BASE_URL", "https://backend.test")
    return fake_apify.Actor


@pytest.fixture()
def backend_calls():
    """Record backend requests made through the mock transport."""
    return []


@pytest.fixture()
def mock_transport(backend_calls):
    """httpx MockTransport with canned backend responses per path."""

    def handler(request: httpx.Request) -> httpx.Response:
        backend_calls.append(request)
        path = request.url.path
        if path == "/price":
            return httpx.Response(
                200,
                json={
                    "price": 249.99,
                    "currency": "USD",
                    "title": "Sony WH-1000XM5",
                    "availability": "InStock",
                    "source": "json-ld",
                },
            )
        if path == "/best-price":
            return httpx.Response(
                200,
                json={
                    "identity": {"kind": "query", "title": "Sony WH-1000XM5", "upc": None},
                    "condition": "new",
                    "country": "US",
                    "verdict": "best_offer",
                    "best_offer": {
                        "retailer": "Best Buy",
                        "seller": None,
                        "price": 249.99,
                        "currency": "USD",
                        "shipping": 0.0,
                        "total_if_known": 249.99,
                        "availability": "in_stock",
                        "condition": "new",
                        "url": "https://www.bestbuy.com/site/x",
                        "source_api": "bestbuy_products_api",
                        "fetched_at": "2026-12-01T19:00:00Z",
                        "match_confidence": 0.97,
                        "title": "Sony WH-1000XM5",
                        "variant_mismatch": False,
                    },
                    "best_found": None,
                    "offers": [],
                    "source_status": {},
                    "fetched_at": "2026-12-01T19:00:00Z",
                    "cache": {"hit": False},
                    "notes": [],
                },
            )
        if path == "/affiliate":
            return httpx.Response(200, json={"url": "https://www.amazon.com/dp/B0X?tag=t-20"})
        return httpx.Response(404, json={"error": "not_found", "message": "no route"})

    return httpx.MockTransport(handler)
