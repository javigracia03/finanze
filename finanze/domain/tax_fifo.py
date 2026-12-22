"""Capital gains and losses of a tax year, first in, first out, as Spanish IRPF
computes them.

FIFO runs per homogeneous asset across every account: units of the same asset
held at different entities are one pool. Events come already in EUR, and the
engine keeps full precision; rounding belongs to whoever reports the result.

Transfers between the user's own accounts do not touch the pool. Units a
transfer loses as a fee are a ``TRANSFER_FEE`` event, see
``TRANSFER_FEE_PROCEEDS``. A crypto swap is a disposal of one asset and an
acquisition of the other at the same timestamp and market value.
"""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
from typing import Hashable, Iterable, Mapping, Optional

from dateutil.relativedelta import relativedelta

from domain.dezimal import Dezimal
from domain.trade_matching import CRYPTO_DUST, SHARE_DUST

ZERO = Dezimal(0)


class TaxClass(str, Enum):
    LISTED_SECURITY = "LISTED_SECURITY"
    FUND = "FUND"
    CRYPTO = "CRYPTO"


class AmountSource(str, Enum):
    """Where the EUR amount of an event came from. Only carried through."""

    NATIVE_EUR = "NATIVE_EUR"
    LINKED_CASH = "LINKED_CASH"
    FISCAL_REPORT = "FISCAL_REPORT"
    ECB = "ECB"


class TaxEventKind(str, Enum):
    ACQUISITION = "ACQUISITION"
    REWARD = "REWARD"
    TRANSFER_IN = "TRANSFER_IN"
    DISPOSAL = "DISPOSAL"
    TRANSFER_OUT = "TRANSFER_OUT"
    TRANSFER_FEE = "TRANSFER_FEE"
    FUND_SWITCH = "FUND_SWITCH"


ACQUIRING_KINDS = frozenset({TaxEventKind.ACQUISITION, TaxEventKind.REWARD})
INCOMING_KINDS = ACQUIRING_KINDS | {TaxEventKind.TRANSFER_IN}
DISPOSING_KINDS = frozenset({TaxEventKind.DISPOSAL, TaxEventKind.TRANSFER_FEE})

# Units lost as the fee of a transfer between own accounts are disposed of for
# nothing, so the FIFO cost they take is a loss. Paying a fee in units is
# exchanging them for a service worth what they were worth, and that worth is
# the fee itself: the net proceeds are zero either way. The rest of the lots
# keep their cost untouched, which keeps every lot traceable to its purchase.
TRANSFER_FEE_PROCEEDS = ZERO

# Art. 33.5.f LIRPF defers a loss when homogeneous securities listed on a
# regulated market are bought within two months before or after the sale, and
# 33.5.g within one year for the rest. Whether and how funds and crypto fall
# under either is not settled here: TO BE CONFIRMED. Until then they take the
# longer window, which flags more losses rather than fewer.
DEFAULT_ANTI_APPLICATION_MONTHS: Mapping[TaxClass, int] = {
    TaxClass.LISTED_SECURITY: 2,
    TaxClass.FUND: 12,
    TaxClass.CRYPTO: 12,
}


def quantity_dust(tax_class: TaxClass) -> Dezimal:
    """Below this many units nothing is left of a lot."""
    return CRYPTO_DUST if tax_class == TaxClass.CRYPTO else SHARE_DUST


@dataclass(frozen=True)
class FundSwitchTarget:
    asset: str
    quantity: Dezimal


@dataclass(frozen=True)
class TaxEvent:
    asset: str
    kind: TaxEventKind
    timestamp: datetime
    quantity: Dezimal
    # EUR. Fees go apart, unless the amount already has them applied
    amount: Dezimal
    tax_class: TaxClass
    amount_source: AmountSource
    source_ref: Hashable = None
    fees: Dezimal = ZERO
    switch_target: Optional[FundSwitchTarget] = None

    def __post_init__(self):
        if self.quantity <= 0:
            raise ValueError("A tax event needs a positive quantity")
        if (self.kind == TaxEventKind.FUND_SWITCH) != (self.switch_target is not None):
            raise ValueError("Only a fund switch, and every one, has a target")

    @property
    def net_amount(self) -> Dezimal:
        """What an acquisition cost or a disposal brought in, fees included. A
        reward costs what it was worth when received."""
        if self.kind == TaxEventKind.ACQUISITION:
            return self.amount + self.fees
        if self.kind == TaxEventKind.DISPOSAL:
            return self.amount - self.fees
        if self.kind == TaxEventKind.TRANSFER_FEE:
            return TRANSFER_FEE_PROCEEDS
        return self.amount


@dataclass(frozen=True)
class TaxLot:
    asset: str
    # a fund switch keeps the date of the original purchase
    acquired_at: datetime
    quantity: Dezimal
    cost: Dezimal
    source_refs: tuple[Hashable, ...]
    amount_sources: frozenset[AmountSource]

    def split(self, quantity: Dezimal) -> tuple["TaxLot", "TaxLot"]:
        """``quantity`` units of this lot and what is left of it."""
        taken_cost = self.cost * quantity / self.quantity
        taken = replace(self, quantity=quantity, cost=taken_cost)
        left = replace(
            self, quantity=self.quantity - quantity, cost=self.cost - taken_cost
        )
        return taken, left


@dataclass(frozen=True)
class Disposal:
    # a DISPOSAL or TRANSFER_FEE event
    event: TaxEvent
    proceeds: Dezimal
    lots: tuple[TaxLot, ...]
    # units disposed of that no lot covered; no cost is assumed for them
    shortfall: Dezimal = ZERO

    @property
    def cost(self) -> Dezimal:
        return sum((lot.cost for lot in self.lots), ZERO)

    @property
    def gain(self) -> Dezimal:
        return self.proceeds - self.cost

    @property
    def amount_sources(self) -> frozenset[AmountSource]:
        lot_sources = (source for lot in self.lots for source in lot.amount_sources)
        return frozenset({self.event.amount_source, *lot_sources})


class TaxWarningKind(str, Enum):
    # more units disposed of or switched than were held
    SHORTFALL = "SHORTFALL"
    # a loss the anti-application rule may defer
    DEFERRED_LOSS = "DEFERRED_LOSS"


@dataclass(frozen=True)
class TaxWarning:
    kind: TaxWarningKind
    event: TaxEvent
    # units missing, or homogeneous units bought within the window
    quantity: Dezimal
    # the part of the loss that is deferred, negative like the loss
    amount: Dezimal = ZERO


@dataclass(frozen=True)
class TaxFifoReport:
    disposals: tuple[Disposal, ...]
    rewards: tuple[TaxEvent, ...]
    # lots still held after the last event, oldest first
    open_lots: dict[str, tuple[TaxLot, ...]]
    warnings: tuple[TaxWarning, ...]


@dataclass(frozen=True)
class YearSummary:
    year: int
    tax_class: TaxClass
    proceeds: Dezimal
    cost: Dezimal
    gains: Dezimal
    losses: Dezimal
    # already within losses; shown apart, not taken out of them
    deferred_losses: Dezimal

    @property
    def net(self) -> Dezimal:
        return self.gains + self.losses


def _chronological(events: Iterable[TaxEvent]) -> list[TaxEvent]:
    # stable, so events of the same instant and direction keep the input order
    return sorted(
        events, key=lambda event: (event.timestamp, event.kind not in INCOMING_KINDS)
    )


def _take_oldest(
    lots: list[TaxLot], quantity: Dezimal, dust: Dezimal
) -> tuple[list[TaxLot], Dezimal]:
    """Takes ``quantity`` units from the oldest lots. Returns what was taken and
    the units there were no lots for."""
    taken: list[TaxLot] = []
    remaining = quantity
    while lots and remaining > dust:
        lot = lots[0]
        if lot.quantity - remaining <= dust:
            taken.append(lots.pop(0))
            remaining -= lot.quantity
            continue
        part, lots[0] = lot.split(remaining)
        taken.append(part)
        remaining = ZERO
    return taken, remaining if remaining > dust else ZERO


def _new_lot(event: TaxEvent) -> TaxLot:
    return TaxLot(
        asset=event.asset,
        acquired_at=event.timestamp,
        quantity=event.quantity,
        cost=event.net_amount,
        source_refs=(event.source_ref,),
        amount_sources=frozenset({event.amount_source}),
    )


def _switched_lot(lot: TaxLot, event: TaxEvent) -> TaxLot:
    target = event.switch_target
    return replace(
        lot,
        asset=target.asset,
        quantity=target.quantity * lot.quantity / event.quantity,
        source_refs=(*lot.source_refs, event.source_ref),
    )


@dataclass
class _Replay:
    anti_application_months: Mapping[TaxClass, int]
    lots: dict[str, list[TaxLot]] = field(default_factory=lambda: defaultdict(list))
    disposals: list[Disposal] = field(default_factory=list)
    rewards: list[TaxEvent] = field(default_factory=list)
    warnings: list[TaxWarning] = field(default_factory=list)
    # losses and the homogeneous units bought shortly before that were still held
    losses: list[tuple[Disposal, Dezimal]] = field(default_factory=list)

    def apply(self, event: TaxEvent):
        if event.kind in ACQUIRING_KINDS:
            self._acquire(event)
        elif event.kind in DISPOSING_KINDS:
            self._dispose(event)
        elif event.kind == TaxEventKind.FUND_SWITCH:
            self._switch(event)

    def _acquire(self, event: TaxEvent):
        self.lots[event.asset].append(_new_lot(event))
        if event.kind == TaxEventKind.REWARD:
            self.rewards.append(event)

    def _take(self, event: TaxEvent) -> tuple[list[TaxLot], Dezimal]:
        dust = quantity_dust(event.tax_class)
        taken, shortfall = _take_oldest(self.lots[event.asset], event.quantity, dust)
        if shortfall > 0:
            self.warnings.append(TaxWarning(TaxWarningKind.SHORTFALL, event, shortfall))
        return taken, shortfall

    def _dispose(self, event: TaxEvent):
        taken, shortfall = self._take(event)
        disposal = Disposal(event, event.net_amount, tuple(taken), shortfall)
        self.disposals.append(disposal)
        if disposal.gain < 0:
            self.losses.append((disposal, self._recently_bought_held(disposal)))

    def _switch(self, event: TaxEvent):
        destination = self.lots[event.switch_target.asset]
        taken, _ = self._take(event)
        destination.extend(_switched_lot(lot, event) for lot in taken)
        destination.sort(key=lambda lot: lot.acquired_at)

    def _recently_bought_held(self, disposal: Disposal) -> Dezimal:
        months = self.anti_application_months.get(disposal.event.tax_class, 0)
        since = disposal.event.timestamp - relativedelta(months=months)
        held = self.lots[disposal.event.asset]
        return sum((lot.quantity for lot in held if lot.acquired_at >= since), ZERO)


def _bought_after(events: list[TaxEvent], sale: TaxEvent, months: int) -> Dezimal:
    until = sale.timestamp + relativedelta(months=months)
    return sum(
        (
            event.quantity
            for event in events
            if event.asset == sale.asset
            and event.kind in ACQUIRING_KINDS
            and sale.timestamp < event.timestamp <= until
        ),
        ZERO,
    )


def _deferred_loss_warnings(
    replay: _Replay, events: list[TaxEvent]
) -> list[TaxWarning]:
    """The anti-application rule defers the loss in proportion to the disposed
    units that homogeneous ones bought within the window replace."""
    warnings = []
    for disposal, bought_before in replay.losses:
        sale = disposal.event
        months = replay.anti_application_months.get(sale.tax_class, 0)
        replaced = bought_before + _bought_after(events, sale, months)
        if months <= 0 or replaced <= 0:
            continue
        deferred = disposal.gain * min(replaced / sale.quantity, Dezimal(1))
        warnings.append(
            TaxWarning(TaxWarningKind.DEFERRED_LOSS, sale, replaced, deferred)
        )
    return warnings


def compute_tax_fifo(
    events: Iterable[TaxEvent],
    anti_application_months: Mapping[TaxClass, int] = DEFAULT_ANTI_APPLICATION_MONTHS,
) -> TaxFifoReport:
    """Disposals with the lots they consumed, rewards, the lots left and every
    warning, over the whole history of ``events``."""
    ordered = _chronological(events)
    replay = _Replay(anti_application_months)
    for event in ordered:
        replay.apply(event)
    return TaxFifoReport(
        disposals=tuple(replay.disposals),
        rewards=tuple(replay.rewards),
        open_lots={asset: tuple(lots) for asset, lots in replay.lots.items() if lots},
        warnings=tuple(replay.warnings + _deferred_loss_warnings(replay, ordered)),
    )


def open_lots_at(
    events: Iterable[TaxEvent], as_of: datetime
) -> dict[str, tuple[TaxLot, ...]]:
    """Lots held at ``as_of``, a year end for instance."""
    past = [event for event in events if event.timestamp <= as_of]
    return compute_tax_fifo(past, {}).open_lots


def summarize_by_year(report: TaxFifoReport) -> list[YearSummary]:
    """Totals per tax year and tax class, in year order."""
    deferred: dict[tuple[int, TaxClass], Dezimal] = defaultdict(lambda: ZERO)
    for warning in report.warnings:
        if warning.kind == TaxWarningKind.DEFERRED_LOSS:
            key = (warning.event.timestamp.year, warning.event.tax_class)
            deferred[key] += warning.amount
    grouped: dict[tuple[int, TaxClass], list[Disposal]] = defaultdict(list)
    for disposal in report.disposals:
        key = (disposal.event.timestamp.year, disposal.event.tax_class)
        grouped[key].append(disposal)
    return [
        _year_summary(key, grouped[key], deferred[key])
        for key in sorted(grouped, key=lambda key: (key[0], key[1].value))
    ]


def _year_summary(
    key: tuple[int, TaxClass], disposals: list[Disposal], deferred: Dezimal
) -> YearSummary:
    gains = [disposal.gain for disposal in disposals]
    return YearSummary(
        year=key[0],
        tax_class=key[1],
        proceeds=sum((disposal.proceeds for disposal in disposals), ZERO),
        cost=sum((disposal.cost for disposal in disposals), ZERO),
        gains=sum((gain for gain in gains if gain > 0), ZERO),
        losses=sum((gain for gain in gains if gain < 0), ZERO),
        deferred_losses=deferred,
    )


def reward_income_by_year(report: TaxFifoReport) -> dict[int, Dezimal]:
    income: dict[int, Dezimal] = defaultdict(lambda: ZERO)
    for reward in report.rewards:
        income[reward.timestamp.year] += reward.net_amount
    return dict(sorted(income.items()))
