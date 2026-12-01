"""Tushare news: broker research reports and market headlines, inside the window.

Two rules carry the point-in-time correctness of this vendor:

* **Nothing published after the as-of date is served.** The window's end is
  clamped to today, and every row that comes back is filtered on its own date
  again: the answer the API gives is checked, not trusted, because a headline
  feed that ignored the window would put tomorrow's news in the answer.
* **One research report is one entry.** Tushare's ``report_rc`` answers with one
  row per forecast quarter -- the 招商证券 report of 2025-11-30 arrives as its
  2027Q4 row and as its 2026Q4 row -- so the rows are grouped by report before
  they are rendered, or the 68 rows of a month would read as 68 reports.

The units are converted and stated, because the analyst reads this answer next
to the US one: Tushare's forecast amounts (``op_rt``, ``op_pr``, ``tp``, ``np``)
are in 万元, while its EPS and its target prices are per-share figures in 元.
The forecast amounts are printed in millions, the scale the statement vendor
uses; the per-share figures stay in yuan.

Two interfaces are reachable on this account, and only two: ``report_rc``
(broker research reports, filterable by ticker) and ``major_news`` (the
market-wide headline feed). The exchange-announcement interface (``anns_d``)
and the research-report library that carries the abstracts (``research_report``)
need separately paid permissions, so this vendor never asks for them.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from tradingagents.dataflows.config import get_config
from tradingagents.dataflows.errors import NoMarketDataError, VendorUnavailableError

from .tushare_client import ROW_CAPS, TushareClient, clamp_as_of
from .tushare_symbols import tushare_symbol

# The columns this vendor reads. Asking for them pins the answer's shape: the
# default column set of report_rc changed during the probe day (14 -> 21
# columns), so a vendor that reads a column it did not ask for reads a number
# that may not be there. The client turns a response that is missing one of
# these into an error rather than a row with a hole in it.
REPORT_RC_FIELDS = (
    "ts_code,name,report_date,report_title,org_name,quarter,rating,max_price,"
    "min_price,eps,pe,roe,ev_ebitda,op_rt,op_pr,tp,np"
)
MAJOR_NEWS_FIELDS = "title,pub_time,src,url"

# The headline feed answers at most this many headlines per call and keeps the
# newest ones. The client owns the cap: it splits a window that comes back at
# the cap and merges the halves, and refuses to serve an answer it could not
# fetch whole. So the rows that reach the vendor are the whole window, and the
# vendor never has to claim that headlines are missing -- it cannot know it.
MAJOR_NEWS_CAP = ROW_CAPS["major_news"]

# Tushare's forecast amounts are in 万元. The analyst reads the same scale as
# the statement vendor, which prints CNY in millions.
WAN_TO_MILLION = 100.0

# The defaults the engine's config carries, used when it does not.
DEFAULT_NEWS_LIMIT = 20
DEFAULT_GLOBAL_LOOKBACK_DAYS = 7
DEFAULT_GLOBAL_LIMIT = 10


def get_tushare_news(symbol: str, start_date: str, end_date: str) -> str:
    """Broker research reports about an A-share, and the market's headlines, in the window.

    The window is the one the analyst asked for, and its end is clamped to
    today: a run must not read a report published after it. The research
    reports come first, because they are about the instrument; the headlines
    are the market's, and the answer says which is which.

    The headlines are fetched only when the reports leave room for them: a
    capped headline window costs the client several calls to split and merge,
    and the answer would be the same without them.
    """
    ts_code = tushare_symbol(symbol)
    as_of = _parse_date(clamp_as_of(end_date))
    start = _parse_date(start_date)
    limit = get_config().get("news_article_limit", DEFAULT_NEWS_LIMIT)
    client = _client()
    reports = _research_reports(client, ts_code, start, as_of)
    headlines: list[str] = []
    note = ""
    failure: VendorUnavailableError | None = None
    if limit > 0 and len(reports) >= limit:
        # The reports fill the limit on their own, so the headlines would not be
        # in the answer. Asking for them would cost the calls a capped window
        # needs to be split into, for an answer that would be the same. (A limit
        # of zero shows nothing at all, so the feed is still asked.)
        note = (
            "The market headlines were not fetched: the research reports already fill "
            f"the limit of {limit} entries.\n"
        )
    else:
        try:
            headlines = [
                _render_headline(row, ts_code)
                for row in _headlines(client, start, as_of)
            ]
        except VendorUnavailableError as exc:
            # The headlines are a supplement to the research reports, so a feed that
            # could not be served whole is noted instead of taking the reports down
            # with it.
            failure = exc
            note = (
                "The market headlines were not available: the headline feed could not be "
                f"served whole ({exc}).\n"
            )
    if not reports and not headlines:
        raise NoMarketDataError(symbol, ts_code, _no_news_detail(ts_code, start, as_of, failure))
    entries = (reports + headlines)[:limit]
    hidden = len(reports) + len(headlines) - len(entries)
    return _answer(
        f"## {_label(symbol, ts_code)} News, from {start_date} to {end_date}:",
        entries,
        hidden,
        limit,
        note,
    )


def get_tushare_global_news(
    as_of_date: str, look_back_days: int | None = None, limit: int | None = None
) -> str:
    """The market's headlines of the last few days: the macro view of an A-share run.

    The window ends on the as-of date, clamped to today, and reaches back
    ``look_back_days``; both the window and the number of headlines come from
    the engine's configuration when the caller does not give them.
    """
    config = get_config()
    if look_back_days is None:
        look_back_days = config.get("global_news_lookback_days", DEFAULT_GLOBAL_LOOKBACK_DAYS)
    if limit is None:
        limit = config.get("global_news_article_limit", DEFAULT_GLOBAL_LIMIT)
    as_of = _parse_date(clamp_as_of(as_of_date))
    start = as_of - timedelta(days=look_back_days)
    rows = _headlines(_client(), start, as_of)
    if not rows:
        return f"No global news found between {start.isoformat()} and {as_of.isoformat()}\n"
    entries = [_render_headline(row) for row in rows[:limit]]
    hidden = len(rows) - len(entries)
    return _answer(
        f"## Global Market News, from {start.isoformat()} to {as_of.isoformat()}:",
        entries,
        hidden,
        limit,
    )


def _client() -> TushareClient:
    """A client for one answer. The token comes from the environment."""
    return TushareClient()


def _research_reports(
    client: TushareClient, ts_code: str, start: date, as_of: date
) -> list[str]:
    """The broker research reports about the ticker, one entry per report.

    The window is asked for, because a query without one comes back at the
    interface's row cap, and the rows that come back are filtered on their own
    date again: the answer the API gives is checked, not trusted.
    """
    rows = client.call(
        "report_rc",
        {
            "ts_code": ts_code,
            "start_date": start.strftime("%Y%m%d"),
            "end_date": as_of.strftime("%Y%m%d"),
        },
        fields=REPORT_RC_FIELDS,
    )
    visible = [row for row in rows if _in_window(_report_date(row), start, as_of)]
    return [_render_report(group) for group in _group_reports(visible)]


def _headlines(client: TushareClient, start: date, as_of: date) -> list[dict]:
    """The market-wide headlines published in the window.

    The feed carries no ticker, so its headlines are the market's rather than
    the instrument's. It answers at most ``MAJOR_NEWS_CAP`` headlines per call
    and keeps the newest ones; the client splits a window that comes back at
    the cap and merges the halves, and refuses to serve an answer it could not
    fetch whole. So the rows that come back are the whole window: a window
    whose days are themselves at the cap comes back as a vendor error rather
    than as a short answer, and the vendor never has to say that headlines are
    missing -- it cannot know that any are.
    """
    rows = client.call(
        "major_news",
        {
            "start_date": start.strftime("%Y%m%d"),
            "end_date": as_of.strftime("%Y%m%d"),
        },
        fields=MAJOR_NEWS_FIELDS,
    )
    dated = sorted(
        ((_pub_time(row), row) for row in rows), key=lambda pair: pair[0], reverse=True
    )
    return [row for when, row in dated if _in_window(when.date(), start, as_of)]


def _group_reports(rows: list[dict]) -> list[list[dict]]:
    """The rows grouped by report, the newest report first.

    The rows that share a report date, a broker and a title are the forecast
    quarters of one report, so they are one entry.
    """
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        key = (row.get("report_date"), row.get("org_name"), row.get("report_title"))
        groups.setdefault(key, []).append(row)
    ordered = sorted(groups.values(), key=lambda group: _report_date(group[0]), reverse=True)
    return [_quarters(group) for group in ordered]


def _quarters(group: list[dict]) -> list[dict]:
    """The rows of one report, one per forecast quarter, the earliest quarter first.

    A quarter that is repeated -- Tushare sends some rows twice -- is kept once.
    """
    seen: dict[str, dict] = {}
    for row in group:
        seen.setdefault(str(row.get("quarter") or ""), row)
    return [seen[quarter] for quarter in sorted(seen)]


def _render_report(group: list[dict]) -> str:
    """One research report: its title and its broker, and a line per forecast quarter."""
    first = group[0]
    title = _text(first.get("report_title")) or "untitled report"
    org = _text(first.get("org_name")) or "unknown broker"
    lines = [f"### {title} (source: {org})\n"]
    lines.extend(f"{_render_quarter(row)}\n" for row in group)
    lines.append("\n")
    return "".join(lines)


def _render_quarter(row: dict) -> str:
    """One forecast quarter: the date, the rating, the target price and the forecasts."""
    return " | ".join(
        (
            _text(row.get("quarter")) or "n/a",
            _report_date(row).isoformat(),
            f"rating: {_text(row.get('rating')) or 'n/a'}",
            f"target price: {_target_price(row)}",
            f"eps: {_per_share(row.get('eps'))}",
            f"revenue: {_amount(row.get('op_rt'))}",
            f"operating profit: {_amount(row.get('op_pr'))}",
            f"total profit: {_amount(row.get('tp'))}",
            f"net profit: {_amount(row.get('np'))}",
        )
    )


def _render_headline(row: dict, subject: str | None = None) -> str:
    """One market-wide headline: its title, its source and the day it was published."""
    title = _text(row.get("title")) or "untitled headline"
    src = _text(row.get("src")) or "unknown source"
    where = f"market-wide headline, not about {subject}" if subject else "market-wide headline"
    return f"### {title} (source: {src})\n{_pub_time(row).date().isoformat()} | {where}\n\n"


def _answer(header: str, entries: list[str], hidden: int, limit: int, note: str = "") -> str:
    """The answer: the header, the entries, and what was left out of them."""
    return f"{header}\n\n{''.join(entries)}{_truncation_note(hidden, limit)}{note}"


def _label(symbol: str, ts_code: str) -> str:
    """How the header names the instrument: the code, and the ticker it answers.

    The analyst asked about a ticker and the answer is about a ts_code. When
    the two differ the header says which ticker the code is the answer to, the
    way the market vendor names its table (see tushare_market.py).
    """
    asked = symbol.strip()
    return ts_code if ts_code == asked else f"{ts_code} (from {asked})"


def _no_news_detail(
    ts_code: str, start: date, as_of: date, failure: VendorUnavailableError | None
) -> str:
    """Why there is no news: an absence, or a feed that could not be served.

    The two are different facts. A feed that failed is not an absence of news,
    and the error says which one it is, the way the market vendor's stale-frame
    error says why it refused the frame.
    """
    window = f"between {start.isoformat()} and {as_of.isoformat()}"
    if failure is None:
        return f"tushare returned no news for {ts_code} {window}"
    return (
        f"the research-report feed returned no report for {ts_code} {window}, and the "
        f"headline feed could not be served whole: {failure}"
    )


def _truncation_note(hidden: int, limit: int) -> str:
    """The note that says what the limit left out; a silent cut reads as the whole."""
    if hidden <= 0:
        return ""
    noun = "entry was" if hidden == 1 else "entries were"
    return f"{hidden} more news {noun} not shown (the limit is {limit}).\n"


def _target_price(row: dict) -> str:
    """The broker's target price in yuan, or the part of the range it gave."""
    low = _number(row.get("min_price"))
    high = _number(row.get("max_price"))
    if low is None and high is None:
        return "n/a CNY"
    if low is None:
        return f"{high:.2f} CNY"
    if high is None:
        return f"{low:.2f} CNY"
    return f"{low:.2f}-{high:.2f} CNY"


def _amount(value: object) -> str:
    """A forecast amount in millions, from Tushare's unit of ten thousand."""
    number = _number(value)
    if number is None:
        return "n/a CNY mn"
    return f"{number / WAN_TO_MILLION:.0f} CNY mn"


def _per_share(value: object) -> str:
    """A per-share figure in yuan."""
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


def _text(value: object) -> str:
    """A text field, without the space around it."""
    return str(value).strip() if value is not None else ""


def _report_date(row: dict) -> date:
    """The day the research report was published."""
    raw = row.get("report_date")
    try:
        return datetime.strptime(str(raw).strip(), "%Y%m%d").date()
    except (AttributeError, ValueError) as exc:
        raise VendorUnavailableError(
            f"tushare returned a row with an unreadable report_date: {raw!r}"
        ) from exc


def _pub_time(row: dict) -> datetime:
    """The moment the headline was published."""
    raw = row.get("pub_time")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(raw).strip(), fmt)
        except (AttributeError, ValueError):
            continue
    raise VendorUnavailableError(
        f"tushare returned a headline with an unreadable pub_time: {raw!r}"
    )


def _in_window(day: date, start: date, as_of: date) -> bool:
    """Whether a date falls inside the window."""
    return start <= day <= as_of


def _parse_date(value: str) -> date:
    """The date in a YYYY-MM-DD (or YYYYMMDD) string."""
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(str(value).strip(), fmt).date()
        except (AttributeError, ValueError):
            continue
    raise ValueError(f"{value!r} is not a date; give it as YYYY-MM-DD")
