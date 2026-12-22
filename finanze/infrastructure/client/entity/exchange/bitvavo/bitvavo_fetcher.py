import logging
from collections import Counter
from datetime import datetime, timezone
from uuid import uuid4

from application.ports.financial_entity_fetcher import FinancialEntityFetcher
from domain.constants import FIAT_CURRENCIES
from domain.crypto import CryptoCurrencyType
from domain.dezimal import Dezimal
from domain.entity_login import EntityLoginParams, EntityLoginResult
from domain.fetch_record import DataSource
from domain.fetch_result import FetchOptions
from domain.global_position import (
    Account,
    Accounts,
    AccountType,
    CryptoCurrencies,
    CryptoCurrencyPosition,
    CryptoCurrencyWallet,
    GlobalPosition,
    ProductType,
)
from domain.native_entities import BITVAVO
from domain.transactions import CryptoCurrencyTx, Transactions, TxType
from infrastructure.client.entity.exchange.bitvavo.bitvavo_client import BitvavoClient

QUOTE_CURRENCY = "EUR"

TRADE_TX_TYPES = {
    "buy": TxType.BUY,
    "convert_buy": TxType.BUY,
    "sell": TxType.SELL,
    "convert_sell": TxType.SELL,
}

TRANSFER_TX_TYPES = {
    "deposit": TxType.TRANSFER_IN,
    "withdrawal": TxType.TRANSFER_OUT,
}

REWARD_TX_TYPES = {"staking", "fixed_staking", "distribution", "rebate", "affiliate"}

# Without a start date the account history returned only the latest weeks of
# transactions in practice, although the API docs say it returns all of them
HISTORY_START_MS = 0


def _to_dezimal(value) -> Dezimal | None:
    if value is None or value == "":
        return None
    return Dezimal(str(value))


def _parse_executed_at(value) -> datetime:
    # Bitvavo documents executedAt as an ISO date-time but also calls it a Unix timestamp
    if isinstance(value, (int, float)):
        date = datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    else:
        date = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return date.astimezone()


class BitvavoFetcher(FinancialEntityFetcher):
    def __init__(self):
        self._client = BitvavoClient()
        self._log = logging.getLogger(__name__)

    async def login(self, login_params: EntityLoginParams) -> EntityLoginResult:
        api_key = login_params.credentials.get("apiKey")
        secret_key = login_params.credentials.get("secretKey")
        return await self._client.setup(api_key, secret_key)

    async def global_position(self) -> GlobalPosition:
        balances = await self._client.get_balance()
        prices = await self._build_price_index()

        positions = []
        accounts = []
        for balance in balances:
            symbol = balance.get("symbol")
            if not symbol:
                continue
            amount = (_to_dezimal(balance.get("available")) or Dezimal(0)) + (
                _to_dezimal(balance.get("inOrder")) or Dezimal(0)
            )
            if amount == 0:
                continue

            if symbol in FIAT_CURRENCIES:
                accounts.append(
                    Account(
                        id=uuid4(),
                        total=amount,
                        currency=symbol,
                        type=AccountType.VIRTUAL_WALLET,
                        source=DataSource.REAL,
                    )
                )
                continue

            price = prices.get(f"{symbol}-{QUOTE_CURRENCY}")
            positions.append(
                CryptoCurrencyPosition(
                    id=uuid4(),
                    name=symbol,
                    symbol=symbol,
                    amount=amount,
                    type=CryptoCurrencyType.NATIVE,
                    market_value=round(amount * price, 4) if price else None,
                    currency=QUOTE_CURRENCY if price else None,
                )
            )

        products = {
            ProductType.CRYPTO: CryptoCurrencies(
                [CryptoCurrencyWallet(assets=positions)]
            )
        }
        if accounts:
            products[ProductType.ACCOUNT] = Accounts(accounts)

        return GlobalPosition(
            id=uuid4(),
            entity=BITVAVO,
            products=products,
        )

    async def _build_price_index(self) -> dict[str, Dezimal]:
        try:
            tickers = await self._client.get_ticker_prices()
        except Exception as e:
            self._log.warning(f"Could not fetch Bitvavo ticker prices: {e}")
            return {}
        return {
            ticker["market"]: Dezimal(ticker["price"])
            for ticker in tickers
            if ticker.get("market") and ticker.get("price")
        }

    async def transactions(
        self, registered_txs: set[str], options: FetchOptions
    ) -> Transactions:
        history = await self._client.get_account_history(from_date_ms=HISTORY_START_MS)
        self._log.info(
            "Received %d Bitvavo history items: %s",
            len(history),
            dict(Counter((item.get("type") or "").lower() for item in history)),
        )

        investment_txs = []
        for item in history:
            ref = str(item.get("transactionId") or "")
            if not ref or ref in registered_txs:
                continue
            try:
                tx = self._map_history_item(item)
            except Exception:
                self._log.warning(
                    "Skipping Bitvavo transaction %s due to mapping error",
                    ref,
                    exc_info=True,
                )
                continue
            if tx:
                investment_txs.append(tx)

        return Transactions(investment=investment_txs)

    def _map_history_item(self, item: dict) -> CryptoCurrencyTx | None:
        raw_type = (item.get("type") or "").lower()
        if raw_type in TRADE_TX_TYPES:
            return self._map_trade(item, TRADE_TX_TYPES[raw_type])
        if raw_type in TRANSFER_TX_TYPES:
            return self._map_transfer(item, TRANSFER_TX_TYPES[raw_type])
        if raw_type in REWARD_TX_TYPES:
            return self._map_reward(item)
        self._log.debug(f"Ignoring Bitvavo transaction type {raw_type}")
        return None

    def _map_trade(self, item: dict, tx_type: TxType) -> CryptoCurrencyTx | None:
        is_buy = tx_type == TxType.BUY
        side = "received" if is_buy else "sent"
        cash_side = "sent" if is_buy else "received"

        symbol = item.get(f"{side}Currency")
        quantity = _to_dezimal(item.get(f"{side}Amount"))
        price = _to_dezimal(item.get("priceAmount"))
        currency = item.get("priceCurrency") or item.get(f"{cash_side}Currency")
        if not symbol or not quantity or price is None or not currency:
            self._log.warning(f"Incomplete Bitvavo trade {item.get('transactionId')}")
            return None

        fees = self._fees_in_quote(item, symbol, currency, price)
        cash = _to_dezimal(item.get(f"{cash_side}Amount"))
        if cash is None or item.get(f"{cash_side}Currency") != currency:
            gross = round(quantity * price, 2)
            net_amount = gross + fees if is_buy else gross - fees
        else:
            net_amount = abs(cash)
            gross = net_amount - fees if is_buy else net_amount + fees

        return self._build_tx(
            item,
            tx_type=tx_type,
            symbol=symbol,
            quantity=quantity,
            price=price,
            currency=currency,
            amount=gross,
            net_amount=net_amount,
            fees=fees,
        )

    def _map_transfer(self, item: dict, tx_type: TxType) -> CryptoCurrencyTx | None:
        side = "received" if tx_type == TxType.TRANSFER_IN else "sent"
        symbol = item.get(f"{side}Currency")
        quantity = _to_dezimal(item.get(f"{side}Amount"))
        if not symbol or symbol in FIAT_CURRENCIES or not quantity:
            return None

        price = _to_dezimal(item.get("priceAmount")) or Dezimal(0)
        currency = item.get("priceCurrency") or QUOTE_CURRENCY
        amount = round(quantity * price, 2)
        fees = self._fees_in_quote(item, symbol, currency, price)
        return self._build_tx(
            item,
            tx_type=tx_type,
            symbol=symbol,
            quantity=quantity,
            price=price,
            currency=currency,
            amount=amount,
            net_amount=amount,
            fees=fees,
        )

    def _map_reward(self, item: dict) -> CryptoCurrencyTx | None:
        symbol = item.get("receivedCurrency")
        quantity = _to_dezimal(item.get("receivedAmount"))
        if not symbol or symbol in FIAT_CURRENCIES or not quantity:
            return None

        return self._build_tx(
            item,
            tx_type=TxType.REWARD,
            symbol=symbol,
            quantity=quantity,
            price=Dezimal(0),
            currency=item.get("priceCurrency") or QUOTE_CURRENCY,
            amount=Dezimal(0),
            net_amount=Dezimal(0),
            fees=Dezimal(0),
        )

    @staticmethod
    def _fees_in_quote(
        item: dict, symbol: str, currency: str, price: Dezimal
    ) -> Dezimal:
        fees = _to_dezimal(item.get("feesAmount"))
        if not fees:
            return Dezimal(0)
        fees_currency = item.get("feesCurrency")
        if fees_currency == currency:
            return abs(fees)
        if fees_currency == symbol:
            return abs(fees) * price
        return Dezimal(0)

    @staticmethod
    def _build_tx(
        item: dict,
        *,
        tx_type: TxType,
        symbol: str,
        quantity: Dezimal,
        price: Dezimal,
        currency: str,
        amount: Dezimal,
        net_amount: Dezimal,
        fees: Dezimal,
    ) -> CryptoCurrencyTx:
        return CryptoCurrencyTx(
            id=uuid4(),
            ref=str(item["transactionId"]),
            name=f"{symbol}-{currency}",
            amount=amount,
            currency=currency,
            type=tx_type,
            date=_parse_executed_at(item.get("executedAt")),
            entity=BITVAVO,
            net_amount=net_amount,
            symbol=symbol,
            contract_address=None,
            currency_amount=abs(quantity),
            price=price,
            fees=fees,
            retentions=Dezimal(0),
            order_date=None,
            product_type=ProductType.CRYPTO,
            source=DataSource.REAL,
        )
