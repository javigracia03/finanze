import asyncio
import hashlib
import hmac
import logging
import time
from urllib.parse import urlencode

import httpx
from aiocache import Cache, cached

from domain.entity_login import EntityLoginResult, LoginResultCode
from infrastructure.client.http.http_session import HttpSession, get_http_session

_MAX_RETRIES = 3
# Bitvavo blocks an API key for one minute once its weight budget is exhausted
_DEFAULT_RETRY_AFTER = 60
_ACCESS_WINDOW_MS = 10000
_HISTORY_PAGE_SIZE = 100


class BitvavoClient:
    BASE_URL = "https://api.bitvavo.com"
    API_PREFIX = "/v2"

    def __init__(self):
        self._api_key: str = ""
        self._secret_key: str = ""
        self._log = logging.getLogger(__name__)
        self._session: HttpSession = get_http_session()

    def _sign(self, message: str) -> str:
        return hmac.new(
            self._secret_key.encode("utf-8"),
            message.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def _auth_headers(self, method: str, request_path: str) -> dict:
        timestamp = str(int(time.time() * 1000))
        return {
            "Bitvavo-Access-Key": self._api_key,
            "Bitvavo-Access-Timestamp": timestamp,
            "Bitvavo-Access-Signature": self._sign(timestamp + method + request_path),
            "Bitvavo-Access-Window": str(_ACCESS_WINDOW_MS),
        }

    async def _wait_if_rate_limited(self, response, attempt: int) -> bool:
        if response.status != 429 or attempt >= _MAX_RETRIES:
            return False

        retry_after = _DEFAULT_RETRY_AFTER
        reset_at = response.headers.get("bitvavo-ratelimit-resetat")
        if reset_at:
            try:
                retry_after = max(1, int(reset_at) / 1000 - time.time())
            except ValueError:
                pass

        self._log.warning(
            f"Rate limited by Bitvavo, waiting {retry_after:.0f}s "
            f"(attempt {attempt + 1}/{_MAX_RETRIES})"
        )
        await asyncio.sleep(retry_after)
        return True

    async def _get(self, path: str, params: dict | None = None, signed=False):
        query_string = urlencode(params or {})
        request_path = self.API_PREFIX + path
        if query_string:
            request_path += f"?{query_string}"
        url = self.BASE_URL + request_path

        for attempt in range(_MAX_RETRIES + 1):
            headers = self._auth_headers("GET", request_path) if signed else None
            response = await self._session.get(url, headers=headers)
            if response.ok:
                return await response.json()
            if await self._wait_if_rate_limited(response, attempt):
                continue
            body = await response.text()
            self._log.error(f"Bitvavo API error ({response.status}): {body}")
            response.raise_for_status()
        return None

    async def setup(self, api_key: str, secret_key: str) -> EntityLoginResult:
        self._api_key = api_key
        self._secret_key = secret_key

        try:
            await self.get_balance()
            return EntityLoginResult(LoginResultCode.CREATED)
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            self._log.error(f"Bitvavo setup error ({status})")
            if 400 <= status < 500:
                return EntityLoginResult(
                    LoginResultCode.INVALID_CREDENTIALS,
                    message=f"Authentication failed ({status})",
                )
            return EntityLoginResult(LoginResultCode.UNEXPECTED_ERROR, message=str(e))
        except Exception as e:
            self._log.error(f"Bitvavo setup error: {e}")
            return EntityLoginResult(LoginResultCode.UNEXPECTED_ERROR, message=str(e))

    async def get_balance(self) -> list[dict]:
        return await self._get("/balance", signed=True) or []

    async def get_account_history(self, from_date_ms: int | None = None) -> list[dict]:
        items: list[dict] = []
        page = 1
        while True:
            params = {"page": page, "maxItems": _HISTORY_PAGE_SIZE}
            if from_date_ms is not None:
                params["fromDate"] = from_date_ms
            result = await self._get("/account/history", params, signed=True) or {}
            items.extend(result.get("items") or [])
            total_pages = result.get("totalPages") or 0
            if page >= total_pages:
                return items
            page += 1

    @cached(cache=Cache.MEMORY, ttl=30)
    async def get_ticker_prices(self) -> list[dict]:
        return await self._get("/ticker/price") or []
