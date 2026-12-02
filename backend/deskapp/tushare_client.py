"""Tushare API client: requests, error mapping, rate limiting and the local store.

Every call to Tushare goes through this module, so the engine sees one error
taxonomy instead of vendor-specific failures: a missing or rejected token is
``VendorNotConfiguredError``, a throttled or failed request is
``VendorUnavailableError``, and a blank symbol is ``NoMarketDataError``. An
answer that leaves out a column the caller asked for is a failure as well: a
row with a hole in it reads as a zero. The token never appears in a message,
not even when the server echoes it back.

A refused call carries the server's own reason. Tushare's code 40203 covers
two different failures -- the account has no permission for the interface, and
the account has spent the interface's call quota -- and the server tells them
apart in the message text. The message therefore names the quota when the
quota is what ran out: an operator who read "no permission" would go and buy
a permission the account already has.

The client also owns the two things every vendor function would otherwise
repeat: pacing the calls so the account stays under its limit, and keeping the
answers in the local store. The store holds a ticker's data in one place, so
the client asks it what it is missing and asks the vendor only for that. The
newest days of a window are fetched again every time, so that a restatement of
them reaches the store; what the store saves is the history, and a wider
window does not cost more calls. The pacing only works if the same client
serves every call, so the vendor modules hold one client each rather than
building one per call. The token is read from the environment when the
request is made rather than when the client is built, so a client that was
built before the desk loaded the token answers once the token is there.

A window that comes back at the interface's row cap is not the whole window:
the feed says nothing about the rows it dropped. The client splits such a
window once and merges the halves, and when even that cannot be split -- a
single day that comes back at the cap -- it serves the rows it has and says
that the window may hold more. A hard failure would leave the analyst with
nothing; a short answer that says it is short is usable and honest. Such an
answer confirms nothing in the store: the range it was asked for is asked for
again, because the rows it dropped may be exactly the rows that were missing.
The same goes for an answer the store had to leave a row out of, unless the
dataset says those rows can never be fetched again -- the headline feed keeps
only its newest rows, so its dropped row comes back dropped every time.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from typing import Any

from tradingagents.dataflows.errors import (
    NoMarketDataError,
    VendorNotConfiguredError,
    VendorUnavailableError,
)

from .tushare_store import DatasetSpec, TushareStore

log = logging.getLogger("deskapp.tushare_client")

TUSHARE_API = "https://api.tushare.pro"

# Row caps per interface. Where the documentation and the measurement disagree,
# the smaller number wins: splitting earlier costs a few extra calls, splitting
# later silently drops rows.
ROW_CAPS = {
    "adj_factor": 6000,    # the same 6000 as the daily bars it adjusts
    "anns_d": 2000,        # doc_id=176
    "balancesheet": 100,   # the statements answer at most 100 rows per call
    "cashflow": 100,
    "daily": 6000,
    "daily_basic": 6000,   # doc_id=32
    "income": 100,
    "major_news": 800,     # measured hard cap
    "report_rc": 3000,     # doc_id=292 says 3000; 5000 was measured
}

# How many times a window that came back at the row cap may be split. Every
# level of splitting doubles the calls, and the tightest interface allows forty
# calls a day: an unbounded split turns a window of seven days into fifteen
# calls and a quota into a wall. One level still recovers a window that was
# only a little too wide, and the answer says what the split could not get.
MAX_SPLIT_DEPTH = 1

# The seconds between two calls. Tushare's documented limit for most interfaces
# is 500 calls a minute, which is 0.12 seconds apart.
DEFAULT_MIN_INTERVAL = 0.12

# The seconds between two calls of the interfaces whose own limit is tighter.
# The headline feed allows 20 calls a minute on this account, so its calls are
# spaced three seconds apart instead.
MIN_INTERVALS = {
    "major_news": 3.0,
}

# The API's answer when the token is missing or wrong.
INVALID_TOKEN_CODES = {-2001, 40002}
# The API's answer when the account is being throttled.
RATE_LIMIT_CODES = {40003, 40202}
# The API's answer when the account has no access to the interface -- or when
# the account has spent the interface's call quota. The two share the code and
# the server tells them apart in the message text.
PERMISSION_CODES = {40203}

# The words the server uses when the permission, not the quota, is the problem:
# "您没有接口(news)访问权限". The quota message ("频率超限(40次/天)") carries none of
# them, so the marker tells the two apart even when the server rewords the rest.
PERMISSION_MARKER = "访问权限"

# The words the server uses when the quota, not the permission, is the problem.
# The permission message ("您没有接口(news)访问权限") carries none of them.
QUOTA_WORDS = (
    "频率超限", "频次超限", "次数超限", "调用超限", "超出限制", "超过限制",
    "超出配额", "quota", "rate limit", "too many requests",
)

# The quota the server names, e.g. "40次/天" or "20 calls/minute".
QUOTA_RE = re.compile(
    r"(\d+)\s*(?:次|calls?)\s*/\s*(天|日|小时|分钟|月|day|hour|minute|month)"
)

# The period a quota is counted over, in the words the desk's messages use.
QUOTA_PERIODS = {
    "天": "day", "日": "day", "小时": "hour", "分钟": "minute", "月": "month",
}

# The store the client reads and writes. One instance for the process, so every
# vendor sees the same files; it is made on first use, so a caller that wants a
# store of its own can put one there.
_STORE: TushareStore | None = None


def _store() -> TushareStore:
    """The store the client reads and writes."""
    global _STORE
    if _STORE is None:
        _STORE = TushareStore()
    return _STORE


def clamp_as_of(date_str: str | None) -> str:
    """Return date_str as YYYY-MM-DD, or today when it is None or in the future.

    A future as-of must never pull in data published after the run. A date that
    cannot be read is read as today, so the clamp can never look ahead either.
    """
    today = date.today()
    if not date_str:
        return today.isoformat()
    parsed = _parse_date(date_str)
    if parsed is None or parsed > today:
        return today.isoformat()
    return parsed.isoformat()


class TushareClient:
    """One Tushare client: a token, the pace of the calls and the local store."""

    def __init__(self, token: str | None = None,
                 min_interval: float = DEFAULT_MIN_INTERVAL) -> None:
        # A token the caller passed is pinned: it is what the caller asked for.
        # A client built without one reads the environment when it makes the
        # request, so a client built before the desk loaded the token is not
        # stuck without one. The vendor modules hold one client each -- that is
        # what makes the pacing work -- so a client that froze the token when it
        # was built would never recover.
        self._token = (token or "").strip()
        self._pinned = bool(self._token)
        self._min_interval = min_interval
        self._last_request: float | None = None

    @property
    def token(self) -> str:
        """The token this client sends: the one it was given, or the environment's."""
        if self._pinned:
            return self._token
        return (os.environ.get("TUSHARE_TOKEN") or "").strip()

    def call(self, api_name: str, params: dict, fields: str = "") -> list[dict]:
        """POST one Tushare call; returns rows as dicts keyed by the response's field names.
        Raises NoMarketDataError / VendorUnavailableError / VendorNotConfiguredError.
        A response that does not carry every requested field is an error, not a
        row with a missing value."""
        rows, _ = self.call_capped(api_name, params, fields)
        return rows

    def call_capped(self, api_name: str, params: dict, fields: str = "") -> tuple[list[dict], int | None]:
        """The rows for one call, and the row cap the answer came back at.

        The second value is None when the answer was whole, and the interface's
        row cap when it was not: the feed does not say how many rows it
        dropped, so the caller says the window may hold more rather than the
        whole answer failing.
        """
        self._reject_a_blank_symbol(params)
        rows = self._fetch(api_name, params, fields)
        return self._split_if_capped(api_name, params, fields, rows, depth=0)

    # --- the window, read from the store and filled from the vendor -------------------
    def call_stored(self, api_name: str, params: dict, spec: DatasetSpec,
                    ts_code: str, fields: str = "") -> tuple[list[dict], int | None]:
        """The rows of a window: the store's, and whatever the vendor is still missing.

        The window is the one in ``params``. The store is asked what it does not
        hold, the vendor is asked only for that, and the answer is written back:
        a ticker's data accumulates in one place, and the next call for the same
        window asks for less and less.

        The rows that come back are the store's rows for the whole window, not
        only the ones this call fetched: a window that was fetched last week
        still holds its rows.

        The second value is the row cap the answer came back at, as in
        ``call_capped``. An answer that came back at the cap may have dropped
        rows, so it confirms nothing: the range it was asked for is asked for
        again, because the rows it dropped may be the rows that were missing.
        A dataset that knows the dropped rows can never be fetched again (the
        headline feed keeps only its newest rows) says so, and keeps its range.

        The cap is also reported for a window that was read from the store and
        fetched nothing: a window holding as many rows as the interface's cap
        allows may hold more than the desk has, and that does not change
        because the rows came from the store.
        """
        start, end = _window_of(api_name, params)
        store = _store()
        gap = self.store_call(api_name, store.gap, ts_code, spec.name, start, end)
        cap: int | None = None
        if gap is not None:
            rows, cap = self.call_capped(
                api_name, {**params, "start_date": gap[0], "end_date": gap[1]}, fields
            )
            covered = gap if cap is None or spec.keep_short else None
            self.store_call(api_name, store.merge, ts_code, spec.name, rows,
                             self._name_of(store, ts_code), covered)
        rows = self.store_call(api_name, store.read, ts_code, spec.name, start, end)
        if cap is None and _at_the_cap(api_name, len(rows)):
            # The window holds as many rows as the interface's cap allows, so
            # it may hold more than the desk has.
            cap = ROW_CAPS.get(api_name)
        return rows, cap

    def store_call(self, api_name: str, call: Callable[..., Any], *args: Any) -> Any:
        """The store's answer, or the engine's "the vendor could not answer".

        The store raises when it cannot do its part -- a row it cannot place,
        a file it cannot read -- and a bare exception must not leave the
        client: the router knows the engine's error types and nothing else.

        The macro vendor reads and writes the store itself (its interfaces
        name their dates by period, not by date), and it comes through here
        so that its errors are the engine's too.
        """
        try:
            return call(*args)
        except (ValueError, OSError) as exc:
            raise VendorUnavailableError(
                f"Tushare {api_name} could not be served from the local store: {exc}"
            ) from None

    def _name_of(self, store: TushareStore, ts_code: str) -> str | None:
        """The ticker's Chinese name: the one its directory carries, or one that is fetched.

        The name is in the directory name, for the reader's benefit only, so a
        name that cannot be fetched must not stop the run: the directory is
        then the code alone, and the data is stored just the same.

        It is fetched once. The directory a ticker is first written to is
        never renamed, so a name fetched later would be thrown away: the name
        is asked for only while the ticker has no directory at all.
        """
        code = str(ts_code or "").strip()
        if not code:
            return None
        known = store.name_of(code)
        if known is not None:
            return known
        if store.dataset_dir(code).exists():
            # The directory was fixed by an earlier write, with no name in it.
            return None
        try:
            rows = self.call("stock_basic", {"ts_code": code}, fields="ts_code,name")
        except (NoMarketDataError, VendorNotConfiguredError, VendorUnavailableError) as exc:
            log.warning("Tushare could not name %s: %s", code, exc)
            return None
        for row in rows:
            name = str(row.get("name") or "").strip()
            if name:
                return name
        return None

    # --- the request --------------------------------------------------------------------
    def _fetch(self, api_name: str, params: dict, fields: str) -> list[dict]:
        """The rows for one request."""
        import requests

        if not self.token:
            raise VendorNotConfiguredError("TUSHARE_TOKEN is not set: the Tushare vendor cannot be used")
        try:
            payload = self._post(api_name, params, fields)
        except requests.RequestException as exc:
            # ``from None``: the original exception carries the request URL, and
            # a traceback that escapes the router would print it unsanitised.
            raise VendorUnavailableError(
                self._scrub(f"Tushare request failed for {api_name}: {exc}")
            ) from None
        code, msg = _code_and_msg(payload)
        if code != 0:
            raise _error_for(code, self._scrub(msg), api_name)
        response_fields, items = _read_data(payload, api_name)
        rows = _rows_from(response_fields, items, api_name)
        # A row that lost a column must not be served as a plain success: the
        # caller would read the missing value as a zero. An answer with no rows
        # is not malformed, it is empty, and stays empty.
        missing = _requested_fields(fields) - set(response_fields)
        if missing and rows:
            raise VendorUnavailableError(
                f"Tushare answered {api_name} without the requested column(s) "
                f"{', '.join(sorted(missing))}: the answer would be short"
            )
        return rows

    def _post(self, api_name: str, params: dict, fields: str = "") -> dict:
        """POST one request to Tushare and return the decoded answer."""
        import requests

        self._pace(api_name)
        body = {"api_name": api_name, "token": self.token, "params": params, "fields": fields}
        res = requests.post(TUSHARE_API, json=body, timeout=30)
        res.raise_for_status()
        return res.json()

    def _pace(self, api_name: str) -> None:
        """Keep at least the interface's minimum interval between two requests."""
        interval = MIN_INTERVALS.get(api_name, self._min_interval)
        now = time.monotonic()
        if self._last_request is not None:
            wait = interval - (now - self._last_request)
            if wait > 0:
                time.sleep(wait)
        self._last_request = time.monotonic()

    def _scrub(self, text: str) -> str:
        """The text with the token taken out of it.

        The client never puts the token in a message itself, but the server
        echoes whatever it likes and the router logs a vendor error at
        WARNING: a message that carried the key would put it in the log.
        """
        token = self.token
        if not token:
            return text
        return text.replace(token, "***")

    # --- the window that came back full ------------------------------------------------
    def _split_if_capped(self, api_name: str, params: dict, fields: str, rows: list[dict],
                         depth: int) -> tuple[list[dict], int | None]:
        """A window that came back at the row cap is fetched in halves and merged.

        Splitting makes the answer independent of which end of the window the
        server keeps: every half is small enough to come back whole. The split
        is bounded (``MAX_SPLIT_DEPTH``), because every level doubles the calls
        and the tightest interface allows forty calls a day.

        A window that cannot be split further -- a single day that comes back at
        the cap -- is served as it is: the answer says the window may hold
        more. Which end of the window the feed kept is not known for every
        interface -- the headline feed was measured keeping the newest rows --
        and the answer does not rely on it: the split is what makes the answer
        independent of it.
        """
        if not _at_the_cap(api_name, len(rows)):
            return rows, None
        cap = ROW_CAPS.get(api_name)
        halves = _split_window(params)
        if not halves or depth >= MAX_SPLIT_DEPTH:
            return rows, cap
        merged: list[dict] = []
        capped: int | None = None
        for half in halves:
            half_rows = self._fetch(api_name, half, fields)
            half_rows, half_cap = self._split_if_capped(
                api_name, half, fields, half_rows, depth + 1
            )
            merged.extend(half_rows)
            capped = _merge_caps(capped, half_cap)
        return _dedupe(merged), capped

    def _reject_a_blank_symbol(self, params: dict) -> None:
        """A blank ts_code can only come back as no data, so it never reaches the API."""
        ts_code = params.get("ts_code")
        if ts_code is None:
            return
        if isinstance(ts_code, str) and ts_code.strip():
            return
        symbol = ts_code if isinstance(ts_code, str) else ""
        raise NoMarketDataError(symbol, symbol, "the ts_code is empty or whitespace")


def _window_of(api_name: str, params: dict) -> tuple[str, str]:
    """The window a stored call is about, or an error naming what is missing.

    A window the store cannot be asked about is a caller's mistake, and it is
    caught before anything is fetched: the store would have to be asked for a
    window it does not have.
    """
    missing = [key for key in ("start_date", "end_date") if not params.get(key)]
    if missing:
        raise ValueError(
            f"Tushare {api_name} needs a window: {', '.join(missing)} is missing"
        )
    return str(params["start_date"]), str(params["end_date"])


def _parse_date(value: str) -> date | None:
    """The date in a Tushare parameter: YYYYMMDD, or YYYY-MM-DD."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _format_date(original: str, value: date) -> str:
    """A date in the spelling the request used."""
    return value.isoformat() if "-" in original else value.strftime("%Y%m%d")


def _split_window(params: dict) -> list[dict]:
    """The two halves of a date window, or [] when there is nothing to split."""
    start_raw, end_raw = params.get("start_date"), params.get("end_date")
    if not start_raw or not end_raw:
        return []
    start, end = _parse_date(start_raw), _parse_date(end_raw)
    if start is None or end is None or start >= end:
        return []
    middle = start + (end - start) // 2
    return [
        {**params, "start_date": _format_date(start_raw, start), "end_date": _format_date(end_raw, middle)},
        {**params, "start_date": _format_date(start_raw, middle + timedelta(days=1)),
         "end_date": _format_date(end_raw, end)},
    ]


def _requested_fields(fields: str) -> set[str]:
    """The field names the caller asked for."""
    return {name.strip() for name in (fields or "").split(",") if name.strip()}


def _at_the_cap(api_name: str, rows: int) -> bool:
    """Whether the answer is as long as the interface's row cap allows."""
    cap = ROW_CAPS.get(api_name)
    return cap is not None and rows >= cap


def _merge_caps(current: int | None, other: int | None) -> int | None:
    """The cap of two halves of a window: None means that half was whole.

    One half at the cap and the other whole is the ordinary busy-day shape --
    a busy day earlier in the window and a quiet day later -- so the two are
    merged without asking which of them carries the cap: the answer is short
    when either half is short.
    """
    if current is None:
        return other
    if other is None:
        return current
    return max(current, other)


def _read_data(payload: dict, api_name: str) -> tuple[list, list]:
    """The field names and the rows of an answer, or an error if it cannot be read.

    A payload that is not shaped like a Tushare answer is a failed answer, not
    a crash: it must reach the router as one of the engine's vendor errors.
    """
    data = payload.get("data")
    if data is None:
        return [], []
    if not isinstance(data, dict):
        raise _unreadable(api_name)
    fields = data.get("fields")
    items = data.get("items")
    if (fields is not None and not isinstance(fields, list)) or (
            items is not None and not isinstance(items, list)):
        raise _unreadable(api_name)
    return list(fields or []), list(items or [])


def _unreadable(api_name: str) -> VendorUnavailableError:
    """The error for an answer the client cannot make sense of."""
    return VendorUnavailableError(
        f"Tushare answered {api_name} with an unreadable payload: the answer could not be read"
    )


def _rows_from(fields: list, items: list, api_name: str) -> list[dict]:
    """The rows of an answer, one dict per item, keyed by the field names."""
    rows = []
    for item in items:
        if not isinstance(item, list) or len(item) != len(fields):
            length = len(item) if isinstance(item, list) else "not a row"
            raise VendorUnavailableError(
                f"Tushare answered {api_name} with a row of {length} values for "
                f"{len(fields)} fields: the response is malformed"
            )
        rows.append(dict(zip(fields, item)))
    return rows


def _dedupe(rows: list[dict]) -> list[dict]:
    """The rows without the repeats Tushare sometimes sends."""
    seen = set()
    unique = []
    for row in rows:
        key = json.dumps(row, sort_keys=True, ensure_ascii=False, default=str)
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return unique


def _code_and_msg(payload: dict) -> tuple[int, str]:
    """The code and the message of an answer."""
    if not isinstance(payload, dict):
        return -1, "unreadable answer"
    raw = payload.get("code")
    msg = str(payload.get("msg") or "")
    try:
        return int(raw), msg
    except (TypeError, ValueError):
        return -1, msg or f"unreadable code {raw!r}"


def _error_for(code: int, msg: str, api_name: str) -> Exception:
    """The engine's error for a refused call. The token is never part of it."""
    if code in INVALID_TOKEN_CODES:
        return VendorNotConfiguredError(
            f"Tushare rejected the token (code {code}): the API key is missing or wrong"
        )
    if code in RATE_LIMIT_CODES:
        return VendorUnavailableError(
            f"Tushare is throttling this account (code {code}); the call was not served"
        )
    if code in PERMISSION_CODES:
        # The permission marker first: it is the one the server always writes,
        # while the quota message is worded one way today and may be reworded
        # tomorrow. Neither is guessed at: a message that matches neither says
        # only that the server refused the call.
        if _permission_denied(msg):
            return VendorUnavailableError(
                f"Tushare says this account has no permission for {api_name} (code {code}): {msg}"
            )
        if _quota_exceeded(msg):
            return VendorUnavailableError(
                f"Tushare says the call quota for {api_name} was exceeded (code {code}); "
                f"{_quota_name(msg)}: {msg}"
            )
        return VendorUnavailableError(
            f"Tushare refused the call for {api_name} (code {code}): {msg}"
        )
    return VendorUnavailableError(f"Tushare returned code {code} for {api_name}: {msg}")


def _permission_denied(msg: str) -> bool:
    """Whether the server's message says the permission, not the quota, is missing."""
    return PERMISSION_MARKER in msg


def _quota_exceeded(msg: str) -> bool:
    """Whether the server's message says the quota ran out, not the permission."""
    lowered = msg.lower()
    return any(word in lowered for word in QUOTA_WORDS)


def _quota_name(msg: str) -> str:
    """The quota the server named, in the desk's words.

    The server writes the quota it is enforcing -- "40次/天", "20 calls/minute"
    -- and an operator who is told the quota but not its size cannot tell
    whether the account is over its daily cap or its per-minute one. When the
    message names no quota, that is said rather than guessed at.
    """
    match = QUOTA_RE.search(msg)
    if match is None:
        return "the server did not name the quota"
    count, period = match.group(1), match.group(2)
    return f"the quota it named is {count} calls/{QUOTA_PERIODS.get(period, period)}"
