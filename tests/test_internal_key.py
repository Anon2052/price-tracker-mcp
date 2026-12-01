"""Tests for the internal service-key payment bypass (Apify Actor channel).

Contract (2026-12-01 build):
- A REST tool call carrying a matching ``X-IOConnex-Internal-Key`` skips
  x402 payment AND the monthly free bucket; served calls roll up in
  ``usage_daily`` as plan_type ``internal`` at list-price credits.
- Fail closed: env var unset, env key shorter than the minimum, header
  absent, or wrong key all fall through to normal metering (402 challenge
  or the free bucket, exactly as if the header were not there).
- Rate limiting still applies to bypassed calls.
- MCP paths are never bypassed (REST_TOOL_MAP scope).
- No key material in logs.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from price_tracker import billing
from price_tracker import x402 as x402_mod
from price_tracker.rest_app import create_app

from .test_payments import _mock_facilitator_down

PAY_TO = "0xAbC1230000000000000000000000000000000000"
INTERNAL_KEY = "test-internal-key-0123456789abcdef0123456789"
WRONG_KEY = "wrong-internal-key-0123456789abcdef0123456"
PRICE_HTML = (
    "<html><head><title>Widget</title>"
    '<meta property="og:price:amount" content="9.99" /></head></html>'
)


@pytest.fixture(autouse=True)
def _isolated_billing_db(monkeypatch, tmp_path):
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "billing.db"))


def _stub_price_backend(monkeypatch):
    from price_tracker import price as price_mod

    monkeypatch.setattr(price_mod, "fetch_html", lambda url, timeout=20: PRICE_HTML)


def _enable_x402_no_free_tier(monkeypatch):
    monkeypatch.setenv("X402_ENABLED", "true")
    monkeypatch.setenv("X402_PAY_TO", PAY_TO)
    monkeypatch.setenv("X402_FACILITATOR_URL", "https://x402.test/facilitator")
    monkeypatch.setenv("FREE_TIER_ENABLED", "0")


def _internal_headers(key: str = INTERNAL_KEY) -> dict:
    return {"X-IOConnex-Internal-Key": key}


@pytest.fixture()
def internal_client(monkeypatch, tmp_path):
    """x402 on, free tier OFF, internal key configured. Anonymous = 402."""
    _enable_x402_no_free_tier(monkeypatch)
    monkeypatch.setenv("IOCONNEX_INTERNAL_KEY", INTERNAL_KEY)
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "internal.db"))
    _stub_price_backend(monkeypatch)
    x402_mod._reset_replay_cache()
    with TestClient(create_app()) as client:
        yield client


# ------------------------------------------------------------ bypass works


def test_internal_key_serves_without_payment(internal_client):
    r = internal_client.post(
        "/price", json={"url": "https://example.com/"}, headers=_internal_headers()
    )
    assert r.status_code == 200
    assert r.json()["price"] == 9.99


def test_internal_key_covers_paid_alias_and_affiliate(internal_client):
    r = internal_client.post(
        "/paid/price", json={"url": "https://example.com/"}, headers=_internal_headers()
    )
    assert r.status_code == 200
    r = internal_client.post(
        "/affiliate",
        json={"url": "https://www.amazon.com/dp/B0X", "tag": "t-20"},
        headers=_internal_headers(),
    )
    assert r.status_code == 200
    assert "tag=t-20" in r.json()["url"]


def test_internal_key_covers_best_price(internal_client, monkeypatch):
    from price_tracker import bestprice as bestprice_mod

    monkeypatch.setattr(
        bestprice_mod,
        "find_best_price",
        lambda **kwargs: {"verdict": "no_confident_match", "offers": []},
    )
    r = internal_client.post("/best-price", json={"query": "widget"}, headers=_internal_headers())
    assert r.status_code == 200
    assert r.json()["verdict"] == "no_confident_match"


def test_internal_bypass_precedes_payment_flow(internal_client, monkeypatch):
    # Facilitator down would 503 a paying caller; the bypass must not care.
    _mock_facilitator_down(monkeypatch)
    r = internal_client.post(
        "/price", json={"url": "https://example.com/"}, headers=_internal_headers()
    )
    assert r.status_code == 200


def test_internal_usage_rollup(internal_client):
    internal_client.post(
        "/price", json={"url": "https://example.com/"}, headers=_internal_headers()
    )
    internal_client.post(
        "/affiliate",
        json={"url": "https://www.amazon.com/dp/B0X", "tag": "t-20"},
        headers=_internal_headers(),
    )
    stats = billing.get_usage_stats(1)
    tools = stats["days"][0]["tools"]
    assert tools["check_price"]["internal"] == {"calls": 1, "credits": 0.8}
    assert tools["make_affiliate_link"]["internal"] == {"calls": 1, "credits": 0.5}
    assert stats["totals"]["internal"] == {"calls": 2, "credits": 1.3}
    assert stats["totals"]["free"] == {"calls": 0, "credits": 0.0}
    assert stats["totals"]["x402"] == {"calls": 0, "credits": 0.0}


def test_internal_calls_do_not_consume_free_bucket(monkeypatch, tmp_path):
    _enable_x402_no_free_tier(monkeypatch)
    monkeypatch.delenv("FREE_TIER_ENABLED", raising=False)  # free tier ON
    monkeypatch.setenv("FREE_MONTHLY_CREDITS", "4")  # 5 check_price calls
    monkeypatch.setenv("IOCONNEX_INTERNAL_KEY", INTERNAL_KEY)
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "free.db"))
    _stub_price_backend(monkeypatch)
    x402_mod._reset_replay_cache()
    with TestClient(create_app()) as client:
        for _ in range(6):  # more internal calls than the bucket allows
            r = client.post(
                "/price",
                json={"url": "https://example.com/"},
                headers={**_internal_headers(), "X-Forwarded-For": "10.0.0.9"},
            )
            assert r.status_code == 200
        # The bucket is untouched: an anonymous call from the same IP
        # still draws free credit instead of hitting free_tier_exhausted.
        r = client.post(
            "/price",
            json={"url": "https://example.com/"},
            headers={"X-Forwarded-For": "10.0.0.9"},
        )
        assert r.status_code == 200
    stats = billing.get_usage_stats(1)
    assert stats["totals"]["internal"] == {"calls": 6, "credits": 4.8}
    assert stats["totals"]["free"] == {"calls": 1, "credits": 0.8}


# ------------------------------------------------------------ fail closed


def test_no_header_still_requires_payment(internal_client):
    r = internal_client.post("/price", json={"url": "https://example.com/"})
    assert r.status_code == 402
    assert r.json()["error"] == "payment_required"


def test_wrong_key_falls_through_to_payment(internal_client):
    r = internal_client.post(
        "/price", json={"url": "https://example.com/"}, headers=_internal_headers(WRONG_KEY)
    )
    assert r.status_code == 402
    assert r.json()["error"] == "payment_required"


def test_env_unset_disables_bypass(monkeypatch, tmp_path):
    _enable_x402_no_free_tier(monkeypatch)
    monkeypatch.delenv("IOCONNEX_INTERNAL_KEY", raising=False)
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "unset.db"))
    _stub_price_backend(monkeypatch)
    x402_mod._reset_replay_cache()
    with TestClient(create_app()) as client:
        r = client.post("/price", json={"url": "https://example.com/"}, headers=_internal_headers())
        assert r.status_code == 402


def test_short_env_key_disables_bypass(monkeypatch, tmp_path):
    _enable_x402_no_free_tier(monkeypatch)
    monkeypatch.setenv("IOCONNEX_INTERNAL_KEY", "short")
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "short.db"))
    _stub_price_backend(monkeypatch)
    x402_mod._reset_replay_cache()
    with TestClient(create_app()) as client:
        r = client.post(
            "/price", json={"url": "https://example.com/"}, headers=_internal_headers("short")
        )
        assert r.status_code == 402
    assert not x402_mod.internal_key_configured()


def test_internal_key_configured_flag(monkeypatch):
    monkeypatch.delenv("IOCONNEX_INTERNAL_KEY", raising=False)
    assert not x402_mod.internal_key_configured()
    monkeypatch.setenv("IOCONNEX_INTERNAL_KEY", INTERNAL_KEY)
    assert x402_mod.internal_key_configured()


# ------------------------------------------------- scope + rate limiting


def test_mcp_path_not_bypassed(internal_client):
    r = internal_client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "check_price", "arguments": {"url": "https://example.com/"}},
        },
        headers=_internal_headers(),
    )
    assert r.status_code == 402


def test_rate_limit_still_applies(monkeypatch, tmp_path):
    _enable_x402_no_free_tier(monkeypatch)
    monkeypatch.setenv("IOCONNEX_INTERNAL_KEY", INTERNAL_KEY)
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "rl.db"))
    _stub_price_backend(monkeypatch)
    x402_mod._reset_replay_cache()
    with TestClient(create_app(rate_limit="2/minute")) as client:
        for _ in range(2):
            r = client.post(
                "/price", json={"url": "https://example.com/"}, headers=_internal_headers()
            )
            assert r.status_code == 200
        r = client.post("/price", json={"url": "https://example.com/"}, headers=_internal_headers())
        assert r.status_code == 429
        assert r.json()["error"] == "rate_limited"


def test_bypass_attributed_when_payments_off(monkeypatch, tmp_path):
    monkeypatch.delenv("X402_ENABLED", raising=False)
    monkeypatch.setenv("IOCONNEX_INTERNAL_KEY", INTERNAL_KEY)
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "off.db"))
    _stub_price_backend(monkeypatch)
    with TestClient(create_app()) as client:
        r = client.post("/price", json={"url": "https://example.com/"}, headers=_internal_headers())
        assert r.status_code == 200
    stats = billing.get_usage_stats(1)
    assert stats["totals"]["internal"] == {"calls": 1, "credits": 0.8}


def test_no_key_material_in_logs(internal_client, caplog):
    with caplog.at_level("INFO", logger="price_tracker.x402"):
        internal_client.post(
            "/price", json={"url": "https://example.com/"}, headers=_internal_headers()
        )
    assert INTERNAL_KEY not in caplog.text
    assert "internal service call served" in caplog.text
