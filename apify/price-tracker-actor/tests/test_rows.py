"""Tests for dataset row builders."""

from __future__ import annotations

import json

from src import rows

TS = "2026-12-01T19:00:00Z"


def test_check_price_row_shape():
    row = rows.check_price_row(
        3,
        {"url": "https://www.bestbuy.com/site/x"},
        {
            "price": 249.99,
            "currency": "USD",
            "title": "Sony WH-1000XM5",
            "availability": "InStock",
            "source": "json-ld",
        },
        TS,
        "product-checked",
    )
    assert row["item_index"] == 3
    assert row["mode"] == "check_price"
    assert row["status"] == "ok"
    assert row["charged_event"] == "product-checked"
    assert row["retailer"] == "bestbuy.com"
    assert row["product"] == "Sony WH-1000XM5"
    assert row["price"] == 249.99
    assert row["checked_at"] == TS


def test_best_price_row_uses_best_offer():
    result = {
        "identity": {"title": "Widget", "upc": "012345678905"},
        "verdict": "best_offer",
        "best_offer": {
            "retailer": "Best Buy",
            "price": 10.0,
            "currency": "USD",
            "shipping": 0.0,
            "total_if_known": 10.0,
            "availability": "in_stock",
            "url": "https://www.bestbuy.com/site/x",
        },
        "best_found": None,
        "offers": [{"retailer": "Best Buy"}],
        "condition": "new",
        "country": "US",
        "notes": [],
    }
    row = rows.best_price_row(0, {"query": "widget"}, result, TS, "best-price-comparison")
    assert row["best_retailer"] == "Best Buy"
    assert row["best_total_if_known"] == 10.0
    assert row["upc"] == "012345678905"
    assert row["verdict"] == "best_offer"
    assert row["offers"] == [{"retailer": "Best Buy"}]


def test_best_price_row_falls_back_to_best_found():
    result = {
        "identity": {"title": "Widget"},
        "verdict": "best_found_total_unverified",
        "best_offer": None,
        "best_found": {"retailer": "eBay", "price": 8.0, "currency": "USD", "shipping": None},
        "offers": [],
        "notes": ["shipping unknown"],
    }
    row = rows.best_price_row(1, {"upc": "012345678905"}, result, TS, "best-price-comparison")
    assert row["best_retailer"] == "eBay"
    assert row["best_total_if_known"] is None
    assert row["notes"] == ["shipping unknown"]


def test_best_price_row_no_winner():
    result = {"identity": {}, "verdict": "no_confident_match", "offers": [], "notes": []}
    row = rows.best_price_row(2, {"query": "rare"}, result, TS, "best-price-comparison")
    assert row["best_price"] is None
    assert row["best_retailer"] is None
    assert row["status"] == "ok"


def test_affiliate_row():
    row = rows.affiliate_row(
        0,
        {"url": "https://www.amazon.com/dp/B0X", "tag": "t-20"},
        {"url": "https://www.amazon.com/dp/B0X?tag=t-20"},
        TS,
        "affiliate-link",
    )
    assert row["affiliate_url"].endswith("tag=t-20")
    assert row["program"] == "amazon"
    assert row["charged_event"] == "affiliate-link"


def test_error_and_skipped_rows_never_charged():
    err = rows.error_row(0, "check_price", TS, "price_not_found", "no price")
    assert err["status"] == "error"
    assert err["charged_event"] is None
    assert err["error_code"] == "price_not_found"
    skip = rows.skipped_row(1, "best_price", TS, "per_run_cap")
    assert skip["status"] == "skipped"
    assert skip["charged_event"] is None
    assert skip["skip_reason"] == "per_run_cap"


def test_rows_contain_no_internal_urls():
    built = [
        rows.check_price_row(0, {"url": "https://example.com/p"}, {"price": 1.0}, TS, None),
        rows.best_price_row(1, {"query": "w"}, {"identity": {}, "offers": []}, TS, None),
        rows.affiliate_row(2, {"url": "https://example.com/p"}, {"url": "https://x"}, TS, None),
        rows.error_row(3, "check_price", TS, "backend_timeout", "timed out"),
    ]
    blob = json.dumps(built)
    assert "onrender.com" not in blob
    assert "backend.test" not in blob
