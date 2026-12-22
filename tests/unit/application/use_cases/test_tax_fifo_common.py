from datetime import date, datetime
from unittest.mock import AsyncMock
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from application.use_cases.tax_fifo_common import TAX_PRODUCT_TYPES, TaxEventLoader
from domain.dezimal import Dezimal
from domain.entity import Entity, EntityOrigin, EntityType
from domain.exchange_rate import HistoricExchangeRates, HistoricExchangeRateSeries
from domain.fetch_record import DataSource
from domain.global_position import ProductType
from domain.tax_events import TaxEventIssue
from domain.tax_fifo import AmountSource
from domain.transactions import StockTx, Transactions, TxType

D = Dezimal
BROKER = Entity(
    id=uuid4(),
    name="Broker",
    natural_id=None,
    type=EntityType.FINANCIAL_INSTITUTION,
    origin=EntityOrigin.NATIVE,
    icon_url=None,
)


def buy(currency, ref):
    return StockTx(
        id=uuid4(),
        ref=ref,
        name="Asset",
        amount=D(125),
        currency=currency,
        type=TxType.BUY,
        date=datetime(2025, 3, 3, 12, tzinfo=ZoneInfo("Europe/Madrid")),
        entity=BROKER,
        source=DataSource.REAL,
        product_type=ProductType.STOCK_ETF,
        shares=D(1),
        price=D(125),
        fees=D(0),
        isin="US0000000001",
    )


def loader(txs, rates):
    transaction_port = AsyncMock()
    transaction_port.get_all = AsyncMock(return_value=txs)
    fx = AsyncMock()
    fx.get_historic_rates = AsyncMock(return_value=rates)
    return TaxEventLoader(transaction_port, fx), transaction_port, fx


USD = HistoricExchangeRates(
    series={
        "USD": HistoricExchangeRateSeries(
            days=(date(2025, 3, 3),), units_per_eur=(D("1.25"),)
        )
    }
)


@pytest.mark.asyncio
async def test_loads_rates_only_for_foreign_currencies():
    txs = Transactions(investment=[buy("usd", "a"), buy("EUR", "b")], account=[])
    tax_loader, transaction_port, fx = loader(txs, USD)

    result = await tax_loader.load({(BROKER.id, "b"): D(120)})

    transaction_port.get_all.assert_awaited_once_with(product_types=TAX_PRODUCT_TYPES)
    fx.get_historic_rates.assert_awaited_once_with({"USD"})
    assert [(e.amount_source, e.amount) for e in result.events] == [
        (AmountSource.ECB, D(100)),
        (AmountSource.FISCAL_REPORT, D(120)),
    ]


@pytest.mark.asyncio
async def test_skips_rates_when_everything_is_in_eur():
    tax_loader, _, fx = loader(Transactions(investment=[buy("EUR", "a")]), None)

    result = await tax_loader.load()

    fx.get_historic_rates.assert_not_awaited()
    assert len(result.events) == 1


@pytest.mark.asyncio
async def test_unavailable_rates_leave_foreign_trades_as_warnings():
    tax_loader, _, _ = loader(Transactions(investment=[buy("USD", "a")]), None)

    result = await tax_loader.load()

    assert result.events == ()
    assert result.warnings[0].issue == TaxEventIssue.MISSING_EUR_AMOUNT
