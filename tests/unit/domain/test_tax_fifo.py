from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from domain.dezimal import Dezimal
from domain.tax_fifo import (
    AmountSource,
    FundSwitchTarget,
    TaxClass,
    TaxEvent,
    TaxEventKind,
    TaxWarningKind,
    compute_tax_fifo,
    open_lots_at,
    reward_income_by_year,
    summarize_by_year,
)

D = Dezimal
TZ = ZoneInfo("Europe/Madrid")
K = TaxEventKind


def at(year, month, day, hour=12, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=TZ)


def event(
    kind,
    when,
    quantity,
    amount="0",
    asset="BTC",
    tax_class=TaxClass.CRYPTO,
    ref=None,
    fees="0",
    source=AmountSource.NATIVE_EUR,
    switch_target=None,
):
    return TaxEvent(
        asset=asset,
        kind=kind,
        timestamp=when,
        quantity=D(quantity),
        amount=D(amount),
        tax_class=tax_class,
        amount_source=source,
        source_ref=ref,
        fees=D(fees),
        switch_target=switch_target,
    )


def stock(kind, when, quantity, amount, ref=None, fees="0"):
    return event(
        kind,
        when,
        quantity,
        amount,
        "ES0000000001",
        TaxClass.LISTED_SECURITY,
        ref,
        fees,
    )


def lots(report, asset):
    return [
        (lot.acquired_at, lot.quantity, lot.cost)
        for lot in report.open_lots.get(asset, ())
    ]


def warnings_of(report, kind):
    return [warning for warning in report.warnings if warning.kind == kind]


class TestFifo:
    def test_one_pool_across_entities(self):
        report = compute_tax_fifo(
            [
                event(K.ACQUISITION, at(2023, 1, 1), "1", "20000", ref="binance-buy"),
                event(K.ACQUISITION, at(2023, 6, 1), "1", "30000", ref="bitvavo-buy"),
                event(K.TRANSFER_OUT, at(2023, 7, 1), "1", ref="binance-out"),
                event(K.TRANSFER_IN, at(2023, 7, 1), "1", ref="tr-in"),
                event(K.DISPOSAL, at(2024, 2, 1), "1.5", "60000", ref="tr-sell"),
            ]
        )

        [disposal] = report.disposals
        assert [lot.source_refs for lot in disposal.lots] == [
            ("binance-buy",),
            ("bitvavo-buy",),
        ]
        assert disposal.cost == D(35000)
        assert disposal.gain == D(25000)
        assert lots(report, "BTC") == [(at(2023, 6, 1), D("0.5"), D(15000))]
        assert report.warnings == ()

    def test_partial_lot_consumption(self):
        report = compute_tax_fifo(
            [
                stock(K.ACQUISITION, at(2024, 1, 10), "25", "500"),
                stock(K.ACQUISITION, at(2024, 2, 10), "24", "500"),
                stock(K.DISPOSAL, at(2024, 9, 10), "24.5", "498"),
            ]
        )

        [disposal] = report.disposals
        assert [(lot.quantity, lot.cost) for lot in disposal.lots] == [
            (D("24.5"), D(490))
        ]
        assert disposal.gain == D(8)
        assert lots(report, "ES0000000001") == [
            (at(2024, 1, 10), D("0.5"), D(10)),
            (at(2024, 2, 10), D(24), D(500)),
        ]

    def test_fees_raise_cost_and_lower_proceeds(self):
        report = compute_tax_fifo(
            [
                stock(K.ACQUISITION, at(2024, 1, 10), "10", "1000", fees="5"),
                stock(K.DISPOSAL, at(2024, 5, 10), "10", "1200", fees="3"),
            ]
        )

        [disposal] = report.disposals
        assert disposal.cost == D(1005)
        assert disposal.proceeds == D(1197)
        assert disposal.gain == D(192)

    def test_amount_sources_of_sale_and_lots(self):
        report = compute_tax_fifo(
            [
                event(
                    K.ACQUISITION, at(2024, 1, 1), "1", "100", source=AmountSource.ECB
                ),
                event(
                    K.DISPOSAL,
                    at(2024, 2, 1),
                    "1",
                    "150",
                    source=AmountSource.LINKED_CASH,
                ),
            ]
        )

        assert report.disposals[0].amount_sources == {
            AmountSource.ECB,
            AmountSource.LINKED_CASH,
        }


class TestRewards:
    def test_reward_lot_costs_its_value_and_counts_as_income(self):
        report = compute_tax_fifo(
            [
                event(K.REWARD, at(2024, 3, 1), "0.01", "300", ref="staking"),
                event(K.REWARD, at(2025, 3, 1), "0.01", "400"),
                event(K.DISPOSAL, at(2025, 6, 1), "0.015", "700"),
            ]
        )

        [disposal] = report.disposals
        assert disposal.cost == D(500)
        assert disposal.gain == D(200)
        assert [reward.source_ref for reward in report.rewards] == ["staking", None]
        assert reward_income_by_year(report) == {2024: D(300), 2025: D(400)}


class TestTransfers:
    def test_unit_fee_is_a_disposal_for_nothing(self):
        report = compute_tax_fifo(
            [
                event(K.ACQUISITION, at(2024, 1, 1), "1", "30000"),
                event(K.TRANSFER_OUT, at(2024, 2, 1), "1"),
                event(K.TRANSFER_FEE, at(2024, 2, 1), "0.00002", "1", ref="fee"),
                event(K.TRANSFER_IN, at(2024, 2, 1), "0.99998"),
            ],
            {},
        )

        [fee] = report.disposals
        assert fee.event.kind == K.TRANSFER_FEE
        assert fee.proceeds == D(0)
        assert fee.cost == D("0.6")
        assert fee.gain == D("-0.6")
        assert lots(report, "BTC") == [(at(2024, 1, 1), D("0.99998"), D("29999.4"))]


class TestFundSwitch:
    def test_switch_keeps_dates_and_cost_without_a_gain(self):
        fund_b = FundSwitchTarget("FUND-B", D(300))
        report = compute_tax_fifo(
            [
                event(
                    K.ACQUISITION,
                    at(2020, 3, 1),
                    "100",
                    "1000",
                    "FUND-A",
                    TaxClass.FUND,
                    "a1",
                ),
                event(
                    K.ACQUISITION,
                    at(2021, 6, 1),
                    "50",
                    "600",
                    "FUND-A",
                    TaxClass.FUND,
                    "a2",
                ),
                event(
                    K.ACQUISITION,
                    at(2022, 1, 1),
                    "10",
                    "150",
                    "FUND-B",
                    TaxClass.FUND,
                    "b1",
                ),
                event(
                    K.FUND_SWITCH,
                    at(2023, 1, 1),
                    "150",
                    "1900",
                    "FUND-A",
                    TaxClass.FUND,
                    "switch",
                    switch_target=fund_b,
                ),
                event(
                    K.DISPOSAL, at(2024, 1, 1), "250", "2500", "FUND-B", TaxClass.FUND
                ),
            ],
            {},
        )

        assert "FUND-A" not in report.open_lots
        [disposal] = report.disposals
        assert [
            (lot.acquired_at, lot.quantity, lot.cost, lot.source_refs)
            for lot in disposal.lots
        ] == [
            (at(2020, 3, 1), D(200), D(1000), ("a1", "switch")),
            (at(2021, 6, 1), D(50), D(300), ("a2", "switch")),
        ]
        assert disposal.gain == D(1200)
        assert lots(report, "FUND-B") == [
            (at(2021, 6, 1), D(50), D(300)),
            (at(2022, 1, 1), D(10), D(150)),
        ]

    def test_switch_needs_a_target(self):
        with pytest.raises(ValueError):
            event(K.FUND_SWITCH, at(2023, 1, 1), "1", asset="FUND-A")


class TestSwap:
    def test_swap_disposes_and_acquires_at_the_same_value(self):
        report = compute_tax_fifo(
            [
                event(K.ACQUISITION, at(2024, 1, 1), "1", "2000", "ETH"),
                event(K.DISPOSAL, at(2024, 5, 1), "1", "2500", "ETH", ref="swap"),
                event(K.ACQUISITION, at(2024, 5, 1), "0.05", "2500", "BTC", ref="swap"),
            ]
        )

        [disposal] = report.disposals
        assert (disposal.event.asset, disposal.gain) == ("ETH", D(500))
        assert lots(report, "BTC") == [(at(2024, 5, 1), D("0.05"), D(2500))]
        assert "ETH" not in report.open_lots


class TestWarnings:
    def test_oversell_reports_shortfall_without_inventing_cost(self):
        report = compute_tax_fifo(
            [
                event(K.ACQUISITION, at(2024, 1, 1), "1", "100"),
                event(K.DISPOSAL, at(2024, 2, 1), "1.5", "300", ref="sell"),
            ]
        )

        [disposal] = report.disposals
        assert disposal.shortfall == D("0.5")
        assert disposal.cost == D(100)
        [warning] = report.warnings
        assert (warning.kind, warning.quantity, warning.event.source_ref) == (
            TaxWarningKind.SHORTFALL,
            D("0.5"),
            "sell",
        )

    def test_loss_with_a_buy_within_two_months_before(self):
        report = compute_tax_fifo(
            [
                stock(K.ACQUISITION, at(2024, 1, 10), "10", "1000"),
                stock(K.ACQUISITION, at(2024, 4, 20), "5", "300"),
                stock(K.DISPOSAL, at(2024, 6, 1), "10", "600", ref="sell"),
            ]
        )

        [warning] = warnings_of(report, TaxWarningKind.DEFERRED_LOSS)
        assert (warning.event.source_ref, warning.quantity) == ("sell", D(5))
        assert warning.amount == D(-200)
        assert report.disposals[0].gain == D(-400)

    def test_loss_with_a_buy_within_two_months_after(self):
        report = compute_tax_fifo(
            [
                stock(K.ACQUISITION, at(2024, 1, 10), "10", "1000"),
                stock(K.DISPOSAL, at(2024, 6, 1), "10", "600"),
                stock(K.ACQUISITION, at(2024, 7, 31), "20", "1000"),
            ]
        )

        [warning] = warnings_of(report, TaxWarningKind.DEFERRED_LOSS)
        assert warning.amount == D(-400)
        [summary] = summarize_by_year(report)
        assert (summary.losses, summary.deferred_losses) == (D(-400), D(-400))

    def test_buys_outside_the_window_or_lots_sold_defer_nothing(self):
        report = compute_tax_fifo(
            [
                stock(K.ACQUISITION, at(2024, 4, 20), "10", "1000"),
                stock(K.DISPOSAL, at(2024, 6, 1), "10", "600"),
                stock(K.ACQUISITION, at(2024, 8, 2), "10", "500"),
            ]
        )

        assert warnings_of(report, TaxWarningKind.DEFERRED_LOSS) == []

    def test_windows_are_set_per_tax_class(self):
        events = [
            event(K.ACQUISITION, at(2024, 1, 1), "1", "1000"),
            event(K.DISPOSAL, at(2024, 6, 1), "1", "500"),
            event(K.ACQUISITION, at(2024, 11, 1), "1", "500"),
        ]

        assert warnings_of(compute_tax_fifo(events), TaxWarningKind.DEFERRED_LOSS)
        assert not compute_tax_fifo(events, {TaxClass.CRYPTO: 2}).warnings

    def test_gains_are_never_deferred(self):
        report = compute_tax_fifo(
            [
                stock(K.ACQUISITION, at(2024, 1, 10), "10", "1000"),
                stock(K.DISPOSAL, at(2024, 6, 1), "10", "1500"),
                stock(K.ACQUISITION, at(2024, 6, 2), "10", "1500"),
            ]
        )

        assert report.warnings == ()


class TestYears:
    def test_summary_splits_years_and_tax_classes(self):
        report = compute_tax_fifo(
            [
                stock(K.ACQUISITION, at(2024, 1, 1), "20", "2000"),
                event(K.ACQUISITION, at(2024, 1, 1), "2", "2000"),
                stock(K.DISPOSAL, at(2024, 12, 31, 23, 59), "10", "1500"),
                event(K.DISPOSAL, at(2024, 12, 31, 23, 59), "1", "800"),
                stock(K.DISPOSAL, at(2025, 1, 1, 0, 0), "10", "900"),
            ],
            {},
        )

        summaries = [
            (s.year, s.tax_class, s.proceeds, s.cost, s.gains, s.losses, s.net)
            for s in summarize_by_year(report)
        ]
        assert summaries == [
            (2024, TaxClass.CRYPTO, D(800), D(1000), D(0), D(-200), D(-200)),
            (2024, TaxClass.LISTED_SECURITY, D(1500), D(1000), D(500), D(0), D(500)),
            (2025, TaxClass.LISTED_SECURITY, D(900), D(1000), D(0), D(-100), D(-100)),
        ]

    def test_open_lots_at_year_end(self):
        events = [
            event(K.ACQUISITION, at(2024, 1, 1), "2", "2000"),
            event(K.DISPOSAL, at(2024, 6, 1), "1", "1500"),
            event(K.DISPOSAL, at(2025, 2, 1), "1", "1500"),
        ]

        [lot] = open_lots_at(events, at(2024, 12, 31, 23, 59))["BTC"]
        assert (lot.acquired_at, lot.quantity, lot.cost) == (
            at(2024, 1, 1),
            D(1),
            D(1000),
        )
        assert open_lots_at(events, at(2025, 12, 31, 23, 59)) == {}


class TestOrdering:
    def test_acquisitions_go_first_on_the_same_timestamp(self):
        same = at(2024, 3, 1)
        report = compute_tax_fifo(
            [
                event(K.DISPOSAL, same, "1", "150", ref="sell"),
                event(K.ACQUISITION, same, "1", "100", ref="buy"),
            ]
        )

        assert report.warnings == ()
        assert report.disposals[0].lots[0].source_refs == ("buy",)

    def test_same_timestamp_keeps_input_order(self):
        same = at(2024, 3, 1)
        report = compute_tax_fifo(
            [
                event(K.ACQUISITION, same, "1", "100", ref="first"),
                event(K.ACQUISITION, same, "1", "200", ref="second"),
                event(K.DISPOSAL, at(2024, 4, 1), "1", "300"),
            ]
        )

        assert report.disposals[0].lots[0].source_refs == ("first",)
