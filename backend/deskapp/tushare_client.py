"""Tushare API client: requests, error mapping, rate limiting and disk cache.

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
repeat: pacing the calls so the account stays under its limit, and caching the
answers on disk. A cached entry that is empty or short of a column is treated
as a miss, so a failed fetch cannot poison the cache forever.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from tradingagents.dataflows.errors import (
    NoMarketDataError,
    VendorNotConfiguredError,
    VendorUnavailableError,
)

from .settings import ENGINE_STATE_DIR

log = logging.getLogger("deskapp.tushare_client")

TUSHARE_API = "https://api.tushare.pro"

# The desk's own cache for Tushare's answers: a directory under the engine's
# state directory, where the desk keeps what it shares with the engine, named
# the way the desk names its other caches (see AIHF_DATA_CACHE in settings.py).
TUSHARE_CACHE_DIR = ENGINE_STATE_DIR / "tushare_data_cache"

# Row caps per interface. Where the documentation and the measurement disagree,
# the smaller number wins: splitting earlier costs a few extra calls, splitting
# later silently drops rows.
ROW_CAPS = {
    "anns_d": 2000,        # doc_id=176
    "balancesheet": 100,   # the statements answer at most 100 rows per call
    "cashflow": 100,
    "daily": 6000,
    "daily_basic": 6000,   # doc_id=32
    "income": 100,
    "major_news": 800,     # measured hard cap
    "report_rc": 3000,     # doc_id=292 says 3000; 5000 was measured
}

# The API's answer when the token is missing or wrong.
INVALID_TOKEN_CODES = {-2001, 40002}
# The API's answer when the account is being throttled.
RATE_LIMIT_CODES = {40003, 40202}
# The API's answer when the account has no access to the interface -- or when
# the account has spent the interface's call quota. The two share the code and
# the server tells them apart in the message text.
PERMISSION_CODES = {40203}

# The words the server uses when the quota, not the permission, is the problem.
# The permission message ("您没有接口(news)访问权限") carries none of them.
QUOTA_WORDS = (
    "频率超限", "频次超限", "次数超限", "调用超限", "超出限制",
    "quota", "rate limit", "too many requests",
)

# The quota the server names, e.g. "40次/天" or "20 calls/minute".
QUOTA_RE = re.compile(
    r"(\d+)\s*(?:次|calls?)\s*/\s*(天|日|小时|分钟|月|day|hour|minute|month)"
)

# The period a quota is counted over, in the words the desk's messages use.
QUOTA_PERIODS = {
    "天": "day", "日": "day", "小时": "hour", "分钟": "minute", "月": "month",
}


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
    """One Tushare client: a token, a cache directory and the pace of the calls."""

    def __init__(self, token: str | None = None, cache_dir: Path | None = None,
                 min_interval: float = 0.05) -> None:
        self._token = (token or os.environ.get("TUSHARE_TOKEN") or "").strip()
        self._cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._min_interval = min_interval
        self._last_request: float | None = None

    def call(self, api_name: str, params: dict, fields: str = "") -> list[dict]:
        """POST one Tushare call; returns rows as dicts keyed by the response's field names.
        Raises NoMarketDataError / VendorUnavailableError / VendorNotConfiguredError.
        A response that does not carry every requested field is an error, not a
        row with a missing value."""
        self._reject_a_blank_symbol(params)
        rows = self._fetch(api_name, params, fields)
        return self._split_if_capped(api_name, params, fields, rows)

    # --- the request --------------------------------------------------------------------
    def _fetch(self, api_name: str, params: dict, fields: str) -> list[dict]:
        """The rows for one request: the cache first, the API second."""
        import requests

        if not self._token:
            raise VendorNotConfiguredError("TUSHARE_TOKEN is not set: the Tushare vendor cannot be used")
        cached = self._read_cache(api_name, params, fields)
        if cached is not None:
            return cached
        try:
            payload = self._post(api_name, params, fields)
        except requests.RequestException as exc:
            raise VendorUnavailableError(
                self._scrub(f"Tushare request failed for {api_name}: {exc}")
            ) from exc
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
        # Only a whole answer is worth keeping: an empty one or a truncated one
        # (at the row cap) would serve a wrong answer later.
        if rows and not _at_the_cap(api_name, len(items)):
            self._write_cache(api_name, params, fields, response_fields, items)
        return rows

    def _post(self, api_name: str, params: dict, fields: str = "") -> dict:
        """POST one request to Tushare and return the decoded answer."""
        import requests

        self._pace()
        body = {"api_name": api_name, "token": self._token, "params": params, "fields": fields}
        res = requests.post(TUSHARE_API, json=body, timeout=30)
        res.raise_for_status()
        return res.json()

    def _pace(self) -> None:
        """Keep at least ``min_interval`` seconds between two requests."""
        now = time.monotonic()
        if self._last_request is not None:
            wait = self._min_interval - (now - self._last_request)
            if wait > 0:
                time.sleep(wait)
        self._last_request = time.monotonic()

    def _scrub(self, text: str) -> str:
        """The text with the token taken out of it.

        The client never puts the token in a message itself, but the server
        echoes whatever it likes and the router logs a vendor error at
        WARNING: a message that carried the key would put it in the log.
        """
        if not self._token:
            return text
        return text.replace(self._token, "***")

    # --- the cache ---------------------------------------------------------------------
    def _cache_path(self, api_name: str, params: dict, fields: str) -> Path | None:
        """Where the answer for this request is kept, or None when caching is off."""
        if self._cache_dir is None:
            return None
        key = json.dumps({"params": params, "fields": fields}, sort_keys=True, default=str)
        digest = hashlib.md5(key.encode("utf-8"), usedforsecurity=False).hexdigest()
        return self._cache_dir / f"{api_name}-{digest}.json"

    def _read_cache(self, api_name: str, params: dict, fields: str) -> list[dict] | None:
        """The cached rows for this request, or None when the cache cannot serve it."""
        path = self._cache_path(api_name, params, fields)
        if path is None or not path.exists():
            return None
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(entry, dict):
            return None
        cached_fields = entry.get("fields")
        items = entry.get("items")
        if not isinstance(cached_fields, list) or not isinstance(items, list) or not items:
            return None
        if not _covers(cached_fields, fields):
            return None
        if any(not isinstance(item, list) or len(item) != len(cached_fields) for item in items):
            return None
        return [dict(zip(cached_fields, item)) for item in items]

    def _write_cache(self, api_name: str, params: dict, fields: str,
                     response_fields: list, items: list) -> None:
        """Keep the answer on disk, so the next call for it needs no request."""
        path = self._cache_path(api_name, params, fields)
        if path is None:
            return
        entry = {"fields": list(response_fields), "items": [list(item) for item in items]}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            # The rows are already in hand: a cache that cannot be written must
            # not cost the caller its answer.
            log.warning("Tushare cache write failed for %s: %s", api_name, exc)

    # --- the window that came back full ------------------------------------------------
    def _split_if_capped(self, api_name: str, params: dict, fields: str, rows: list[dict]) -> list[dict]:
        """A window that came back at the row cap is fetched in halves and merged.

        Splitting makes the answer independent of which end of the window the
        server keeps: every half is small enough to come back whole.
        """
        if not _at_the_cap(api_name, len(rows)):
            return rows
        halves = _split_window(params)
        if not halves:
            raise VendorUnavailableError(
                f"Tushare returned {len(rows)} rows for {api_name}, its row cap, and the "
                f"request has no date window to split: the answer would be truncated"
            )
        merged: list[dict] = []
        for half in halves:
            merged.extend(self.call(api_name, half, fields))
        return _dedupe(merged)

    def _reject_a_blank_symbol(self, params: dict) -> None:
        """A blank ts_code can only come back as no data, so it never reaches the API."""
        ts_code = params.get("ts_code")
        if ts_code is None:
            return
        if isinstance(ts_code, str) and ts_code.strip():
            return
        symbol = ts_code if isinstance(ts_code, str) else ""
        raise NoMarketDataError(symbol, symbol, "the ts_code is empty or whitespace")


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


def _covers(answer_fields: list, requested: str) -> bool:
    """Whether the answer carries every field the caller asked for."""
    return _requested_fields(requested) <= set(answer_fields)


def _at_the_cap(api_name: str, rows: int) -> bool:
    """Whether the answer is as long as the interface's row cap allows."""
    cap = ROW_CAPS.get(api_name)
    return cap is not None and rows >= cap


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
        if _quota_exceeded(msg):
            return VendorUnavailableError(
                f"Tushare says the call quota for {api_name} was exceeded (code {code}); "
                f"{_quota_name(msg)}: {msg}"
            )
        return VendorUnavailableError(
            f"Tushare says this account has no permission for {api_name} (code {code}): {msg}"
        )
    return VendorUnavailableError(f"Tushare returned code {code} for {api_name}: {msg}")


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
