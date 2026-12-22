import pytest

from domain.instrument import InstrumentType
from infrastructure.client.instrument.yfinance_client import YFinanceClient


@pytest.mark.parametrize(
    "query",
    [
        "ISHRS EMRG MARKT INDX FND D EU",
        "Fondo Naranja Prudente FI",
        "IE00BYWYCC39",
        "0P0001AINL.F.EXTRA.LONG",
    ],
)
def test_non_ticker_queries_are_not_ticker_shaped(query):
    assert YFinanceClient._looks_like_ticker(query) is False


@pytest.mark.parametrize("query", ["AAPL", "REP.MC", "0P0001AINL.F", "BRK-B", "^GSPC"])
def test_ticker_shaped_queries(query):
    assert YFinanceClient._looks_like_ticker(query) is True


@pytest.mark.asyncio
async def test_empty_lookup_for_name_returns_no_candidates(monkeypatch):
    client = YFinanceClient.__new__(YFinanceClient)

    class _EmptyLookup:
        def __init__(self, query):
            pass

        def get_mutualfund(self):
            return None

    monkeypatch.setattr(
        "infrastructure.client.instrument.yfinance_client.yf.Lookup", _EmptyLookup
    )

    candidates = await client._resolve_symbol_candidates.__wrapped__(
        client, "ISHRS EMRG MARKT INDX FND D EU", InstrumentType.MUTUAL_FUND
    )

    assert candidates == []


@pytest.mark.parametrize(
    "instrument_type",
    [InstrumentType.MUTUAL_FUND, InstrumentType.ETF, InstrumentType.STOCK],
)
@pytest.mark.asyncio
async def test_name_never_becomes_a_ticker_for_any_type(monkeypatch, instrument_type):
    client = YFinanceClient.__new__(YFinanceClient)

    class _EmptyLookup:
        def __init__(self, query):
            pass

        def get_mutualfund(self):
            return None

        get_etf = get_mutualfund
        get_stock = get_mutualfund

    monkeypatch.setattr(
        "infrastructure.client.instrument.yfinance_client.yf.Lookup", _EmptyLookup
    )

    candidates = await client._resolve_symbol_candidates.__wrapped__(
        client, "Vanguard FTSE All-World UCITS ETF", instrument_type
    )

    assert candidates == []


@pytest.mark.asyncio
async def test_name_search_still_returns_symbols_when_lookup_hits(monkeypatch):
    import pandas as pd

    client = YFinanceClient.__new__(YFinanceClient)

    class _HitLookup:
        def __init__(self, query):
            pass

        def get_etf(self):
            return pd.DataFrame(
                {"exchange": ["GER", "AMS"]}, index=["VWCE.DE", "VWRL.AS"]
            )

    monkeypatch.setattr(
        "infrastructure.client.instrument.yfinance_client.yf.Lookup", _HitLookup
    )

    candidates = await client._resolve_symbol_candidates.__wrapped__(
        client, "Vanguard FTSE All-World UCITS ETF", InstrumentType.ETF
    )

    assert set(candidates) == {"VWCE.DE", "VWRL.AS"}


def _listing_lookup(listings_by_query):
    import pandas as pd

    class _Lookup:
        def __init__(self, query):
            self._symbols = listings_by_query.get(query, [])

        def get_stock(self):
            if not self._symbols:
                return None
            return pd.DataFrame(
                {"exchange": ["X"] * len(self._symbols)}, index=self._symbols
            )

    return _Lookup


def _history_client(monkeypatch, listings_by_query, currencies):
    from domain.dezimal import Dezimal
    from domain.instrument_history import InstrumentPricePoint

    client = YFinanceClient.__new__(YFinanceClient)
    client._log = __import__("logging").getLogger("test")
    fetched: list[str] = []

    def fetch_history(symbol, from_date, to_date):
        fetched.append(symbol)
        return [
            InstrumentPricePoint(date=from_date, price=Dezimal(price), currency="")
            for price in ("1", "2", "3")
        ]

    monkeypatch.setattr(
        "infrastructure.client.instrument.yfinance_client.yf.Lookup",
        _listing_lookup(listings_by_query),
    )
    client._fetch_history = fetch_history
    client._fetch_currency = lambda symbol: currencies[symbol]
    return client, fetched


@pytest.mark.asyncio
async def test_history_falls_back_to_the_broker_listing_in_the_holding_currency(
    monkeypatch,
):
    from datetime import date

    from domain.instrument import InstrumentDataRequest

    client, _ = _history_client(
        monkeypatch,
        {
            "CA11777Q2099": ["BTO.TO"],
            "B2GOLD": ["BTG", "BTO.TO", "5BG.F"],
        },
        {"BTO.TO": "CAD", "BTG": "USD", "5BG.F": "EUR"},
    )
    request = InstrumentDataRequest(
        type=InstrumentType.STOCK,
        isin="CA11777Q2099",
        name="B2GOLD CORPORATION",
        ticker="BTG US",
        currency="USD",
    )

    points, symbol, source = await client.get_history(
        request, date(2025, 1, 1), date(2025, 2, 1)
    )

    assert symbol == "BTG"
    assert source == "yfinance"
    assert {point.currency for point in points} == {"USD"}


@pytest.mark.asyncio
async def test_history_by_name_keeps_only_the_broker_share_class(monkeypatch):
    from datetime import date

    from domain.instrument import InstrumentDataRequest

    client, fetched = _history_client(
        monkeypatch,
        {"Berkshire Hathaway": ["BRYN.DE", "BRH.F", "BRK-B"]},
        {"BRYN.DE": "EUR", "BRH.F": "EUR", "BRK-B": "USD"},
    )
    request = InstrumentDataRequest(
        type=InstrumentType.STOCK,
        isin="US0846701086",
        name="Berkshire Hathaway Inc",
        ticker="BRH",
        currency="EUR",
    )

    _, symbol, _ = await client.get_history(request, date(2025, 1, 1), date(2025, 2, 1))

    assert symbol == "BRH.F"
    assert "BRYN.DE" not in fetched


@pytest.mark.asyncio
async def test_history_without_broker_ticker_does_not_search_by_short_name(
    monkeypatch,
):
    from datetime import date

    from domain.instrument import InstrumentDataRequest

    client, fetched = _history_client(
        monkeypatch,
        {"CA0000000001": ["XYZ.TO"], "XYZ GOLD": ["XYZ"]},
        {"XYZ.TO": "CAD", "XYZ": "USD"},
    )
    request = InstrumentDataRequest(
        type=InstrumentType.STOCK,
        isin="CA0000000001",
        name="XYZ GOLD CORP",
        currency="USD",
    )

    assert await client.get_history(request, date(2025, 1, 1), date(2025, 2, 1)) == (
        [],
        None,
        None,
    )
    assert fetched == ["XYZ.TO"]


@pytest.mark.parametrize(
    "name, expected",
    [
        ("B2GOLD CORPORATION", ["B2GOLD"]),
        ("BARRICK MINING CORP", ["BARRICK MINING", "BARRICK"]),
        ("Iberpapel Gestion S.A.", ["Iberpapel Gestion", "Iberpapel"]),
        (
            "Semapa Sociedade de Investo e Gst SGPSSA",
            ["Semapa Sociedade de Investo e Gst", "Semapa"],
        ),
        ("Corp", []),
    ],
)
def test_company_name_queries_drop_the_legal_form(name, expected):
    assert YFinanceClient._company_name_queries(name) == expected


@pytest.mark.parametrize(
    "ticker, expected", [("BTG US", "BTG"), ("5bg", "5BG"), ("  ", None), (None, None)]
)
def test_base_ticker_drops_the_broker_market(ticker, expected):
    assert YFinanceClient._base_ticker(ticker) == expected
