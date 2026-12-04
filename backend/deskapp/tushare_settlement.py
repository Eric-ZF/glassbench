"""The memory settlement on the A-share path: China's own prices, and the CSI 300.

The engine settles a past decision once its holding window has traded: it takes
the instrument's closes and the benchmark's closes, and writes the reflection
into the memory log. Both closes come from Yahoo
(``vendors/yahoo/market.get_closes``), and the benchmark is picked by the
exchange suffix -- the engine's map has no Chinese suffix, so an A-share decision
was scored against SPY: dollars, the US market, and a reflection that says the
decision lost to a benchmark it was never measured against. That reflection goes
into the shared memory log, and every later A-share run reads it.

So the desk substitutes the two functions the engine calls -- the closes and the
benchmark. An A-share and the CSI 300 are priced from Tushare's own store: the
raw bars and the raw adjustment factors for a stock, the index points for the
benchmark. Every other symbol keeps the engine's own Yahoo series, byte for
byte.

The dispatch is on the symbol, not on the run's variant: the shared log holds
the decisions of both markets, and a run settles the pending entries of every
ticker in it, so a variant could not decide whose prices to use.
"""

from __future__ import annotations

import functools
import logging

import pandas as pd

from .tushare_client import TushareClient
from .tushare_store import SPECS
from .tushare_symbols import is_a_share, tushare_symbol

log = logging.getLogger("deskapp.tushare_settlement")

# The benchmark an A-share decision is scored against: the CSI 300 **total
# return** index ("300收益"). The engine's benchmark map has no Chinese
# suffix, so an A-share decision was scored against SPY -- dollars, the US
# market -- and the reflection went into the shared memory log.
#
# The total-return version and not the price index: the stock's leg is a
# total-return series (the raw close times the adjustment factor), so a price
# index as the benchmark would make the excess return look better than it is,
# by about the index's dividend yield. Measured with a real token on
# 2026-12-04: both series carry the same 242 trading days of 2024, and the
# total-return one sits higher (5642 vs 3935 at the end of the year).
TUSHARE_BENCHMARK = "H00300.CSI"

# The columns each interface is asked for. Asking for them pins the answer's
# shape, and the client turns a response that is missing one into an error
# rather than a row with a hole in it.
STORED_FIELDS = {
    "daily": "ts_code,trade_date,close",
    "adj_factor": "ts_code,trade_date,adj_factor",
    "index_daily": "ts_code,trade_date,close",
}

_CLIENT: TushareClient | None = None


def _client() -> TushareClient:
    """The client the settlement fetches with.

    One client, not one per call: the client paces the calls against the
    account's limit, and a client built per call paces nothing.
    """
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = TushareClient()
    return _CLIENT


def _vendor_date(day: str) -> str:
    """A day the way Tushare's interfaces write it: ``YYYYMMDD``.

    The interfaces answer an ISO date with no rows and no error, so the
    spelling is not optional.
    """
    text = str(day).strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return text[:4] + text[5:7] + text[8:10]
    return text


def _stored_rows(api_name: str, ts_code: str, start: str, end: str) -> list[dict]:
    """The rows of a window, from the store: what it holds, and what it fetches.

    The store keeps one file per ticker, and its coverage is per file, so the
    index is stored under its own code: two indices in one file would share
    one coverage, and the second one's history would never be fetched.
    """
    rows, _ = _client().call_stored(
        api_name,
        {"ts_code": ts_code, "start_date": _vendor_date(start), "end_date": _vendor_date(end)},
        SPECS[api_name],
        ts_code,
        fields=STORED_FIELDS[api_name],
    )
    return rows


def _number(row: dict, key: str) -> float:
    """The number in a row, or the desk's error when the answer cannot be read.

    The store hands back a missing value as None, and reading it as a number
    would raise a TypeError, which says nothing about what was wrong. The
    engine catches it and leaves the decision pending; the log has to say which
    field was empty.
    """
    where = row.get("trade_date") or row.get("ts_code")
    value = row.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError(f"No {key} for {where}: the answer has no value")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Unusable {key} for {where}: {value!r}") from exc


def _factor_in_force(factors: dict[str, float], day: str) -> float | None:
    """The factor in force on a day: the last one published on or before it."""
    value = None
    for factor_day in sorted(factors):
        if factor_day > day:
            break
        value = factors[factor_day]
    return value


def _closes_series(closes: list[tuple[str, float]]) -> pd.Series:
    """A Series of closes on an ordered DatetimeIndex, the shape the engine expects.

    The engine drops the closes that are not positive, takes the timezone off
    if there is one, and asks the benchmark for the close on or before a date,
    so the index has to be ordered and in dates.
    """
    if not closes:
        return pd.Series(dtype=float)
    index = pd.DatetimeIndex([pd.to_datetime(day, format="%Y%m%d") for day, _ in closes])
    return pd.Series([value for _, value in closes], index=index, dtype=float).sort_index()


def _tushare_closes(symbol: str, start_date: str, end_date: str) -> pd.Series:
    """The closes of an A-share or the CSI 300, on Tushare's own prices.

    The stock's closes carry the adjustment: the raw close times the factor in
    force on that day, which is the total-return series Yahoo's ``auto_adjust``
    serves. The index's closes are its points: an index carries no dividends,
    so there is nothing to adjust.

    The end date is not included, as in the engine's own Yahoo call.
    """
    if symbol == TUSHARE_BENCHMARK:
        rows = _stored_rows("index_daily", TUSHARE_BENCHMARK, start_date, end_date)
        closes = [(row["trade_date"], _number(row, "close")) for row in rows
                  if row.get("ts_code") == TUSHARE_BENCHMARK
                  and row["trade_date"] < _vendor_date(end_date)]
        return _closes_series(closes)

    ts_code = tushare_symbol(symbol)
    factors = {row["trade_date"]: _number(row, "adj_factor")
               for row in _stored_rows("adj_factor", ts_code, start_date, end_date)
               if row.get("ts_code") == ts_code}
    closes = []
    for row in _stored_rows("daily", ts_code, start_date, end_date):
        day = row["trade_date"]
        if row.get("ts_code") != ts_code or day >= _vendor_date(end_date):
            continue
        factor = _factor_in_force(factors, day)
        if factor is None:
            continue  # a bar from before the first factor has no total return to state
        closes.append((day, _number(row, "close") * factor))
    return _closes_series(closes)


def _is_tushare_symbol(symbol: str) -> bool:
    """Whether a symbol is priced from Tushare: an A-share, or the benchmark."""
    return symbol == TUSHARE_BENCHMARK or is_a_share(symbol)


def install_settlement_substitution() -> bool:
    """Point the engine's memory settlement at Tushare's prices for A-shares.

    True when the substitution is in place. False, and a line in the log, when
    the engine no longer has the functions to substitute: the desk then keeps
    the engine's own behaviour rather than breaking every run.
    """
    try:
        from tradingagents.memory import settlement as engine_settlement
    except ImportError:
        log.warning("the engine has no settlement module; the A-share settlement keeps the engine's own behaviour")
        return False

    original_closes = getattr(engine_settlement, "get_closes", None)
    original_benchmark = getattr(engine_settlement, "resolve_benchmark", None)
    if original_closes is None or original_benchmark is None:
        log.warning(
            "the engine's settlement no longer has get_closes/resolve_benchmark; "
            "the A-share settlement keeps the engine's own behaviour"
        )
        return False
    if getattr(original_closes, "_desk_tushare_settlement", False):
        return True  # already substituted

    @functools.wraps(original_closes)
    def get_closes(symbol, start_date, end_date, *args, **kwargs):
        """The closes: Tushare's for an A-share or the benchmark, the engine's own otherwise."""
        if _is_tushare_symbol(symbol):
            return _tushare_closes(symbol, start_date, end_date)
        return original_closes(symbol, start_date, end_date, *args, **kwargs)

    @functools.wraps(original_benchmark)
    def resolve_benchmark(ticker, config, *args, **kwargs):
        """The benchmark: the CSI 300 for an A-share, the engine's own otherwise."""
        if is_a_share(ticker):
            return TUSHARE_BENCHMARK
        return original_benchmark(ticker, config, *args, **kwargs)

    get_closes._desk_tushare_settlement = True
    engine_settlement.get_closes = get_closes
    engine_settlement.resolve_benchmark = resolve_benchmark
    log.info("the memory settlement reads Tushare's prices and the CSI 300 for A-shares")
    return True
