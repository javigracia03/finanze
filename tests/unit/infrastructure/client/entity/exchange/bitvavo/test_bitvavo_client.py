from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio

from domain.entity_login import LoginResultCode
from infrastructure.client.entity.exchange.bitvavo import bitvavo_client
from infrastructure.client.entity.exchange.bitvavo.bitvavo_client import BitvavoClient

FIXED_NOW = 1548172481.125
FIXED_NOW_MS = "1548172481125"


def _response(status=200, payload=None, headers=None):
    response = MagicMock()
    response.ok = 200 <= status < 300
    response.status = status
    response.headers = headers or {}
    response.json = AsyncMock(return_value=payload)
    response.text = AsyncMock(return_value=str(payload))
    if not response.ok:
        response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "error",
            request=httpx.Request("GET", BitvavoClient.BASE_URL),
            response=httpx.Response(status),
        )
    return response


def _history_page(items, current_page, total_pages):
    return {
        "items": items,
        "currentPage": current_page,
        "totalPages": total_pages,
        "maxItems": 100,
    }


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(bitvavo_client.time, "time", lambda: FIXED_NOW)
    client = BitvavoClient()
    client._api_key = "api-key"
    client._secret_key = "bitvavo"
    client._session = MagicMock()
    return client


@pytest_asyncio.fixture(autouse=True)
async def clear_ticker_cache():
    await BitvavoClient.get_ticker_prices.cache.clear()
    yield
    await BitvavoClient.get_ticker_prices.cache.clear()


def test_signature_matches_documented_vector(client):
    body = (
        '{"market":"BTC-EUR","side":"buy","price":"5000",'
        '"amount":"1.23","orderType":"limit"}'
    )

    signature = client._sign(FIXED_NOW_MS + "POST" + "/v2/order" + body)

    assert (
        signature == "44d022723a20973a18f7ee97398b9fdd405d2d019c8d39e24b8cc0dcb39ca016"
    )


@pytest.mark.asyncio
async def test_signed_request_signs_path_with_prefix_and_query(client):
    client._session.get = AsyncMock(
        return_value=_response(payload=_history_page([], 1, 1))
    )

    await client.get_account_history(from_date_ms=1000)

    request_path = "/v2/account/history?page=1&maxItems=100&fromDate=1000"
    client._session.get.assert_awaited_once()
    url = client._session.get.await_args.args[0]
    headers = client._session.get.await_args.kwargs["headers"]
    assert url == "https://api.bitvavo.com" + request_path
    assert headers["Bitvavo-Access-Key"] == "api-key"
    assert headers["Bitvavo-Access-Timestamp"] == FIXED_NOW_MS
    assert headers["Bitvavo-Access-Signature"] == client._sign(
        FIXED_NOW_MS + "GET" + request_path
    )


@pytest.mark.asyncio
async def test_account_history_collects_every_page(client):
    client._session.get = AsyncMock(
        side_effect=[
            _response(payload=_history_page([{"transactionId": "a"}], 1, 2)),
            _response(payload=_history_page([{"transactionId": "b"}], 2, 2)),
        ]
    )

    items = await client.get_account_history()

    assert [item["transactionId"] for item in items] == ["a", "b"]
    second_url = client._session.get.await_args_list[1].args[0]
    assert "page=2" in second_url


@pytest.mark.asyncio
async def test_account_history_without_transactions_returns_empty(client):
    client._session.get = AsyncMock(
        return_value=_response(payload=_history_page([], 1, 0))
    )

    assert await client.get_account_history() == []
    client._session.get.assert_awaited_once()


@pytest.mark.asyncio
async def test_setup_with_rejected_key_returns_invalid_credentials(client):
    client._session.get = AsyncMock(
        return_value=_response(403, {"errorCode": 309, "error": "invalid signature"})
    )

    result = await client.setup("bad-key", "bad-secret")

    assert result.code == LoginResultCode.INVALID_CREDENTIALS


@pytest.mark.asyncio
async def test_setup_with_valid_key_returns_created(client):
    client._session.get = AsyncMock(
        return_value=_response(payload=[{"symbol": "BTC", "available": "0.1"}])
    )

    result = await client.setup("api-key", "secret")

    assert result.code == LoginResultCode.CREATED


@pytest.mark.asyncio
async def test_rate_limited_request_waits_until_reset_and_retries(client, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(bitvavo_client.asyncio, "sleep", sleep)
    reset_at = str(int(FIXED_NOW * 1000) + 5000)
    client._session.get = AsyncMock(
        side_effect=[
            _response(429, {"errorCode": 105}, {"bitvavo-ratelimit-resetat": reset_at}),
            _response(payload=[{"symbol": "BTC", "available": "0.1"}]),
        ]
    )

    balance = await client.get_balance()

    assert balance == [{"symbol": "BTC", "available": "0.1"}]
    sleep.assert_awaited_once()
    assert sleep.await_args.args[0] == pytest.approx(5)


@pytest.mark.asyncio
async def test_ticker_prices_are_requested_without_authentication(client):
    client._session.get = AsyncMock(
        return_value=_response(payload=[{"market": "BTC-EUR", "price": "42540"}])
    )

    prices = await client.get_ticker_prices()

    assert prices == [{"market": "BTC-EUR", "price": "42540"}]
    assert client._session.get.await_args.kwargs["headers"] is None
