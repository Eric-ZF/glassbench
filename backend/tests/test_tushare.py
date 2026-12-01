"""Tushare vendor, offline: symbol normalization and the API client.

Tushare spells Shanghai ``.SH`` and Shenzhen ``.SZ``; the engine's symbols.py rewrites
``.SH`` to Yahoo's ``.SS``. The vendor keeps the Tushare spelling, so a Shanghai code
survives a round trip, and a bare six-digit code is passed through untouched because
Tushare cannot infer the exchange from it.

The client is the only place that talks to Tushare: it maps the API's error codes onto
the engine's vendor errors, paces the calls, caches the answers and splits a date
window that comes back at the row cap. Its tests use a hand-made transport instead of
the network.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import requests

from deskapp import tushare_client, tushare_symbols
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


if __name__ == "__main__":
    unittest.main()
