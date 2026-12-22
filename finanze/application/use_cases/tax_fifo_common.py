from typing import Optional

from application.ports.historic_exchange_rate_provider import (
    HistoricExchangeRateProvider,
)
from application.ports.transaction_port import TransactionPort
from domain.exchange_rate import FX_HISTORY_BASE, HistoricExchangeRates
from domain.global_position import ProductType
from domain.tax_events import FiscalAmounts, TaxEvents, tax_events

TAX_PRODUCT_TYPES = [
    ProductType.STOCK_ETF,
    ProductType.FUND,
    ProductType.CRYPTO,
    # the cash movements that tell what an order cost in EUR
    ProductType.ACCOUNT,
]


class TaxEventLoader:
    """The tax events of everything the user holds or held, from every entity,
    ready for the FIFO engine."""

    def __init__(
        self,
        transaction_port: TransactionPort,
        historic_exchange_rate_provider: HistoricExchangeRateProvider,
    ):
        self._transaction_port = transaction_port
        self._fx = historic_exchange_rate_provider

    async def load(self, fiscal_amounts: Optional[FiscalAmounts] = None) -> TaxEvents:
        txs = await self._transaction_port.get_all(product_types=TAX_PRODUCT_TYPES)
        investment = txs.investment or []
        foreign = {
            tx.currency.upper()
            for tx in investment
            if tx.currency.upper() != FX_HISTORY_BASE
        }
        rates = await self._fx.get_historic_rates(foreign) if foreign else None
        return tax_events(
            investment,
            txs.account or [],
            rates or HistoricExchangeRates(),
            fiscal_amounts,
        )
