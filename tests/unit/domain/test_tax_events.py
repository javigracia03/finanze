from datetime import date, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from domain.dezimal import Dezimal
from domain.entity import Entity, EntityOrigin, EntityType
from domain.exchange_rate import HistoricExchangeRates, HistoricExchangeRateSeries
from domain.fetch_record import DataSource
from domain.global_position import ProductType
from domain.tax_events import TaxEventIssue, tax_events
from domain.tax_fifo import AmountSource, TaxClass, TaxEventKind, compute_tax_fifo
from domain.transactions import AccountTx, CryptoCurrencyTx, FundTx, StockTx, TxType

D = Dezimal
TZ = ZoneInfo("Europe/Madrid")
K = TaxEventKind
NO_RATES = HistoricExchangeRates()
USD_RATES = HistoricExchangeRates(
    series={
        "USD": HistoricExchangeRateSeries(
            days=(date(2025, 3, 3),), units_per_eur=(D("1.25"),)
        )
    }
)


def entity(name):
    return Entity(
        id=uuid4(),
        name=name,
        natural_id=None,
        type=EntityType.FINANCIAL_INSTITUTION,
        origin=EntityOrigin.MANUAL,
        icon_url=None,
    )


BROKER = entity("Broker")
EXCHANGE = entity("Exchange")
WALLET = entity("Wallet")


def at(day, hour=12):
    return datetime(2025, 3, day, hour, tzinfo=TZ)


def common(tx_type, day, amount, currency, owner, ref):
    return dict(
        id=uuid4(),
        ref=ref or str(uuid4()),
        name="Asset",
        amount=D(amount),
        currency=currency,
        type=tx_type,
        date=at(day),
        entity=owner,
        source=DataSource.REAL,
    )


def stock(
    tx_type,
    day,
    shares,
    amount,
    isin="US0000000001",
    currency="EUR",
    fees="0",
    owner=BROKER,
    ref=None,
):
    return StockTx(
        **common(tx_type, day, amount, currency, owner, ref),
        product_type=ProductType.STOCK_ETF,
        shares=D(shares),
        price=D(1),
        fees=D(fees),
        retentions=D(0),
        isin=isin,
    )


def fund(tx_type, day, shares, amount, isin, currency="EUR", owner=BROKER):
    return FundTx(
        **common(tx_type, day, amount, currency, owner, None),
        product_type=ProductType.FUND,
        shares=D(shares),
        price=D(1),
        fees=D(0),
        isin=isin,
    )


def coin(tx_type, day, quantity, amount, owner=EXCHANGE, fees="0"):
    return CryptoCurrencyTx(
        **common(tx_type, day, amount, "EUR", owner, None),
        product_type=ProductType.CRYPTO,
        currency_amount=D(quantity),
        symbol="BTC",
        price=D(1),
        fees=D(fees),
    )


def cash(tx_type, amount, linked_tx, currency="EUR", owner=BROKER):
    return AccountTx(
        **common(tx_type, 3, amount, currency, owner, None),
        product_type=ProductType.ACCOUNT,
        fees=D(0),
        retentions=D(0),
        linked_tx=linked_tx,
    )


def events_of(investment, account=(), rates=NO_RATES, fiscal=None):
    return tax_events(investment, account, rates, fiscal)


def issues(result):
    return [(warning.issue, warning.tx.type) for warning in result.warnings]


def test_maps_trades_to_engine_kinds_with_their_class():
    result = events_of(
        [
            stock(TxType.BUY, 3, "10", "100", fees="1"),
            stock(TxType.SELL, 5, "4", "60", fees="1"),
            coin(TxType.REWARD, 6, "0.001", "50"),
            fund(TxType.SUBSCRIPTION, 7, "2", "20", "ES0000000001"),
        ]
    )

    assert [(e.kind, e.tax_class) for e in result.events] == [
        (K.ACQUISITION, TaxClass.LISTED_SECURITY),
        (K.DISPOSAL, TaxClass.LISTED_SECURITY),
        (K.REWARD, TaxClass.CRYPTO),
        (K.ACQUISITION, TaxClass.FUND),
    ]
    buy = result.events[0]
    assert (buy.asset, buy.quantity, buy.amount, buy.fees) == (
        "US0000000001",
        D(10),
        D(100),
        D(1),
    )
    assert buy.amount_source == AmountSource.NATIVE_EUR
    assert result.warnings == ()


def test_crypto_swap_is_a_disposal_and_an_acquisition():
    result = events_of(
        [coin(TxType.SWAP_FROM, 3, "1", "500"), coin(TxType.SWAP_TO, 3, "2", "500")]
    )

    assert [e.kind for e in result.events] == [K.DISPOSAL, K.ACQUISITION]


def test_dividends_interest_and_other_products_change_no_lot():
    result = events_of(
        [
            stock(TxType.DIVIDEND, 3, "10", "5"),
            stock(TxType.FEE, 3, "10", "1"),
            cash(TxType.INFLOW, "100", None),
        ]
    )

    assert result.events == ()
    assert result.warnings == ()


def test_splits_and_rights_are_warned_about():
    result = events_of([stock(TxType.SPLIT, 3, "10", "0")])

    assert result.events == ()
    assert issues(result) == [(TaxEventIssue.UNSUPPORTED_TYPE, TxType.SPLIT)]


def test_renamed_isin_is_the_same_asset():
    result = events_of(
        [
            stock(TxType.BUY, 3, "10", "100", isin="CA0679011084"),
            stock(TxType.SELL, 5, "10", "150", isin="CA06849F1080"),
        ]
    )

    assert {e.asset for e in result.events} == {"CA06849F1080"}
    assert compute_tax_fifo(result.events).disposals[0].gain == D(50)


def test_linked_cash_movements_give_the_eur_amount():
    buy = stock(TxType.BUY, 3, "10", "120", currency="USD", fees="2", ref="order-1")
    movements = [
        cash(TxType.OUTFLOW, "110", "order-1"),
        cash(TxType.FEE, "12", "order-1"),
        cash(TxType.OUTFLOW, "999", "order-2"),
    ]

    event = events_of([buy], movements, USD_RATES).events[0]

    assert event.amount_source == AmountSource.LINKED_CASH
    assert event.amount + event.fees == D(122)
    assert event.fees == D(2)


def test_linked_cash_of_another_entity_or_currency_is_ignored():
    buy = stock(TxType.BUY, 3, "10", "125", currency="USD", ref="order-1")
    movements = [
        cash(TxType.OUTFLOW, "50", "order-1", owner=EXCHANGE),
        cash(TxType.OUTFLOW, "60", "order-1", currency="USD"),
    ]

    event = events_of([buy], movements, USD_RATES).events[0]

    assert (event.amount_source, event.amount) == (AmountSource.ECB, D(100))


def test_fiscal_amount_comes_after_linked_cash_and_before_the_ecb_rate():
    linked = stock(TxType.BUY, 3, "1", "125", currency="USD", ref="order-1")
    reported = stock(TxType.BUY, 3, "1", "125", currency="USD", ref="order-2")
    fiscal = {
        (BROKER.id, "order-1"): D(90),
        (BROKER.id, "order-2"): D(95),
    }

    result = events_of(
        [linked, reported], [cash(TxType.OUTFLOW, "99", "order-1")], USD_RATES, fiscal
    )

    assert [(e.amount_source, e.amount) for e in result.events] == [
        (AmountSource.LINKED_CASH, D(99)),
        (AmountSource.FISCAL_REPORT, D(95)),
    ]


def test_missing_rate_is_warned_about():
    result = events_of([stock(TxType.BUY, 3, "1", "10", currency="GBP")], [], USD_RATES)

    assert result.events == ()
    assert issues(result) == [(TaxEventIssue.MISSING_EUR_AMOUNT, TxType.BUY)]


def test_trade_without_quantity_is_warned_about():
    result = events_of([stock(TxType.BUY, 3, "0", "10")])

    assert issues(result) == [(TaxEventIssue.MISSING_QUANTITY, TxType.BUY)]


def test_fund_switch_pairs_both_sides_by_day_and_cash():
    result = events_of(
        [
            fund(TxType.SUBSCRIPTION, 1, "10", "100", "IE000000000A"),
            fund(TxType.SWITCH_FROM, 3, "10", "120.00", "IE000000000A"),
            fund(TxType.SWITCH_TO, 3, "40", "120.01", "IE000000000B"),
        ]
    )

    switch = result.events[1]
    assert switch.kind == K.FUND_SWITCH
    assert (switch.asset, switch.quantity) == ("IE000000000A", D(10))
    assert switch.switch_target.asset == "IE000000000B"
    assert switch.switch_target.quantity == D(40)
    assert result.warnings == ()
    report = compute_tax_fifo(result.events)
    assert report.open_lots["IE000000000B"][0].cost == D(100)


def test_ambiguous_or_lonely_fund_switches_are_warned_about():
    result = events_of(
        [
            fund(TxType.TRANSFER_OUT, 3, "10", "50", "IE000000000A"),
            fund(TxType.TRANSFER_OUT, 3, "20", "50", "IE000000000C"),
            fund(TxType.TRANSFER_IN, 3, "5", "50", "IE000000000B"),
            fund(TxType.SWITCH_TO, 4, "5", "70", "IE000000000B"),
        ]
    )

    assert result.events == ()
    assert [issue for issue, _ in issues(result)] == [
        TaxEventIssue.UNPAIRED_TRANSFER
    ] * 4


def test_fund_switch_of_other_entities_is_not_paired():
    result = events_of(
        [
            fund(TxType.SWITCH_FROM, 3, "10", "50", "IE000000000A"),
            fund(TxType.SWITCH_TO, 3, "5", "50", "IE000000000B", owner=EXCHANGE),
        ]
    )

    assert len(result.warnings) == 2


def test_fund_transfer_of_the_same_fund_is_neutral():
    result = events_of(
        [
            fund(TxType.TRANSFER_OUT, 3, "10", "50", "IE000000000A"),
            fund(TxType.TRANSFER_IN, 3, "10", "50", "IE000000000A"),
        ]
    )

    assert result.events == ()
    assert result.warnings == ()


def test_coin_moved_between_own_wallets_only_disposes_of_its_fee():
    result = events_of(
        [
            coin(TxType.BUY, 1, "0.03", "3000"),
            coin(TxType.TRANSFER_OUT, 3, "0.001", "100"),
            coin(TxType.TRANSFER_OUT, 3, "0.02", "2000"),
            coin(TxType.TRANSFER_IN, 4, "0.01998", "0", owner=WALLET),
            coin(TxType.TRANSFER_IN, 4, "0.00098", "0", owner=WALLET),
        ]
    )

    fees = [e for e in result.events if e.kind == K.TRANSFER_FEE]
    assert [(e.quantity, e.amount) for e in fees] == [
        (D("0.00002"), D(2)),
        (D("0.00002"), D(2)),
    ]
    assert result.warnings == ()
    report = compute_tax_fifo(result.events)
    assert sum(lot.quantity for lot in report.open_lots["BTC"]) == D("0.02996")


def test_transfers_that_lose_too_much_or_arrive_late_are_not_paired():
    result = events_of(
        [
            coin(TxType.TRANSFER_OUT, 3, "1", "100"),
            coin(TxType.TRANSFER_IN, 4, "0.5", "0", owner=WALLET),
            coin(TxType.TRANSFER_OUT, 3, "2", "100"),
            coin(TxType.TRANSFER_IN, 10, "2", "0", owner=WALLET),
        ]
    )

    assert result.events == ()
    assert len(result.warnings) == 4


def test_share_migration_without_loss_adds_no_event():
    result = events_of(
        [
            stock(TxType.TRANSFER_OUT, 3, "10", "0"),
            stock(TxType.TRANSFER_IN, 3, "10", "0"),
        ]
    )

    assert result.events == ()
    assert result.warnings == ()
