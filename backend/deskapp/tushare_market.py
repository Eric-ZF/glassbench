"""Tushare market data: daily bars, priced on the basis that was known on the as-of date.

Two rules carry the point-in-time correctness of this vendor:

* **A price is adjusted with the factor in force on the as-of date**, never with
  today's factor. A dividend paid later rewrites the whole historical price
  series, so today's factor would hand the analyst a price that did not exist
  on the run date. Every bar is scaled by ``factor(day) / factor(as-of)``,
  which puts the whole series on one basis and leaves the price on the as-of
  day the price that was traded.
* **A frame whose last bar is far behind the as-of date is refused** rather
  than served. An empty answer becomes the engine's "no data" sentinel and the
  analyst reports the data as unavailable; a stale price is simply believed.

The units are the vendor's own, not the engine's: Tushare's ``vol`` is in lots
(a lot is a hundred shares) where the Yahoo path's ``Volume`` is in shares, so
the volume is converted and the units are stated in the table. The analyst
reads the two providers side by side.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Annotated

import pandas as pd
from stockstats import wrap

from tradingagents.dataflows.errors import NoMarketDataError, VendorUnavailableError

from .tushare_client import TushareClient, clamp_as_of
from .tushare_indicators import INDICATOR_DESCRIPTIONS
from .tushare_store import SPECS
from .tushare_symbols import tushare_symbol

# A vendor's latest bar this many calendar days before the as-of date is stale.
# Wider than the engine's ten days (``vendors/yahoo/ohlcv.py``), which is sized
# for US holidays: a Chinese New Year closure leaves eleven calendar days
# between two trading days (2024-02-08 -> 02-19), so ten days would call a
# fresh A-share frame stale. Twenty days still catches a stock suspended for
# months, which is the case the check exists for.
MAX_STALE_DAYS = 20

# How much history to fetch before the reported window. An average needs its
# own history: the longest indicator the engine asks for is a 200-day SMA, and
# with only the reported window every long average would be empty. The Yahoo
# path computes its indicators on five years of bars; 400 calendar days is
# about 270 trading days, and on that history stockstats returns the same
# values five years would (an average's seed has decayed away long before
# that).
INDICATOR_HISTORY_DAYS = 400

# The columns this vendor reads. Asking for them pins the answer's shape, and
# the client turns a response that is missing one into an error rather than a
# row with a hole in it. Tushare's ``amount`` (turnover, in thousand yuan) is
# not among them: the engine's table has no turnover column, and a column the
# Yahoo run does not have is one more thing for the analyst to read differently.
DAILY_FIELDS = "ts_code,trade_date,open,high,low,close,vol"
ADJ_FACTOR_FIELDS = "ts_code,trade_date,adj_factor"

# Tushare counts volume in lots; one lot is a hundred shares.
SHARES_PER_LOT = 100

# The client this module uses, created on first use (see _client).
_CLIENT: TushareClient | None = None


def get_tushare_stock(
    symbol: Annotated[str, "ticker symbol of the company"],
    start_date: Annotated[str, "Start date in yyyy-mm-dd format"],
    end_date: Annotated[str, "End date in yyyy-mm-dd format"],
) -> str:
    """Daily bars for an A-share, adjusted with the factor known on the as-of date.

    The as-of date is the end of the window, clamped to today: a window that
    runs into the future must not pull in a price or a factor that was not
    published yet.
    """
    ts_code = tushare_symbol(symbol)
    as_of = _parse_date(clamp_as_of(end_date))
    daily_rows, factor_rows = _fetch_window(ts_code, _parse_date(start_date), as_of)
    frame = _adjusted_frame(daily_rows, factor_rows, as_of, symbol, ts_code)
    _assert_not_stale(frame, as_of, symbol, ts_code)
    return _render_stock(frame, symbol, ts_code, start_date, end_date, as_of)


def get_tushare_indicators(
    symbol: Annotated[str, "ticker symbol of the company"],
    indicator: Annotated[str, "technical indicator to get the analysis and report of"],
    as_of_date: Annotated[str, "The current trading date you are trading on, YYYY-mm-dd"],
    look_back_days: Annotated[int, "how many days to look back"],
) -> str:
    """One technical indicator for an A-share, on the prices known on the as-of date.

    The indicator names and their guidance are the engine's own (see
    ``tushare_indicators``), so an A-share run reads the same advice a US run
    reads.
    """
    if indicator not in INDICATOR_DESCRIPTIONS:
        raise ValueError(
            f"Indicator {indicator} is not supported. Please choose from: {list(INDICATOR_DESCRIPTIONS.keys())}"
        )
    ts_code = tushare_symbol(symbol)
    as_of = _parse_date(clamp_as_of(as_of_date))
    before = as_of - timedelta(days=look_back_days)
    # The window is fetched with the history the longest indicator needs; only
    # the days the caller asked for are reported.
    daily_rows, factor_rows = _fetch_window(
        ts_code, before - timedelta(days=INDICATOR_HISTORY_DAYS), as_of
    )
    frame = _adjusted_frame(daily_rows, factor_rows, as_of, symbol, ts_code)
    _assert_not_stale(frame, as_of, symbol, ts_code)
    values = _indicator_values(frame, indicator)

    lines = []
    day = as_of
    while day >= before:
        value = values.get(day.isoformat(), "N/A: Not a trading day (weekend or holiday)")
        lines.append(f"{day.isoformat()}: {value}\n")
        day -= timedelta(days=1)

    return (
        f"## {indicator} values from {before.isoformat()} to {as_of.isoformat()}:\n\n"
        f"# The values are computed on the prices in CNY, adjusted with the factor in "
        f"force on {as_of.isoformat()}, the same basis as the price table\n\n"
        + "".join(lines)
        + "\n\n"
        + INDICATOR_DESCRIPTIONS[indicator]
    )


def get_tushare_snapshot_rows(symbol: Annotated[str, "ticker symbol of the company"],
                              as_of_date: Annotated[str, "the current trading date you are trading on, YYYY-mm-dd"]) -> pd.DataFrame:
    """The rows the engine's verification snapshot is built from, on the as-of basis.

    The same window, adjustment and cutoff as the price table: the factor in force
    on the as-of date, and no row after it. The history is the one the longest
    indicator needs (see ``INDICATOR_HISTORY_DAYS``), because the snapshot quotes a
    200-day average and a shorter window would leave it empty.
    """
    ts_code = tushare_symbol(symbol)
    as_of = _parse_date(clamp_as_of(as_of_date))
    before = as_of - timedelta(days=INDICATOR_HISTORY_DAYS)
    daily_rows, factor_rows = _fetch_window(ts_code, before, as_of)
    frame = _adjusted_frame(daily_rows, factor_rows, as_of, symbol, ts_code)
    _assert_not_stale(frame, as_of, symbol, ts_code)
    return frame


def _client() -> TushareClient:
    """The client every call in this module goes through.

    One client, not one per call: the client paces the calls against the
    account's limit, and a client built per call would pace nothing. It is
    created on first use, and the client reads the token from the environment
    when it makes the request, so a client built before the desk loaded the
    token is not stuck without one.
    """
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = TushareClient()
    return _CLIENT


def _fetch_window(ts_code: str, start: date, end: date) -> tuple[list[dict], list[dict]]:
    """The daily bars and the adjustment factors for one window.

    The bars go through the store: what it already holds is not fetched
    again, and only the gap is asked of the vendor. What is stored is what
    the vendor sent -- the raw bars and the raw adjustment factors -- because
    the adjusted price depends on the as-of date and is worked out per run.
    """
    client = _client()
    params = {
        "ts_code": ts_code,
        "start_date": start.strftime("%Y%m%d"),
        "end_date": end.strftime("%Y%m%d"),
    }
    daily, _ = client.call_stored("daily", dict(params), SPECS["daily"], ts_code,
                                  fields=DAILY_FIELDS)
    factors, _ = client.call_stored("adj_factor", dict(params), SPECS["adj_factor"],
                                    ts_code, fields=ADJ_FACTOR_FIELDS)
    return daily, factors


def _adjusted_frame(
    daily_rows: list[dict], factor_rows: list[dict], as_of: date, symbol: str, ts_code: str
) -> pd.DataFrame:
    """The daily bars on the as-of basis: every price times ``factor(day) / factor(as-of)``.

    The factor in force on a day is the last one published on or before it, and
    the factor in force on the as-of date is the base: that is the factor the
    market knew when the analyst asked.
    """
    bars = sorted(
        (row for row in daily_rows if _trade_date(row) <= as_of),
        key=_trade_date,
    )
    if not bars:
        raise NoMarketDataError(symbol, ts_code, "tushare daily returned no rows")

    factors = sorted(
        ((_trade_date(row), _number(row, "adj_factor")) for row in factor_rows
         if _trade_date(row) <= as_of),
        key=lambda pair: pair[0],
    )
    if not factors:
        raise NoMarketDataError(symbol, ts_code, "tushare adj_factor returned no rows")
    base = factors[-1][1]

    records = []
    for row in bars:
        day = _trade_date(row)
        factor = _factor_in_force(factors, day)
        if factor is None:
            raise NoMarketDataError(
                symbol, ts_code, f"tushare adj_factor has no factor on or before {day}"
            )
        scale = factor / base
        records.append({
            "Date": day.isoformat(),
            "Open": round(_number(row, "open") * scale, 2),
            "High": round(_number(row, "high") * scale, 2),
            "Low": round(_number(row, "low") * scale, 2),
            "Close": round(_number(row, "close") * scale, 2),
            "Volume": int(round(_number(row, "vol") * SHARES_PER_LOT)),
        })
    return pd.DataFrame(records, columns=["Date", "Open", "High", "Low", "Close", "Volume"])


def _factor_in_force(factors: list[tuple[date, float]], day: date) -> float | None:
    """The factor in force on a day: the last one published on or before it."""
    value = None
    for factor_day, factor in factors:
        if factor_day > day:
            break
        value = factor
    return value


def _assert_not_stale(frame: pd.DataFrame, as_of: date, symbol: str, ts_code: str) -> None:
    """Refuse a frame whose last bar is far behind the as-of date.

    Rows that are present but old are more dangerous than no rows at all: an
    empty answer becomes the engine's no-data signal, while a stale price is
    believed and analysed.
    """
    latest = date.fromisoformat(str(frame["Date"].iloc[-1]))
    stale_days = (as_of - latest).days
    if stale_days > MAX_STALE_DAYS:
        raise NoMarketDataError(
            symbol,
            ts_code,
            f"latest row is {latest}, {stale_days} days before the requested "
            f"{as_of} (stale) - refusing to use it",
        )


def _indicator_values(frame: pd.DataFrame, indicator: str) -> dict[str, str]:
    """The indicator's value on every day the frame has a bar.

    The series is computed with ``stockstats``, the library the engine's Yahoo
    path uses, so both providers answer on the same measure.
    """
    stats = wrap(frame.copy())
    values = stats[indicator]  # this is what makes stockstats compute it
    return {
        str(day): ("N/A" if pd.isna(value) else str(value))
        for day, value in zip(stats["Date"], values)
    }


def _render_stock(
    frame: pd.DataFrame, symbol: str, ts_code: str, start_date: str, end_date: str, as_of: date
) -> str:
    """The table the analyst reads, in the shape the Yahoo vendor's table has."""
    label = ts_code if ts_code == symbol.upper() else f"{ts_code} (from {symbol})"
    header = f"# Stock data for {label} from {start_date} to {end_date}\n"
    header += f"# Total records: {len(frame)}\n"
    header += (
        f"# Prices in CNY, adjusted with the factor in force on {as_of.isoformat()}; "
        f"volume in shares\n\n"
    )
    return header + frame.to_csv(index=False)


def _parse_date(value: str) -> date:
    """The date in a YYYY-MM-DD (or YYYYMMDD) string."""
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(str(value).strip(), fmt).date()
        except (AttributeError, ValueError):
            continue
    raise ValueError(f"{value!r} is not a date; give it as YYYY-MM-DD")


def _trade_date(row: dict) -> date:
    """The trading day of a row."""
    raw = row.get("trade_date")
    try:
        return datetime.strptime(str(raw).strip(), "%Y%m%d").date()
    except (TypeError, ValueError) as exc:
        raise VendorUnavailableError(
            f"tushare returned a row with an unreadable trade_date: {raw!r}"
        ) from exc


def _number(row: dict, key: str) -> float:
    """The number in a row, or a vendor error when the answer cannot be read."""
    try:
        return float(row[key])
    except (KeyError, TypeError, ValueError) as exc:
        raise VendorUnavailableError(
            f"tushare returned a row with an unusable {key}: {row.get(key)!r}"
        ) from exc
