from unittest.mock import AsyncMock, MagicMock

import pytest

from domain.dezimal import Dezimal
from domain.fetch_result import FetchOptions
from domain.global_position import AccountType, ProductType
from domain.native_entities import BITVAVO
from domain.transactions import TxType
from infrastructure.client.entity.exchange.bitvavo.bitvavo_fetcher import (
    BitvavoFetcher,
)


def _fetcher(history=None, balance=None, prices=None):
    fetcher = BitvavoFetcher()
    fetcher._client = MagicMock()
    fetcher._client.get_account_history = AsyncMock(return_value=history or [])
    fetcher._client.get_balance = AsyncMock(return_value=balance or [])
    fetcher._client.get_ticker_prices = AsyncMock(return_value=prices or [])
    return fetcher


def _item(tx_id, tx_type, **fields):
    return {
        "transactionId": tx_id,
        "executedAt": "2026-03-10T09:30:00.000Z",
        "type": tx_type,
        "priceCurrency": None,
        "priceAmount": None,
        "sentCurrency": None,
        "sentAmount": None,
        "receivedCurrency": None,
        "receivedAmount": None,
        "feesCurrency": None,
        "feesAmount": None,
        "address": None,
        **fields,
    }


BUY = _item(
    "buy-1",
    "buy",
    priceCurrency="EUR",
    priceAmount="50000",
    sentCurrency="EUR",
    sentAmount="100.25",
    receivedCurrency="BTC",
    receivedAmount="0.002",
    feesCurrency="EUR",
    feesAmount="0.25",
)


async def _transactions(fetcher, registered=None):
    result = await fetcher.transactions(registered or set(), FetchOptions())
    return result.investment


@pytest.mark.asyncio
async def test_buy_records_the_exact_cash_paid_and_fee():
    txs = await _transactions(_fetcher([BUY]))

    assert len(txs) == 1
    tx = txs[0]
    assert tx.type == TxType.BUY
    assert tx.ref == "buy-1"
    assert tx.entity == BITVAVO
    assert tx.symbol == "BTC"
    assert tx.currency == "EUR"
    assert tx.currency_amount == Dezimal("0.002")
    assert tx.price == Dezimal("50000")
    assert tx.net_amount == Dezimal("100.25")
    assert tx.fees == Dezimal("0.25")
    assert tx.amount == Dezimal("100")
    assert tx.product_type == ProductType.CRYPTO
    assert tx.date.tzinfo is not None


@pytest.mark.asyncio
async def test_sell_records_the_cash_received_after_fee():
    sell = _item(
        "sell-1",
        "sell",
        priceCurrency="EUR",
        priceAmount="60000",
        sentCurrency="BTC",
        sentAmount="0.001",
        receivedCurrency="EUR",
        receivedAmount="59.85",
        feesCurrency="EUR",
        feesAmount="0.15",
    )

    txs = await _transactions(_fetcher([sell]))

    tx = txs[0]
    assert tx.type == TxType.SELL
    assert tx.currency_amount == Dezimal("0.001")
    assert tx.net_amount == Dezimal("59.85")
    assert tx.amount == Dezimal("60")
    assert tx.fees == Dezimal("0.15")


@pytest.mark.asyncio
async def test_fee_charged_in_crypto_is_converted_to_quote_currency():
    buy = {**BUY, "feesCurrency": "BTC", "feesAmount": "0.00001"}

    txs = await _transactions(_fetcher([buy]))

    assert txs[0].fees == Dezimal("0.5")


@pytest.mark.asyncio
async def test_crypto_deposit_and_withdrawal_are_transfers_and_fiat_is_ignored():
    history = [
        _item("dep-btc", "deposit", receivedCurrency="BTC", receivedAmount="0.01"),
        _item("dep-eur", "deposit", receivedCurrency="EUR", receivedAmount="100"),
        _item("wd-btc", "withdrawal", sentCurrency="BTC", sentAmount="0.004"),
    ]

    txs = await _transactions(_fetcher(history))

    by_ref = {tx.ref: tx for tx in txs}
    assert set(by_ref) == {"dep-btc", "wd-btc"}
    assert by_ref["dep-btc"].type == TxType.TRANSFER_IN
    assert by_ref["dep-btc"].currency_amount == Dezimal("0.01")
    assert by_ref["wd-btc"].type == TxType.TRANSFER_OUT
    assert by_ref["wd-btc"].currency_amount == Dezimal("0.004")


@pytest.mark.asyncio
async def test_staking_reward_has_zero_amount():
    reward = _item(
        "stake-1", "staking", receivedCurrency="ETH", receivedAmount="0.0003"
    )

    txs = await _transactions(_fetcher([reward]))

    assert txs[0].type == TxType.REWARD
    assert txs[0].currency_amount == Dezimal("0.0003")
    assert txs[0].amount == Dezimal(0)


@pytest.mark.asyncio
async def test_registered_and_unsupported_transactions_are_skipped():
    history = [BUY, _item("loan-1", "margin_loan_borrow")]

    txs = await _transactions(_fetcher(history), registered={"buy-1"})

    assert txs == []


@pytest.mark.asyncio
async def test_history_is_requested_from_the_beginning():
    fetcher = _fetcher([BUY])

    await _transactions(fetcher)

    fetcher._client.get_account_history.assert_awaited_once_with(from_date_ms=0)


@pytest.mark.asyncio
async def test_malformed_transaction_does_not_drop_the_others():
    broken = {**BUY, "transactionId": "broken", "priceAmount": "not-a-number"}

    txs = await _transactions(_fetcher([broken, BUY]))

    assert [tx.ref for tx in txs] == ["buy-1"]


@pytest.mark.asyncio
async def test_global_position_values_crypto_in_eur_and_keeps_fiat_out_of_crypto():
    balance = [
        {"symbol": "BTC", "available": "0.02", "inOrder": "0.01"},
        {"symbol": "EUR", "available": "15.5", "inOrder": "0"},
        {"symbol": "XYZ", "available": "3", "inOrder": "0"},
        {"symbol": "ETH", "available": "0", "inOrder": "0"},
    ]
    prices = [{"market": "BTC-EUR", "price": "50000"}]

    position = await _fetcher(balance=balance, prices=prices).global_position()

    assert position.entity == BITVAVO
    assets = position.products[ProductType.CRYPTO].entries[0].assets
    by_symbol = {asset.symbol: asset for asset in assets}
    assert set(by_symbol) == {"BTC", "XYZ"}
    assert by_symbol["BTC"].amount == Dezimal("0.03")
    assert by_symbol["BTC"].market_value == Dezimal("1500")
    assert by_symbol["BTC"].currency == "EUR"
    assert by_symbol["XYZ"].market_value is None


@pytest.mark.asyncio
async def test_global_position_reports_fiat_balances_as_accounts():
    balance = [
        {"symbol": "BTC", "available": "0.02658421", "inOrder": "0"},
        {"symbol": "EUR", "available": "89.5", "inOrder": "10"},
        {"symbol": "USD", "available": "0", "inOrder": "0"},
    ]

    position = await _fetcher(balance=balance).global_position()

    accounts = position.products[ProductType.ACCOUNT].entries
    assert len(accounts) == 1
    account = accounts[0]
    assert account.currency == "EUR"
    assert account.total == Dezimal("99.5")
    assert account.type == AccountType.VIRTUAL_WALLET
    assert account.id is not None
    assets = position.products[ProductType.CRYPTO].entries[0].assets
    assert [asset.symbol for asset in assets] == ["BTC"]


@pytest.mark.asyncio
async def test_global_position_has_no_account_product_without_fiat_balance():
    balance = [
        {"symbol": "BTC", "available": "0.01", "inOrder": "0"},
        {"symbol": "EUR", "available": "0", "inOrder": "0"},
    ]

    position = await _fetcher(balance=balance).global_position()

    assert ProductType.ACCOUNT not in position.products
