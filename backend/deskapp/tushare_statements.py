"""Tushare statements and fundamentals: only what was announced by the as-of date.

Two rules carry the point-in-time correctness of this vendor:

* **A period is visible only once it was announced.** A quarter's figures become
  knowable on its announcement date, not at its period end: the third-quarter
  report of a company that files in late October was not knowable in September.
  Every report row is therefore filtered on ``ann_date <= as_of_date``, and every
  figure printed carries the date it was announced, so a reader can judge the
  vintage of each number instead of trusting the period it belongs to.
* **The figures are the version that had been announced by the as-of date.** A
  report restated after that date is a different version, and the store keeps
  it beside the original: a run dated before the restatement reads the figures
  that were knowable then, and a run dated after it reads the restated ones.
  A report period with no version announced by the as-of date has no row at
  all -- the corrected figures carry information the analyst did not have.

One interface difference matters to a reader who compares the two markets: a US
10-Q covers three months, while Tushare's income statement and cash-flow
figures are **year-to-date cumulative** for every period. The balance sheet is
a position rather than a flow, so its figures are the balances as of the
period end, and its rows say so rather than claiming a span of months. Every
row names the span its figures cover, so an A-share quarter is not read as a
US quarter.

The date parameters are not the same on every interface, which was measured
rather than recalled (see ``docs/tushare-field-map.md``): on the three
statements ``start_date``/``end_date`` bound the **announcement** date, while on
``fina_indicator`` they bound the **report period**. Each interface is asked
for one window of seven years rather than one period at a time, and the
announcement date is checked on the rows that come back.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from tradingagents.dataflows.errors import NoMarketDataError, VendorUnavailableError

from .tushare_client import TushareClient, clamp_as_of
from .tushare_store import SPECS
from .tushare_symbols import tushare_symbol

# The report periods the table shows. The Yahoo path shows about five quarters,
# so five report periods keeps the two providers comparable.
REPORT_PERIODS = 5

# How many years back the window reaches. A-share reports are dated to the
# calendar quarter, so seven years of windows hold about twenty-eight report
# periods -- far more than the five the table shows.
CANDIDATE_YEARS = 6

# The market snapshot is fetched as one window ending on the as-of date, not one
# call per day: a call takes about 1.5 seconds, so a day-by-day walk would take
# minutes. The window is wide enough to cover a holiday closure -- a Chinese New
# Year leaves eleven calendar days between two trading days.
DAILY_BASIC_WINDOW_DAYS = 15

# Tushare's statements are in yuan; the analyst reads the US path in millions.
YUAN_PER_MILLION = 1e6

# Tushare counts the share counts and the market caps in units of ten
# thousand, so they are converted before they are printed.
TEN_THOUSAND = 1e4

# The client this module uses, created on first use (see _client).
_CLIENT: TushareClient | None = None

# One entry per statement: the Tushare interface, the title the analyst reads,
# and the line items to print with the label each carries. The field names are
# the ones the API returns (see ``docs/tushare-field-map.md``); the labels are
# the ones the SEC EDGAR path uses, so the two markets' statements read alike.
STATEMENTS: dict[str, dict] = {
    "balance_sheet": {
        "api_name": "balancesheet",
        "title": "Balance Sheet",
        "columns": (
            ("total_assets", "Total Assets"),
            ("total_liab", "Total Liabilities"),
            ("total_hldr_eqy_exc_min_int", "Equity Attributable to Parent"),
            ("money_cap", "Cash and Equivalents"),
        ),
    },
    "income_statement": {
        "api_name": "income",
        "title": "Income Statement",
        "columns": (
            ("revenue", "Revenue"),
            ("operate_profit", "Operating Profit"),
            ("total_profit", "Total Profit"),
            ("n_income", "Net Income"),
            ("n_income_attr_p", "Net Income Attributable to Parent"),
        ),
    },
    "cashflow": {
        "api_name": "cashflow",
        "title": "Cash Flow Statement",
        "columns": (
            ("n_cashflow_act", "Operating Cash Flow"),
            ("n_cashflow_inv_act", "Investing Cash Flow"),
            ("n_cash_flows_fnc_act", "Financing Cash Flow"),
            ("c_fr_sale_sg", "Cash Received from Sales"),
        ),
    },
}

# The market snapshot: the valuation multiples and the market cap of the last
# trading day on or before the as-of date.
DAILY_BASIC_FIELDS = (
    "pe_ttm",
    "pb",
    "ps_ttm",
    "total_share",
    "total_mv",
    "circ_mv",
    "turnover_rate",
    "dv_ttm",
)

# The reported fundamentals: the returns, the margins, the solvency ratios and
# the per-share figures of the latest report announced by the as-of date.
# ``grossprofit_margin`` is the margin; ``gross_margin`` is an amount in yuan
# despite its name, and is never printed.
FINA_FIELDS = (
    "roe",
    "roe_dt",
    "grossprofit_margin",
    "netprofit_margin",
    "debt_to_assets",
    "current_ratio",
    "quick_ratio",
    "eps",
    "bps",
    "ocfps",
)


def get_tushare_balance_sheet(
    ticker: str, freq: str = "quarterly", as_of_date: str | None = None
) -> str:
    """Balance sheet for an A-share, as announced on or before ``as_of_date``."""
    return _statement("balance_sheet", ticker, freq, as_of_date)


def get_tushare_cashflow(
    ticker: str, freq: str = "quarterly", as_of_date: str | None = None
) -> str:
    """Cash flow statement for an A-share, as announced on or before ``as_of_date``."""
    return _statement("cashflow", ticker, freq, as_of_date)


def get_tushare_income_statement(
    ticker: str, freq: str = "quarterly", as_of_date: str | None = None
) -> str:
    """Income statement for an A-share, as announced on or before ``as_of_date``."""
    return _statement("income_statement", ticker, freq, as_of_date)


def get_tushare_fundamentals(ticker: str, as_of_date: str | None = None) -> str:
    """Valuation and reported fundamentals for an A-share, as of ``as_of_date``.

    The market snapshot is the last trading day on or before the as-of date,
    never today's. The reported fundamentals are the latest report announced by
    that date, and every one of them carries its announcement date.

    The two halves are answered separately: a company that listed last month has
    a market snapshot but no report announced yet, and failing the whole answer
    would throw away the figures the analyst can have. A section with no data
    says so rather than going quiet.
    """
    ts_code = tushare_symbol(ticker)
    as_of = _parse_date(clamp_as_of(as_of_date))
    client = _client()
    snapshot = _market_snapshot(client, ts_code, as_of)
    reported = _reported_fundamentals(client, ts_code, as_of)
    if snapshot is None and reported is None:
        raise NoMarketDataError(
            ticker,
            ts_code,
            f"tushare returned no fundamentals on or before {as_of.isoformat()}",
        )
    return _render_fundamentals(ts_code, as_of, snapshot, reported)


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


def _statement(kind: str, ticker: str, freq: str, as_of_date: str | None) -> str:
    """One statement, filtered to the reports announced by the as-of date."""
    spec = STATEMENTS[kind]
    ts_code = tushare_symbol(ticker)
    as_of = _parse_date(clamp_as_of(as_of_date))
    rows = _announced_periods(_client(), spec, ts_code, freq, as_of)
    if not rows:
        raise NoMarketDataError(
            ticker,
            ts_code,
            f"tushare {spec['api_name']} reported nothing announced on or before "
            f"{as_of.isoformat()}",
        )
    return _render_statement(spec, rows, ts_code, freq, as_of)


def _announced_periods(
    client: TushareClient, spec: dict, ts_code: str, freq: str, as_of: date
) -> list[dict]:
    """The report periods announced by the as-of date, oldest period first.

    The window is one request: the statements' ``start_date`` and ``end_date``
    bound the announcement date, so one call brings back every report
    announced in seven years -- about twenty-eight periods -- instead of one call
    per period.

    Only the versions announced by the as-of date are used, and of those the
    one with the latest announcement date is the version of that report: a
    report restated after the as-of date is a different version, and the
    corrected figures carry information the analyst did not have then. A
    report period with no version announced by then has no row at all.
    """
    fields = ",".join(
        ("ts_code", "ann_date", "end_date", *(name for name, _ in spec["columns"]))
    )
    rows, _ = client.call_stored(
        spec["api_name"],
        {
            "ts_code": ts_code,
            "start_date": _window_start(as_of).strftime("%Y%m%d"),
            "end_date": as_of.strftime("%Y%m%d"),
        },
        SPECS[spec["api_name"]],
        ts_code,
        fields=fields,
    )
    periods: dict[str, dict] = {}
    for row in _dedupe(rows):
        if not _announced_by(row, as_of):
            continue
        end = _end_date(row).isoformat()
        if not _wanted_period(end, freq):
            continue
        current = periods.get(end)
        if current is None or _ann_date(row) > _ann_date(current):
            periods[end] = row
    return [periods[end] for end in sorted(periods)][-REPORT_PERIODS:]


def _window_start(as_of: date) -> date:
    """The start of the window the statements are asked for.

    Seven years, which is the reach the old candidate-period walk had: it
    listed the quarter ends of every year from the as-of year down to the
    seventh year back. A name whose latest report was announced six or
    seven years ago -- a long suspension, a delisting -- was answered by
    that walk, so it has to be answered here too.
    """
    return as_of - timedelta(days=365 * (CANDIDATE_YEARS + 1))


def _wanted_period(end: str, freq: str) -> bool:
    """Whether a report period is one the caller asked for.

    The annual frequency wants the year ends only: a quarter is not a year.
    """
    if str(freq).lower() == "annual":
        return end.endswith("-12-31")
    return True


def _render_statement(
    spec: dict, rows: list[dict], ts_code: str, freq: str, as_of: date
) -> str:
    """The table the analyst reads: one row per report period, with its announcement date."""
    # A balance sheet is a stock, not a flow: its amounts are the balances as of
    # the period end. The income statement and the cash-flow statement are flows:
    # their amounts are cumulative for the year to date.
    amounts = (
        "Amounts are the balances as of the period end, not cumulative"
        if spec["api_name"] == "balancesheet"
        else "Amounts are year-to-date cumulative, not single-quarter"
    )
    header = (
        f"# {spec['title']} for {ts_code} ({freq} report periods, each row stating the "
        f"span it covers),\n# CNY in millions unless the row says otherwise\n"
        f"# Tushare {spec['api_name']} announced on or before {as_of.isoformat()}: the\n"
        f"# version of each report that had been announced by then. A report restated\n"
        f"# after that date is a different version, kept beside the original; a report\n"
        f"# period with no version announced by then has no row here.\n"
        f"# {amounts}\n\n"
    )
    header_row = ",".join(
        ("Period End", "Announced", *(label for _, label in spec["columns"]))
    )
    lines = [header_row]
    for row in rows:
        end = _end_date(row)
        cells = [
            f"{end.isoformat()}{_span(end, spec['api_name'])}",
            _ann_date(row).isoformat(),
            *(_amount(row.get(name)) for name, _ in spec["columns"]),
        ]
        lines.append(",".join(cells))
    return header + "\n".join(lines) + "\n"


def _span(end: date, api_name: str = "") -> str:
    """The span a report period covers, named the way the US path names it.

    A report period ends in the month of the year it covers to date, so a report
    ending 03-31 covers three months and one ending 12-31 covers twelve. The US
    path writes the same span beside the period end (" (3 months)"), so a reader
    never has to infer what a column's figures cover.

    A balance sheet is a position, not a flow: its amounts are the balances as
    of the period end, so a row of it says so rather than claiming a span of
    months it does not cover.
    """
    if api_name == "balancesheet":
        return " (as of period end)"
    return f" ({end.month} months)"


def _market_snapshot(client: TushareClient, ts_code: str, as_of: date) -> dict | None:
    """The daily_basic row of the last trading day on or before the as-of date."""
    start = as_of - timedelta(days=DAILY_BASIC_WINDOW_DAYS)
    rows, _ = client.call_stored(
        "daily_basic",
        {
            "ts_code": ts_code,
            "start_date": start.strftime("%Y%m%d"),
            "end_date": as_of.strftime("%Y%m%d"),
        },
        SPECS["daily_basic"],
        ts_code,
        fields=",".join(("ts_code", "trade_date", *DAILY_BASIC_FIELDS)),
    )
    on_or_before = [row for row in rows if _trade_date(row) <= as_of]
    if not on_or_before:
        return None
    return max(on_or_before, key=_trade_date)


def _reported_fundamentals(client: TushareClient, ts_code: str, as_of: date) -> dict | None:
    """The latest report announced by the as-of date, and the row that carries it.

    The window is the report period: ``fina_indicator``'s ``start_date`` and
    ``end_date`` bound the period, not the announcement date. So the rows are
    read by their period, and the announcement date is checked on the rows
    themselves: a version announced after the as-of date is not knowable then,
    whatever period it belongs to.

    The newest report period wins, and within it the version with the latest
    announcement date: an old period restated after a newer one was announced
    is still the older period.
    """
    fields = ",".join(("ts_code", "ann_date", "end_date", *FINA_FIELDS))
    rows, _ = client.call_stored(
        "fina_indicator",
        {
            "ts_code": ts_code,
            "start_date": _window_start(as_of).strftime("%Y%m%d"),
            "end_date": as_of.strftime("%Y%m%d"),
        },
        SPECS["fina_indicator"],
        ts_code,
        fields=fields,
    )
    visible = [row for row in _dedupe(rows) if _announced_by(row, as_of)]
    if not visible:
        return None
    newest = max(_end_date(row) for row in visible)
    same_period = [row for row in visible if _end_date(row) == newest]
    return max(same_period, key=_ann_date)


def _render_fundamentals(
    ts_code: str, as_of: date, snapshot: dict | None, reported: dict | None
) -> str:
    """The fields the analyst reads, each labelled with the date it belongs to."""
    header = [f"# Company Fundamentals for {ts_code}"]
    fields: list[tuple[str, str]] = []
    if snapshot is None:
        header.append(
            f"# Market snapshot: no trading day on or before {as_of.isoformat()}"
        )
        fields.append(
            ("Market Snapshot", f"unavailable (no trading day on or before {as_of.isoformat()})")
        )
    else:
        trade = _trade_date(snapshot).isoformat()
        header.append(
            f"# Market snapshot: the last trading day on or before {as_of.isoformat()} "
            f"({trade}), Tushare daily_basic"
        )
        fields.extend(_snapshot_fields(snapshot, trade))
    if reported is None:
        header.append(
            f"# Reported fundamentals: none announced on or before {as_of.isoformat()}"
        )
        fields.append(
            ("Reported Fundamentals", f"none announced on or before {as_of.isoformat()}")
        )
    else:
        announced = _ann_date(reported).isoformat()
        period = _end_date(reported)
        header.append(
            f"# Reported fundamentals: report period {period.isoformat()}{_span(period)}, "
            f"announced {announced}, Tushare fina_indicator"
        )
        header.append(
            f"# The reported figures are the version of that report that had been announced\n"
            f"# on or before {as_of.isoformat()}; a report restated after that date is a\n"
            f"# different version, kept beside the original."
        )
        fields.extend(_reported_fields(reported, announced))
    header.append("# Money is in the main currency unit (CNY).")
    body = [f"{label}: {value}" for label, value in fields]
    return "\n".join(header) + "\n\n" + "\n".join(body) + "\n"


def _snapshot_fields(snapshot: dict, trade: str) -> list[tuple[str, str]]:
    """The market snapshot's fields, each labelled with the trading day it belongs to.

    A field the answer does not carry is printed as "n/a": a line that is
    missing is a field the analyst cannot see at all, and a missing figure
    reads as a zero.
    """
    return [
        (f"Market Cap (as of {trade})", _money(snapshot.get("total_mv"))),
        (f"Circulating Market Cap (as of {trade})", _money(snapshot.get("circ_mv"))),
        (f"Total Shares (as of {trade})", _shares(snapshot.get("total_share"))),
        (f"PE Ratio TTM (as of {trade})", _ratio(snapshot.get("pe_ttm"))),
        (f"Price to Book (as of {trade})", _ratio(snapshot.get("pb"))),
        (f"Price to Sales TTM (as of {trade})", _ratio(snapshot.get("ps_ttm"))),
        (f"Turnover Rate (as of {trade})", _percent(snapshot.get("turnover_rate"))),
        (f"Dividend Yield TTM (as of {trade})", _percent(snapshot.get("dv_ttm"))),
    ]


def _reported_fields(reported: dict, announced: str) -> list[tuple[str, str]]:
    """The reported fundamentals' fields, each labelled with its announcement date."""
    return [
        (f"Return on Equity (announced {announced})", _percent(reported.get("roe"))),
        (f"Return on Equity, Diluted (announced {announced})", _percent(reported.get("roe_dt"))),
        (f"Gross Margin (announced {announced})", _percent(reported.get("grossprofit_margin"))),
        (f"Net Margin (announced {announced})", _percent(reported.get("netprofit_margin"))),
        (f"Debt to Assets (announced {announced})", _percent(reported.get("debt_to_assets"))),
        (f"Current Ratio (announced {announced})", _ratio(reported.get("current_ratio"))),
        (f"Quick Ratio (announced {announced})", _ratio(reported.get("quick_ratio"))),
        (f"EPS (announced {announced})", _per_share(reported.get("eps"))),
        (f"Book Value per Share (announced {announced})", _per_share(reported.get("bps"))),
        (f"Operating Cash Flow per Share (announced {announced})", _per_share(reported.get("ocfps"))),
    ]


def _announced_by(row: dict, as_of: date) -> bool:
    """Whether the report was announced on or before the as-of date.

    A row that does not say when it was announced is not knowable, so it stays
    out: a figure without a vintage cannot be judged by a reader.
    """
    ann_date = _ann_date(row)
    return ann_date is not None and ann_date <= as_of


def _dedupe(rows: list[dict]) -> list[dict]:
    """The rows without the repeats Tushare sometimes sends."""
    seen = set()
    unique = []
    for row in rows:
        key = tuple(sorted((name, str(value)) for name, value in row.items()))
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return unique


def _ann_date(row: dict) -> date | None:
    """The date the report was announced, or None when the row does not say."""
    raw = row.get("ann_date")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        return datetime.strptime(str(raw).strip(), "%Y%m%d").date()
    except ValueError as exc:
        raise VendorUnavailableError(
            f"tushare returned a row with an unreadable ann_date: {raw!r}"
        ) from exc


def _end_date(row: dict) -> date:
    """The report period the row covers."""
    raw = row.get("end_date")
    try:
        return datetime.strptime(str(raw).strip(), "%Y%m%d").date()
    except (AttributeError, ValueError) as exc:
        raise VendorUnavailableError(
            f"tushare returned a row with an unreadable end_date: {raw!r}"
        ) from exc


def _trade_date(row: dict) -> date:
    """The trading day of a row."""
    raw = row.get("trade_date")
    try:
        return datetime.strptime(str(raw).strip(), "%Y%m%d").date()
    except (AttributeError, ValueError) as exc:
        raise VendorUnavailableError(
            f"tushare returned a row with an unreadable trade_date: {raw!r}"
        ) from exc


def _amount(value: object) -> str:
    """An amount in millions, as a plain number a CSV field can carry."""
    number = _number(value)
    if number is None:
        return ""
    return f"{number / YUAN_PER_MILLION:.0f}"


def _money(value: object) -> str:
    """A market cap in the main currency unit, from Tushare's unit of ten thousand."""
    number = _number(value)
    if number is None:
        return "n/a CNY"
    return f"{number * TEN_THOUSAND:.0f} CNY"


def _shares(value: object) -> str:
    """A share count in shares, from Tushare's unit of ten thousand."""
    number = _number(value)
    if number is None:
        return "n/a shares"
    return f"{number * TEN_THOUSAND:.0f} shares"


def _ratio(value: object) -> str:
    """A ratio, dimensionless."""
    number = _number(value)
    if number is None:
        return "n/a"
    return f"{number:.2f}"


def _percent(value: object) -> str:
    """A percentage, which Tushare already gives in percent."""
    number = _number(value)
    if number is None:
        return "n/a%"
    return f"{number:.2f}%"


def _per_share(value: object) -> str:
    """A per-share figure, in the main currency unit per share."""
    number = _number(value)
    if number is None:
        return "n/a CNY/share"
    return f"{number:.2f} CNY/share"


def _number(value: object) -> float | None:
    """The number in a field, or None when the field carries no value."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise VendorUnavailableError(
            f"tushare returned a field that is not a number: {value!r}"
        ) from exc


def _parse_date(value: str) -> date:
    """The date in a YYYY-MM-DD string."""
    return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
