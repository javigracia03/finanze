import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from urllib.parse import quote

from domain.crypto_price_history import CryptoDailyClose, closes_at
from domain.dezimal import Dezimal
from domain.exception.exceptions import InstrumentProviderUnavailable
from domain.external_integration import ExternalIntegrationId
from infrastructure.client.http.backoff import http_get_with_backoff


class DefiLlamaClient:
    """Prices of any past day, in dollars, from DefiLlama's public API. It is
    asked from the app and never republished, as its terms want."""

    SOURCE = "defillama"
    BASE_URL = "https://coins.llama.fi"
    TIMEOUT = 8
    # how far from the moment asked for the price can be
    SEARCH_HOURS = 4
    # before this day its series holds a single price a day, stamped when the
    # day begins although it is a price of that day
    FIRST_DAY_WITH_CLOSES = date(2018, 1, 29)
    # how it names the ids other providers give
    ID_PREFIXES = {ExternalIntegrationId.COINGECKO.value: "coingecko"}
    # its chart refuses spans much longer than this
    MAX_CHART_DAYS = 365

    def __init__(self):
        self._log = logging.getLogger(__name__)

    def _coin(self, external_ids: dict[str, str]) -> Optional[str]:
        for provider, prefix in self.ID_PREFIXES.items():
            external_id = external_ids.get(provider)
            if external_id:
                return f"{prefix}:{external_id}"
        return None

    def covers(self, external_ids: dict[str, str], day: date, today: date) -> bool:
        return self._coin(external_ids) is not None

    async def get_close(
        self, external_ids: dict[str, str], day: date
    ) -> Optional[CryptoDailyClose]:
        coin = self._coin(external_ids)
        if coin is None:
            return None
        approximate = day < self.FIRST_DAY_WITH_CLOSES
        moment = (
            datetime.combine(day, time(), tzinfo=timezone.utc)
            if approximate
            else closes_at(day)
        )
        timestamp = int(moment.timestamp())
        try:
            response = await http_get_with_backoff(
                f"{self.BASE_URL}/prices/historical/{timestamp}/{quote(coin, safe=':')}",
                params={"searchWidth": f"{self.SEARCH_HOURS}h"},
                request_timeout=self.TIMEOUT,
                max_retries=1,
                log=self._log,
            )
            if not response.ok:
                raise InstrumentProviderUnavailable(
                    f"DefiLlama answered {response.status}"
                )
            data = await response.json()
        except InstrumentProviderUnavailable:
            raise
        except Exception as e:
            raise InstrumentProviderUnavailable(str(e)) from e
        # a coin or a day it does not know is left out of the answer
        found = ((data or {}).get("coins") or {}).get(coin) or {}
        raw, stamped = found.get("price"), found.get("timestamp")
        if raw is None or stamped is None:
            return None
        price = Dezimal(str(raw))
        if price <= 0 or abs(int(stamped) - timestamp) > self.SEARCH_HOURS * 3600:
            return None
        return CryptoDailyClose(
            day=day, price=price, source=self.SOURCE, approximate=approximate
        )

    async def get_closes(
        self, external_ids: dict[str, str], from_date: date, to_date: date
    ) -> list[CryptoDailyClose]:
        coin = self._coin(external_ids)
        if coin is None or from_date > to_date:
            return []
        closes: list[CryptoDailyClose] = []
        chunk_start = from_date
        while chunk_start <= to_date:
            chunk_end = min(
                chunk_start + timedelta(days=self.MAX_CHART_DAYS - 1), to_date
            )
            closes.extend(await self._chart(coin, chunk_start, chunk_end))
            chunk_start = chunk_end + timedelta(days=1)
        return closes

    async def _chart(
        self, coin: str, from_date: date, to_date: date
    ) -> list[CryptoDailyClose]:
        span = (to_date - from_date).days + 1
        try:
            response = await http_get_with_backoff(
                f"{self.BASE_URL}/chart/{quote(coin, safe=':')}",
                params={
                    "start": int(closes_at(from_date).timestamp()),
                    "span": span,
                    "period": "1d",
                    "searchWidth": f"{self.SEARCH_HOURS}h",
                },
                request_timeout=self.TIMEOUT,
                max_retries=1,
                log=self._log,
            )
            if not response.ok:
                raise InstrumentProviderUnavailable(
                    f"DefiLlama answered {response.status}"
                )
            data = await response.json()
        except InstrumentProviderUnavailable:
            raise
        except Exception as e:
            raise InstrumentProviderUnavailable(str(e)) from e
        found = ((data or {}).get("coins") or {}).get(coin) or {}
        closes: dict[date, CryptoDailyClose] = {}
        for point in found.get("prices") or []:
            raw, stamped = point.get("price"), point.get("timestamp")
            if raw is None or stamped is None:
                continue
            moment = datetime.fromtimestamp(int(stamped), tz=timezone.utc)
            # each price is stamped close to when the next day begins
            day = (moment - timedelta(hours=12)).date()
            price = Dezimal(str(raw))
            if not from_date <= day <= to_date or price <= 0:
                continue
            if abs(moment - closes_at(day)) > timedelta(hours=self.SEARCH_HOURS):
                continue
            closes[day] = CryptoDailyClose(
                day=day,
                price=price,
                source=self.SOURCE,
                approximate=day < self.FIRST_DAY_WITH_CLOSES,
            )
        return [closes[day] for day in sorted(closes)]
