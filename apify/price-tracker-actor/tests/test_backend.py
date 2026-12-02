"""Tests for the backend HTTP client (retries, error mapping, hygiene)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from src.backend import BackendClient, BackendError

KEY = "test-internal-key-0123456789abcdef0123456789"


def _run(coro):
    return asyncio.run(coro)


def _client(handler, **kwargs) -> BackendClient:
    return BackendClient(
        "https://backend.test", KEY, transport=httpx.MockTransport(handler), **kwargs
    )


def test_check_price_success_and_key_header():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["key"] = request.headers.get("x-ioconnex-internal-key")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"price": 9.99, "currency": "USD"})

    async def go():
        async with _client(handler) as client:
            return await client.check_price("https://example.com/p")

    assert _run(go())["price"] == 9.99
    assert seen["key"] == KEY
    assert seen["body"] == {"url": "https://example.com/p"}


def test_422_not_retried_and_message_preserved():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            422, json={"error": "price_not_found", "message": "no price found on page"}
        )

    async def go():
        async with _client(handler) as client:
            await client.check_price("https://example.com/p")

    with pytest.raises(BackendError) as excinfo:
        _run(go())
    assert excinfo.value.code == "price_not_found"
    assert excinfo.value.message == "no price found on page"
    assert len(calls) == 1


def test_429_retried_then_success():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, json={"error": "rate_limited"}, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"price": 1.5, "currency": "USD"})

    async def go():
        async with _client(handler) as client:
            return await client.check_price("https://example.com/p")

    assert _run(go())["price"] == 1.5
    assert len(calls) == 2


def test_500_exhausts_retries():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500, json={"error": "boom"})

    async def go():
        async with _client(handler, max_retries=2) as client:
            await client.check_price("https://example.com/p")

    with pytest.raises(BackendError) as excinfo:
        _run(go())
    assert excinfo.value.code == "backend_unavailable"
    assert len(calls) == 3  # initial + 2 retries


def test_402_maps_to_auth_failed_without_retry():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(402, json={"error": "payment_required"})

    async def go():
        async with _client(handler) as client:
            await client.check_price("https://example.com/p")

    with pytest.raises(BackendError) as excinfo:
        _run(go())
    assert excinfo.value.code == "backend_auth_failed"
    assert len(calls) == 1


def test_timeout_maps_to_sanitized_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    async def go():
        async with _client(handler, max_retries=0) as client:
            await client.check_price("https://example.com/p")

    with pytest.raises(BackendError) as excinfo:
        _run(go())
    assert excinfo.value.code == "backend_timeout"
    assert "backend.test" not in excinfo.value.message
    assert KEY not in excinfo.value.message


def test_transport_error_message_has_no_url_or_key():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async def go():
        async with _client(handler, max_retries=0) as client:
            await client.best_price({"query": "widget"})

    with pytest.raises(BackendError) as excinfo:
        _run(go())
    assert excinfo.value.code == "backend_unreachable"
    assert "backend.test" not in excinfo.value.message
    assert KEY not in excinfo.value.message


def test_non_json_200_is_bad_response():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<html>oops</html>")

    async def go():
        async with _client(handler) as client:
            await client.affiliate_link("https://example.com/p", "t-20", "amazon")

    with pytest.raises(BackendError) as excinfo:
        _run(go())
    assert excinfo.value.code == "bad_backend_response"
