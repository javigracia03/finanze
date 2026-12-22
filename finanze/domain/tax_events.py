"""The events the tax FIFO engine consumes, from the transactions finanze keeps.

Stocks, funds and coins of every entity go together, since FIFO runs per asset
across all of them. Transfers between the user's own accounts change no lot and
are left out, except for the units a transfer loses as its fee. Dividends and
interest change no lot either.

A transaction's EUR amount comes, in this order, from the EUR cash movement it
is linked to, from what a fiscal report says, from the transaction itself when
it is in EUR, and from the ECB reference rate of its day.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, Mapping, Optional
from uuid import UUID

from domain.dezimal import Dezimal
from domain.exchange_rate import FX_HISTORY_BASE, HistoricExchangeRates
from domain.manual_holding_entries import HoldingTx, tx_asset_key, tx_shares
from domain.tax_fifo import (
    AmountSource,
    FundSwitchTarget,
    TaxClass,
    TaxEvent,
    TaxEventKind,
    quantity_dust,
)
from domain.transactions import (
    ACCOUNT_INCOMING_TYPES,
    ACCOUNT_OUTGOING_TYPES,
    AccountTx,
    BaseTx,
    CryptoCurrencyTx,
    FundTx,
    StockTx,
    TxType,
    account_balance_delta,
    compute_net_amount,
)

ZERO = Dezimal(0)

# securities whose ISIN changed while they stayed the same asset
ISIN_SUCCESSORS: Mapping[str, str] = {"CA0679011084": "CA06849F1080"}

TAX_CLASSES: Mapping[type, TaxClass] = {
    StockTx: TaxClass.LISTED_SECURITY,
    FundTx: TaxClass.FUND,
    CryptoCurrencyTx: TaxClass.CRYPTO,
}

EVENT_KINDS: Mapping[TxType, TaxEventKind] = {
    TxType.BUY: TaxEventKind.ACQUISITION,
    TxType.SUBSCRIPTION: TaxEventKind.ACQUISITION,
    TxType.SWAP_TO: TaxEventKind.ACQUISITION,
    TxType.REWARD: TaxEventKind.REWARD,
    TxType.SELL: TaxEventKind.DISPOSAL,
    TxType.SWAP_FROM: TaxEventKind.DISPOSAL,
}
OUTGOING_TRANSFER_TYPES = frozenset({TxType.TRANSFER_OUT, TxType.SWITCH_FROM})
INCOMING_TRANSFER_TYPES = frozenset({TxType.TRANSFER_IN, TxType.SWITCH_TO})
# they change the units held in ways the engine does not follow
UNSUPPORTED_TYPES = frozenset({TxType.SPLIT, TxType.RIGHT_ISSUE, TxType.RIGHT_SELL})

# both sides of a fund switch move the same cash, to the cent
SWITCH_CASH_TOLERANCE = Dezimal("0.01")
# a coin moved between own wallets arrives within a few days, short of the fee
# the exchange or the network took; losing more than this share of it is no fee
MAX_TRANSFER_DAYS = 3
MAX_TRANSFER_FEE_SHARE = Dezimal("0.1")

TxKey = tuple[UUID, str]
# What fiscal reports say a transaction moved in EUR, fees and retentions
# included, by entity and transaction ref. Original transactions stay untouched
FiscalAmounts = Mapping[TxKey, Dezimal]


class TaxEventIssue(str, Enum):
    MISSING_EUR_AMOUNT = "MISSING_EUR_AMOUNT"
    MISSING_QUANTITY = "MISSING_QUANTITY"
    # a transfer or fund switch whose other side was not found, or not only one
    UNPAIRED_TRANSFER = "UNPAIRED_TRANSFER"
    UNSUPPORTED_TYPE = "UNSUPPORTED_TYPE"


@dataclass(frozen=True)
class TaxEventWarning:
    issue: TaxEventIssue
    tx: HoldingTx


@dataclass(frozen=True)
class TaxEvents:
    events: tuple[TaxEvent, ...]
    warnings: tuple[TaxEventWarning, ...]


@dataclass(frozen=True)
class EurAmount:
    amount: Dezimal
    fees: Dezimal
    source: AmountSource


def tx_key(tx: BaseTx) -> TxKey:
    return tx.entity.id, tx.ref


def asset_of(tx: HoldingTx) -> str:
    key = tx_asset_key(tx)
    return ISIN_SUCCESSORS.get(key, key)


def linked_cash_by_tx(account_txs: Iterable[AccountTx]) -> dict[TxKey, Dezimal]:
    """The EUR each investment transaction moved through the account movements
    linked to it."""
    totals: dict[TxKey, Dezimal] = defaultdict(lambda: ZERO)
    for tx in account_txs:
        if not tx.linked_tx or tx.currency.upper() != FX_HISTORY_BASE:
            continue
        if tx.type not in ACCOUNT_INCOMING_TYPES | ACCOUNT_OUTGOING_TYPES:
            continue
        totals[(tx.entity.id, tx.linked_tx)] += account_balance_delta(tx)
    return {key: abs(total) for key, total in totals.items()}


def _scaled(tx: HoldingTx, eur_net: Dezimal, source: AmountSource) -> EurAmount:
    """Amount and fees in EUR, given what the whole transaction came to in EUR,
    fees and retentions included."""
    net = compute_net_amount(tx)
    if net == 0:
        return EurAmount(eur_net, ZERO, source)
    rate = eur_net / net
    return EurAmount(tx.amount * rate, (tx.fees or ZERO) * rate, source)


@dataclass(frozen=True)
class EurAmounts:
    linked_cash: Mapping[TxKey, Dezimal]
    fiscal: FiscalAmounts
    rates: HistoricExchangeRates

    def of(self, tx: HoldingTx) -> Optional[EurAmount]:
        key = tx_key(tx)
        if key in self.linked_cash:
            return _scaled(tx, self.linked_cash[key], AmountSource.LINKED_CASH)
        if key in self.fiscal:
            return _scaled(tx, self.fiscal[key], AmountSource.FISCAL_REPORT)
        fees = tx.fees or ZERO
        if tx.currency.upper() == FX_HISTORY_BASE:
            return EurAmount(tx.amount, fees, AmountSource.NATIVE_EUR)
        units = self.rates.units_per_eur(tx.currency, tx.date.date())
        if not units:
            return None
        return EurAmount(tx.amount / units, fees / units, AmountSource.ECB)


def _same_switch(outgoing: FundTx, incoming: FundTx) -> bool:
    return (
        outgoing.entity.id == incoming.entity.id
        and outgoing.date.date() == incoming.date.date()
        and outgoing.currency == incoming.currency
        and abs(outgoing.amount - incoming.amount) <= SWITCH_CASH_TOLERANCE
    )


def pair_fund_switches(
    outgoing: list[HoldingTx], incoming: list[HoldingTx]
) -> list[tuple[HoldingTx, HoldingTx]]:
    """Sides of a fund switch share nothing but their day and cash, so only a
    side that matches one other side, and only that one, is paired."""
    pairs = []
    for out in outgoing:
        matches = [inc for inc in incoming if _same_switch(out, inc)]
        if len(matches) != 1:
            continue
        if sum(_same_switch(other, matches[0]) for other in outgoing) == 1:
            pairs.append((out, matches[0]))
    return pairs


def transfer_fee(outgoing: HoldingTx, incoming: HoldingTx) -> Optional[Dezimal]:
    """Units lost between both sides of a transfer, None if they are no pair."""
    if asset_of(outgoing) != asset_of(incoming):
        return None
    days = (incoming.date.date() - outgoing.date.date()).days
    if not 0 <= days <= MAX_TRANSFER_DAYS:
        return None
    sent, received = tx_shares(outgoing), tx_shares(incoming)
    if not sent or not received:
        return None
    fee = sent - received
    if fee < 0 or fee > sent * MAX_TRANSFER_FEE_SHARE:
        return None
    return fee


def pair_transfers(
    outgoing: list[HoldingTx], incoming: list[HoldingTx]
) -> list[tuple[HoldingTx, HoldingTx, Dezimal]]:
    """Each transfer with the arrival that lost the fewest units on the way."""
    candidates = []
    for out_index, out in enumerate(outgoing):
        for in_index, inc in enumerate(incoming):
            fee = transfer_fee(out, inc)
            if fee is not None:
                candidates.append((fee, out_index, in_index))
    pairs, used_out, used_in = [], set(), set()
    for fee, out_index, in_index in sorted(candidates):
        if out_index in used_out or in_index in used_in:
            continue
        used_out.add(out_index)
        used_in.add(in_index)
        pairs.append((outgoing[out_index], incoming[in_index], fee))
    return pairs


@dataclass
class _EventBuilder:
    amounts: EurAmounts
    events: list[TaxEvent] = field(default_factory=list)
    warnings: list[TaxEventWarning] = field(default_factory=list)

    def warn(self, issue: TaxEventIssue, tx: HoldingTx):
        self.warnings.append(TaxEventWarning(issue, tx))

    def add_trade(self, tx: HoldingTx):
        if tx.type in UNSUPPORTED_TYPES:
            self.warn(TaxEventIssue.UNSUPPORTED_TYPE, tx)
            return
        kind = EVENT_KINDS.get(tx.type)
        if kind is not None:
            self._add(tx, kind)

    def add_fund_switch(self, outgoing: HoldingTx, incoming: HoldingTx):
        target_asset = asset_of(incoming)
        if asset_of(outgoing) == target_asset:
            return
        target_quantity = tx_shares(incoming)
        if not target_quantity or target_quantity <= 0:
            self.warn(TaxEventIssue.MISSING_QUANTITY, incoming)
            return
        target = FundSwitchTarget(target_asset, target_quantity)
        self._add(outgoing, TaxEventKind.FUND_SWITCH, switch_target=target)

    def add_transfer_fee(self, outgoing: HoldingTx, fee: Dezimal):
        if fee <= quantity_dust(TAX_CLASSES[type(outgoing)]):
            return
        self._add(outgoing, TaxEventKind.TRANSFER_FEE, quantity=fee)

    def _add(
        self,
        tx: HoldingTx,
        kind: TaxEventKind,
        quantity: Optional[Dezimal] = None,
        switch_target: Optional[FundSwitchTarget] = None,
    ):
        shares = tx_shares(tx)
        if not shares or shares <= 0:
            self.warn(TaxEventIssue.MISSING_QUANTITY, tx)
            return
        eur = self.amounts.of(tx)
        if eur is None:
            self.warn(TaxEventIssue.MISSING_EUR_AMOUNT, tx)
            return
        # a fee is part of what the whole transfer was worth
        share = (quantity or shares) / shares
        self.events.append(
            TaxEvent(
                asset=asset_of(tx),
                kind=kind,
                timestamp=tx.date,
                quantity=quantity or shares,
                amount=eur.amount * share,
                tax_class=TAX_CLASSES[type(tx)],
                amount_source=eur.source,
                source_ref=tx.id,
                fees=eur.fees * share,
                switch_target=switch_target,
            )
        )


def _by_direction(txs: list[HoldingTx]) -> tuple[list[HoldingTx], list[HoldingTx]]:
    outgoing = [tx for tx in txs if tx.type in OUTGOING_TRANSFER_TYPES]
    incoming = [tx for tx in txs if tx.type in INCOMING_TRANSFER_TYPES]
    return outgoing, incoming


def _add_transfers(builder: _EventBuilder, transfers: list[HoldingTx]):
    """Fund switches, and moves of the same asset between own accounts.
    Whatever is left unpaired is warned about, not guessed."""
    funds = [tx for tx in transfers if isinstance(tx, FundTx)]
    others = [tx for tx in transfers if not isinstance(tx, FundTx)]
    paired: set[int] = set()
    for out, inc in pair_fund_switches(*_by_direction(funds)):
        builder.add_fund_switch(out, inc)
        paired |= {id(out), id(inc)}
    for out, inc, fee in pair_transfers(*_by_direction(others)):
        builder.add_transfer_fee(out, fee)
        paired |= {id(out), id(inc)}
    for tx in transfers:
        if id(tx) not in paired:
            builder.warn(TaxEventIssue.UNPAIRED_TRANSFER, tx)


def tax_events(
    investment_txs: Iterable[BaseTx],
    account_txs: Iterable[AccountTx],
    rates: HistoricExchangeRates,
    fiscal_amounts: Optional[FiscalAmounts] = None,
) -> TaxEvents:
    """Events of every stock, fund and coin transaction, of every entity, and
    warnings for those that could not become one."""
    amounts = EurAmounts(linked_cash_by_tx(account_txs), fiscal_amounts or {}, rates)
    builder = _EventBuilder(amounts)
    transfers = []
    for tx in investment_txs:
        if type(tx) not in TAX_CLASSES:
            continue
        if tx.type in OUTGOING_TRANSFER_TYPES | INCOMING_TRANSFER_TYPES:
            transfers.append(tx)
            continue
        builder.add_trade(tx)
    _add_transfers(builder, transfers)
    return TaxEvents(tuple(builder.events), tuple(builder.warnings))
