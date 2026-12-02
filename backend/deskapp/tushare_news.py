"""Tushare news: broker research reports and market headlines, inside the window.

Three rules carry the point-in-time correctness of this vendor:

* **Nothing published after the as-of date is served.** The window's end is
  clamped to today, and every row that comes back is filtered on its own date
  again: the answer the API gives is checked, not trusted, because a headline
  feed that ignored the window would put tomorrow's news in the answer.
* **One research report is one entry.** Tushare's ``report_rc`` answers with one
  row per forecast quarter -- the 招商证券 report of 2025-11-30 arrives as its
  2027Q4 row and as its 2026Q4 row -- so the rows are grouped by report before
  they are rendered, or the 68 rows of a month would read as 68 reports.
* **The ticker feed carries the research reports only.** ``major_news`` is a
  market-wide headline feed with no ticker in it: a headline about another
  company's acquisition is not news about this instrument. The headlines belong
  to the global feed, and asking for them per ticker spent the headline
  interface's quota on rows that said nothing about the instrument.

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

Both feeds go through the desk's local store: what it holds is read from it,
and only the part it does not hold is asked of the vendor, so a wider window
does not cost more calls. The headline feed is the one with the tight quota
(40 calls a day, 30 an hour, 20 a minute on this account), and it keeps only
its newest rows: the old end of a window can never be fetched again, so
asking for it again is a wasted call on the account's tightest quota, and the
rest of the day's runs read the window from the store without spending a call.
The research-report feed refreshes the newest days of its window every time,
so a report published during the day is in the answer of the run that follows
it, and the history it already holds is not fetched again.

**A window that comes back at the feed's row cap is served with a note, not
refused.** The feed does not say how many rows it dropped, so the answer says
what is known -- the cap the feed reached -- and says plainly that some
headlines in the window may be missing. Refusing the answer instead would
leave the analyst with nothing on a busy day, and the quota is too small to
buy the whole window with a split: one day of headlines can exceed the cap on
its own. Which end of the window the headline feed keeps was measured -- it
keeps the newest rows -- and only that feed's answer says so.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from tradingagents.dataflows.config import get_config
from tradingagents.dataflows.errors import NoMarketDataError, VendorUnavailableError

from .tushare_client import ROW_CAPS, TushareClient, clamp_as_of
from .tushare_store import SPECS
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
# the cap once and merges the halves, and when even that cannot be split it
# serves the rows it has and says the window may hold more. The client reports
# the same number back when an answer comes back at it, and the answer quotes it.
MAJOR_NEWS_CAP = ROW_CAPS["major_news"]

# Tushare's forecast amounts are in 万元. The analyst reads the same scale as
# the statement vendor, which prints CNY in millions.
WAN_TO_MILLION = 100.0

# The defaults the engine's config carries, used when it does not.
DEFAULT_NEWS_LIMIT = 20
DEFAULT_GLOBAL_LOOKBACK_DAYS = 7
DEFAULT_GLOBAL_LIMIT = 10

# The client this module uses, created on first use (see _client). One client,
# not one per call: the client paces the calls against the account's limit, and
# a client built per call paces nothing.
_CLIENT: TushareClient | None = None


def get_tushare_news(symbol: str, start_date: str, end_date: str) -> str:
    """The broker research reports about an A-share, published inside the window.

    The window is the one the analyst asked for, and its end is clamped to
    today: a run must not read a report published after it.

    Only the research reports are served here. The market headlines are a
    market-wide feed with no ticker in it -- a headline about another
    company's acquisition is not news about this instrument -- so they belong
    to the global feed, and asking for them per ticker spent the headline
    interface's quota on rows that said nothing about the instrument.
    """
    ts_code = tushare_symbol(symbol)
    as_of = _parse_date(clamp_as_of(end_date))
    start = _parse_date(start_date)
    limit = get_config().get("news_article_limit", DEFAULT_NEWS_LIMIT)
    reports, cap = _research_reports(_client(), ts_code, start, as_of)
    if not reports:
        raise NoMarketDataError(symbol, ts_code, _no_news_detail(ts_code, start, as_of, cap))
    entries = reports[:limit]
    hidden = len(reports) - len(entries)
    return _answer(
        f"## {_label(symbol, ts_code)} News, from {start_date} to {end_date}:",
        entries,
        hidden,
        limit,
        _cap_note(cap, "reports"),
    )


def get_tushare_global_news(
    as_of_date: str, look_back_days: int | None = None, limit: int | None = None
) -> str:
    """The market's headlines of the last few days: the macro view of an A-share run.

    The window ends on the as-of date, clamped to today, and reaches back
    ``look_back_days``; both the window and the number of headlines come from
    the engine's configuration when the caller does not give them.

    The headlines come from the local store: the interface allows 40 calls a
    day, 30 an hour and 20 a minute on this account, and the news analyst
    asks for the global news several times a run, so one window is fetched
    once and the rest of the day's runs read it from the store.

    A window that comes back at the feed's cap is answered with the headlines
    the feed kept and a note that says the window may hold more.
    """
    config = get_config()
    if look_back_days is None:
        look_back_days = config.get("global_news_lookback_days", DEFAULT_GLOBAL_LOOKBACK_DAYS)
    if limit is None:
        limit = config.get("global_news_article_limit", DEFAULT_GLOBAL_LIMIT)
    as_of = _parse_date(clamp_as_of(as_of_date))
    start = as_of - timedelta(days=look_back_days)
    rows, cap = _headlines(_client(), start, as_of)
    if not rows:
        # What was checked is the market-wide headline feed: an empty answer says
        # the feed had no headline for that window, not that the market was quiet.
        return _no_headlines(start, as_of, cap)
    entries = [_render_headline(row) for row in rows[:limit]]
    hidden = len(rows) - len(entries)
    return _answer(
        f"## Global Market News, from {start.isoformat()} to {as_of.isoformat()}:",
        entries,
        hidden,
        limit,
        _cap_note(cap, "headlines", newest=True),
    )


def _client() -> TushareClient:
    """The client the research reports and the market headlines go through.

    One client for the module, not one per call: the client paces the calls
    against the account's limit, and a client built per call paces nothing.
    It is created on first use, and the client reads the token from the
    environment when it makes the request, so a client built before the desk
    loaded the token is not stuck without one.

    The research-report feed is on the store too, and refreshes the newest
    days of its window every time: a report published during the day is in
    the answer of the run that follows it.
    """
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = TushareClient()
    return _CLIENT


def _research_reports(
    client: TushareClient, ts_code: str, start: date, as_of: date
) -> tuple[list[str], int | None]:
    """The broker research reports about the ticker, one entry per report.

    The window is asked for, because a query without one comes back at the
    interface's row cap, and the rows that come back are filtered on their own
    date again: the answer the API gives is checked, not trusted.

    The reports go through the store: what it holds is read from it, and only
    the days it does not hold are asked of the vendor. The newest days are
    fetched again every time, so a report published during the day is in the
    answer of the run that follows it, and the history is not fetched again.

    The second value is the row cap the answer came back at, or None when the
    answer was whole.
    """
    rows, cap = client.call_stored(
        "report_rc",
        {
            "ts_code": ts_code,
            "start_date": start.strftime("%Y%m%d"),
            "end_date": as_of.strftime("%Y%m%d"),
        },
        SPECS["report_rc"],
        ts_code,
        fields=REPORT_RC_FIELDS,
    )
    visible = [row for row in rows if _in_window(_report_date(row), start, as_of)]
    return [_render_report(group) for group in _group_reports(visible)], cap


def _headlines(client: TushareClient, start: date, as_of: date) -> tuple[list[dict], int | None]:
    """The market-wide headlines published in the window.

    The feed carries no ticker, so its headlines are the market's rather than
    the instrument's, and they go into the store's market directory. The feed
    answers at most ``MAJOR_NEWS_CAP`` headlines per call and keeps the newest
    ones; the client splits a window that comes back at the cap and merges the
    halves, and when the window cannot be split further it serves the rows it
    has and reports the cap it reached. So the rows that come back are the
    newest ones the feed kept, and the answer says when the window may hold
    more than they do.
    """
    rows, cap = client.call_stored(
        "major_news",
        {
            "start_date": start.strftime("%Y%m%d"),
            "end_date": as_of.strftime("%Y%m%d"),
        },
        SPECS["major_news"],
        ts_code="",
        fields=MAJOR_NEWS_FIELDS,
    )
    dated = sorted(
        ((_pub_time(row), row) for row in rows), key=lambda pair: pair[0], reverse=True
    )
    return [row for when, row in dated if _in_window(when.date(), start, as_of)], cap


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
            f"rating: {_rating(row.get('rating'))}",
            f"target price: {_target_price(row)}",
            f"eps: {_per_share(row.get('eps'))}",
            f"revenue: {_amount(row.get('op_rt'))}",
            f"operating profit: {_amount(row.get('op_pr'))}",
            f"total profit: {_amount(row.get('tp'))}",
            f"net profit: {_amount(row.get('np'))}",
        )
    )


def _render_headline(row: dict) -> str:
    """One market-wide headline: its title, its source and the day it was published."""
    title = _text(row.get("title")) or "untitled headline"
    src = _text(row.get("src")) or "unknown source"
    return f"### {title} (source: {src})\n{_pub_time(row).date().isoformat()} | market-wide headline\n\n"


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


def _no_news_detail(ts_code: str, start: date, as_of: date, cap: int | None = None) -> str:
    """Why there is no news: the research-report feed had nothing for the window.

    The feed carries broker research reports and nothing else, so what was
    checked is the broker's research reports: an empty answer says there was no
    research report, not that the instrument had no news. The interfaces this
    account cannot read -- the exchange announcements and the research-report
    library -- are a different matter, and saying "no news" would be a claim
    about them that nothing here supports.

    A feed that came back at its row cap is a third thing again: the reports it
    dropped may include ones published in the window, so the answer says the
    feed was cut off rather than claiming the window was empty.

    A feed that could not be served is a different fact again -- it raises the
    engine's "unavailable" error instead of this one.
    """
    window = f"between {start.isoformat()} and {as_of.isoformat()}"
    detail = (
        f"tushare returned no broker research report for {ts_code} {window}: the "
        f"report_rc feed carries broker research reports only, so this says nothing "
        f"about the exchange announcements (anns_d) and the research-report library "
        f"(research_report), which this account cannot read"
    )
    if cap is not None:
        detail += (
            f"; the feed came back at its cap of {cap} rows for this window, so the "
            f"reports it dropped may include ones published in the window"
        )
    return detail


def _no_headlines(start: date, as_of: date, cap: int | None) -> str:
    """The answer for a window the headline feed returned nothing for.

    A feed that answered whole says what it means: the market-wide headline
    feed had nothing in this window. A feed that came back at its cap says
    what it knows: the feed was cut off, so the rows it kept may not cover the
    window, and the number of headlines in the window is not known. An answer
    that claimed there was no news would be a claim the desk cannot support.
    """
    window = f"between {start.isoformat()} and {as_of.isoformat()}"
    if cap is None:
        return f"No market-wide headlines found {window}\n"
    return (
        f"No market-wide headline {window} among the rows the feed returned: the feed "
        f"came back at its cap of {cap} rows for this window, so the rows it kept may "
        f"not cover the window, and the number of headlines in it is not known.\n"
    )


def _cap_note(cap: int | None, noun: str, newest: bool = False) -> str:
    """The note that says the feed's row cap may have cost the answer some rows.

    The feed does not say how many rows it dropped, so the answer says what is
    known -- the cap it reached -- and says plainly that the count of the
    missing rows is not known. An answer that hid the shortfall would read as
    the whole window.

    Which end of the window the feed keeps was measured on the headline feed
    only, so the newest-rows half of the note is claimed for that feed alone.
    """
    if cap is None:
        return ""
    kept = " The feed keeps the newest rows." if newest else ""
    return (
        f"The feed came back at its cap of {cap} rows for this window, so some {noun} "
        f"in the window may be missing; the feed does not say how many it dropped."
        f"{kept}\n"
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


def _rating(value: object) -> str:
    """The broker's rating, or n/a when the broker gave none.

    Tushare writes "无" (none) in the rating column when the broker published
    no rating: it is the absence of a rating, not a rating called "none", and
    an English report that prints it raw reads as a rating.
    """
    text = _text(value)
    if not text or text == "无":
        return "n/a"
    return text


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
