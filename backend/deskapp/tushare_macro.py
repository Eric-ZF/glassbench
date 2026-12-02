"""China's own macro series, and the rule that says when each one was published.

An A-share run must not read America's CPI: the macro face of the analysis has
to be China's own. Tushare carries five Chinese macro series, and **none of them
says when its numbers were published** -- the fields are the period and the
value, and nothing more. FRED pins the vintage of every observation with
``realtime_start``/``realtime_end``; there is no such thing here, so the desk
carries the rule itself:

    monthly periods (cn_cpi, cn_ppi, cn_m)   visible 15 days after the period end
    quarterly periods (cn_gdp)                visible 20 days after the period end
    daily periods (shibor)                    visible 1 day after the day

The rule is an approximation -- the official calendar moves -- and it is
deliberately late: a few days late is a missing data point, a few days early is
information from the future.

An indicator China has no equivalent of is **said so**, and which kind of "no"
it is: a measure only the United States publishes, an indicator Tushare has no
interface for, an interface this account has no permission for, a series that
exists but measures something else, or a measure of another economy. An
American value is never passed off as a Chinese one.

The series are kept in the desk's store, in the market directory (they belong
to no ticker), and the store holds every period it has seen: the raw values,
with the period turned into the date the store keeps -- the **end** of the
period, because the publication lag is counted from there.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from tradingagents.dataflows.errors import VendorUnavailableError

from .tushare_client import TushareClient, clamp_as_of
from .tushare_store import TushareStore

# How long after the end of a period its figures are published. China's
# statistics are published with a lag -- the month's CPI in the middle of the
# next month, the quarter's GDP about a month after the quarter -- and
# Tushare carries no publication date at all, so the desk carries the rule
# itself. It is deliberately late: a few days late is a missing data point, a
# few days early is information from the future.
PUBLICATION_LAG_DAYS = {"month": 15, "quarter": 20, "day": 1}

# The trailing window when the caller does not give one. A year holds about
# twelve monthly periods and four quarterly ones.
DEFAULT_LOOKBACK_DAYS = 365

# How many periods the table shows. The most recent ones are what a decision is
# read off; a longer table only crowds the context.
MAX_ROWS = 40


@dataclass(frozen=True)
class MacroSeries:
    """One Chinese macro series: where it comes from, and how it is published."""

    api_name: str
    dataset: str
    period_field: str
    period_kind: str
    headline_field: str
    title: str
    unit: str
    frequency: str
    fields: str

    @property
    def lag_days(self) -> int:
        """How long after the end of a period its figures are published."""
        return PUBLICATION_LAG_DAYS[self.period_kind]


# The Chinese macro series, with the fields the probe measured (see
# ``docs/tushare-probe/probe8-output.txt``). One period is one row.
SERIES: dict[str, MacroSeries] = {
    "cn_cpi": MacroSeries(
        api_name="cn_cpi",
        dataset="cn_cpi",
        period_field="month",
        period_kind="month",
        headline_field="nt_yoy",
        title="China CPI (居民消费价格指数, national)",
        unit="% (year over year)",
        frequency="monthly",
        fields="month,nt_val,nt_yoy,nt_mom,nt_accu",
    ),
    "cn_ppi": MacroSeries(
        api_name="cn_ppi",
        dataset="cn_ppi",
        period_field="month",
        period_kind="month",
        headline_field="ppi_yoy",
        title="China PPI (工业生产者出厂价格指数)",
        unit="% (year over year)",
        frequency="monthly",
        fields="month,ppi_yoy,ppi_mom,ppi_accu",
    ),
    "cn_gdp": MacroSeries(
        api_name="cn_gdp",
        dataset="cn_gdp",
        period_field="quarter",
        period_kind="quarter",
        headline_field="gdp_yoy",
        title="China GDP (国内生产总值, at current prices)",
        unit="% (year over year)",
        frequency="quarterly",
        fields="quarter,gdp,gdp_yoy,pi,pi_yoy,si,si_yoy,ti,ti_yoy",
    ),
    "cn_m": MacroSeries(
        api_name="cn_m",
        dataset="cn_m",
        period_field="month",
        period_kind="month",
        headline_field="m2_yoy",
        title="China money supply (货币供应量, M2)",
        unit="% (year over year)",
        frequency="monthly",
        fields="month,m0,m0_yoy,m0_mom,m1,m1_yoy,m1_mom,m2,m2_yoy,m2_mom",
    ),
    "shibor": MacroSeries(
        api_name="shibor",
        dataset="shibor",
        period_field="date",
        period_kind="day",
        headline_field="on",
        title="China SHIBOR (上海银行间同业拆放利率, overnight)",
        unit="%",
        frequency="daily",
        fields="date,on,1w,2w,1m,3m,6m,9m,1y",
    ),
}

# The engine asks for the FRED aliases; these are the ones China has.
ALIASES: dict[str, str] = {
    "cpi": "cn_cpi",
    "ppi": "cn_ppi",
    "gdp": "cn_gdp",
    "m2": "cn_m",
    "money_supply": "cn_m",
    "fed_funds_rate": "shibor",
    "federal_funds_rate": "shibor",
    "fed_funds": "shibor",
}

# The indicators China has no equivalent of, and which kind of "no" each is.
# The kinds: a measure only the United States publishes, an indicator Tushare
# has no interface for, an interface this account has no permission for, a
# series that exists but measures something else, and a measure of another
# economy.
NO_CHINA_EQUIVALENT: dict[str, tuple[str, str]] = {
    "pce": (
        "a measure only the United States publishes",
        "PCE is the personal consumption expenditures price index; China publishes "
        "no equivalent, and none of Tushare's macro interfaces carries one.",
    ),
    "core_pce": (
        "a measure only the United States publishes",
        "core PCE is a United States measure; China publishes no equivalent, and "
        "none of Tushare's macro interfaces carries one.",
    ),
    "inflation_expectations": (
        "an indicator Tushare has no interface for",
        "the breakeven rate between nominal and inflation-linked bonds is not "
        "among China's macro interfaces.",
    ),
    "vix": (
        "a measure only the United States publishes",
        "the VIX is a United States volatility index; China publishes no "
        "equivalent, and none of Tushare's macro interfaces carries one.",
    ),
    "dollar_index": (
        "a measure only the United States publishes",
        "the trade-weighted dollar index is a United States measure; China "
        "publishes no equivalent in these interfaces.",
    ),
    "consumer_sentiment": (
        "a measure only the United States publishes",
        "the University of Michigan sentiment index is a United States measure; "
        "China publishes no equivalent in these interfaces.",
    ),
    "housing_starts": (
        "an indicator Tushare has no interface for",
        "Tushare publishes no housing-starts interface for China.",
    ),
    "nonfarm_payrolls": (
        "a measure only the United States publishes",
        "non-farm payrolls are a United States labour statistic; China publishes "
        "no equivalent, and none of Tushare's macro interfaces carries one.",
    ),
    "payrolls": (
        "a measure only the United States publishes",
        "non-farm payrolls are a United States labour statistic; China publishes "
        "no equivalent, and none of Tushare's macro interfaces carries one.",
    ),
    "initial_claims": (
        "a measure only the United States publishes",
        "weekly jobless claims are a United States labour statistic; China "
        "publishes no equivalent, and none of Tushare's macro interfaces carries one.",
    ),
    "unemployment": (
        "an indicator Tushare has no interface for",
        "Tushare publishes no unemployment interface for China: the request is "
        "refused as an unknown interface name.",
    ),
    "unemployment_rate": (
        "an indicator Tushare has no interface for",
        "Tushare publishes no unemployment interface for China: the request is "
        "refused as an unknown interface name.",
    ),
    "industrial_production": (
        "an indicator Tushare has no interface for",
        "Tushare publishes no industrial-production interface for China: the "
        "request is refused as an unknown interface name.",
    ),
    "retail_sales": (
        "an indicator Tushare has no interface for",
        "Tushare publishes no retail-sales interface for China: the request is "
        "refused as an unknown interface name.",
    ),
    "core_cpi": (
        "a series that exists but measures something else",
        "cn_cpi breaks the national index down by area (national, urban, rural), "
        "not into a core and a headline series; China publishes no core CPI here.",
    ),
    "real_gdp": (
        "a series that exists but measures something else",
        "cn_gdp is at current prices; these interfaces carry no real (constant "
        "price) GDP series, so the growth rate of the real economy is not served.",
    ),
    "2y_treasury": (
        "an interface this account has no permission for",
        "the China government bond yield curve is served by yc_cb, and this "
        "interface needs a separately licensed permission that this account does "
        "not have.",
    ),
    "10y_treasury": (
        "an interface this account has no permission for",
        "the China government bond yield curve is served by yc_cb, and this "
        "interface needs a separately licensed permission that this account does "
        "not have.",
    ),
    "30y_treasury": (
        "an interface this account has no permission for",
        "the China government bond yield curve is served by yc_cb, and this "
        "interface needs a separately licensed permission that this account does "
        "not have.",
    ),
    "yield_curve": (
        "an interface this account has no permission for",
        "the China government bond yield curve is served by yc_cb, and this "
        "interface needs a separately licensed permission that this account does "
        "not have.",
    ),
    "10y_2y_spread": (
        "an interface this account has no permission for",
        "the China government bond yield curve is served by yc_cb, and this "
        "interface needs a separately licensed permission that this account does "
        "not have.",
    ),
    "ecb_deposit_rate": (
        "a measure of another economy (the euro area), not China's",
        "the ECB deposit rate is a euro-area rate; China's macro interfaces carry "
        "no equivalent.",
    ),
    "ecb_main_refi_rate": (
        "a measure of another economy (the euro area), not China's",
        "the ECB main refinancing rate is a euro-area rate; China's macro "
        "interfaces carry no equivalent.",
    ),
    "euro_hicp": (
        "a measure of another economy (the euro area), not China's",
        "the euro-area HICP measures euro-area inflation; China's macro "
        "interfaces carry no equivalent.",
    ),
    "euro_core_hicp": (
        "a measure of another economy (the euro area), not China's",
        "the euro-area core HICP measures euro-area inflation; China's macro "
        "interfaces carry no equivalent.",
    ),
    "euro_real_gdp": (
        "a measure of another economy (the euro area), not China's",
        "the euro-area real GDP is a euro-area series; China's macro interfaces "
        "carry no equivalent.",
    ),
    "germany_10y": (
        "a measure of another economy (the euro area), not China's",
        "the German ten-year yield is a euro-area rate; the China government "
        "bond curve is behind a separately licensed permission this account does "
        "not have.",
    ),
    "france_10y": (
        "a measure of another economy (the euro area), not China's",
        "the French ten-year yield is a euro-area rate; the China government "
        "bond curve is behind a separately licensed permission this account does "
        "not have.",
    ),
    "eur_usd": (
        "a measure of another economy (the euro area), not China's",
        "the euro-dollar exchange rate is a currency pair, not a Chinese macro "
        "series; China's macro interfaces carry no equivalent.",
    ),
}

# The store the macro series are kept in, and the client they are fetched with.
_STORE: TushareStore | None = None
_CLIENT: TushareClient | None = None


def get_tushare_macro_data(
    indicator: str,
    as_of_date: str,
    look_back_days: int | None = None,
) -> str:
    """China's macro series for the indicator the analyst asked for.

    Args:
        indicator: The engine's macro alias ("cpi", "unemployment",
            "10y_treasury", ...).
        as_of_date: The as-of date (yyyy-mm-dd). It bounds the window and the
            publication rule: a period that had not been published by then is
            not in the answer.
        look_back_days: The trailing window; ``None`` uses a year.

    Returns:
        A markdown report in the shape the FRED vendor returns: the series
        title, units, frequency, the latest value, the change over the window
        and a table of the recent periods. An indicator China has no
        equivalent of says so, and says which kind of "no" it is.
    """
    key = _key_of(indicator)
    if key in ALIASES:
        series = SERIES[ALIASES[key]]
    elif key in NO_CHINA_EQUIVALENT:
        kind, detail = NO_CHINA_EQUIVALENT[key]
        return _no_equivalent(indicator, kind, detail)
    else:
        return _unknown_indicator(indicator)

    as_of = _parse_date(clamp_as_of(as_of_date))
    look_back = look_back_days if look_back_days is not None else DEFAULT_LOOKBACK_DAYS
    start = as_of - timedelta(days=look_back)
    rows = _published_rows(series, start, as_of)
    return _render(series, rows, start, as_of)


def _store() -> TushareStore:
    """The store the macro series are kept in."""
    global _STORE
    if _STORE is None:
        _STORE = TushareStore()
    return _STORE


def _client() -> TushareClient:
    """The client the macro calls go through.

    One client, not one per call: the client paces the calls against the
    account's limit, and a client built per call paces nothing.
    """
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = TushareClient()
    return _CLIENT


def _published_rows(series: MacroSeries, start: date, as_of: date) -> list[dict]:
    """The periods of the window that had been published by the as-of date.

    The store holds every period it has seen; the ones that were not
    published yet are not knowable on the run date, so they are not in the
    answer.
    """
    published = []
    for row in _series_rows(series, start, as_of):
        end = _parse_date(str(row.get("date") or ""))
        if end is None:
            continue
        if end + timedelta(days=series.lag_days) <= as_of:
            published.append(row)
    return published


def _series_rows(series: MacroSeries, start: date, as_of: date) -> list[dict]:
    """The rows of the window: the store's, and whatever the vendor is missing.

    The macro interfaces name their dates by period (``start_m``/``end_m`` for
    a month, ``start_q``/``end_q`` for a quarter), so the client cannot ask
    them for a window the way it asks the others: the store is read and
    written here instead, with the same rules the client uses. A truncated
    answer confirms nothing, so that range is asked for again.
    """
    store = _store()
    client = _client()
    start_text = start.strftime("%Y%m%d")
    end_text = as_of.strftime("%Y%m%d")
    gap = client.store_call(series.api_name, store.gap, "", series.dataset, start_text, end_text)
    if gap:
        rows, cap = client.call_capped(
            series.api_name, _request(series, gap[0], gap[1]), fields=series.fields
        )
        client.store_call(series.api_name, store.merge, "", series.dataset,
                          _normalised_or_error(series, rows), None,
                          gap if cap is None else None)
    return client.store_call(series.api_name, store.read, "", series.dataset, start_text, end_text)


def _request(series: MacroSeries, start: str, end: str) -> dict:
    """The request for a range of periods, in the interface's own spelling."""
    if series.period_kind == "month":
        return {"start_m": _month(start), "end_m": _month(end)}
    if series.period_kind == "quarter":
        return {"start_q": _quarter(start), "end_q": _quarter(end)}
    return {"start_date": start, "end_date": end}


def _normalised(series: MacroSeries, rows: list[dict]) -> list[dict]:
    """The rows with their period turned into the date the store keeps.

    The date is the **end** of the period: the publication lag is counted
    from there, and a date at the start of the period would put the number
    thirty days early.

    A row with no period at all is passed on as it is. The store cannot key
    it -- the key is the date -- so it leaves the row out with a warning and
    does not confirm the range, which is what an answer a row was left out
    of means. Dropping it here instead would hide the loss from the store,
    and the range would be confirmed over a row that is gone for good.
    """
    normalised = []
    for row in rows:
        period = row.get(series.period_field)
        if period is None:
            normalised.append(dict(row))
            continue
        item = dict(row)
        item["date"] = _period_end(str(period))
        normalised.append(item)
    return normalised


def _normalised_or_error(series: MacroSeries, rows: list[dict]) -> list[dict]:
    """The rows the store can hold, or the engine's "the vendor could not answer".

    A period that cannot be read -- a month of thirteen, a quarter of five --
    is a broken answer, and it must not leave the vendor as a bare exception.
    """
    try:
        return _normalised(series, rows)
    except (ValueError, TypeError) as exc:
        raise VendorUnavailableError(
            f"Tushare {series.api_name} answered with a period that cannot be read: {exc}"
        ) from None


def _period_end(period: str) -> str:
    """The last day of the period the interface names.

    ``202511`` is November 2025 and ``2025Q4`` is the fourth quarter of it;
    both end on the last day of their month. A daily period is its own end.
    """
    text = str(period).strip()
    if len(text) == 6 and text.isdigit():
        year, month = int(text[:4]), int(text[4:])
        return f"{year:04d}{month:02d}{calendar.monthrange(year, month)[1]:02d}"
    if len(text) == 6 and text[4].upper() == "Q":
        year, quarter = int(text[:4]), int(text[5])
        month = quarter * 3
        return f"{year:04d}{month:02d}{calendar.monthrange(year, month)[1]:02d}"
    return text


def _month(day: str) -> str:
    """The month a day falls in, as the monthly interfaces write it."""
    return str(day)[:6]


def _quarter(day: str) -> str:
    """The quarter a day falls in, as the quarterly interfaces write it."""
    text = str(day)
    month = int(text[4:6])
    return f"{text[:4]}Q{(month - 1) // 3 + 1}"


def _render(series: MacroSeries, rows: list[dict], start: date, as_of: date) -> str:
    """The report the analyst reads: the latest value, the change, and the table.

    Every period carries the day it was published, so a reader can judge
    whether the figure was knowable on the run date.
    """
    header = (
        f"## Tushare: {series.title} ({series.dataset})\n"
        f"- Units: {series.unit}\n"
        f"- Frequency: {series.frequency}\n"
        f"- Window: {start.isoformat()} to {as_of.isoformat()}\n"
        f"- Publication: a period's figures are published about {series.lag_days} "
        f"{'day' if series.lag_days == 1 else 'days'} after the period ends, so a period "
        f"is shown only once that date has passed\n"
    )
    points = []
    for row in rows:
        end = _parse_date(str(row.get("date") or ""))
        if end is not None:
            points.append((end, row.get(series.headline_field)))
    if not points:
        return header + (
            f"\nNo figures for {series.dataset} published on or before "
            f"{as_of.isoformat()}. The series may publish less often than the window, "
            f"or no period had been published by then.\n"
        )

    first_day, first_value = points[0]
    last_day, last_value = points[-1]
    try:
        delta = float(last_value) - float(first_value)
        base = float(first_value)
        pct = f" ({delta / base * 100:+.2f}%)" if base else ""
        summary = (
            f"\n**Latest:** {last_value} ({last_day.isoformat()}) | "
            f"**Change from {first_day.isoformat()} to {last_day.isoformat()}:** "
            f"{delta:+.2f}{pct}, from {first_value}\n"
        )
    except (TypeError, ValueError):
        summary = f"\n**Latest:** {last_value} ({last_day.isoformat()})\n"

    shown = points[-MAX_ROWS:]
    note = ""
    if len(points) > MAX_ROWS:
        note = f"\n_(showing the most recent {MAX_ROWS} of {len(points)} periods)_\n"
    table = (
        "\n| Period | Published | Value |\n| --- | --- | --- |\n"
        + "\n".join(
            f"| {day.isoformat()} | "
            f"{(day + timedelta(days=series.lag_days)).isoformat()} | {value} |"
            for day, value in shown
        )
        + "\n"
    )
    return header + summary + note + table


def _no_equivalent(indicator: str, kind: str, detail: str) -> str:
    """The answer for an indicator China has no equivalent of.

    It says which kind of "no" it is, so an operator can tell a measure
    nobody publishes from one this account simply may not read.
    """
    return (
        f"## Macro: `{indicator}` has no Chinese equivalent for this indicator\n\n"
        f"- Why: {kind} -- {detail}\n"
        f"- The Chinese macro series this vendor serves: {', '.join(sorted(ALIASES))}\n"
    )


def _unknown_indicator(indicator: str) -> str:
    """The answer for a name this vendor does not know.

    A usage hint rather than an exception: a bad argument from the model
    must not abort the run.
    """
    return (
        f"## Macro: `{indicator}` is not a macro indicator this vendor serves\n\n"
        f"Use one of: {', '.join(sorted(ALIASES))}.\n"
    )


def _key_of(indicator: str) -> str:
    """The name the tables are keyed by."""
    return str(indicator or "").strip().lower().replace(" ", "_").replace("-", "_")


def _parse_date(value: str) -> date:
    """The date in a YYYY-MM-DD (or YYYYMMDD) string."""
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(str(value).strip(), fmt).date()
        except (AttributeError, ValueError):
            continue
    raise ValueError(f"{value!r} is not a date; give it as YYYY-MM-DD")
