"""Tushare vendor, offline: symbol normalization, the API client and the market data.

Tushare spells Shanghai ``.SH`` and Shenzhen ``.SZ``; the engine's symbols.py rewrites
``.SH`` to Yahoo's ``.SS``. The vendor keeps the Tushare spelling, so a Shanghai code
survives a round trip, and a bare six-digit code is passed through untouched because
Tushare cannot infer the exchange from it.

The client is the only place that talks to Tushare: it maps the API's error codes onto
the engine's vendor errors, paces the calls, caches the answers and splits a date
window that comes back at the row cap. Its tests use a hand-made transport instead of
the network.

The market vendor adjusts prices with the factor in force on the as-of date, never with
today's factor: a dividend paid later rewrites the whole historical price series, and
using today's factor would hand the analyst a price that did not exist on the run date.
Its tests use hand-made daily bars and adjustment factors instead of the network.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import requests

from deskapp import tushare_client, tushare_indicators, tushare_market, tushare_symbols
from tradingagents.dataflows.errors import (
    NoMarketDataError,
    VendorNotConfiguredError,
    VendorUnavailableError,
)


class TushareSymbols(unittest.TestCase):
    def test_shanghai_code_keeps_the_sh_suffix(self):
        self.assertEqual(tushare_symbols.tushare_symbol("600519.sh"), "600519.SH")

    def test_shenzhen_code_keeps_the_sz_suffix(self):
        self.assertEqual(tushare_symbols.tushare_symbol("000001.sz"), "000001.SZ")

    def test_a_bare_six_digit_code_is_returned_as_typed(self):
        """Tushare cannot infer the exchange from a bare code; the caller decides."""
        self.assertEqual(tushare_symbols.tushare_symbol("600519"), "600519")

    def test_a_us_ticker_is_upper_cased_and_unchanged(self):
        self.assertEqual(tushare_symbols.tushare_symbol(" nvda "), "NVDA")


def _payload(fields, items):
    """A successful Tushare answer: the field names and the rows that go with them."""
    return {"code": 0, "msg": "ok", "data": {"fields": fields, "items": items}}


def _error(code, msg):
    """A refused Tushare answer: a code and the message the API sent with it."""
    return {"code": code, "msg": msg, "data": None}


class _Transport:
    """A stand-in for the network: records the calls and replays preset payloads."""

    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = []

    def __call__(self, api_name, params, fields=""):
        self.calls.append((api_name, dict(params), fields))
        payload = self.payloads.pop(0)
        if isinstance(payload, Exception):
            raise payload
        return payload


def _client(payloads, token="test-token", cache_dir=None):
    """A client whose transport answers with the preset payloads instead of Tushare."""
    transport = _Transport(payloads)
    client = tushare_client.TushareClient(token=token, cache_dir=cache_dir)
    client._post = transport
    return client, transport


def _dated_rows(total, first_day, per_day=20):
    """(date, index) pairs, several rows a day, over consecutive days."""
    rows = []
    day = first_day
    for index in range(total):
        rows.append((day.strftime("%Y%m%d"), index))
        if (index + 1) % per_day == 0:
            day += timedelta(days=1)
    return rows


def _capped_server(rows, cap, keep):
    """A server that answers a window with its rows, but never more than the cap.

    ``keep`` decides which end of the window survives the truncation.
    """
    calls = []

    def post(api_name, params, fields=""):
        calls.append((api_name, dict(params), fields))
        window = [row for row in rows if params["start_date"] <= row[0] <= params["end_date"]]
        if len(window) > cap:
            window = window[:cap] if keep == "oldest" else window[-cap:]
        return _payload(["pub_time", "n"], [[day, n] for day, n in window])

    return post, calls


class TushareClientCalls(unittest.TestCase):
    """The client turns a Tushare answer into rows, and a failure into a typed error."""

    def test_a_zero_code_response_becomes_rows(self):
        """Rows come back as dicts keyed by the response's own field names."""
        client, _ = _client([_payload(["ts_code", "close"], [["600519.SH", "1500.0"]])])
        self.assertEqual(client.call("daily", {"ts_code": "600519.SH"}),
                         [{"ts_code": "600519.SH", "close": "1500.0"}])

    def test_an_invalid_token_becomes_a_not_configured_error(self):
        """A rejected token is a configuration problem, and it stays out of the message."""
        client, _ = _client([_error(-2001, "token 不对")], token="dummy-key-abc123")
        with self.assertRaises(VendorNotConfiguredError) as caught:
            client.call("daily", {"ts_code": "600519.SH"})
        self.assertNotIn("dummy-key-abc123", str(caught.exception))

    def test_a_rate_limit_code_becomes_an_unavailable_error(self):
        client, _ = _client([_error(40003, "接口访问超限")])
        with self.assertRaises(VendorUnavailableError):
            client.call("daily", {"ts_code": "600519.SH"})

    def test_an_unknown_error_code_carries_the_message(self):
        client, _ = _client([_error(99999, "weird")])
        with self.assertRaises(VendorUnavailableError) as caught:
            client.call("daily", {"ts_code": "600519.SH"})
        self.assertIn("weird", str(caught.exception))

    def test_the_request_carries_the_api_name_the_token_the_params_and_the_fields(self):
        """The body is the API's contract, so its four keys are pinned here."""
        with mock.patch("requests.post") as post:
            post.return_value.json.return_value = _payload(["ts_code"], [["600519.SH"]])
            client = tushare_client.TushareClient(token="dummy-key-abc123")
            client.call("daily", {"ts_code": "600519.SH"}, fields="ts_code")
        self.assertEqual(post.call_args.kwargs["json"],
                         {"api_name": "daily", "token": "dummy-key-abc123",
                          "params": {"ts_code": "600519.SH"}, "fields": "ts_code"})
        self.assertEqual(post.call_args.kwargs["timeout"], 30)

    def test_a_transport_failure_becomes_an_unavailable_error(self):
        client, _ = _client([requests.Timeout("timed out")])
        with self.assertRaises(VendorUnavailableError):
            client.call("daily", {"ts_code": "600519.SH"})

    def test_a_response_missing_a_field_raises_rather_than_returning_a_short_row(self):
        """A row that lost a column must not print as a zero; raise instead."""
        client, _ = _client([_payload(["ts_code", "close"], [["600519.SH"]])])
        with self.assertRaises(VendorUnavailableError):
            client.call("daily", {"ts_code": "600519.SH"})

    def test_a_response_without_a_requested_column_raises(self):
        """A column the caller asked for and the server did not send is an error.

        The row would arrive with a hole in it, and the caller would read the
        missing value as a zero.
        """
        client, _ = _client([_payload(["ts_code"], [["600519.SH"]])])
        with self.assertRaises(VendorUnavailableError) as caught:
            client.call("daily", {"ts_code": "600519.SH"}, fields="ts_code,close")
        self.assertIn("close", str(caught.exception))

    def test_a_response_with_more_columns_than_asked_is_accepted(self):
        """Extra columns are not a defect: the answer carries what was asked for."""
        client, _ = _client([_payload(["ts_code", "close", "vol"], [["600519.SH", "1500.0", "100"]])])
        rows = client.call("daily", {"ts_code": "600519.SH"}, fields="ts_code,close")
        self.assertEqual(rows, [{"ts_code": "600519.SH", "close": "1500.0", "vol": "100"}])

    def test_a_payload_that_cannot_be_read_raises(self):
        """An answer that is not shaped like a Tushare answer is a vendor failure.

        It must not escape as an AttributeError: the router only knows the
        engine's three vendor errors.
        """
        client, _ = _client([{"code": 0, "msg": "ok", "data": ["not", "an", "answer"]}])
        with self.assertRaises(VendorUnavailableError):
            client.call("daily", {"ts_code": "600519.SH"})

    def test_rows_are_cached_and_a_second_call_makes_no_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            client, transport = _client([_payload(["ts_code", "close"], [["600519.SH", "1500.0"]])],
                                        cache_dir=Path(tmp))
            first = client.call("daily", {"ts_code": "600519.SH"})
            second = client.call("daily", {"ts_code": "600519.SH"})
        self.assertEqual(first, second)
        self.assertEqual(len(transport.calls), 1)

    def test_the_cache_key_separates_different_parameters(self):
        with tempfile.TemporaryDirectory() as tmp:
            client, transport = _client([_payload(["ts_code", "close"], [["600519.SH", "1500.0"]]),
                                         _payload(["ts_code", "close"], [["600519.SH", "1501.0"]])],
                                        cache_dir=Path(tmp))
            client.call("daily", {"ts_code": "600519.SH", "start_date": "20250101"})
            client.call("daily", {"ts_code": "600519.SH", "start_date": "20250102"})
        self.assertEqual(len(transport.calls), 2)

    def test_the_cache_key_separates_different_field_lists(self):
        """Same params, different field list -> two transport calls.

        The rows carry different columns, so one cache entry cannot serve both.
        The server answers with the same columns both times, so the cache key
        alone has to keep the two calls apart.
        """
        with tempfile.TemporaryDirectory() as tmp:
            client, transport = _client([_payload(["ts_code", "close"], [["600519.SH", "1500.0"]]),
                                         _payload(["ts_code", "close"], [["600519.SH", "1500.0"]])],
                                        cache_dir=Path(tmp))
            first = client.call("daily", {"ts_code": "600519.SH"}, fields="ts_code")
            second = client.call("daily", {"ts_code": "600519.SH"}, fields="ts_code,close")
            cached = list(Path(tmp).glob("daily-*.json"))
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(len(cached), 2, "one cache file per field list")
        self.assertEqual(first, [{"ts_code": "600519.SH", "close": "1500.0"}])
        self.assertEqual(second, [{"ts_code": "600519.SH", "close": "1500.0"}])

    def test_a_response_at_the_row_cap_is_fetched_in_split_windows(self):
        """A capped response is re-queried in half-windows and the rows merged.
        Splitting is independent of which end the server keeps."""
        rows = _dated_rows(1000, date(2025, 1, 1))
        window = {"start_date": rows[0][0], "end_date": rows[-1][0]}
        for keep in ("oldest", "newest"):
            with self.subTest(keep=keep):
                post, calls = _capped_server(rows, 800, keep)
                client = tushare_client.TushareClient(token="test-token")
                client._post = post
                got = client.call("major_news", dict(window))
                self.assertEqual(len(got), len(rows), "the window is fetched in full")
                self.assertEqual({row["n"] for row in got}, {n for _, n in rows})
                self.assertEqual(len(calls), 3, "the capped window and its two halves")

    def test_clamp_as_of_passes_a_past_date_through(self):
        """clamp_as_of('2025-11-25') == '2025-11-25'."""
        self.assertEqual(tushare_client.clamp_as_of("2025-11-25"), "2025-11-25")

    def test_clamp_as_of_replaces_a_future_date_with_today(self):
        """A future as-of must never pull in data published after the run."""
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        self.assertEqual(tushare_client.clamp_as_of(tomorrow), date.today().isoformat())

    def test_clamp_as_of_defaults_to_today(self):
        """clamp_as_of(None) is today's date."""
        self.assertEqual(tushare_client.clamp_as_of(None), date.today().isoformat())

    def test_a_missing_token_is_not_configured(self):
        """Without a token the vendor is not configured, and nothing is sent."""
        with mock.patch.dict(os.environ, {"TUSHARE_TOKEN": ""}):
            client, transport = _client([_payload(["ts_code"], [["600519.SH"]])], token=None)
            with self.assertRaises(VendorNotConfiguredError):
                client.call("daily", {"ts_code": "600519.SH"})
        self.assertEqual(transport.calls, [])

    def test_a_blank_symbol_is_rejected_before_the_request(self):
        """A blank ts_code can only come back as no data, so it never reaches the API."""
        client, transport = _client([_payload(["ts_code"], [["600519.SH"]])])
        with self.assertRaises(NoMarketDataError):
            client.call("daily", {"ts_code": "   "})
        self.assertEqual(transport.calls, [])

    def test_a_permission_code_says_the_account_lacks_access(self):
        client, _ = _client([_error(40203, "抱歉，您没有接口(news)访问权限")])
        with self.assertRaises(VendorUnavailableError) as caught:
            client.call("news", {"ts_code": "600519.SH"})
        self.assertIn("permission", str(caught.exception))

    def test_the_token_never_appears_in_an_error_message(self):
        """Neither an API error nor a transport failure leaks the token."""
        client, _ = _client([_error(99999, "weird")], token="dummy-key-abc123")
        with self.assertRaises(VendorUnavailableError) as caught:
            client.call("daily", {"ts_code": "600519.SH"})
        self.assertNotIn("dummy-key-abc123", str(caught.exception))

        client, _ = _client([requests.Timeout("timed out")], token="dummy-key-abc123")
        with self.assertRaises(VendorUnavailableError) as caught:
            client.call("daily", {"ts_code": "600519.SH"})
        self.assertNotIn("dummy-key-abc123", str(caught.exception))

    def test_a_server_message_that_echoes_the_token_is_scrubbed(self):
        """The token must not reach the log even when the server sends it back.

        The router logs a vendor error at WARNING, so the message is a place
        the key could escape.
        """
        client, _ = _client([_error(99999, "token dummy-key-abc123 is wrong")],
                            token="dummy-key-abc123")
        with self.assertRaises(VendorUnavailableError) as caught:
            client.call("daily", {"ts_code": "600519.SH"})
        self.assertNotIn("dummy-key-abc123", str(caught.exception))
        self.assertIn("***", str(caught.exception))

    def test_an_empty_cache_file_is_fetched_again(self):
        """An empty cache entry is a miss: a failed fetch must not poison the cache forever."""
        with tempfile.TemporaryDirectory() as tmp:
            client, transport = _client([_payload(["ts_code", "close"], [["600519.SH", "1500.0"]]),
                                         _payload(["ts_code", "close"], [["600519.SH", "1500.0"]]),
                                         _payload(["ts_code", "close"], [["600519.SH", "1500.0"]])],
                                        cache_dir=Path(tmp))
            client.call("daily", {"ts_code": "600519.SH"})
            cached = next(Path(tmp).glob("daily-*.json"))
            cached.write_text("", encoding="utf-8")
            rows = client.call("daily", {"ts_code": "600519.SH"})
            self.assertEqual(len(transport.calls), 2)
            # an entry that holds no rows is empty as well
            cached.write_text(json.dumps({"fields": ["ts_code", "close"], "items": []}),
                              encoding="utf-8")
            rows = client.call("daily", {"ts_code": "600519.SH"})
            self.assertEqual(len(transport.calls), 3)
        self.assertEqual(rows, [{"ts_code": "600519.SH", "close": "1500.0"}])

    def test_a_cached_file_missing_a_column_is_fetched_again(self):
        """A cache entry that lost a column is a miss, not an answer with a zero in it."""
        with tempfile.TemporaryDirectory() as tmp:
            client, transport = _client([_payload(["ts_code", "close"], [["600519.SH", "1500.0"]]),
                                         _payload(["ts_code", "close"], [["600519.SH", "1500.0"]])],
                                        cache_dir=Path(tmp))
            client.call("daily", {"ts_code": "600519.SH"}, fields="ts_code,close")
            cached = next(Path(tmp).glob("daily-*.json"))
            entry = json.loads(cached.read_text(encoding="utf-8"))
            entry["fields"] = ["ts_code"]
            entry["items"] = [["600519.SH"]]
            cached.write_text(json.dumps(entry), encoding="utf-8")
            rows = client.call("daily", {"ts_code": "600519.SH"}, fields="ts_code,close")
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(rows, [{"ts_code": "600519.SH", "close": "1500.0"}])

    def test_a_cached_file_with_a_short_row_is_fetched_again(self):
        """A cache entry whose row lost a value is a miss, not an answer with a hole.

        The entry still names every column the caller asked for, so only the
        row's own length can tell that it is broken.
        """
        with tempfile.TemporaryDirectory() as tmp:
            client, transport = _client([_payload(["ts_code", "close"], [["600519.SH", "1500.0"]]),
                                         _payload(["ts_code", "close"], [["600519.SH", "1500.0"]])],
                                        cache_dir=Path(tmp))
            client.call("daily", {"ts_code": "600519.SH"}, fields="ts_code,close")
            cached = next(Path(tmp).glob("daily-*.json"))
            entry = json.loads(cached.read_text(encoding="utf-8"))
            entry["items"] = [["600519.SH"]]
            cached.write_text(json.dumps(entry), encoding="utf-8")
            rows = client.call("daily", {"ts_code": "600519.SH"}, fields="ts_code,close")
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(rows, [{"ts_code": "600519.SH", "close": "1500.0"}])


# The day the vendor's clock is fixed to. A test that pins "today" cannot have
# its answer changed halfway through by a run that crosses midnight.
FIXED_TODAY = date(2024, 6, 10)


class _FixedClock(date):
    """A stand-in for the date class whose ``today`` is the day the test chose."""

    @classmethod
    def today(cls):
        return FIXED_TODAY


class _FakeMarket:
    """A stand-in for the Tushare client: canned rows per interface, recorded calls."""

    def __init__(self, daily=(), factors=()):
        self.daily = [dict(row) for row in daily]
        self.factors = [dict(row) for row in factors]
        self.calls = []

    def call(self, api_name, params, fields=""):
        self.calls.append((api_name, dict(params), fields))
        if api_name == "daily":
            return [dict(row) for row in self.daily]
        if api_name == "adj_factor":
            return [dict(row) for row in self.factors]
        raise AssertionError(f"the market vendor asked for an unexpected interface: {api_name}")


def _bar(trade_date, close, vol=1000.0):
    """One daily bar, shaped like Tushare's: prices in yuan, volume in lots."""
    close = float(close)
    return {
        "ts_code": "600519.SH",
        "trade_date": trade_date,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "vol": float(vol),
    }


def _factor(trade_date, adj_factor):
    """One adjustment factor, shaped like Tushare's."""
    return {"ts_code": "600519.SH", "trade_date": trade_date, "adj_factor": float(adj_factor)}


def _weekdays(last_day, count):
    """The weekdays up to ``last_day``, oldest first."""
    days = []
    day = last_day
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    days.reverse()
    return days


def _weekday_bars(last_day, count, close=100.0, vol=1000.0):
    """A run of daily bars on the weekdays up to ``last_day``."""
    return [_bar(day.strftime("%Y%m%d"), close, vol) for day in _weekdays(last_day, count)]


def _weekday_factors(last_day, count, factor=1.0):
    """The adjustment factors for the same weekdays."""
    return [_factor(day.strftime("%Y%m%d"), factor) for day in _weekdays(last_day, count)]


def _table(text):
    """The rows of a stock-data table: {date: {column: value}}."""
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    columns = lines[0].split(",")
    table = {}
    for line in lines[1:]:
        row = dict(zip(columns, line.split(",")))
        table[row["Date"]] = row
    return table


class TushareMarket(unittest.TestCase):
    """The market vendor prices an A-share on the basis that was known on the as-of date."""

    def _stock(self, fake, symbol="600519.SH", start="2024-06-03", end="2024-06-10"):
        """The rendered stock table, with the fake client standing in for the network."""
        with mock.patch.object(tushare_market, "_client", return_value=fake):
            return tushare_market.get_tushare_stock(symbol, start, end)

    def test_the_price_is_adjusted_with_the_factor_known_on_the_as_of_date(self):
        """A price is adjusted by the factor in force on the as-of date, not today's factor."""
        # A dividend on 2024-06-10 takes the raw price from 100 to 80 and lifts the
        # factor from 1.0 to 1.25. A later dividend, on 2024-07-01, lifts it to 1.5 --
        # but that one was not known on the as-of date.
        fake = _FakeMarket(
            daily=[_bar("20240603", 100.0), _bar("20240610", 80.0)],
            factors=[_factor("20240603", 1.0), _factor("20240610", 1.25), _factor("20240701", 1.5)],
        )
        table = _table(self._stock(fake))
        # On the as-of date the factor in force is the base, so the price is the
        # traded price: 80.0. With today's factor (1.5) it would be 66.67.
        self.assertEqual(table["2024-06-10"]["Close"], "80.0")
        # And the day before the ex-dividend date is on that same basis.
        self.assertEqual(table["2024-06-03"]["Close"], "80.0")

    def test_a_factor_published_after_the_as_of_date_is_not_used(self):
        """The as-of filter must not pick up a factor that was published later."""
        fake = _FakeMarket(
            daily=[_bar("20240603", 100.0), _bar("20240610", 80.0)],
            factors=[_factor("20240603", 1.0), _factor("20240610", 1.25), _factor("20240620", 1.5)],
        )
        table = _table(self._stock(fake))
        # The factor of 2024-06-20 is ignored: with it as the base the price would
        # be 66.67 instead of the traded 80.0.
        self.assertEqual(table["2024-06-10"]["Close"], "80.0")
        # And it is not even asked for.
        asked = [params for name, params, _ in fake.calls if name == "adj_factor"]
        self.assertEqual(asked[0]["end_date"], "20240610")

    def test_both_sides_of_an_ex_dividend_date_use_one_adjustment_basis(self):
        """A factor change between two trading days must not split the series."""
        fake = _FakeMarket(
            daily=[_bar("20240603", 100.0), _bar("20240610", 80.0)],
            factors=[_factor("20240603", 1.0), _factor("20240610", 1.25)],
        )
        table = _table(self._stock(fake))
        # The dividend took a fifth off the raw price; on one basis the series does
        # not show the drop.
        self.assertEqual(table["2024-06-03"]["Close"], "80.0")
        self.assertEqual(table["2024-06-10"]["Close"], "80.0")

    def test_an_as_of_date_in_the_future_is_clamped_to_today(self):
        """Asking for tomorrow must not fetch tomorrow's factor."""
        today = FIXED_TODAY
        tomorrow = today + timedelta(days=1)
        fake = _FakeMarket(
            daily=[_bar(today.strftime("%Y%m%d"), 100.0)],
            factors=[_factor(today.strftime("%Y%m%d"), 1.0), _factor(tomorrow.strftime("%Y%m%d"), 1.5)],
        )
        # The vendor reads "today" from the clock; the clock is pinned here, so
        # a run that crosses midnight cannot change the answer.
        with mock.patch.object(tushare_client, "date", _FixedClock):
            table = _table(self._stock(fake, start=today.isoformat(), end=tomorrow.isoformat()))
        # Tomorrow's factor is not in force today: the price is the traded one.
        self.assertEqual(table[today.isoformat()]["Close"], "100.0")
        for _, params, _ in fake.calls:
            self.assertEqual(params["end_date"], today.strftime("%Y%m%d"))

    def test_a_bar_dated_after_the_as_of_date_is_not_in_the_table(self):
        """A vendor that answers past the window must not put a later bar in the table.

        The fake client ignores the requested window, so the guard that keeps a
        later bar out of the price table is the only thing standing between the
        answer and a price the analyst could not have seen on the run date.
        """
        fake = _FakeMarket(
            daily=[_bar("20240603", 100.0), _bar("20240610", 80.0), _bar("20240620", 60.0)],
            factors=[_factor("20240603", 1.0), _factor("20240610", 1.25), _factor("20240620", 1.25)],
        )
        text = self._stock(fake)
        table = _table(text)
        # The 2024-06-20 bar is after the as-of date (2024-06-10): it is not in
        # the table, and the table says it has two records.
        self.assertNotIn("2024-06-20", table)
        self.assertEqual(sorted(table), ["2024-06-03", "2024-06-10"])
        self.assertIn("# Total records: 2", text)

    def test_a_symbol_tushare_does_not_know_has_no_rows(self):
        """Empty result -> NoMarketDataError, not an empty string."""
        fake = _FakeMarket(daily=[], factors=[])
        with self.assertRaises(NoMarketDataError):
            self._stock(fake, symbol="999999.SH")

    def test_the_volume_is_reported_in_shares(self):
        """Tushare's vol is in lots; the column the analyst reads next to Yahoo's is in shares."""
        fake = _FakeMarket(daily=[_bar("20240603", 100.0, vol=23211.21)],
                           factors=[_factor("20240603", 1.0)])
        table = _table(self._stock(fake))
        self.assertEqual(table["2024-06-03"]["Volume"], "2321121")

    def test_the_table_names_the_units_and_the_record_count(self):
        """The analyst reads the Tushare and Yahoo columns side by side: the units are said."""
        fake = _FakeMarket(daily=[_bar("20240603", 100.0)], factors=[_factor("20240603", 1.0)])
        text = self._stock(fake)
        self.assertIn("# Total records: 1", text)
        self.assertIn("shares", text)
        self.assertIn("CNY", text)

    def test_the_request_uses_the_tushare_spelling_of_the_symbol(self):
        fake = _FakeMarket(daily=[_bar("20240603", 100.0)], factors=[_factor("20240603", 1.0)])
        self._stock(fake, symbol="600519.sh")
        for _, params, _ in fake.calls:
            self.assertEqual(params["ts_code"], "600519.SH")

    def test_the_request_asks_for_the_columns_the_vendor_reads(self):
        """The field list is the request's contract, so its spelling is pinned here.

        A typo in it would only show up live, as the client turning the short
        answer into a vendor error.
        """
        fake = _FakeMarket(daily=[_bar("20240603", 100.0)], factors=[_factor("20240603", 1.0)])
        self._stock(fake)
        asked = {name: fields for name, _, fields in fake.calls}
        self.assertEqual(asked["daily"], "ts_code,trade_date,open,high,low,close,vol")
        self.assertEqual(asked["adj_factor"], "ts_code,trade_date,adj_factor")

    def test_a_frame_whose_last_row_is_far_behind_the_as_of_date_is_refused(self):
        """A stale price is believed; an empty answer becomes the engine's no-data signal."""
        fake = _FakeMarket(daily=[_bar("20240501", 100.0)], factors=[_factor("20240501", 1.0)])
        with self.assertRaises(NoMarketDataError) as caught:
            self._stock(fake, start="2024-05-01", end="2024-06-10")
        self.assertIn("stale", str(caught.exception))

    def test_the_chinese_new_year_gap_is_not_stale(self):
        """Eleven calendar days between two trading days is a holiday, not a stale frame."""
        fake = _FakeMarket(daily=[_bar("20240208", 100.0)], factors=[_factor("20240208", 1.0)])
        text = self._stock(fake, start="2024-02-08", end="2024-02-19")
        self.assertIn("2024-02-08", text)

    def test_a_frame_nineteen_days_behind_the_as_of_date_is_still_fresh(self):
        """The staleness window is twenty days, so a frame nineteen days old is fresh."""
        fake = _FakeMarket(daily=[_bar("20240522", 100.0)], factors=[_factor("20240522", 1.0)])
        text = self._stock(fake, start="2024-05-22", end="2024-06-10")
        self.assertIn("2024-05-22", text)

    def test_a_frame_twentyone_days_behind_the_as_of_date_is_refused(self):
        """Twenty-one days behind the as-of date is outside the window: the frame is stale."""
        fake = _FakeMarket(daily=[_bar("20240520", 100.0)], factors=[_factor("20240520", 1.0)])
        with self.assertRaises(NoMarketDataError) as caught:
            self._stock(fake, start="2024-05-20", end="2024-06-10")
        self.assertIn("stale", str(caught.exception))


class TushareIndicators(unittest.TestCase):
    """The indicator vendor answers in the engine's shape, on the as-of prices."""

    def _indicators(self, fake, indicator="close_10_ema", symbol="600519.SH",
                    as_of="2024-06-10", look_back=30):
        """The rendered indicator table, with the fake client standing in for the network."""
        with mock.patch.object(tushare_market, "_client", return_value=fake):
            return tushare_market.get_tushare_indicators(symbol, indicator, as_of, look_back)

    def _flat_market(self):
        """A market that never moved: 40 weekday bars of 100, all with the same factor."""
        return _FakeMarket(daily=_weekday_bars(date(2024, 6, 10), 40),
                           factors=_weekday_factors(date(2024, 6, 10), 40))

    def test_an_indicator_the_engine_does_not_use_is_refused(self):
        """The message names the same thirteen indicators the engine's own vendor names."""
        with self.assertRaises(ValueError) as caught:
            self._indicators(self._flat_market(), indicator="sma_50")
        self.assertEqual(
            str(caught.exception),
            "Indicator sma_50 is not supported. Please choose from: "
            "['close_50_sma', 'close_200_sma', 'close_10_ema', 'macd', 'macds', 'macdh', "
            "'rsi', 'boll', 'boll_ub', 'boll_lb', 'atr', 'vwma', 'mfi']",
        )

    def test_the_output_has_the_shape_the_engine_expects(self):
        """The analyst reads this answer in place of the Yahoo vendor's."""
        text = self._indicators(self._flat_market())
        self.assertIn("## close_10_ema values from 2024-05-11 to 2024-06-10:", text)
        self.assertIn("2024-06-10: 100.0", text)

    def test_a_day_the_market_was_closed_is_marked_as_such(self):
        """A calendar day with no bar is not a missing value: it is not a trading day."""
        text = self._indicators(self._flat_market())
        self.assertIn("2024-06-09: N/A: Not a trading day (weekend or holiday)", text)

    def test_the_output_carries_the_usage_guidance(self):
        """The guidance reaches the analyst only through the last paragraph of the answer."""
        text = self._indicators(self._flat_market())
        self.assertIn(tushare_indicators.INDICATOR_DESCRIPTIONS["close_10_ema"], text)

    def test_the_rsi_guidance_is_carried_over(self):
        """The 70/30 thresholds the US run reads are in the A-share run too."""
        text = self._indicators(self._flat_market(), indicator="rsi")
        self.assertIn("70/30 thresholds", text)

    def test_the_indicator_is_computed_on_the_adjusted_prices(self):
        """The series the indicator sees is the one the as-of basis produces."""
        # A flat raw price of 100 with a factor step on the as-of date: on the as-of
        # basis the earlier prices are lower, so the average cannot be 100.
        factors = _weekday_factors(date(2024, 6, 10), 40)
        factors[-1] = _factor("20240610", 1.25)
        fake = _FakeMarket(daily=_weekday_bars(date(2024, 6, 10), 40), factors=factors)
        text = self._indicators(fake)
        value = float(text.split("2024-06-10: ")[1].splitlines()[0])
        self.assertLess(value, 100.0)

    def test_an_as_of_date_in_the_future_is_clamped_to_today_on_the_indicator_path(self):
        """Asking for tomorrow must not fetch tomorrow's bar on this path either."""
        today = FIXED_TODAY
        tomorrow = today + timedelta(days=1)
        fake = _FakeMarket(
            daily=_weekday_bars(today, 40) + [_bar(tomorrow.strftime("%Y%m%d"), 60.0)],
            factors=_weekday_factors(today, 40) + [_factor(tomorrow.strftime("%Y%m%d"), 2.0)],
        )
        with mock.patch.object(tushare_client, "date", _FixedClock):
            text = self._indicators(fake, as_of=tomorrow.isoformat())
        # The window ends today, so tomorrow's bar and factor are never asked for.
        for _, params, _ in fake.calls:
            self.assertEqual(params["end_date"], today.strftime("%Y%m%d"))
        # And the answer stops at today: tomorrow is not one of its days.
        self.assertIn("## close_10_ema values from 2024-05-11 to 2024-06-10:", text)
        self.assertNotIn("2024-06-11:", text)

    def test_a_long_average_is_computed_even_for_a_short_window(self):
        """A 200-day SMA needs its own history; the window the caller asked for is not all of it."""
        fake = _FakeMarket(daily=_weekday_bars(date(2024, 6, 10), 300),
                           factors=_weekday_factors(date(2024, 6, 10), 300))
        text = self._indicators(fake, indicator="close_200_sma")
        self.assertEqual(text.split("2024-06-10: ")[1].splitlines()[0], "100.0")
        # And the request carried the history the average needs.
        asked = [params for name, params, _ in fake.calls if name == "daily"]
        start = datetime.strptime(asked[0]["start_date"], "%Y%m%d").date()
        self.assertGreaterEqual((date(2024, 6, 10) - start).days, 365)


if __name__ == "__main__":
    unittest.main()
