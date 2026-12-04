"""Tushare vendor, offline: symbol normalization, the API client and the market data.

Tushare spells Shanghai ``.SH`` and Shenzhen ``.SZ``; the engine's symbols.py rewrites
``.SH`` to Yahoo's ``.SS``. The vendor keeps the Tushare spelling, so a Shanghai code
survives a round trip, and a bare six-digit code is passed through untouched because
Tushare cannot infer the exchange from it.

The client is the only place that talks to Tushare: it maps the API's error codes onto
the engine's vendor errors, paces the calls, reads and writes the local store and
splits a date window that comes back at the row cap. Its tests use a hand-made
transport instead of the network.

The market vendor adjusts prices with the factor in force on the as-of date, never with
today's factor: a dividend paid later rewrites the whole historical price series, and
using today's factor would hand the analyst a price that did not exist on the run date.
Its tests use hand-made daily bars and adjustment factors instead of the network.

The statement vendor serves a report only once it was announced: a quarter's figures
become knowable on the announcement date, not at the period end, so every row is
filtered on the announcement date and every figure printed carries it. Its tests use
hand-made report rows instead of the network.

The news vendor serves what was published inside the window the analyst asked for, and
it groups the rows of one broker research report: Tushare answers with one row per
forecast quarter, so the rows of a month would otherwise read as dozens of reports. Its
tests use hand-made research reports and headlines instead of the network.

The wiring is what makes the engine reach those vendors at all: the implementations are
registered into the engine's VENDOR_METHODS before a run starts, and the ``tushare_cn``
variant routes the run's tools to them. A run without the variant keeps the US vendors.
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
from fastapi import HTTPException
import pandas as pd

from deskapp import (
    backtest,
    simulate,
    tushare_client,
    tushare_indicators,
    tushare_market,
    tushare_news,
    tushare_statements,
    tushare_store,
    tushare_symbols,
)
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

    def test_the_yahoo_shanghai_spelling_becomes_the_tushare_one(self):
        """.SS is Yahoo's spelling of a Shanghai listing; Tushare spells it .SH.

        The two name one instrument, so they must not reach two different
        vendors: the prices of the two paths are not the same numbers.
        """
        self.assertEqual(tushare_symbols.tushare_symbol("600519.SS"), "600519.SH")
        self.assertEqual(tushare_symbols.tushare_symbol("600519.ss"), "600519.SH")

    def test_a_blank_symbol_is_returned_unchanged(self):
        """The blank is the client's to refuse: it turns it into the engine's "no data".

        The symbol module must not raise or invent a code for it.
        """
        self.assertEqual(tushare_symbols.tushare_symbol("   "), "   ")
        self.assertEqual(tushare_symbols.tushare_symbol(""), "")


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


def _client(payloads, token="test-token"):
    """A client whose transport answers with the preset payloads instead of Tushare."""
    transport = _Transport(payloads)
    client = tushare_client.TushareClient(token=token)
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


def _capped_halves_server(cap, early_rows, late_rows):
    """A server whose window comes back at the cap and whose halves may or may not.

    The feed keeps the newest rows of a window that is too long, so a window of
    more than ``cap`` rows comes back as exactly ``cap`` rows. The rows are
    dated in the earlier and the later half of the window, so one half can be
    long -- and come back at the cap -- while the other is short and comes back
    whole. That is the busy-day shape: a busy day earlier in the window and a
    quiet day later.
    """
    rows = [("20250102", n) for n in range(early_rows)]
    rows += [("20250107", n) for n in range(early_rows, early_rows + late_rows)]
    calls = []

    def post(api_name, params, fields=""):
        calls.append((api_name, dict(params), fields))
        window = [row for row in rows if params["start_date"] <= row[0] <= params["end_date"]]
        if len(window) > cap:
            window = window[-cap:]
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

    def test_a_window_that_cannot_be_split_is_answered_with_the_cap_reported(self):
        """One busy day exceeds the feed's cap on its own, so there is nothing to split.

        The rows the feed kept are the newest ones, and the answer says the
        window may hold more. Refusing it instead would leave the analyst with
        nothing on a day the feed is busiest.
        """
        rows = _dated_rows(1000, date(2025, 1, 1), per_day=1000)
        post, calls = _capped_server(rows, 800, "newest")
        client = tushare_client.TushareClient(token="test-token")
        client._post = post
        got, cap = client.call_capped("major_news", {"start_date": "20250101", "end_date": "20250101"})
        self.assertEqual(len(got), 800, "the rows the feed kept are served")
        self.assertEqual(cap, 800, "the answer says the feed came back at its cap")
        self.assertEqual(len(calls), 1, "a window that cannot be split is not split")

    def test_a_capped_window_is_split_only_once(self):
        """The split is bounded: every level doubles the calls, and the quota is small.

        A window whose halves are themselves at the cap costs three calls, not
        fifteen: the answer is the newest rows of each half, and it says the
        window may hold more.
        """
        rows = _dated_rows(8000, date(2025, 1, 1), per_day=1000)
        post, calls = _capped_server(rows, 800, "newest")
        client = tushare_client.TushareClient(token="test-token")
        client._post = post
        got, cap = client.call_capped("major_news", {"start_date": "20250101", "end_date": "20250108"})
        self.assertEqual(len(calls), 3, "the window and its two halves, and no deeper split")
        self.assertEqual(cap, 800, "the answer says the feed came back at its cap")
        self.assertEqual(len(got), 1600, "the newest rows of each half")

    def test_a_whole_window_reports_no_cap(self):
        """An answer that is whole must not claim that rows may be missing."""
        rows = _dated_rows(100, date(2025, 1, 1))
        post, calls = _capped_server(rows, 800, "newest")
        client = tushare_client.TushareClient(token="test-token")
        client._post = post
        got, cap = client.call_capped("major_news", {"start_date": "20250101", "end_date": "20250105"})
        self.assertEqual(len(got), 100)
        self.assertIsNone(cap, "the answer was whole")

    def test_the_two_halves_merge_whether_one_of_them_is_capped_or_not(self):
        """A busy day earlier in the window and a quiet day later must not raise.

        The two halves of a split window can each be whole or each come back at
        the cap, and the answer has to come back in all four cases. Comparing a
        cap with "no cap" used to raise a TypeError, and that is neither of the
        engine's vendor errors: the router caught it generically and rendered a
        Python message where the data-unavailable sentinel belonged.
        """
        for early, late, expected_rows, expected_cap in (
            (400, 401, 801, None),     # neither half at the cap
            (1200, 400, 1200, 800),    # the earlier half at the cap
            (400, 1200, 1200, 800),    # the later half at the cap
            (1200, 1200, 1600, 800),   # both halves at the cap
        ):
            with self.subTest(early=early, late=late):
                post, calls = _capped_halves_server(800, early, late)
                client = tushare_client.TushareClient(token="test-token")
                client._post = post
                got, cap = client.call_capped(
                    "major_news", {"start_date": "20250101", "end_date": "20250108"}
                )
                self.assertEqual(len(got), expected_rows, "the answer came back")
                self.assertEqual(cap, expected_cap, "the answer says whether it is short")
                self.assertEqual(len(calls), 3, "the window and its two halves")

    def test_the_adjustment_factors_have_a_row_cap(self):
        """Without a cap a long factor window would be truncated silently."""
        self.assertEqual(tushare_client.ROW_CAPS["adj_factor"], 6000)
        self.assertTrue(tushare_client._at_the_cap("adj_factor", 6000))

    def test_a_refusal_the_client_cannot_classify_says_only_that_the_server_refused_it(self):
        """40203 covers two failures; a message that says neither is neither.

        The client must not assert a permission problem it cannot support: an
        operator who read "no permission" would go and buy a permission the
        account may well have.
        """
        client, _ = _client([_error(40203, "抱歉，此接口当前不可用")])
        with self.assertRaises(VendorUnavailableError) as caught:
            client.call("major_news", {"start_date": "20251101", "end_date": "20251130"})
        message = str(caught.exception)
        self.assertIn("refused the call", message)
        self.assertIn("40203", message)
        self.assertNotIn("permission", message.lower())
        self.assertNotIn("quota", message.lower())

    def test_the_other_spellings_of_the_quota_message_are_read_as_the_quota(self):
        """The server words a spent quota in more than one way."""
        for server_text in ("抱歉，您访问接口(major_news)超出配额(40次/天)",
                            "抱歉，您访问接口(major_news)超过限制(40次/天)"):
            with self.subTest(text=server_text):
                client, _ = _client([_error(40203, server_text)])
                with self.assertRaises(VendorUnavailableError) as caught:
                    client.call("major_news", {"start_date": "20251101", "end_date": "20251130"})
                message = str(caught.exception)
                self.assertIn("quota", message.lower())
                self.assertNotIn("permission", message.lower())

    def test_the_transport_failure_does_not_keep_the_original_exception(self):
        """A traceback that escapes the router must not print the request URL."""
        client, _ = _client([requests.Timeout("timed out")])
        with self.assertRaises(VendorUnavailableError) as caught:
            client.call("daily", {"ts_code": "600519.SH"})
        self.assertIsNone(caught.exception.__cause__)

    def test_the_pacing_survives_across_calls(self):
        """Two calls through one client are spaced: the client keeps the last request.

        A client built per call would pace nothing, which is why the vendor
        modules hold one client each.
        """
        with mock.patch("requests.post") as post:
            post.return_value.json.return_value = _payload(["ts_code"], [["600519.SH"]])
            client = tushare_client.TushareClient(token="test-token")
            with mock.patch.object(tushare_client.time, "sleep") as sleep:
                client.call("daily", {"ts_code": "600519.SH"})
                client.call("daily", {"ts_code": "600519.SH"})
        self.assertEqual(sleep.call_count, 1, "the second call waited for the first")
        self.assertAlmostEqual(sleep.call_args.args[0], 0.12, places=2,
                               msg="Tushare allows 500 calls a minute")

    def test_the_headline_feed_is_paced_at_its_own_rate(self):
        """The headline feed allows 20 calls a minute; its calls are spaced wider."""
        with mock.patch("requests.post") as post:
            post.return_value.json.return_value = _payload(["title"], [["a headline"]])
            client = tushare_client.TushareClient(token="test-token")
            with mock.patch.object(tushare_client.time, "sleep") as sleep:
                client.call("major_news", {"start_date": "20251101", "end_date": "20251130"})
                client.call("major_news", {"start_date": "20251101", "end_date": "20251130"})
        self.assertAlmostEqual(sleep.call_args.args[0], 3.0, places=1)

    def test_clamp_as_of_passes_a_past_date_through(self):
        """clamp_as_of('2025-11-25') == '2025-11-25'."""
        self.assertEqual(tushare_client.clamp_as_of("2025-11-25"), "2025-11-25")

    def test_clamp_as_of_replaces_a_future_date_with_today(self):
        """A future as-of must never pull in data published after the run."""
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        self.assertEqual(tushare_client.clamp_as_of(tomorrow), date.today().isoformat())

    def test_clamp_as_of_defaults_to_today(self):
        """clamp_as_of(None) is today's date.

        Both sides read the same day: the vendor's clock is pinned here, so a run
        that crosses midnight cannot make the answer change halfway through.
        """
        with mock.patch.object(tushare_client, "date", _FixedClock):
            self.assertEqual(tushare_client.clamp_as_of(None), FIXED_TODAY.isoformat())

    def test_a_missing_token_is_not_configured(self):
        """Without a token the vendor is not configured, and nothing is sent."""
        with mock.patch.dict(os.environ, {"TUSHARE_TOKEN": ""}):
            client, transport = _client([_payload(["ts_code"], [["600519.SH"]])], token=None)
            with self.assertRaises(VendorNotConfiguredError):
                client.call("daily", {"ts_code": "600519.SH"})
        self.assertEqual(transport.calls, [])

    def test_a_client_built_before_the_token_appears_answers_afterwards(self):
        """A client held by a vendor module must not be stuck without a token.

        The modules hold one client each -- that is what makes the pacing work
        -- so a client built before the desk loaded the token would never
        answer, while a client built per call would have recovered. The client
        reads the environment when it makes the request, so the token that
        appeared is the one that is sent.
        """
        with mock.patch.dict(os.environ, {"TUSHARE_TOKEN": ""}):
            client = tushare_client.TushareClient()
            with self.assertRaises(VendorNotConfiguredError):
                client.call("daily", {"ts_code": "600519.SH"})
        with mock.patch.dict(os.environ, {"TUSHARE_TOKEN": "token-that-arrived"}), \
                mock.patch.object(tushare_client.time, "sleep"):
            with mock.patch("requests.post") as post:
                post.return_value.json.return_value = _payload(["ts_code"], [["600519.SH"]])
                rows = client.call("daily", {"ts_code": "600519.SH"})
            self.assertEqual(post.call_args.kwargs["json"]["token"], "token-that-arrived")
        self.assertEqual(rows, [{"ts_code": "600519.SH"}])

    def test_a_client_notices_a_token_that_changed(self):
        """A token that was replaced is the one that is sent."""
        client = tushare_client.TushareClient()
        for token in ("first-token", "second-token"):
            with self.subTest(token=token):
                with mock.patch.dict(os.environ, {"TUSHARE_TOKEN": token}), \
                        mock.patch.object(tushare_client.time, "sleep"):
                    with mock.patch("requests.post") as post:
                        post.return_value.json.return_value = _payload(["ts_code"], [["600519.SH"]])
                        client.call("daily", {"ts_code": "600519.SH"})
                    self.assertEqual(post.call_args.kwargs["json"]["token"], token)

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

    def test_a_quota_message_says_the_quota_and_not_a_missing_permission(self):
        """40203 covers two failures; the message must not blame a permission.

        The server tells them apart in the message text -- the quota case reads
        "频率超限(40次/天)". A message that said "no permission" would send an
        operator off to buy a permission the account already has.
        """
        for server_text, named in (
            ("抱歉，您访问接口(major_news)频率超限(40次/天)", "40 calls/day"),
            ("抱歉，您访问接口(major_news)频率超限(30次/小时)", "30 calls/hour"),
            ("抱歉，您访问接口(major_news)频率超限(20次/分钟)", "20 calls/minute"),
        ):
            with self.subTest(quota=named):
                client, _ = _client([_error(40203, server_text)])
                with self.assertRaises(VendorUnavailableError) as caught:
                    client.call("major_news", {"start_date": "20251101", "end_date": "20251130"})
                message = str(caught.exception)
                self.assertIn("quota", message.lower())
                self.assertIn(named, message)
                self.assertNotIn("permission", message.lower())

    def test_a_quota_error_is_still_a_vendor_failure(self):
        """The error type does not change: both cases are "the vendor could not answer".

        The engine's handling of a spent quota and a missing permission is the
        same -- the data is reported unavailable -- so only the message changes.
        """
        client, _ = _client([_error(40203, "抱歉，您访问接口(major_news)频率超限(40次/天)")])
        with self.assertRaises(VendorUnavailableError):
            client.call("major_news", {"start_date": "20251101", "end_date": "20251130"})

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


class _ByInterface:
    """A stand-in for the network: every interface answers with its own payloads.

    The payloads of an interface are used in order and the last one answers
    every call after it, so a test does not have to know how many calls the
    client will make, nor in which order it will make them.
    """

    def __init__(self, answers):
        self.answers = {name: list(payloads) for name, payloads in answers.items()}
        self.calls = []

    def __call__(self, api_name, params, fields=""):
        self.calls.append((api_name, dict(params), fields))
        payloads = self.answers.get(api_name)
        if not payloads:
            raise AssertionError(f"the client asked for an unexpected interface: {api_name}")
        payload = payloads.pop(0)
        if not payloads:
            payloads.append(payload)
        return payload

    def asked(self, api_name):
        """The params the client asked this interface for, in order."""
        return [params for name, params, _ in self.calls if name == api_name]


def _headlines(count, day):
    """Headlines published on one day, each with its own title."""
    return [{"title": f"头条{n}", "src": "凤凰财经", "pub_time": f"{day} 09:00:00"}
            for n in range(count)]


def _headline_payload(count, day):
    """A Tushare answer carrying a day of headlines."""
    return _payload(["title", "src", "pub_time"],
                    [[row["title"], row["src"], row["pub_time"]] for row in _headlines(count, day)])


def _daily_payload(count, days=31):
    """A Tushare answer with bars spread over the days of a January window."""
    items = [[f"202401{(n % days) + 1:02d}", f"{n}.00"] for n in range(count)]
    return _payload(["trade_date", "close"], items)


class TushareStoredCalls(unittest.TestCase):
    """The client reads the store first and asks the vendor only for what it is missing."""

    CODE = "600519.SH"
    NAME = "贵州茅台"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = tushare_store.TushareStore(root=self.root)
        patcher = mock.patch.object(tushare_client, "_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _client(self, answers, token="test-token"):
        """A client whose transport answers per interface instead of going to Tushare."""
        transport = _ByInterface(answers)
        client = tushare_client.TushareClient(token=token)
        client._post = transport
        return client, transport

    def _window(self, start, end):
        """The window of a daily call."""
        return {"ts_code": self.CODE, "start_date": start, "end_date": end}

    def _daily(self, client, window):
        """The rows of a stored daily call, and the cap the answer came back at."""
        return client.call_stored("daily", window, tushare_store.SPECS["daily"], self.CODE)

    def test_the_window_is_fetched_once_and_the_next_call_asks_only_for_the_tail(self):
        """A window the store holds is not fetched again: only its newest days are.

        The number of calls must not grow with the width of the window: a run
        that asks for a year of bars and a run that asks for a week of them
        must cost the same the second time.
        """
        client, transport = self._client({
            "daily": [_payload(["trade_date", "close"], [["20240102", "10.00"]]),
                      _payload(["trade_date", "close"], [["20240130", "11.00"]])],
            "stock_basic": [_payload(["ts_code", "name"], [[self.CODE, self.NAME]])],
        })
        window = self._window("20240101", "20240131")

        first, first_cap = self._daily(client, window)
        second, second_cap = self._daily(client, window)

        self.assertIsNone(first_cap)
        self.assertIsNone(second_cap)
        asked = transport.asked("daily")
        self.assertEqual(len(asked), 2, "one call per window")
        self.assertEqual((asked[0]["start_date"], asked[0]["end_date"]),
                         ("20240101", "20240131"), "the whole window the first time")
        self.assertEqual((asked[1]["start_date"], asked[1]["end_date"]),
                         ("20240127", "20240131"), "the tail of it the second time")
        # And the rows of the first call are still in the answer.
        self.assertEqual([row["trade_date"] for row in first], ["20240102"])
        self.assertEqual([row["trade_date"] for row in second], ["20240102", "20240130"])

    def test_the_part_the_store_holds_is_not_asked_for_again(self):
        """The request carries the gap, not the window the caller asked for."""
        self.store.merge(self.CODE, "daily", [_bar("20240105", "10.00")],
                         covered=("20240101", "20240110"))
        client, transport = self._client({
            "daily": [_payload(["trade_date", "close"], [["20240112", "10.00"]])],
            "stock_basic": [_payload(["ts_code", "name"], [[self.CODE, self.NAME]])],
        })

        self._daily(client, self._window("20240101", "20240120"))

        asked = transport.asked("daily")
        self.assertEqual(len(asked), 1)
        self.assertEqual((asked[0]["start_date"], asked[0]["end_date"]),
                         ("20240111", "20240120"), "the days the store does not hold")

    def test_the_answer_holds_the_rows_of_the_whole_window(self):
        """The rows that come back are the window's rows, not only the fetched ones."""
        client, transport = self._client({
            "daily": [_payload(["trade_date", "close"], [["20240102", "10.00"]]),
                      _payload(["trade_date", "close"], [["20240112", "11.00"]])],
            "stock_basic": [_payload(["ts_code", "name"], [[self.CODE, self.NAME]])],
        })

        first, _ = self._daily(client, self._window("20240101", "20240110"))
        second, _ = self._daily(client, self._window("20240101", "20240120"))

        self.assertEqual([row["trade_date"] for row in first], ["20240102"])
        self.assertEqual([row["trade_date"] for row in second], ["20240102", "20240112"],
                         "the rows of the earlier window are in the answer too")

    def test_a_whole_answer_confirms_the_range_it_was_asked_for(self):
        """The store knows the range it holds whole, so it will not ask for it again."""
        client, _ = self._client({
            "daily": [_payload(["trade_date", "close"], [["20240102", "10.00"]])],
            "stock_basic": [_payload(["ts_code", "name"], [[self.CODE, self.NAME]])],
        })

        self._daily(client, self._window("20240101", "20240131"))

        self.assertEqual(self.store.covered(self.CODE, "daily"), [("20240101", "20240131")])

    def test_an_answer_that_came_back_at_the_cap_confirms_nothing(self):
        """A short answer may have dropped rows, so its range is asked for again.

        A window that came back at the feed's row cap is not the whole window:
        the rows it dropped may be exactly the rows that were missing. The
        range therefore stays unconfirmed, and the next call asks for the
        whole window instead of only its tail.
        """
        client, transport = self._client({
            "daily": [_daily_payload(6000)],
            "stock_basic": [_payload(["ts_code", "name"], [[self.CODE, self.NAME]])],
        })
        window = self._window("20240101", "20240131")

        _, first_cap = self._daily(client, window)
        self._daily(client, window)

        self.assertEqual(first_cap, 6000, "the answer says it is short")
        self.assertEqual(self.store.covered(self.CODE, "daily"), [],
                         "a short answer confirms nothing")
        windows = [params for params in transport.asked("daily")
                   if (params["start_date"], params["end_date"]) == ("20240101", "20240131")]
        self.assertEqual(len(windows), 2, "the window was asked for twice")
        self.assertEqual(windows[1]["start_date"], "20240101",
                         "the whole window is asked again, not only its tail")

    def test_a_malformed_headline_does_not_kill_the_run(self):
        """A headline the store cannot tell apart is left out; the rest stands.

        A vendor that sends a row with no title must not take the whole
        answer with it: the rows around it are good, and they are stored.
        """
        payload = _payload(["title", "src", "pub_time"], [
            ["头条一", "凤凰财经", "2024-01-02 09:00:00"],
            ["", "凤凰财经", "2024-01-02 09:00:00"],
            ["头条二", "凤凰财经", "2024-01-03 09:00:00"],
        ])
        client, transport = self._client({"major_news": [payload]})

        rows, cap = client.call_stored("major_news", {"start_date": "20240101", "end_date": "20240131"},
                                       tushare_store.SPECS["major_news"], "")

        self.assertEqual(len(rows), 2, "the headlines that could be told apart are stored")
        self.assertIsNone(cap)
        self.assertEqual(self.store.covered("", "major_news"), [("20240101", "20240131")])

    def test_a_headline_whose_day_cannot_be_read_is_a_vendor_failure(self):
        """A row the store cannot place is the engine's error type, not a bare one.

        The date is the column the whole dataset is organised by, so an
        answer that carries a day nobody can read is refused -- and the
        refusal must reach the router as the engine's "the vendor could not
        answer", not as a Python error.
        """
        payload = _payload(["title", "src", "pub_time"], [
            ["头条一", "凤凰财经", "not a time"],
        ])
        client, transport = self._client({"major_news": [payload]})

        with self.assertRaises(VendorUnavailableError):
            client.call_stored("major_news", {"start_date": "20240101", "end_date": "20240131"},
                               tushare_store.SPECS["major_news"], "")

    def test_a_store_file_that_cannot_be_read_is_a_vendor_failure(self):
        """A file the store cannot open is the engine's error type, not a bare one.

        The store refuses to answer with an empty dataset when a file cannot
        be read -- the rows in it are still there -- so the refusal reaches
        the router as the engine's "the vendor could not answer".
        """
        client, transport = self._client({
            "daily": [_payload(["trade_date", "close"], [["20240102", "10.00"]])],
            "stock_basic": [_payload(["ts_code", "name"], [[self.CODE, self.NAME]])],
        })
        real_open = Path.open

        def refuse(this, *args, **kwargs):
            # What happens when another process holds the file open.
            if this.name.endswith(".csv"):
                raise PermissionError("held open")
            return real_open(this, *args, **kwargs)

        with mock.patch.object(Path, "open", refuse):
            with self.assertRaises(VendorUnavailableError):
                self._daily(client, self._window("20240101", "20240110"))

    def test_an_answer_a_row_was_left_out_of_does_not_confirm_the_range(self):
        """A row the store could not place makes the answer short: the range is asked again.

        The store holds no row for the window, so it must not claim to hold
        the window: a range confirmed by an answer that lost a row is never
        fetched again, and the rows that were lost are lost for good.
        """
        payload = _payload(["trade_date", "close"], [["", "10.00"], ["", "11.00"]])
        client, transport = self._client({
            "daily": [payload],
            "stock_basic": [_payload(["ts_code", "name"], [[self.CODE, self.NAME]])],
        })
        window = self._window("20240101", "20240110")

        rows, cap = self._daily(client, window)

        self.assertEqual(rows, [], "no row could be placed")
        self.assertIsNone(cap)
        self.assertEqual(self.store.covered(self.CODE, "daily"), [],
                         "an answer a row was left out of is not a whole answer")
        # And the range is asked for again.
        self._daily(client, window)
        asked = [params for params in transport.asked("daily")
                 if (params["start_date"], params["end_date"]) == ("20240101", "20240110")]
        self.assertEqual(len(asked), 2, "the range was asked for again")

    def test_a_call_without_a_token_is_not_configured(self):
        """The vendor's own errors are not the store's: a missing token stays a missing token.

        ``VendorNotConfiguredError`` is a ``ValueError``, so a wrapper around
        the vendor call would turn "the token is not set" into "the vendor
        could not answer" -- and the router would skip the next vendor,
        calling a configuration problem a data problem.
        """
        transport = _Transport([_payload(["trade_date"], [])])
        client = tushare_client.TushareClient()
        client._post = transport

        with mock.patch.dict(os.environ, {"TUSHARE_TOKEN": ""}):
            with self.assertRaises(VendorNotConfiguredError):
                client.call_stored("daily", self._window("20240101", "20240110"),
                                   tushare_store.SPECS["daily"], self.CODE)

        self.assertEqual(transport.calls, [], "nothing was requested")

    def test_the_headline_window_is_fetched_once_and_read_from_the_store_afterwards(self):
        """The headline feed allows 40 calls a day: the second run must not spend one.

        The feed keeps only its newest rows, so the old end of the window can
        never be fetched again: asking for it again is a wasted call. The
        store holds the window, and the same window is read from it.
        """
        client, transport = self._client({
            "major_news": [_headline_payload(5, "2024-01-02")],
        })
        window = {"start_date": "20240101", "end_date": "20240131"}

        first, first_cap = client.call_stored("major_news", window,
                                              tushare_store.SPECS["major_news"], "")
        second, second_cap = client.call_stored("major_news", window,
                                                tushare_store.SPECS["major_news"], "")
        third, third_cap = client.call_stored("major_news", window,
                                              tushare_store.SPECS["major_news"], "")

        self.assertEqual(len(transport.asked("major_news")), 1, "the window was fetched once")
        self.assertEqual([len(first), len(second), len(third)], [5, 5, 5])
        self.assertEqual([first_cap, second_cap, third_cap], [None, None, None])

    def test_a_capped_headline_window_is_not_asked_for_again(self):
        """A short answer from the headline feed keeps its range: asking cannot help.

        The feed dropped rows it will never serve again, so the range it was
        asked for is confirmed: it is not fetched a second time.
        """
        client, transport = self._client({
            "major_news": [_headline_payload(800, "2024-01-02")],
        })
        window = {"start_date": "20240101", "end_date": "20240131"}

        first, first_cap = client.call_stored("major_news", window,
                                              tushare_store.SPECS["major_news"], "")
        second, second_cap = client.call_stored("major_news", window,
                                                tushare_store.SPECS["major_news"], "")

        self.assertEqual(len(transport.asked("major_news")), 3, "the window and its two halves")
        self.assertEqual(first_cap, 800)
        self.assertEqual(len(first), 800)
        self.assertEqual(second_cap, 800, "the answer still says the window may hold more")
        self.assertEqual(len(second), 800)
        self.assertEqual(self.store.covered("", "major_news"), [("20240101", "20240131")],
                         "the range is kept: the rows it dropped can never be fetched")

    def test_a_row_the_store_holds_from_later_is_not_in_the_answer(self):
        """The store holds rows from after the window; the answer is the window's rows.

        The store accumulates what was ever fetched, so it holds rows from
        after the as-of date; the answer must not carry them.
        """
        self.store.merge(self.CODE, "daily", [_bar("20240201", "10.00")],
                         covered=("20240201", "20240201"))
        client, _ = self._client({
            "daily": [_payload(["trade_date", "close"], [["20240102", "10.00"]])],
            "stock_basic": [_payload(["ts_code", "name"], [[self.CODE, self.NAME]])],
        })

        rows, _ = self._daily(client, self._window("20240101", "20240110"))

        self.assertEqual([row["trade_date"] for row in rows], ["20240102"])

    def test_the_window_keeps_the_spelling_the_caller_used(self):
        """A window given as YYYY-MM-DD is asked for the same way, gap included."""
        client, transport = self._client({
            "daily": [_payload(["trade_date", "close"], [["20240102", "10.00"]])],
            "stock_basic": [_payload(["ts_code", "name"], [[self.CODE, self.NAME]])],
        })
        window = self._window("2024-01-01", "2024-01-31")

        self._daily(client, window)
        self._daily(client, window)

        asked = transport.asked("daily")
        self.assertEqual((asked[0]["start_date"], asked[0]["end_date"]),
                         ("2024-01-01", "2024-01-31"))
        self.assertEqual((asked[1]["start_date"], asked[1]["end_date"]),
                         ("2024-01-27", "2024-01-31"), "the gap is asked for in the same spelling")

    def test_the_data_of_no_ticker_is_not_named(self):
        """The market-wide data belongs to no ticker, so no name is fetched for it."""
        client, transport = self._client({
            "major_news": [_headline_payload(1, "2024-01-02")],
        })

        client.call_stored("major_news", {"start_date": "20240101", "end_date": "20240131"},
                           tushare_store.SPECS["major_news"], "")

        self.assertEqual(transport.asked("stock_basic"), [],
                         "the data of no ticker asked for no name")

    def test_a_window_that_is_not_given_is_refused_before_anything_is_fetched(self):
        """A stored call without a window is a caller's mistake, and it costs no call."""
        client, transport = self._client({})

        with self.assertRaises(ValueError) as caught:
            client.call_stored("daily", {"ts_code": self.CODE},
                               tushare_store.SPECS["daily"], self.CODE)

        message = str(caught.exception)
        self.assertIn("daily", message, "the message names the interface")
        self.assertIn("start_date", message)
        self.assertIn("end_date", message)
        self.assertEqual(transport.calls, [], "nothing was fetched")

    def test_the_directory_carries_the_stock_name_and_the_name_is_fetched_once(self):
        """The name is in the directory name, and it is fetched once."""
        client, transport = self._client({
            "daily": [_payload(["trade_date", "close"], [["20240102", "10.00"]])],
            "stock_basic": [_payload(["ts_code", "name"], [[self.CODE, self.NAME]])],
        })

        for start in ("20240101", "20240108", "20240115"):
            self._daily(client, self._window(start, "20240131"))

        self.assertEqual(len(transport.asked("stock_basic")), 1,
                         "the name is fetched once, not once per window")
        self.assertEqual(self.store.dataset_dir(self.CODE).name, f"{self.CODE}_{self.NAME}")

    def test_a_name_that_cannot_be_fetched_does_not_stop_the_run(self):
        """A name is for the reader's benefit only: the data is stored without one.

        And it is not chased: the directory a ticker is first written to is
        never renamed, so a name fetched later would be thrown away.
        """
        client, transport = self._client({
            "daily": [_payload(["trade_date", "close"], [["20240102", "10.00"]])],
            "stock_basic": [_error(40203, "抱歉，您没有接口(stock_basic)访问权限")],
        })

        with self.assertLogs("deskapp.tushare_client", level="WARNING") as logs:
            rows, cap = self._daily(client, self._window("20240101", "20240110"))
        self._daily(client, self._window("20240101", "20240120"))

        self.assertEqual([row["trade_date"] for row in rows], ["20240102"])
        self.assertIsNone(cap)
        self.assertTrue(any("stock_basic" in line for line in logs.output),
                        "the failure is said out loud")
        self.assertEqual(self.store.dataset_dir(self.CODE).name, self.CODE,
                         "the directory is the code alone")
        self.assertEqual(len(transport.asked("stock_basic")), 1,
                         "the name is not fetched again: the directory is already fixed")
        self.assertEqual(len(transport.asked("daily")), 2, "the data was fetched all the same")

    def test_a_truncated_answer_from_the_store_still_says_it_is_truncated(self):
        """The store must not turn a short answer into a whole one.

        A truncated answer says it is short, and it says so again when the
        window is read from the store: the rows the feed dropped are rows the
        desk may never see, so the answer must not read as the whole window.
        """
        client, transport = self._client({
            "major_news": [_headline_payload(800, "2024-01-01")],
        })
        window = {"start_date": "20240101", "end_date": "20240101"}

        first, first_cap = client.call_stored("major_news", window,
                                              tushare_store.SPECS["major_news"], "")
        second, second_cap = client.call_stored("major_news", window,
                                                tushare_store.SPECS["major_news"], "")

        self.assertEqual(first_cap, 800)
        self.assertEqual(second_cap, 800, "the answer still says it is short")
        self.assertEqual(len(second), 800)
        self.assertEqual(len(transport.asked("major_news")), 1,
                         "the feed keeps its range: the rows it dropped are gone for good")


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

    def call_stored(self, api_name, params, spec, ts_code="", fields=""):
        """The rows, as the client answers them from the store.

        The fake stands in for the whole client, so the store is not here:
        the rows it was given are the rows the window holds.
        """
        return self.call(api_name, params, fields), None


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


def _market_transport(bars=(), factors=(), name="贵州茅台"):
    """A transport that answers a window with the bars and factors that fall in it.

    The rows are filtered by the window the client asks for, so a request for
    the gap is answered with the gap's rows and not with the whole window.
    """
    calls = []

    def post(api_name, params, fields=""):
        calls.append((api_name, dict(params), fields))
        if api_name == "stock_basic":
            return _payload(["ts_code", "name"], [[params.get("ts_code"), name]])
        rows = bars if api_name == "daily" else factors
        asked = [name for name in fields.split(",") if name]
        window = [row for row in rows
                  if params["start_date"] <= row["trade_date"] <= params["end_date"]]
        return _payload(asked, [[row.get(name) for name in asked] for row in window])

    return post, calls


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


class TushareMarketStore(unittest.TestCase):
    """The market vendor reads the bars the store holds and fetches only the gap."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = tushare_store.TushareStore(root=self.root)
        patcher = mock.patch.object(tushare_client, "_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _client(self, bars=(), factors=()):
        """A client whose transport answers the windows it is asked for."""
        post, calls = _market_transport(bars, factors)
        client = tushare_client.TushareClient(token="test-token")
        client._post = post
        return client, calls

    def _stock(self, client, symbol="600519.SH", start="2024-06-03", end="2024-06-10"):
        """The rendered stock table, with the real client standing in for the network."""
        with mock.patch.object(tushare_market, "_client", return_value=client):
            return tushare_market.get_tushare_stock(symbol, start, end)

    def test_the_second_run_asks_only_for_the_gap(self):
        """A window the store holds is not fetched again: only its newest days are.

        The number of calls must not grow with the width of the window: a run
        that asks for a year of bars and a run that asks for a week of them
        must cost the same the second time.
        """
        bars = _weekday_bars(date(2024, 6, 10), 8)
        factors = _weekday_factors(date(2024, 6, 10), 8)
        client, calls = self._client(bars, factors)

        first = self._stock(client)
        second = self._stock(client)

        self.assertEqual(first, second)
        asked = [params for name, params, _ in calls if name == "daily"]
        self.assertEqual(len(asked), 2, "one call per window")
        self.assertEqual((asked[0]["start_date"], asked[0]["end_date"]),
                         ("20240603", "20240610"), "the whole window the first time")
        self.assertEqual((asked[1]["start_date"], asked[1]["end_date"]),
                         ("20240606", "20240610"), "the tail of it the second time")
        asked_factors = [params for name, params, _ in calls if name == "adj_factor"]
        self.assertEqual(len(asked_factors), 2, "one call per window")
        self.assertEqual((asked_factors[1]["start_date"], asked_factors[1]["end_date"]),
                         ("20240606", "20240610"), "the factors are asked for the gap too")

    def test_the_store_holds_the_raw_price_and_not_the_adjusted_one(self):
        """The store holds what the vendor sent: the adjusted price is worked out per run.

        The adjustment depends on the factor in force on the as-of date, and
        that factor changes with every dividend: storing the adjusted price
        would put today's factor into yesterday's price and rewrite the
        history under the analyst.
        """
        bars = [_bar("20240603", 100.0), _bar("20240610", 80.0)]
        factors = [_factor("20240603", 1.0), _factor("20240610", 1.25)]
        client, calls = self._client(bars, factors)

        table = _table(self._stock(client))

        # The table is on the as-of basis: the earlier bar is scaled down.
        self.assertEqual(table["2024-06-03"]["Close"], "80.0")
        # The store holds the price the vendor sent.
        stored = self.store.read("600519.SH", "daily")
        self.assertEqual([row["trade_date"] for row in stored], ["20240603", "20240610"])
        self.assertEqual(stored[0]["close"], 100.0, "the raw price is what is stored")
        self.assertEqual(stored[1]["close"], 80.0)
        stored_factors = self.store.read("600519.SH", "adj_factor")
        self.assertEqual([row["adj_factor"] for row in stored_factors], [1.0, 1.25],
                         "the raw factors are what is stored: the scale is worked out per run")

    def test_a_row_after_the_as_of_date_is_not_in_the_table_but_is_kept(self):
        """The store accumulates what was fetched; the answer is the window's rows.

        The store holds rows from after the as-of date -- an earlier run
        fetched them, or another one did -- and they must not reach the
        table: a price the analyst could not have seen on the run date is not
        in the answer. They stay in the store, though: they are the history.
        """
        self.store.merge("600519.SH", "daily", [_bar("20240620", 60.0)])
        bars = [_bar("20240603", 100.0), _bar("20240610", 80.0)]
        factors = [_factor("20240603", 1.0), _factor("20240610", 1.25)]
        client, calls = self._client(bars, factors)

        text = self._stock(client)

        self.assertNotIn("2024-06-20", text, "the row after the as-of date is not in the table")
        self.assertIn("2024-06-10", text)
        stored = [row["trade_date"] for row in self.store.read("600519.SH", "daily")]
        self.assertIn("20240620", stored, "the row is kept: it is the history")
        self.assertIn("20240610", stored, "and the window's rows are stored too")


def _yahoo_frame():
    """A Yahoo-shaped OHLCV frame: the engine's own price loader, canned."""
    return pd.DataFrame({
        "Date": pd.to_datetime(["2024-06-06", "2024-06-07", "2024-06-10"]),
        "Open": [10.0, 11.0, 12.0],
        "High": [11.0, 12.0, 13.0],
        "Low": [9.0, 10.0, 11.0],
        "Close": [10.5, 11.5, 12.5],
        "Volume": [1000, 2000, 3000],
    })


class TushareSnapshot(unittest.TestCase):
    """The verification snapshot the market analyst reads, on the A-share path.

    The engine builds that snapshot from a module-level helper and renders it
    itself, so the analyst sees one shape on both paths. The desk substitutes the
    helper for the runs whose prices come from Tushare; every other run keeps the
    engine's own snapshot, byte for byte.
    """

    AS_OF = "2024-06-10"

    def setUp(self):
        from deskapp.runconfig import install_run_config

        install_run_config()

    def _tushare_config(self):
        from deskapp.settings import engine_config

        return engine_config(1, "deepseek-v4-pro", "deepseek-v4-flash", variant="tushare_cn")

    def _stock_config(self):
        from deskapp.settings import engine_config

        return engine_config(1, "deepseek-v4-pro", "deepseek-v4-flash")

    def _market(self, daily=None, factors=None):
        """A Tushare market: a dividend on the as-of date, and a factor published after it."""
        return _FakeMarket(
            daily=daily if daily is not None else [_bar("20240603", 100.0), _bar("20240610", 80.0)],
            factors=factors if factors is not None else [_factor("20240603", 1.0), _factor("20240610", 1.25),
                                                         _factor("20240701", 1.5)],
        )

    def _snapshot(self, fake, config, symbol="600519.SH", as_of=None):
        """The engine's snapshot for a run whose config is ``config``."""
        from deskapp.runconfig import CURRENT_CONFIG
        from deskapp.tushare_snapshot import install_snapshot_substitution
        from tradingagents.dataflows.vendors.yahoo import snapshot as engine_snapshot

        install_snapshot_substitution()
        token = CURRENT_CONFIG.set(config)
        try:
            with mock.patch.object(tushare_market, "_client", return_value=fake), \
                    mock.patch.object(engine_snapshot, "load_ohlcv",
                                      side_effect=AssertionError("the engine's own price loader was called")):
                return engine_snapshot.build_verified_market_snapshot(symbol, as_of or self.AS_OF)
        finally:
            CURRENT_CONFIG.reset(token)

    def test_a_run_on_the_tushare_path_gets_a_snapshot_from_the_tushare_vendor(self):
        """The snapshot on the A-share path is built from the Tushare vendor's bars."""
        fake = self._market()
        snapshot = self._snapshot(fake, self._tushare_config())

        # The vendor's own interfaces answered, and the engine's own loader did not
        # (the patch above raises if it is called).
        self.assertEqual([name for name, _, _ in fake.calls], ["daily", "adj_factor"])
        # And it is the engine's own rendering, so the analyst sees one shape.
        self.assertIn("## Verified market data snapshot for 600519.SH", snapshot)
        self.assertIn("- Latest trading row used: 2024-06-10", snapshot)
        self.assertIn("### Verified technical indicators (latest row)", snapshot)
        self.assertIn("### Recent verified closes (last 2 rows)", snapshot)

    def test_the_as_of_day_price_in_the_snapshot_is_the_price_that_was_traded(self):
        """The snapshot is on the as-of basis: the as-of day's price is the traded price."""
        fake = self._market()
        snapshot = self._snapshot(fake, self._tushare_config())

        # The bar of 2024-06-10 was traded at 80.00, and the factor in force that day
        # is the base, so the snapshot quotes 80.00. On the factor published later
        # (1.5) it would quote 66.67.
        self.assertIn("| Open | 80.00 |", snapshot)
        self.assertIn("| High | 80.00 |", snapshot)
        self.assertIn("| Low | 80.00 |", snapshot)
        self.assertIn("| Close | 80.00 |", snapshot)
        self.assertNotIn("66.67", snapshot)
        # Volume is in shares, as it is in the price table.
        self.assertIn("| Volume | 100000 |", snapshot)

    def test_no_row_after_the_as_of_date_reaches_the_snapshot(self):
        """The as-of cutoff holds: a bar dated after the analysis date is not in the snapshot."""
        fake = self._market(
            daily=[_bar("20240603", 100.0), _bar("20240610", 80.0), _bar("20240620", 90.0)],
            factors=[_factor("20240603", 1.0), _factor("20240610", 1.25), _factor("20240620", 1.4)],
        )
        snapshot = self._snapshot(fake, self._tushare_config())

        self.assertNotIn("2024-06-20", snapshot)
        self.assertNotIn("90.00", snapshot)
        self.assertIn("- Latest trading row used: 2024-06-10", snapshot)
        # And the vendor was asked for the window that ends on the as-of date.
        for _, params, _ in fake.calls:
            self.assertEqual(params["end_date"], "20240610")

    def test_a_run_on_another_path_gets_the_engine_own_snapshot(self):
        """A run that is not on the A-share path gets the engine's own snapshot, untouched."""
        from deskapp.runconfig import CURRENT_CONFIG
        from deskapp.tushare_snapshot import install_snapshot_substitution
        from tradingagents.dataflows.vendors.yahoo import snapshot as engine_snapshot

        install_snapshot_substitution()
        fake = self._market()
        token = CURRENT_CONFIG.set(self._stock_config())
        try:
            with mock.patch.object(engine_snapshot, "load_ohlcv", return_value=_yahoo_frame()):
                actual = engine_snapshot.build_verified_market_snapshot("AAPL", self.AS_OF)
                # The engine's own helper, without the desk's substitution on top.
                own = getattr(engine_snapshot._verified_rows, "__wrapped__", engine_snapshot._verified_rows)
                with mock.patch.object(engine_snapshot, "_verified_rows", own):
                    expected = engine_snapshot.build_verified_market_snapshot("AAPL", self.AS_OF)
        finally:
            CURRENT_CONFIG.reset(token)

        self.assertEqual(actual, expected)
        self.assertIn("| Close | 12.50 |", actual)
        # The Tushare vendor was not asked at all.
        self.assertEqual(fake.calls, [])

    def test_the_substitution_degrades_when_the_engine_helper_is_gone(self):
        """The desk keeps the engine's behaviour when the engine no longer has the helper."""
        from deskapp.tushare_snapshot import install_snapshot_substitution
        from tradingagents.dataflows.vendors.yahoo import snapshot as engine_snapshot

        original = engine_snapshot._verified_rows
        del engine_snapshot._verified_rows
        try:
            with self.assertLogs("deskapp.tushare_snapshot", level="WARNING") as logs:
                self.assertFalse(install_snapshot_substitution())
            # Nothing was substituted, so the engine's own behaviour stands.
            self.assertIsNone(getattr(engine_snapshot, "_verified_rows", None))
            self.assertTrue(any("_verified_rows" in line for line in logs.output))
        finally:
            engine_snapshot._verified_rows = original

    def test_two_runs_at_once_do_not_affect_each_other(self):
        """The desk runs two at a time; one run's snapshot must not reach the other."""
        import threading

        from deskapp.runconfig import CURRENT_CONFIG
        from deskapp.tushare_snapshot import install_snapshot_substitution
        from tradingagents.dataflows.vendors.yahoo import snapshot as engine_snapshot

        install_snapshot_substitution()
        fake = self._market()
        results, failures, barrier = {}, [], threading.Barrier(2)

        def run(name, config, symbol):
            token = CURRENT_CONFIG.set(config)
            try:
                barrier.wait(timeout=10)  # both runs are configured at the same time
                results[name] = engine_snapshot.build_verified_market_snapshot(symbol, self.AS_OF)
            except Exception as exc:  # noqa: BLE001 — a thread's failure must fail the test
                failures.append(exc)
            finally:
                CURRENT_CONFIG.reset(token)

        threads = [
            threading.Thread(target=run, args=("tushare", self._tushare_config(), "600519.SH")),
            threading.Thread(target=run, args=("stock", self._stock_config(), "AAPL")),
        ]
        with mock.patch.object(tushare_market, "_client", return_value=fake), \
                mock.patch.object(engine_snapshot, "load_ohlcv", return_value=_yahoo_frame()):
            [t.start() for t in threads]
            [t.join(timeout=30) for t in threads]

        self.assertEqual(failures, [])
        self.assertIn("| Close | 80.00 |", results["tushare"])
        self.assertNotIn("| Close | 12.50 |", results["tushare"])
        self.assertIn("| Close | 12.50 |", results["stock"])
        self.assertNotIn("| Close | 80.00 |", results["stock"])
        # Only the A-share run asked the Tushare vendor.
        self.assertEqual(len(fake.calls), 2)

    def test_the_market_analyst_tool_answers_with_the_tushare_snapshot(self):
        """The tool the analyst calls answers with the Tushare snapshot."""
        from deskapp.runconfig import CURRENT_CONFIG
        from deskapp.tushare_snapshot import install_snapshot_substitution
        from tradingagents.agents.tools import get_verified_market_snapshot
        from tradingagents.dataflows.vendors.yahoo import snapshot as engine_snapshot

        install_snapshot_substitution()
        fake = self._market()
        token = CURRENT_CONFIG.set(self._tushare_config())
        try:
            with mock.patch.object(tushare_market, "_client", return_value=fake), \
                    mock.patch.object(engine_snapshot, "load_ohlcv",
                                      side_effect=AssertionError("the engine's own price loader was called")):
                answer = get_verified_market_snapshot.func(
                    symbol="600519.SH", curr_date=self.AS_OF, look_back_days=30, trade_date=self.AS_OF)
        finally:
            CURRENT_CONFIG.reset(token)

        self.assertIn("| Close | 80.00 |", answer)
        self.assertEqual([name for name, _, _ in fake.calls], ["daily", "adj_factor"])

    def test_the_vendor_registration_installs_the_snapshot_substitution(self):
        """The desk installs the substitution where it installs the vendor: before any run."""
        from deskapp.tushare_vendor import install_tushare_vendor
        from tradingagents.dataflows.vendors.yahoo import snapshot as engine_snapshot

        install_tushare_vendor()
        self.assertTrue(getattr(engine_snapshot._verified_rows, "_desk_tushare_snapshot", False))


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

    def test_the_indicator_table_names_the_adjustment_basis(self):
        """The indicator values are computed on the as-of prices, and the answer says so.

        An analyst comparing an indicator with the price table cannot tell the
        two are on the same basis unless the answer states the basis.
        """
        text = self._indicators(self._flat_market())
        self.assertIn("adjusted with the factor in force on 2024-06-10", text)
        self.assertIn("same basis as the price table", text)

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


class _FakeStatements:
    """A stand-in for the Tushare client: canned rows per interface, keyed by period.

    The statements are asked for one report period at a time, so the fake answers
    a request with the rows whose ``end_date`` is the period asked for. It ignores
    the window it is given, which is what makes the vendor's own filtering the
    only thing standing between the answer and a figure the analyst could not have
    seen on the run date.
    """

    def __init__(self, income=(), balancesheet=(), cashflow=(), daily_basic=(), fina_indicator=()):
        self.rows = {
            "income": [dict(row) for row in income],
            "balancesheet": [dict(row) for row in balancesheet],
            "cashflow": [dict(row) for row in cashflow],
            "daily_basic": [dict(row) for row in daily_basic],
            "fina_indicator": [dict(row) for row in fina_indicator],
        }
        self.calls = []

    def call(self, api_name, params, fields=""):
        self.calls.append((api_name, dict(params), fields))
        rows = self.rows.get(api_name, [])
        period = params.get("period")
        if period is not None:
            rows = [row for row in rows if row.get("end_date") == period]
        return [dict(row) for row in rows]

    def call_stored(self, api_name, params, spec, ts_code="", fields=""):
        """The rows, as the client answers them from the store.

        The fake stands in for the whole client, so the store is not here: the
        rows it was given are the rows the window holds.
        """
        return self.call(api_name, params, fields), None


def _report_row(end_date, ann_date, **values):
    """One statement or indicator row, shaped like Tushare's: amounts in yuan."""
    row = {"ts_code": "600519.SH", "ann_date": ann_date, "end_date": end_date}
    row.update(values)
    return row


def _daily_basic_row(trade_date, **values):
    """One daily_basic row, shaped like Tushare's: market cap in 万元, shares in 万股."""
    row = {"ts_code": "600519.SH", "trade_date": trade_date}
    row.update(values)
    return row


def _statement_line(text, period_end):
    """The line of a statement table that belongs to one report period."""
    for line in text.splitlines():
        # The row's first cell is the period end, followed by the span it covers.
        if line.split(",")[0].split(" (")[0] == period_end:
            return line
    raise AssertionError(f"no line for the report period {period_end} in:\n{text}")


class TushareStatements(unittest.TestCase):
    """The statement vendor serves only the reports that were announced by the as-of date."""

    def _income(self, fake, symbol="600519.SH", freq="quarterly", as_of="2024-06-10"):
        """The rendered income statement, with the fake client standing in for the network."""
        with mock.patch.object(tushare_statements, "_client", return_value=fake):
            return tushare_statements.get_tushare_income_statement(symbol, freq, as_of)

    def test_a_period_not_announced_by_the_as_of_date_is_invisible(self):
        """A quarter announced after the as-of date must not appear.

        The report is for a period that ended before the as-of date, so only the
        announcement date keeps it out: the vendor asked for that period and the
        answer carried the row.
        """
        fake = _FakeStatements(income=[
            _report_row("20240331", "20240813", revenue=91_093_762_553.97),
            _report_row("20231231", "20240403", revenue=174_144_069_958.25),
        ])
        text = self._income(fake)
        self.assertNotIn("2024-03-31", text)
        self.assertIn("2023-12-31", text)

    def test_a_period_announced_before_the_as_of_date_is_visible(self):
        """A quarter announced on or before the as-of date appears."""
        fake = _FakeStatements(income=[
            _report_row("20240331", "20240430", revenue=51_943_450_583.77),
        ])
        text = self._income(fake)
        self.assertIn("2024-03-31", text)
        self.assertIn("51943", text)

    def test_a_report_announced_on_the_as_of_date_is_visible(self):
        """The announcement date is inclusive: a report announced that day was knowable."""
        fake = _FakeStatements(income=[
            _report_row("20240331", "20240610", revenue=51_943_450_583.77),
        ])
        text = self._income(fake, as_of="2024-06-10")
        self.assertIn("2024-03-31", text)
        self.assertIn("2024-06-10", _statement_line(text, "2024-03-31"))

    def test_each_figure_carries_its_announcement_date(self):
        """Every printed figure shows the date it was announced, so a reader can judge vintage."""
        fake = _FakeStatements(income=[
            _report_row("20240331", "20240430", revenue=51_943_450_583.77),
        ])
        text = self._income(fake)
        self.assertIn("Period End,Announced,", text)
        line = _statement_line(text, "2024-03-31")
        self.assertEqual(line.split(",")[1], "2024-04-30")

    def test_the_latest_period_wins(self):
        """When several rows cover one period, the most recently announced wins."""
        fake = _FakeStatements(income=[
            _report_row("20240331", "20240430", revenue=51_943_450_583.77),
            _report_row("20240331", "20240520", revenue=52_000_000_000.00),
        ])
        text = self._income(fake)
        self.assertIn("52000", text)
        self.assertNotIn("51943", text)

    def test_an_as_of_date_in_the_future_is_clamped_to_today(self):
        """A future as-of must not pull in a not-yet-announced period."""
        today = FIXED_TODAY
        tomorrow = today + timedelta(days=1)
        fake = _FakeStatements(income=[
            _report_row("20240331", "20240430", revenue=51_943_450_583.77),
            # The same period, revised and announced tomorrow: not knowable today.
            _report_row("20240331", tomorrow.strftime("%Y%m%d"), revenue=52_000_000_000.00),
        ])
        with mock.patch.object(tushare_client, "date", _FixedClock):
            text = self._income(fake, as_of=tomorrow.isoformat())
        self.assertIn(f"on or before {today.isoformat()}", text)
        self.assertNotIn("52000", text)
        self.assertIn("51943", text)

    def test_a_symbol_tushare_does_not_know_has_no_rows(self):
        """Empty result -> NoMarketDataError, not an empty string."""
        fake = _FakeStatements(income=[])
        with self.assertRaises(NoMarketDataError):
            self._income(fake, symbol="999999.SH")

    def test_the_amounts_are_printed_in_millions(self):
        """The analyst reads the US path in millions; this path must be on the same scale."""
        fake = _FakeStatements(income=[
            _report_row("20240331", "20240430", revenue=51_943_450_583.77),
        ])
        text = self._income(fake)
        self.assertIn("CNY in millions", text)
        # The cell is the amount in millions, not the amount in yuan.
        self.assertEqual(_statement_line(text, "2024-03-31").split(",")[2], "51943")
        self.assertNotIn("51943450583", text)

    def test_the_table_says_the_amounts_are_year_to_date_cumulative(self):
        """A Tushare quarter is not a US quarter: the table must say which it is."""
        fake = _FakeStatements(income=[
            _report_row("20240331", "20240430", revenue=51_943_450_583.77),
        ])
        self.assertIn("year-to-date cumulative", self._income(fake))

    def test_the_amounts_are_described_as_the_statement_kind_allows(self):
        """A balance is a stock, not a flow: only the flow statements are cumulative.

        The income statement and the cash-flow statement carry the year's figures
        to date. The balance sheet carries the balances as of the period end, so
        calling its amounts cumulative would say something false of them.
        """
        fake = _FakeStatements(
            balancesheet=[_report_row("20240331", "20240430", total_assets=304_738_184_929.86)],
            cashflow=[_report_row("20240331", "20240430", n_cashflow_act=38_196_802_155.27)],
            income=[_report_row("20240331", "20240430", revenue=51_943_450_583.77)],
        )
        with mock.patch.object(tushare_statements, "_client", return_value=fake):
            balance = tushare_statements.get_tushare_balance_sheet("600519.SH", "quarterly", "2024-06-10")
            cash = tushare_statements.get_tushare_cashflow("600519.SH", "quarterly", "2024-06-10")
            income = tushare_statements.get_tushare_income_statement("600519.SH", "quarterly", "2024-06-10")
        # The balance sheet's amounts are a position at the period end, not a running total.
        self.assertNotIn("year-to-date cumulative", balance)
        self.assertIn("balances as of the period end", balance)
        self.assertIn("not cumulative", balance)
        # The two flow statements keep the year-to-date wording.
        self.assertIn("year-to-date cumulative", income)
        self.assertIn("year-to-date cumulative", cash)

    def test_the_balance_sheet_rows_say_the_amounts_are_a_position(self):
        """A balance sheet's amounts are a position at the period end, not a flow.

        Labelling its rows "(3 months)" says the figures cover a quarter of
        activity, which is a claim about the amounts that is not true.
        """
        fake = _FakeStatements(
            balancesheet=[_report_row("20240331", "20240430", total_assets=304_738_184_929.86)],
        )
        with mock.patch.object(tushare_statements, "_client", return_value=fake):
            balance = tushare_statements.get_tushare_balance_sheet("600519.SH", "quarterly", "2024-06-10")
        self.assertIn("2024-03-31 (as of period end)", balance)
        self.assertNotIn("(3 months)", balance)

    def test_the_header_says_the_version_is_the_one_announced_by_the_as_of_date(self):
        """The figures are the version that had been announced by then.

        A report restated afterwards is a different version: the corrected one
        carries information the analyst did not have on the run date, so the
        header says which version is served.
        """
        fake = _FakeStatements(income=[
            _report_row("20240331", "20240430", revenue=51_943_450_583.77),
        ])
        text = self._income(fake)
        self.assertIn("version of each report that had been announced by then", text)
        self.assertIn("with no version announced by then has no row here", text)
        self.assertNotIn("may have been corrected since they were first published", text)

    def test_each_row_states_the_span_its_figures_cover(self):
        """The span of a row is never left to be inferred, as in the US path.

        A report period ends in the month of the year it covers to date, so the
        four report periods cover three, six, nine and twelve months. Without
        this, a reader cannot tell a quarter's figures from a year's.
        """
        fake = _FakeStatements(income=[
            _report_row("20240331", "20240430", revenue=1_000_000_000.0),
            _report_row("20240630", "20240813", revenue=1_000_000_000.0),
            _report_row("20240930", "20241030", revenue=1_000_000_000.0),
            _report_row("20231231", "20250403", revenue=1_000_000_000.0),
        ])
        text = self._income(fake, as_of="2025-05-31")
        self.assertIn("2024-03-31 (3 months)", text)
        self.assertIn("2024-06-30 (6 months)", text)
        self.assertIn("2024-09-30 (9 months)", text)
        self.assertIn("2023-12-31 (12 months)", text)

    def test_the_header_does_not_call_the_figures_quarterly(self):
        """The frequency names the report periods; the figures are cumulative.

        The figures are year-to-date, so a bare "(quarterly)" beside them would
        claim a span the numbers do not cover.
        """
        fake = _FakeStatements(income=[
            _report_row("20240331", "20240430", revenue=51_943_450_583.77),
        ])
        text = self._income(fake)
        self.assertIn("(quarterly report periods", text)
        self.assertNotIn("(quarterly)", text)
        self.assertIn("year-to-date cumulative", text)

    def test_the_table_shows_five_report_periods(self):
        """The Yahoo path shows about five quarters; this path must be on the same scale."""
        fake = _FakeStatements(income=[
            _report_row(end, ann, revenue=1_000_000_000.0)
            for end, ann in (
                ("20240331", "20240430"),
                ("20231231", "20240403"),
                ("20230930", "20231030"),
                ("20230630", "20230813"),
                ("20230331", "20230430"),
                ("20221231", "20230403"),
            )
        ])
        text = self._income(fake)
        rows = [line for line in text.splitlines() if line[:4].isdigit()]
        self.assertEqual(len(rows), 5)
        # The sixth period is never asked for.
        self.assertNotIn("2022-12-31", text)

    def test_a_duplicate_row_is_printed_once(self):
        """Tushare answers some period queries with the same row twice."""
        row = _report_row("20240331", "20240430", revenue=51_943_450_583.77)
        fake = _FakeStatements(income=[row, dict(row)])
        text = self._income(fake)
        self.assertEqual(text.count("2024-03-31"), 1)

    def test_the_request_asks_for_the_columns_the_vendor_reads(self):
        """The field list is the request's contract, so its spelling is pinned here."""
        fake = _FakeStatements(income=[
            _report_row("20240331", "20240430", revenue=51_943_450_583.77),
        ])
        self._income(fake)
        asked = {name: fields for name, _, fields in fake.calls}
        self.assertEqual(
            asked["income"],
            "ts_code,ann_date,end_date,revenue,operate_profit,total_profit,n_income,n_income_attr_p",
        )

    def test_the_balance_sheet_and_the_cash_flow_ask_for_their_own_columns(self):
        """Each interface's field list is its contract, so its spelling is pinned here too."""
        fake = _FakeStatements(
            balancesheet=[_report_row("20240331", "20240430", total_assets=304_738_184_929.86)],
            cashflow=[_report_row("20240331", "20240430", n_cashflow_act=38_196_802_155.27)],
        )
        with mock.patch.object(tushare_statements, "_client", return_value=fake):
            tushare_statements.get_tushare_balance_sheet("600519.SH", "quarterly", "2024-06-10")
            tushare_statements.get_tushare_cashflow("600519.SH", "quarterly", "2024-06-10")
        asked = {name: fields for name, _, fields in fake.calls}
        self.assertEqual(
            asked["balancesheet"],
            "ts_code,ann_date,end_date,total_assets,total_liab,total_hldr_eqy_exc_min_int,money_cap",
        )
        self.assertEqual(
            asked["cashflow"],
            "ts_code,ann_date,end_date,n_cashflow_act,n_cashflow_inv_act,n_cash_flows_fnc_act,c_fr_sale_sg",
        )

    def test_an_unknown_symbol_costs_one_call(self):
        """The whole window is asked for at once, not one call per period.

        A call takes about 1.5 seconds, so walking all the candidate periods
        would cost an unknown symbol about twenty seconds per statement.
        """
        fake = _FakeStatements(income=[])
        with self.assertRaises(NoMarketDataError):
            self._income(fake, symbol="999999.SH")
        asked = [name for name, _, _ in fake.calls]
        self.assertEqual(asked, ["income"], "the window was asked for once")

    def test_the_request_carries_the_tushare_spelling_of_the_symbol(self):
        fake = _FakeStatements(income=[
            _report_row("20240331", "20240430", revenue=51_943_450_583.77),
        ])
        self._income(fake, symbol="600519.sh")
        for _, params, _ in fake.calls:
            self.assertEqual(params["ts_code"], "600519.SH")

    def test_the_annual_frequency_keeps_the_year_ends_only(self):
        """The engine asks for a frequency; the annual one must not answer with quarters."""
        fake = _FakeStatements(income=[
            _report_row("20231231", "20240403", revenue=174_144_069_958.25),
            _report_row("20230930", "20241030", revenue=91_093_762_553.97),
        ])
        text = self._income(fake, freq="annual", as_of="2024-12-31")
        self.assertIn("2023-12-31", text)
        self.assertNotIn("2023-09-30", text, "a quarter is not a year end")

    def test_the_balance_sheet_and_the_cash_flow_use_their_own_interfaces(self):
        """Each statement reads the interface that carries its line items."""
        fake = _FakeStatements(
            balancesheet=[_report_row("20240331", "20240430", total_assets=304_738_184_929.86)],
            cashflow=[_report_row("20240331", "20240430", n_cashflow_act=38_196_802_155.27)],
        )
        with mock.patch.object(tushare_statements, "_client", return_value=fake):
            balance = tushare_statements.get_tushare_balance_sheet("600519.SH", "quarterly", "2024-06-10")
            cash = tushare_statements.get_tushare_cashflow("600519.SH", "quarterly", "2024-06-10")
        asked = {name for name, _, _ in fake.calls}
        self.assertEqual(asked, {"balancesheet", "cashflow"})
        self.assertIn("304738", balance)
        self.assertIn("38197", cash)


class TushareFundamentals(unittest.TestCase):
    """The fundamentals vendor serves the market snapshot of the as-of date and the latest report."""

    def _fundamentals(self, fake, symbol="600519.SH", as_of="2024-06-10"):
        """The rendered fundamentals, with the fake client standing in for the network."""
        with mock.patch.object(tushare_statements, "_client", return_value=fake):
            return tushare_statements.get_tushare_fundamentals(symbol, as_of)

    def test_the_market_snapshot_is_the_last_trading_day_on_or_before_the_as_of_date(self):
        """The snapshot is the one the analyst could have seen on the run date."""
        fake = _FakeStatements(daily_basic=[
            _daily_basic_row("20240610", pe_ttm=20.0949),
            _daily_basic_row("20240611", pe_ttm=99.1234),
        ])
        text = self._fundamentals(fake)
        self.assertIn("20.09", text)
        self.assertNotIn("99.12", text)

    def test_the_market_snapshot_is_fetched_in_one_call(self):
        """A call takes about 1.5 seconds, so a day-by-day walk would take minutes."""
        fake = _FakeStatements(daily_basic=[_daily_basic_row("20240610", pe_ttm=20.0949)])
        self._fundamentals(fake)
        asked = [name for name, _, _ in fake.calls if name == "daily_basic"]
        self.assertEqual(len(asked), 1)

    def test_the_window_of_the_market_snapshot_ends_on_the_as_of_date(self):
        """A window that runs past the as-of date would fetch a snapshot from the future."""
        fake = _FakeStatements(daily_basic=[_daily_basic_row("20240610", pe_ttm=20.0949)])
        self._fundamentals(fake)
        asked = [params for name, params, _ in fake.calls if name == "daily_basic"]
        self.assertEqual(asked[0]["end_date"], "20240610")

    def test_the_market_cap_is_converted_to_the_main_currency_unit(self):
        """Tushare's total_mv is in 万元; the Yahoo path gives the main currency unit."""
        fake = _FakeStatements(daily_basic=[_daily_basic_row("20240610", total_mv=180909216.61)])
        text = self._fundamentals(fake)
        self.assertIn("1809092166100 CNY", text)

    def test_the_share_count_is_converted_to_shares(self):
        """Tushare's total_share is in 万股."""
        fake = _FakeStatements(daily_basic=[_daily_basic_row("20240610", total_share=125227.0215)])
        text = self._fundamentals(fake)
        self.assertIn("1252270215 shares", text)

    def test_the_gross_margin_is_the_percentage_not_the_amount(self):
        """gross_margin is an amount in yuan; grossprofit_margin is the percentage.

        The two names differ by one word, and printing the amount as a margin
        would hand the analyst a gross margin of 117 billion percent.
        """
        fake = _FakeStatements(fina_indicator=[
            _report_row("20240331", "20240430",
                        gross_margin=117269735582.09, grossprofit_margin=91.29),
        ])
        text = self._fundamentals(fake)
        self.assertIn("91.29%", text)
        self.assertNotIn("117269735582.09", text)

    def test_the_reported_fundamentals_carry_the_announcement_date(self):
        """The reported figures are knowable only from the day they were announced."""
        fake = _FakeStatements(fina_indicator=[
            _report_row("20240331", "20240430", roe=30.41, grossprofit_margin=91.29),
        ])
        text = self._fundamentals(fake)
        self.assertIn("(announced 2024-04-30)", text)
        self.assertIn("30.41%", text)

    def test_a_missing_fundamental_is_printed_as_not_available(self):
        """A field with no value must be visible: a line that is not printed is absent.

        A missing ratio dropped from the answer is a figure the analyst cannot
        see at all, and a line that is missing reads as a zero.
        """
        fake = _FakeStatements(fina_indicator=[
            _report_row("20240331", "20240430", roe=30.41),
        ])
        text = self._fundamentals(fake)
        self.assertIn("Net Margin (announced 2024-04-30): n/a%", text)
        self.assertIn("Current Ratio (announced 2024-04-30): n/a", text)
        self.assertIn("EPS (announced 2024-04-30): n/a CNY/share", text)

    def test_a_missing_market_snapshot_field_is_printed_as_not_available(self):
        """The market snapshot's fields are printed whatever the answer holds."""
        fake = _FakeStatements(daily_basic=[_daily_basic_row("20240610", pe_ttm=20.0949)])
        text = self._fundamentals(fake)
        self.assertIn("Market Cap (as of 2024-06-10): n/a CNY", text)
        self.assertIn("Total Shares (as of 2024-06-10): n/a shares", text)
        self.assertIn("PE Ratio TTM (as of 2024-06-10): 20.09", text)

    def test_a_report_announced_after_the_as_of_date_is_not_used(self):
        """The latest report the analyst could have seen wins over a later announcement."""
        fake = _FakeStatements(fina_indicator=[
            _report_row("20240331", "20240813", roe=88.88),
            _report_row("20231231", "20240403", roe=11.11),
        ])
        text = self._fundamentals(fake)
        self.assertNotIn("88.88", text)
        self.assertIn("11.11%", text)

    def test_the_latest_report_period_wins(self):
        """The newest report the analyst could have seen is the one that answers."""
        fake = _FakeStatements(fina_indicator=[
            _report_row("20231231", "20240403", roe=11.11),
            _report_row("20240331", "20240430", roe=30.41),
        ])
        text = self._fundamentals(fake)
        self.assertIn("30.41%", text)
        self.assertNotIn("11.11", text)

    def test_the_latest_announcement_of_a_period_wins(self):
        """A report revised after its first announcement: the later one is the current version."""
        fake = _FakeStatements(fina_indicator=[
            _report_row("20240331", "20240430", roe=30.41),
            _report_row("20240331", "20240520", roe=33.33),
        ])
        text = self._fundamentals(fake)
        self.assertIn("33.33%", text)
        self.assertNotIn("30.41", text)

    def test_a_symbol_tushare_does_not_know_has_no_fundamentals(self):
        """Empty result -> NoMarketDataError, not an empty string."""
        fake = _FakeStatements()
        with self.assertRaises(NoMarketDataError):
            self._fundamentals(fake, symbol="999999.SH")

    def test_an_unknown_symbol_costs_at_most_three_calls_per_interface(self):
        """The search for the reported figures stops after three empty answers.

        The market snapshot is one call; the reported search would otherwise ask
        for every candidate period, at about 1.5 seconds a call.
        """
        fake = _FakeStatements()
        with self.assertRaises(NoMarketDataError):
            self._fundamentals(fake, symbol="999999.SH")
        asked = [name for name, _, _ in fake.calls]
        self.assertTrue(asked, "the symbol was asked about at all")
        for name in set(asked):
            self.assertLessEqual(asked.count(name), 3, f"{name} was asked too often")

    def test_the_request_asks_for_the_columns_the_vendor_reads(self):
        """The field lists are the requests' contract, so their spelling is pinned here."""
        fake = _FakeStatements(
            daily_basic=[_daily_basic_row("20240610", pe_ttm=20.0949)],
            fina_indicator=[_report_row("20240331", "20240430", roe=30.41)],
        )
        self._fundamentals(fake)
        asked = {name: fields for name, _, fields in fake.calls}
        self.assertEqual(
            asked["daily_basic"],
            "ts_code,trade_date,pe_ttm,pb,ps_ttm,total_share,total_mv,circ_mv,turnover_rate,dv_ttm",
        )
        self.assertEqual(
            asked["fina_indicator"],
            "ts_code,ann_date,end_date,roe,roe_dt,grossprofit_margin,netprofit_margin,"
            "debt_to_assets,current_ratio,quick_ratio,eps,bps,ocfps",
        )


class TushareStatementsStore(unittest.TestCase):
    """The statement vendor serves the version of each report the as-of date knew.

    A report restated after the as-of date is a different version, and the
    store keeps it beside the original: a run dated before the restatement
    reads the figures that were knowable then.
    """

    CODE = "600519.SH"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = tushare_store.TushareStore(root=self.root)
        patcher = mock.patch.object(tushare_client, "_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _client(self, answers):
        """A client whose transport answers each interface with the rows it was given."""
        calls = []

        def post(api_name, params, fields=""):
            calls.append((api_name, dict(params), fields))
            rows = answers.get(api_name, [])
            asked = [name for name in fields.split(",") if name]
            return _payload(asked, [[row.get(name) for name in asked] for row in rows])

        client = tushare_client.TushareClient(token="test-token")
        client._post = post
        return client, calls

    def _income(self, client, as_of="2025-12-01", freq="quarterly"):
        """The rendered income statement, with the real client standing in for the network."""
        with mock.patch.object(tushare_statements, "_client", return_value=client):
            return tushare_statements.get_tushare_income_statement(self.CODE, freq, as_of)

    def _fundamentals(self, client, as_of="2025-12-01"):
        """The rendered fundamentals, with the real client standing in for the network."""
        with mock.patch.object(tushare_statements, "_client", return_value=client):
            return tushare_statements.get_tushare_fundamentals(self.CODE, as_of)

    def test_the_statement_window_ends_on_the_as_of_date(self):
        """The request must not ask for announcements the run date did not know.

        The table stays right even if the window reaches past the as-of date
        (the store's window read and the vendor's own filter both cut the
        rows), so nothing about the answer would catch it -- but the request
        would be asking the vendor for a year of announcements that were not
        yet published on the run's date.
        """
        client, calls = self._client({"income": []})

        with self.assertRaises(NoMarketDataError):
            self._income(client, as_of="2025-12-01")

        income = [params for api, params, _ in calls if api == "income"]
        self.assertEqual(len(income), 1)
        self.assertEqual(income[0]["end_date"], "20251201",
                         "the window ends on the as-of date")
        self.assertTrue(income[0]["start_date"] < "20251201",
                        "the window reaches back for the history")

    def test_the_duplicate_rows_the_vendor_sends_are_dropped(self):
        """Tushare sends the occasional identical row twice (measured on cashflow)."""
        row = {"ts_code": self.CODE, "ann_date": "20251030", "end_date": "20250930"}

        self.assertEqual(len(tushare_statements._dedupe([dict(row), dict(row)])), 1,
                         "the duplicate is dropped")

    def test_the_version_the_as_of_date_knew_is_the_one_that_is_served(self):
        """A report restated after the as-of date is a different version.

        The store keeps both: the one that had been announced by the as-of
        date is the one the analyst could have read then, and the restated
        one belongs to a later run.
        """
        original = _report_row("20240930", "20251030", revenue=123_456_789.0)
        restated = _report_row("20240930", "20251126", revenue=987_654_321.0)
        client, calls = self._client({"income": [restated]})

        # The version that had been announced by 2025-11-01 is in the store.
        self.store.merge(self.CODE, "income", [original])

        early = self._income(client, as_of="2025-11-01")
        late = self._income(client, as_of="2025-12-01")

        self.assertIn("2025-10-30", early, "the version announced by then is served")
        self.assertIn("123", early)
        self.assertNotIn("2025-11-26", early, "the restated version is not knowable then")
        self.assertNotIn("988", early)
        self.assertIn("2025-11-26", late, "and it is served once it was announced")
        self.assertIn("988", late)
        self.assertNotIn("2025-10-30", late)

    def test_a_period_with_no_version_announced_by_then_is_not_in_the_table(self):
        """The corrected version is not a fallback.

        Its figures carry information the analyst did not have on the run
        date, so a report period with no version announced by then has no
        row at all.
        """
        rows = [
            _report_row("20240930", "20251126", revenue=987_654_321.0),
            _report_row("20240630", "20240815", revenue=555_000_000.0),
        ]
        client, calls = self._client({"income": rows})

        text = self._income(client, as_of="2025-11-01")

        self.assertIn("2024-06-30", text, "the period that was announced is served")
        self.assertIn("555", text)
        self.assertNotIn("2024-09-30", text,
                         "the period with no version announced by then has no row")
        self.assertNotIn("988", text, "and none of its figures")

    def test_the_versions_of_a_report_sit_side_by_side_in_the_store(self):
        """The store keeps every version of a report: the key is (period, announcement)."""
        original = _report_row("20240930", "20251030", revenue=123_456_789.0)
        restated = _report_row("20240930", "20251126", revenue=987_654_321.0)
        client, calls = self._client({"income": [restated]})

        self.store.merge(self.CODE, "income", [original])
        self._income(client, as_of="2025-12-01")

        stored = self.store.read(self.CODE, "income")
        self.assertEqual([(row["end_date"], row["ann_date"]) for row in stored],
                         [("20240930", "20251030"), ("20240930", "20251126")],
                         "both versions are in the store")
        self.assertEqual([row["revenue"] for row in stored],
                         [123456789.0, 987654321.0], "and each keeps its own figures")

    def test_a_version_announced_after_the_as_of_date_is_not_served_on_the_indicator_path(self):
        """The indicator window is the report period, so the store cannot filter the version.

        The announcement date is checked on the rows themselves: a version
        announced after the as-of date is not knowable then, whatever period
        it belongs to.
        """
        rows = [
            _report_row("20240930", "20251126", roe=11.111),
            _report_row("20240630", "20240815", roe=22.222),
        ]
        client, calls = self._client({"fina_indicator": rows})

        text = self._fundamentals(client, as_of="2025-11-01")

        self.assertNotIn("2024-09-30", text, "the version announced later is not knowable then")
        self.assertIn("2024-06-30", text)
        self.assertIn("22.22%", text)

    def test_the_newest_report_period_wins_over_the_latest_announcement(self):
        """An old period restated after a newer one was announced is still the older period.

        The figures belong to their period: a restatement of an old period is
        not a newer report, however late it was announced.
        """
        rows = [
            _report_row("20240630", "20240815", roe=22.222),
            _report_row("20240331", "20241030", roe=11.111),
        ]
        client, calls = self._client({"fina_indicator": rows})

        text = self._fundamentals(client, as_of="2024-12-31")

        self.assertIn("2024-06-30", text, "the newest period is the report")
        self.assertNotIn("2024-03-31", text)
        self.assertIn("22.22%", text)

    def test_the_annual_frequency_keeps_the_year_ends_only(self):
        """The engine asks for a frequency; the annual one must not answer with quarters."""
        rows = [
            _report_row("20231231", "20240403", revenue=174_144_069_958.25),
            _report_row("20230930", "20241030", revenue=91_093_762_553.97),
        ]
        client, calls = self._client({"income": rows})

        text = self._income(client, as_of="2024-12-31", freq="annual")

        self.assertIn("2023-12-31", text)
        self.assertNotIn("2023-09-30", text, "a quarter is not a year end")

    def test_the_indicator_window_is_the_report_period(self):
        """``fina_indicator``'s dates bound the report period, not the announcement date.

        The statements' dates bound the announcement date instead, so the two
        datasets are dated by different fields.
        """
        self.assertEqual(tushare_store.SPECS["fina_indicator"].date_field, "end_date")
        self.assertEqual(tushare_store.SPECS["income"].date_field, "ann_date")

        client, calls = self._client({
            "fina_indicator": [_report_row("20240331", "20240430", roe=22.222)],
        })

        self._fundamentals(client, as_of="2024-06-10")

        asked = [params for name, params, _ in calls if name == "fina_indicator"]
        self.assertEqual(len(asked), 1, "the window was asked for once")
        self.assertEqual(asked[0]["end_date"], "20240610")
        span = (date(2024, 6, 10)
                - datetime.strptime(asked[0]["start_date"], "%Y%m%d").date()).days
        self.assertGreater(span, 360 * 5, "the window reaches back about six years")

    def test_the_market_snapshot_is_the_last_trading_day_on_or_before_the_as_of(self):
        """The store holds rows from after the as-of date; the snapshot is not one of them."""
        self.store.merge(self.CODE, "daily_basic", [_daily_basic_row("20240611", pe_ttm=99.1234)])
        client, calls = self._client({
            "daily_basic": [_daily_basic_row("20240610", pe_ttm=20.0949)],
        })

        text = self._fundamentals(client, as_of="2024-06-10")

        self.assertIn("20.09", text)
        self.assertNotIn("99.12", text)
        stored = [row["trade_date"] for row in self.store.read(self.CODE, "daily_basic")]
        self.assertIn("20240610", stored, "the snapshot's row is in the store")
        self.assertIn("20240611", stored, "and the row after the as-of date is still there")


class _FakeNews:
    """A stand-in for the Tushare client: canned rows per interface, recorded calls.

    The fake ignores the window it is given, which is what makes the vendor's own
    filtering the only thing standing between the answer and a row published
    outside the window the analyst asked for.
    """

    def __init__(self, report_rc=(), major_news=(), unavailable=(), capped=()):
        self.rows = {
            "report_rc": [dict(row) for row in report_rc],
            "major_news": [dict(row) for row in major_news],
        }
        self.unavailable = set(unavailable)
        self.capped = set(capped)
        self.calls = []
        self.stored = []

    def call(self, api_name, params, fields=""):
        self.calls.append((api_name, dict(params), fields))
        if api_name in self.unavailable:
            raise VendorUnavailableError(f"tushare could not serve {api_name} whole")
        if api_name not in self.rows:
            raise AssertionError(f"the news vendor asked for an unexpected interface: {api_name}")
        return [dict(row) for row in self.rows[api_name]]

    def call_capped(self, api_name, params, fields=""):
        """The rows, and the row cap the answer came back at.

        A capped interface is one the feed answered at its row cap: the rows it
        kept are the newest ones and the window may hold more.
        """
        rows = self.call(api_name, params, fields)
        cap = tushare_client.ROW_CAPS.get(api_name) if api_name in self.capped else None
        return rows, cap

    def call_stored(self, api_name, params, spec, ts_code="", fields=""):
        """The rows and the cap, as the client answers them from the store.

        The fake stands in for the whole client, so the store is not here: the
        rows it was given are the rows the window holds. What the client
        asked of the store is recorded, so the wiring can be pinned.
        """
        self.stored.append((api_name, dict(params), spec, ts_code, fields))
        return self.call_capped(api_name, params, fields)


def _report_rc_row(report_date, report_title, org_name="招商证券", quarter="2026Q4", **values):
    """One broker research-report row, shaped like Tushare's: amounts in 万元, prices in 元."""
    row = {
        "ts_code": "600519.SH",
        "name": "贵州茅台",
        "report_date": report_date,
        "report_title": report_title,
        "org_name": org_name,
        "quarter": quarter,
        "rating": "强烈推荐",
        "max_price": None,
        "min_price": None,
        "eps": 73.49,
        "pe": 19.7,
        "roe": 34.0,
        "ev_ebitda": 13.8,
        "op_rt": 18741700.0,
        "op_pr": None,
        "tp": 12769400.0,
        "np": 9203400.0,
    }
    row.update(values)
    return row


def _major_news_row(pub_time, title, src="凤凰财经"):
    """One market-wide headline, shaped like Tushare's."""
    return {
        "title": title,
        "pub_time": pub_time,
        "src": src,
        "url": "https://finance.ifeng.com/c/8oe06Sjm0Sk",
    }


class TushareNews(unittest.TestCase):
    """The news vendor serves what was published in the window, and says what it left out."""

    def _news(self, fake, symbol="600519.SH", start="2025-11-01", end="2025-11-30"):
        """The rendered ticker news, with the fake client standing in for the network."""
        with mock.patch.object(tushare_news, "_client", return_value=fake):
            return tushare_news.get_tushare_news(symbol, start, end)

    def _global(self, fake, as_of="2025-11-30", look_back=None, limit=None):
        """The rendered global news, with the fake client standing in for the network."""
        with mock.patch.object(tushare_news, "_client", return_value=fake):
            return tushare_news.get_tushare_global_news(as_of, look_back, limit)

    def test_announcements_come_back_in_the_requested_window(self):
        """Rows outside [start_date, end_date] are dropped."""
        fake = _FakeNews(report_rc=[
            _report_rc_row("20251103", "窗口内的研报"),
            _report_rc_row("20251031", "窗口之前的研报"),
            _report_rc_row("20251201", "窗口之后的研报"),
        ])
        text = self._news(fake, start="2025-11-01", end="2025-11-30")
        self.assertIn("窗口内的研报", text)
        self.assertNotIn("窗口之前的研报", text)
        self.assertNotIn("窗口之后的研报", text)

    def test_a_row_keeps_its_title_and_date(self):
        """The printed row carries the announcement date and title."""
        fake = _FakeNews(report_rc=[
            _report_rc_row("20251130", "贵州茅台：新起点，目标理性进取"),
        ])
        text = self._news(fake)
        self.assertIn("### 贵州茅台：新起点，目标理性进取 (source: 招商证券)", text)
        self.assertIn("2025-11-30", text)

    def test_the_header_names_the_ticker_the_caller_passed(self):
        """The analyst asked about a ticker; the header says which ticker the code answers."""
        fake = _FakeNews(report_rc=[_report_rc_row("20251130", "贵州茅台")])
        text = self._news(fake, symbol="600519.sh")
        self.assertIn("## 600519.SH (from 600519.sh) News, from 2025-11-01 to 2025-11-30:", text)
        # And a ticker that already is the code is not repeated.
        text = self._news(fake, symbol="600519.SH")
        self.assertIn("## 600519.SH News, from 2025-11-01 to 2025-11-30:", text)

    def test_no_rows_raises_no_market_data(self):
        """Empty result -> NoMarketDataError, not an empty string."""
        fake = _FakeNews()
        with self.assertRaises(NoMarketDataError):
            self._news(fake)

    def test_an_empty_window_with_a_failed_report_feed_is_not_an_absence_of_news(self):
        """A feed that could not be served is not an absence of news.

        The analyst would read "no news" as a fact about the instrument, but
        the truth is that the feed failed, so the failure is raised as the
        engine's unavailable error rather than dressed up as an empty answer.
        """
        fake = _FakeNews(report_rc=[], unavailable=["report_rc"])
        with self.assertRaises(VendorUnavailableError):
            self._news(fake)

    def test_an_empty_window_with_a_served_feed_reads_as_an_absence(self):
        """The report feed answered and had nothing: that is a fact about the feed.

        The feed carries broker research reports and nothing else, so what was
        checked is the broker's research reports. The message must not say
        "no news": the exchange announcements and the research-report library
        this account cannot read are a different matter, and the analyst is
        told the data is unavailable rather than that the company had no news.
        """
        fake = _FakeNews(report_rc=[], major_news=[])
        with self.assertRaises(NoMarketDataError) as caught:
            self._news(fake)
        message = str(caught.exception)
        self.assertIn("no broker research report", message)
        self.assertIn("report_rc", message)
        self.assertNotIn("returned no news", message)

    def test_the_empty_ticker_news_names_the_interfaces_the_account_cannot_read(self):
        """The account can read the market-wide headline feed; it cannot read these.

        Saying it cannot read "the headlines" is false -- it reads the headline
        feed every run -- and a reader who took the message at face value would
        not ask for the market-wide news.
        """
        fake = _FakeNews(report_rc=[])
        with self.assertRaises(NoMarketDataError) as caught:
            self._news(fake)
        message = str(caught.exception)
        self.assertIn("anns_d", message)
        self.assertIn("research_report", message)
        self.assertNotIn("the headlines this account cannot read", message)

    def test_the_empty_ticker_news_says_the_feed_was_capped(self):
        """A capped report feed may have dropped a report published in the window.

        The claim that there was no research report is a claim about the feed's
        rows; when the feed was cut off at its cap, the rows it dropped may
        include one published inside the window.
        """
        fake = _FakeNews(report_rc=[], capped=["report_rc"])
        with self.assertRaises(NoMarketDataError) as caught:
            self._news(fake)
        self.assertIn("came back at its cap of 3000 rows", str(caught.exception))

    def test_one_report_is_one_entry_however_many_quarters_it_covers(self):
        """A report arrives as one row per forecast quarter; it is one entry."""
        fake = _FakeNews(report_rc=[
            _report_rc_row("20251130", "贵州茅台：新起点，目标理性进取", quarter="2027Q4", eps=76.96),
            _report_rc_row("20251130", "贵州茅台：新起点，目标理性进取", quarter="2026Q4", eps=73.49),
        ])
        text = self._news(fake)
        self.assertEqual(text.count("### 贵州茅台：新起点，目标理性进取 (source: 招商证券)"), 1)
        # Both forecast quarters are in it: the report is not split into two.
        self.assertIn("2027Q4", text)
        self.assertIn("2026Q4", text)

    def test_a_second_broker_on_the_same_day_is_a_second_entry(self):
        """Two brokers publishing on one day are two reports, even under one title."""
        fake = _FakeNews(report_rc=[
            _report_rc_row("20251130", "贵州茅台：新起点", org_name="招商证券"),
            _report_rc_row("20251130", "贵州茅台：新起点", org_name="中信证券"),
        ])
        text = self._news(fake)
        self.assertEqual(text.count("### "), 2)
        self.assertIn("### 贵州茅台：新起点 (source: 招商证券)", text)
        self.assertIn("### 贵州茅台：新起点 (source: 中信证券)", text)

    def test_a_second_title_from_the_same_broker_is_a_second_entry(self):
        """One broker publishing two reports on one day is two reports."""
        fake = _FakeNews(report_rc=[
            _report_rc_row("20251130", "研报甲"),
            _report_rc_row("20251130", "研报乙"),
        ])
        text = self._news(fake)
        self.assertEqual(text.count("### "), 2)
        self.assertIn("### 研报甲 (source: 招商证券)", text)
        self.assertIn("### 研报乙 (source: 招商证券)", text)

    def test_the_same_title_on_another_day_is_a_second_entry(self):
        """The report's date is part of what makes it a report."""
        fake = _FakeNews(report_rc=[
            _report_rc_row("20251129", "贵州茅台：新起点"),
            _report_rc_row("20251130", "贵州茅台：新起点"),
        ])
        text = self._news(fake)
        self.assertEqual(text.count("### "), 2)

    def test_the_forecast_amounts_are_printed_in_millions(self):
        """Tushare's forecast amounts are in 万元; the analyst reads them in millions."""
        fake = _FakeNews(report_rc=[
            _report_rc_row("20251130", "贵州茅台", op_rt=19682800.0, op_pr=12777600.0,
                           tp=12766600.0, np=9230200.0),
        ])
        text = self._news(fake)
        self.assertIn("revenue: 196828 CNY mn", text)
        self.assertIn("operating profit: 127776 CNY mn", text)
        self.assertIn("total profit: 127666 CNY mn", text)
        self.assertIn("net profit: 92302 CNY mn", text)
        # The 万元 figure itself is not printed: it reads as a dirty number.
        self.assertNotIn("19682800", text)

    def test_the_per_share_figures_stay_in_yuan(self):
        """EPS and the target price are per-share figures: they stay in yuan."""
        fake = _FakeNews(report_rc=[
            _report_rc_row("20251130", "贵州茅台", eps=76.96, max_price=1800.0, min_price=1600.0),
        ])
        text = self._news(fake)
        self.assertIn("eps: 76.96 CNY/share", text)
        self.assertIn("target price: 1600.00-1800.00 CNY", text)

    def test_a_forecast_the_broker_left_out_says_so(self):
        """A missing forecast is not a zero: it says that the broker did not give it."""
        fake = _FakeNews(report_rc=[
            _report_rc_row("20251130", "贵州茅台", op_pr=None, max_price=None, min_price=None),
        ])
        text = self._news(fake)
        self.assertIn("operating profit: n/a CNY mn", text)
        self.assertIn("target price: n/a CNY", text)

    def test_the_request_carries_the_window_and_the_tushare_spelling(self):
        """The window is asked for: a query without one comes back at the row cap."""
        fake = _FakeNews(report_rc=[_report_rc_row("20251130", "贵州茅台")])
        self._news(fake, symbol="600519.sh", start="2025-11-01", end="2025-11-30")
        asked = [params for name, params, _ in fake.calls if name == "report_rc"]
        self.assertEqual(len(asked), 1)
        self.assertEqual(asked[0]["ts_code"], "600519.SH")
        self.assertEqual(asked[0]["start_date"], "20251101")
        self.assertEqual(asked[0]["end_date"], "20251130")

    def test_the_request_asks_for_the_columns_the_vendor_reads(self):
        """The field lists are the requests' contract, so their spelling is pinned here."""
        fake = _FakeNews(report_rc=[_report_rc_row("20251130", "贵州茅台")])
        self._news(fake)
        asked = {name: fields for name, _, fields in fake.calls}
        self.assertEqual(
            asked["report_rc"],
            "ts_code,name,report_date,report_title,org_name,quarter,rating,max_price,"
            "min_price,eps,pe,roe,ev_ebitda,op_rt,op_pr,tp,np",
        )
        # The headline feed is not asked for here at all.
        self.assertNotIn("major_news", asked)

    def test_the_answer_is_limited_and_says_how_many_were_left_out(self):
        """A truncated answer says what it left out: a silent cut reads as the whole."""
        fake = _FakeNews(report_rc=[
            _report_rc_row(f"202511{day:02d}", f"研报{day}") for day in range(1, 6)
        ])
        with mock.patch.object(tushare_news, "get_config", return_value={"news_article_limit": 2}):
            text = self._news(fake)
        self.assertEqual(text.count("### "), 2)
        self.assertIn("3 more news entries were not shown", text)

    def test_the_reports_are_cut_to_the_limit_and_the_headlines_are_not_asked_for(self):
        """The limit cuts the reports, and the headline feed is never asked for it.

        The headline feed is the market's, not the instrument's, and a capped
        headline window costs the client several calls to split and merge.
        """
        fake = _FakeNews(
            report_rc=[_report_rc_row(f"202511{day:02d}", f"研报{day}") for day in range(1, 6)],
            major_news=[_major_news_row("2025-11-30 09:00:00", "市场头条")],
        )
        with mock.patch.object(tushare_news, "get_config", return_value={"news_article_limit": 2}):
            text = self._news(fake)
        asked = [name for name, _, _ in fake.calls]
        self.assertNotIn("major_news", asked)
        self.assertEqual(text.count("### "), 2)
        # And the cut is said out loud: a silent cut reads as the whole.
        self.assertIn("3 more news entries were not shown", text)

    def test_the_ticker_news_never_asks_for_the_market_headlines(self):
        """The headline feed is market-wide: it says nothing about the ticker.

        A live run put a headline about another company's acquisition into the
        answer for 600519.SH. The per-ticker feed is the broker research
        reports and nothing else: the market headlines belong to the global
        feed, so the ticker answer must not carry them and must not spend the
        headline interface's quota on them.
        """
        fake = _FakeNews(
            report_rc=[_report_rc_row("20251130", "贵州茅台")],
            major_news=[_major_news_row("2025-11-27 23:58:13", "零跑董事长回应一汽入股")],
        )
        text = self._news(fake)
        asked = [name for name, _, _ in fake.calls]
        self.assertEqual(asked, ["report_rc"])
        self.assertNotIn("零跑董事长回应一汽入股", text)
        # The research report itself is still in the answer.
        self.assertIn("贵州茅台", text)

    def test_a_future_window_ends_on_the_as_of_date(self):
        """Asking for tomorrow must not fetch tomorrow's report."""
        today = FIXED_TODAY
        tomorrow = today + timedelta(days=1)
        fake = _FakeNews(report_rc=[_report_rc_row(today.strftime("%Y%m%d"), "今天的研报")])
        # The vendor reads "today" from the clock; the clock is pinned here, so a run
        # that crosses midnight cannot change the answer.
        with mock.patch.object(tushare_client, "date", _FixedClock):
            self._news(fake, start=today.isoformat(), end=tomorrow.isoformat())
        asked = [params for name, params, _ in fake.calls if name == "report_rc"]
        self.assertEqual(asked[0]["end_date"], today.strftime("%Y%m%d"))

    def test_the_market_headlines_are_labelled_as_market_wide(self):
        """The headline feed carries no ticker: its headlines are about no instrument."""
        fake = _FakeNews(
            major_news=[_major_news_row("2025-11-27 23:58:13", "零跑董事长回应一汽入股")],
        )
        text = self._global(fake, as_of="2025-11-27", look_back=7)
        self.assertIn("零跑董事长回应一汽入股", text)
        self.assertIn("market-wide headline", text)

    def test_a_whole_feed_is_not_reported_as_truncated(self):
        """The client splits a capped window and merges the halves: the answer is whole.

        A window of 800 headlines comes back whole, so the answer must not
        claim that older headlines may be missing -- none are, and saying so
        would be a falsehood about the feed.
        """
        fake = _FakeNews(
            major_news=[_major_news_row("2025-11-30 09:00:00", f"头条{n}") for n in range(800)],
        )
        with mock.patch.object(tushare_news, "get_config", return_value={"global_news_article_limit": 1000}):
            text = self._global(fake, as_of="2025-11-30", look_back=7)
        # Every headline is in the answer, and the answer says none is missing.
        self.assertEqual(text.count("### "), 800)
        self.assertNotIn("may be missing", text)
        self.assertNotIn("at most 800", text)

    def test_a_capped_feed_is_answered_and_says_what_may_be_missing(self):
        """A window at the feed's cap is an answer with a note, not a failure.

        On a busy day one day of headlines exceeds the cap, so there is no
        window left to split. The answer serves the headlines the feed kept and
        says that some of the window's headlines may be missing -- and says that
        the count of the missing ones is not known.
        """
        fake = _FakeNews(
            major_news=[_major_news_row("2025-11-27 23:58:13", "头条")],
            capped=["major_news"],
        )
        text = self._global(fake, as_of="2025-11-27", look_back=7)
        self.assertIn("头条", text)
        self.assertIn("came back at its cap of 800 rows", text)
        self.assertIn("may be missing", text)
        self.assertIn("does not say how many it dropped", text)

    def test_the_headline_note_says_the_feed_keeps_the_newest_rows(self):
        """That one was measured: the probe output shows the newest slice kept."""
        fake = _FakeNews(
            major_news=[_major_news_row("2025-11-27 23:58:13", "头条")],
            capped=["major_news"],
        )
        text = self._global(fake, as_of="2025-11-27", look_back=7)
        self.assertIn("keeps the newest rows", text)

    def test_the_research_report_note_does_not_claim_which_end_the_feed_keeps(self):
        """Only the headline feed was measured keeping the newest rows.

        The research-report query never reached its cap, so which end it keeps
        is unmeasured, and the answer must not claim it.
        """
        fake = _FakeNews(
            report_rc=[_report_rc_row("20251130", "贵州茅台")],
            capped=["report_rc"],
        )
        text = self._news(fake)
        self.assertIn("came back at its cap of 3000 rows", text)
        self.assertNotIn("newest rows", text)

    def test_an_empty_global_answer_says_the_feed_was_capped(self):
        """A capped feed that kept nothing in the window must not claim there was none.

        The cap dropped rows the desk does not count, so "no market-wide
        headlines found" would be a claim of absence the desk knows may be
        false.
        """
        fake = _FakeNews(major_news=[], capped=["major_news"])
        text = self._global(fake, as_of="2025-11-30", look_back=7)
        self.assertNotIn("No market-wide headlines found", text)
        self.assertIn("came back at its cap of 800 rows", text)

    def test_a_capped_research_report_window_says_what_may_be_missing(self):
        """The ticker feed says it too: a short answer must not read as the whole."""
        fake = _FakeNews(
            report_rc=[_report_rc_row("20251130", "贵州茅台")],
            capped=["report_rc"],
        )
        text = self._news(fake)
        self.assertIn("贵州茅台", text)
        self.assertIn("came back at its cap of 3000 rows", text)
        self.assertIn("may be missing", text)

    def test_a_rating_the_broker_did_not_give_is_printed_as_not_available(self):
        """Tushare writes "无" for a missing rating; it is the absence of one.

        An English report that prints it raw reads as a rating called "none".
        """
        fake = _FakeNews(report_rc=[_report_rc_row("20251130", "贵州茅台", rating="无")])
        text = self._news(fake)
        self.assertIn("rating: n/a", text)
        self.assertNotIn("无", text)

    def test_a_global_feed_that_cannot_be_served_whole_is_not_served_short(self):
        """The client's raise is the honest signal: a cut feed is not served as if it were whole."""
        fake = _FakeNews(major_news=[], unavailable=["major_news"])
        with self.assertRaises(VendorUnavailableError):
            self._global(fake, as_of="2025-11-30", look_back=7)

    def test_the_global_news_covers_the_look_back_window(self):
        """The window reaches back from the as-of date, and the rows are filtered on it."""
        fake = _FakeNews(major_news=[
            _major_news_row("2025-11-28 09:00:00", "窗口内的头条"),
            _major_news_row("2025-11-20 09:00:00", "窗口之前的头条"),
        ])
        text = self._global(fake, as_of="2025-11-30", look_back=7)
        self.assertIn("窗口内的头条", text)
        self.assertNotIn("窗口之前的头条", text)
        asked = [params for name, params, _ in fake.calls if name == "major_news"]
        self.assertEqual(asked[0]["start_date"], "20251123")
        self.assertEqual(asked[0]["end_date"], "20251130")

    def test_the_global_news_header_matches_the_us_path(self):
        """The analyst reads this answer in place of the Yahoo vendor's."""
        fake = _FakeNews(major_news=[_major_news_row("2025-11-28 09:00:00", "宏观头条")])
        text = self._global(fake, as_of="2025-11-30", look_back=7)
        self.assertIn("## Global Market News, from 2025-11-23 to 2025-11-30:", text)

    def test_the_global_news_defaults_come_from_the_engine_config(self):
        """The window and the number of headlines come from the config when not given."""
        fake = _FakeNews(major_news=[
            _major_news_row(f"2025-11-{day:02d} 09:00:00", f"头条{day}") for day in (30, 29, 28)
        ])
        with mock.patch.object(tushare_news, "get_config",
                               return_value={"global_news_lookback_days": 3,
                                             "global_news_article_limit": 2}):
            text = self._global(fake, as_of="2025-11-30")
        self.assertIn("## Global Market News, from 2025-11-27 to 2025-11-30:", text)
        self.assertEqual(text.count("### "), 2)
        self.assertIn("1 more news entry was not shown", text)

    def test_the_global_news_is_limited_and_says_how_many_were_left_out(self):
        """A truncated answer says what it left out: a silent cut reads as the whole."""
        fake = _FakeNews(major_news=[
            _major_news_row(f"2025-11-{day:02d} 09:00:00", f"头条{day}") for day in (28, 27, 26)
        ])
        text = self._global(fake, as_of="2025-11-30", look_back=7, limit=2)
        self.assertEqual(text.count("### "), 2)
        self.assertIn("1 more news entry was not shown", text)

    def test_the_global_news_says_when_the_window_holds_no_news(self):
        """No headline in the window is an answer, not a failure.

        What was checked is the market-wide headline feed, so the answer says
        that: it must not claim the market was quiet.
        """
        fake = _FakeNews(major_news=[])
        text = self._global(fake, as_of="2025-11-30", look_back=7)
        self.assertIn("No market-wide headlines found between 2025-11-23 and 2025-11-30", text)
        self.assertNotIn("No global news found", text)

    def test_the_global_news_is_fetched_once_and_read_from_the_store_afterwards(self):
        """The headline feed allows 40 calls a day; the second run must not spend one.

        The feed keeps only its newest rows, so the old end of the window can
        never be fetched again: asking for it again is a wasted call. The
        store holds the window, and the rest of the day's runs read it from
        there.
        """
        calls = []

        def post(self, api_name, params, fields=""):
            calls.append((api_name, dict(params), fields))
            return _payload(
                ["title", "pub_time", "src", "url"],
                [["宏观头条", "2025-11-28 09:00:00", "凤凰财经", "https://example.com/x"]],
            )

        with tempfile.TemporaryDirectory() as tmp:
            store = tushare_store.TushareStore(root=Path(tmp))
            with mock.patch.object(tushare_client, "_store", return_value=store), \
                    mock.patch.object(tushare_news, "_CLIENT", None), \
                    mock.patch.dict(os.environ, {"TUSHARE_TOKEN": "test-token"}), \
                    mock.patch.object(tushare_client.TushareClient, "_post", post):
                first = tushare_news.get_tushare_global_news("2025-11-30", 7, 10)
                second = tushare_news.get_tushare_global_news("2025-11-30", 7, 10)
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 1, "the window was fetched once")
        self.assertEqual(calls[0][1]["start_date"], "20251123")
        self.assertEqual(calls[0][1]["end_date"], "20251130")

    def test_a_capped_global_feed_still_says_the_window_may_hold_more(self):
        """The note does not disappear because the answer came from the store.

        The window holds as many headlines as the feed's cap allows, so it
        may hold more than the desk has: the answer says so, whether the
        rows came from the vendor or from the store.
        """
        calls = []

        def post(self, api_name, params, fields=""):
            calls.append((api_name, dict(params), fields))
            items = [[f"头条{n}", "2025-11-28 09:00:00", "凤凰财经", "https://example.com/x"]
                     for n in range(800)]
            return _payload(["title", "pub_time", "src", "url"], items)

        with tempfile.TemporaryDirectory() as tmp:
            store = tushare_store.TushareStore(root=Path(tmp))
            with mock.patch.object(tushare_client, "_store", return_value=store), \
                    mock.patch.object(tushare_news, "_CLIENT", None), \
                    mock.patch.dict(os.environ, {"TUSHARE_TOKEN": "test-token"}), \
                    mock.patch.object(tushare_client.TushareClient, "_post", post), \
                    mock.patch.object(tushare_news, "get_config",
                                      return_value={"global_news_article_limit": 1000}):
                first = tushare_news.get_tushare_global_news("2025-11-30", 7, 10)
                second = tushare_news.get_tushare_global_news("2025-11-30", 7, 10)
        self.assertIn("came back at its cap of 800 rows", first)
        self.assertIn("came back at its cap of 800 rows", second)
        self.assertEqual(len(calls), 3, "the window and its two halves, and no more")

    def test_the_headlines_go_through_the_store_without_a_ticker(self):
        """The headline feed is the market's: it goes into the store's market directory.

        The spec is the feed's own -- it says how its rows are told apart and
        how fresh they must be -- and there is no ticker to name.
        """
        fake = _FakeNews(major_news=[_major_news_row("2025-11-27 23:58:13", "零跑董事长回应一汽入股")])

        self._global(fake, as_of="2025-11-27", look_back=7)

        api_name, params, spec, ts_code, fields = fake.stored[0]
        self.assertEqual(api_name, "major_news")
        self.assertIs(spec, tushare_store.SPECS["major_news"])
        self.assertEqual(ts_code, "", "the headline feed belongs to no ticker")
        self.assertEqual(fields, tushare_news.MAJOR_NEWS_FIELDS)


class TushareReportsStore(unittest.TestCase):
    """The broker research reports are kept in the store, one row per forecast quarter."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = tushare_store.TushareStore(root=self.root)
        patcher = mock.patch.object(tushare_client, "_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _client(self, batches):
        """A client whose transport answers with the report rows of each batch.

        The batches are used in order and the last one answers every call
        after it, so a test can say what the feed holds at one moment and what
        it holds later.
        """
        calls = []
        pending = [list(batch) for batch in batches]

        def post(api_name, params, fields=""):
            calls.append((api_name, dict(params), fields))
            if api_name == "stock_basic":
                # The ticker's Chinese name, for the directory the rows go to.
                return _payload(["ts_code", "name"], [[params.get("ts_code"), "贵州茅台"]])
            batch = pending.pop(0)
            if not pending:
                pending.append(batch)
            asked = [name for name in fields.split(",") if name]
            window = [row for row in batch
                      if params["start_date"] <= row["report_date"] <= params["end_date"]]
            return _payload(asked, [[row.get(name) for name in asked] for row in window])

        client = tushare_client.TushareClient(token="test-token")
        client._post = post
        return client, calls

    def _news(self, client, symbol="600519.SH", start="2025-11-01", end="2025-11-30"):
        """The rendered ticker news, with the real client standing in for the network."""
        with mock.patch.object(tushare_news, "_client", return_value=client):
            return tushare_news.get_tushare_news(symbol, start, end)

    def test_one_report_with_several_quarters_is_still_one_entry(self):
        """The store keeps one row per forecast quarter; the answer is still one report.

        A report of 2025-11-30 arrives as its 2027Q4 row and as its 2026Q4
        row, and the two rows are one report to the analyst.
        """
        title = "贵州茅台：新起点，目标理性进取"
        client, calls = self._client([[
            _report_rc_row("20251130", title, quarter="2027Q4", eps=76.96),
            _report_rc_row("20251130", title, quarter="2026Q4", eps=73.49),
        ]])

        text = self._news(client)

        self.assertEqual(text.count(f"### {title}"), 1, "one report is one entry")
        self.assertIn("2027Q4", text)
        self.assertIn("2026Q4", text)

    def test_the_second_run_asks_only_for_the_gap(self):
        """A window the store holds is not fetched again: only its newest days are.

        The number of calls must not grow with the width of the window: a run
        that asks for a month of reports and a run that asks for a week of
        them must cost the same the second time.
        """
        client, calls = self._client([[_report_rc_row("20251130", "研报")]])

        self._news(client)
        self._news(client)

        asked = [params for name, params, _ in calls if name == "report_rc"]
        self.assertEqual(len(asked), 2, "one call per window")
        self.assertEqual((asked[0]["start_date"], asked[0]["end_date"]),
                         ("20251101", "20251130"), "the whole window the first time")
        self.assertEqual((asked[1]["start_date"], asked[1]["end_date"]),
                         ("20251126", "20251130"), "the tail of it the second time")

    def test_a_report_published_during_the_day_is_in_the_answer_of_a_later_run(self):
        """The newest days are fetched again every time.

        A report published during the day must be in the answer of the run
        that follows it, and the reports of yesterday must still be there.
        """
        client, calls = self._client([
            [_report_rc_row("20251129", "昨天的研报")],
            [_report_rc_row("20251129", "昨天的研报"), _report_rc_row("20251130", "当天的研报")],
        ])

        first = self._news(client)
        second = self._news(client)

        self.assertIn("昨天的研报", first)
        self.assertNotIn("当天的研报", first, "it had not been published yet")
        self.assertIn("当天的研报", second, "a report of today is in the later run's answer")
        self.assertIn("昨天的研报", second, "and the older report is still there")

    def test_the_reports_are_stored_once(self):
        """The store keys a report by (date, broker, title, quarter).

        The same report fetched twice is one row per forecast quarter, not one
        row per run.
        """
        client, calls = self._client([[
            _report_rc_row("20251130", "研报", quarter="2026Q4"),
            _report_rc_row("20251130", "研报", quarter="2027Q4"),
        ]])

        self._news(client)
        self._news(client)

        stored = self.store.read("600519.SH", "report_rc")
        self.assertEqual(len(stored), 2, "one row per forecast quarter, not one per run")
        self.assertEqual([row["quarter"] for row in stored], ["2026Q4", "2027Q4"])


class TushareWiring(unittest.TestCase):
    """The engine must be able to reach the vendor, and a run must be able to ask for it.

    The imports are inside the tests, so a failure names the module that is missing
    instead of stopping the whole file from being collected.
    """

    def test_the_variant_is_listed_for_the_ui(self):
        """VARIANTS carries a tushare_cn entry with a label and a detail."""
        from deskapp.variants import VARIANTS, ensure_available

        entry = VARIANTS["tushare_cn"]
        self.assertTrue(entry["label"])
        self.assertTrue(entry["detail"])
        # The run path takes the same id: ensure_available refuses an unknown one.
        ensure_available("tushare_cn")

    def test_the_variant_detail_names_what_the_vendor_serves(self):
        """The detail names the news the vendor serves: broker research reports and headlines.

        The account has no permission for the announcement interface, so a detail that
        promised 公告 would be a false statement about every A-share run that reads it.
        """
        from deskapp.variants import VARIANTS

        detail = VARIANTS["tushare_cn"]["detail"]
        self.assertIn("研报", detail)
        self.assertIn("快讯", detail)
        self.assertNotIn("公告走", detail)  # announcements are not served, so they are not claimed

    def test_the_variant_routes_every_tushare_method(self):
        """engine_config(variant="tushare_cn") names tushare for every method in TUSHARE_METHODS."""
        from deskapp.settings import engine_config
        from deskapp.tushare_vendor import TUSHARE_METHODS

        cfg = engine_config(1, "deepseek-v4-pro", "deepseek-v4-flash", variant="tushare_cn")
        self.assertEqual(cfg["tool_vendors"], {m: "tushare" for m in TUSHARE_METHODS})

    def test_a_run_without_the_variant_keeps_the_default_vendors(self):
        """tool_vendors stays empty by default, so the US path is untouched."""
        from deskapp.settings import engine_config

        cfg = engine_config(1, "deepseek-v4-pro", "deepseek-v4-flash")
        self.assertEqual(cfg.get("tool_vendors"), {})

    def test_the_token_is_allowlisted(self):
        """TUSHARE_TOKEN is in KEY_ALLOWLIST, so load_keys() will read it from .env."""
        from deskapp.settings import KEY_ALLOWLIST

        self.assertIn("TUSHARE_TOKEN", KEY_ALLOWLIST)

    def test_install_registers_the_vendor_in_the_engine(self):
        """After install_tushare_vendor(), the engine's VENDOR_METHODS carry a 'tushare' key."""
        try:
            from tradingagents.dataflows import router as interface  # 0.5.1 renamed interface to router
        except ImportError:
            from tradingagents.dataflows import interface
        from deskapp.tushare_vendor import TUSHARE_METHODS, install_tushare_vendor

        count = install_tushare_vendor()
        self.assertEqual(count, len(TUSHARE_METHODS))
        for method in TUSHARE_METHODS:
            self.assertIn("tushare", interface.VENDOR_METHODS[method])
            # The engine routes by category: a method it cannot categorise is refused.
            self.assertTrue(interface.get_category_for_method(method))
        # The key names the Tushare implementation, not a copy of another vendor's.
        self.assertIs(interface.VENDOR_METHODS["get_stock_data"]["tushare"], TUSHARE_METHODS["get_stock_data"])

    def test_the_fundamentals_function_takes_the_ticker_and_the_as_of_date_first(self):
        """The variant wrapper calls the vendor positionally: fn(ticker, curr_date)."""
        import inspect

        from deskapp.tushare_vendor import TUSHARE_METHODS

        params = list(inspect.signature(TUSHARE_METHODS["get_fundamentals"]).parameters)
        self.assertEqual(params[:2], ["ticker", "as_of_date"])

    def test_the_app_registers_the_vendor_when_it_starts(self):
        """The desk installs the vendor at startup, so no run can start without it.

        The router reads the implementation out of the engine's table when it routes
        a call, so a run that asks for the vendor before it is installed is refused.
        """
        import asyncio

        from deskapp import api

        async def _start():
            async with api.lifespan(api.app):
                pass

        loop_before = api.bus.loop
        try:
            with mock.patch.object(api, "install_tushare_vendor") as install, \
                    mock.patch.object(api, "store"), \
                    mock.patch.object(api, "RunManager"), \
                    mock.patch.object(api, "BacktestManager"), \
                    mock.patch.object(api.aihf, "describe", return_value={"installed": False}):
                asyncio.run(_start())
        finally:
            api.bus.loop = loop_before
        install.assert_called_once_with()


class TushareEndToEnd(unittest.TestCase):
    """The whole chain, offline: a run configured for Tushare reaches the Tushare code.

    Three links have to hold at once for an A-share run to be served by Tushare: the
    variant names the vendor, the vendor is registered in the engine's table, and the
    engine's own router picks the implementation. This test walks the chain the desk
    walks -- the run config from settings.py, the registration from tushare_vendor.py,
    the router from the engine -- with the network replaced by a stand-in client, so a
    break in any link of it is a failing test here and not a live run that quietly
    serves another provider's data.
    """

    def test_a_run_configured_for_tushare_reaches_the_tushare_implementation(self):
        """engine_config(variant='tushare_cn') + route_to_vendor lands on the Tushare function.

        Install the vendor, build the run config, then call the engine's router
        with a stubbed client and assert the Tushare implementation was used.
        """
        try:
            from tradingagents.dataflows import router as interface  # 0.5.1 renamed interface to router
        except ImportError:
            from tradingagents.dataflows import interface
        from deskapp.runconfig import CURRENT_CONFIG, install_run_config
        from deskapp.settings import engine_config
        from deskapp.tushare_vendor import install_tushare_vendor

        # The desk registers the vendor when the app starts; the router reads the
        # implementation out of the engine's table when it routes a call.
        install_tushare_vendor()

        # The config the desk builds for a run on the A-share path.
        config = engine_config(1, "deepseek-v4-pro", "deepseek-v4-flash", variant="tushare_cn")

        # The run's config travels in a context variable and the engine's get_config
        # reads it first (see deskapp/runconfig.py), the way the desk's runner sets it.
        install_run_config()
        token = CURRENT_CONFIG.set(config)
        try:
            # The variant names the vendor for this method, so the router has one chain
            # to walk and no other provider can answer in its place.
            self.assertEqual(interface.get_vendor("core_stock_apis", "get_stock_data"), "tushare")

            fake = _FakeMarket(daily=_weekday_bars(date(2024, 6, 10), 5),
                               factors=_weekday_factors(date(2024, 6, 10), 5))
            with mock.patch.object(tushare_market, "_client", return_value=fake):
                answer = interface.route_to_vendor("get_stock_data", "600519.SH", "2024-06-03", "2024-06-10")
        finally:
            CURRENT_CONFIG.reset(token)

        # The Tushare implementation answered: it asked Tushare's own interfaces for the
        # bars and the adjustment factors, and it printed the Tushare table, on the
        # adjustment basis that was in force on the as-of date.
        self.assertEqual([name for name, _, _ in fake.calls], ["daily", "adj_factor"])
        self.assertIn("# Stock data for 600519.SH from 2024-06-03 to 2024-06-10", answer)
        self.assertIn("adjusted with the factor in force on 2024-06-10", answer)


class RunVariant(unittest.TestCase):
    """A live run carries a variant: the one the request names, or the A-share path.

    The desk starts one run per ticker, so each ticker is its own run and can carry its
    own variant. The manager is a mock: no run starts, no key is read, no network is touched.
    """

    def setUp(self):
        from deskapp import api

        self.api = api
        self.manager = mock.Mock()
        self.manager.submit.side_effect = lambda *a, **k: f"run-{len(self.manager.submit.call_args_list)}"
        manager_patch = mock.patch.object(api, "manager", self.manager)
        manager_patch.start()
        self.addCleanup(manager_patch.stop)
        keys = mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"})
        keys.start()
        self.addCleanup(keys.stop)

    def variants_asked_for(self, tickers, variant=""):
        """The variants the manager was asked for, one per ticker."""
        self.manager.submit.reset_mock()
        self.api.create_runs(self.api.RunRequest(tickers=list(tickers), variant=variant))
        return [call.kwargs.get("variant") for call in self.manager.submit.call_args_list]

    def test_the_variant_the_request_names_reaches_the_manager(self):
        """The run carries the variant the caller asked for."""
        self.assertEqual(self.variants_asked_for(["AAPL", "600519.SH"], "tushare_cn"), ["tushare_cn", "tushare_cn"])

    def test_a_named_variant_wins_over_the_a_share_default(self):
        """A named variant is used whatever the ticker is; the default only fills a gap."""
        self.assertEqual(self.variants_asked_for(["600519.SH"], "units_labeled"), ["units_labeled"])

    def test_an_a_share_ticker_without_a_variant_gets_the_tushare_variant(self):
        """A run on an A-share code with no variant of its own takes the Tushare path."""
        self.assertEqual(self.variants_asked_for(["600519.SH", "000001.sz"]), ["tushare_cn", "tushare_cn"])

    def test_a_us_ticker_without_a_variant_keeps_the_stock_framework(self):
        """A US ticker with no variant runs as it always has."""
        self.assertEqual(self.variants_asked_for(["AAPL", "NVDA"]), ["", ""])

    def test_the_yahoo_shanghai_spelling_takes_the_tushare_path(self):
        """The two spellings name one instrument, so they must not reach two vendors.

        Yahoo's .SS spelling is what the engine's own symbols.py uses for
        Shanghai, and what the desk's own answers quote back. Serving it from
        Yahoo and .SH from Tushare would put two different vintages of the same
        company in front of the analyst.
        """
        self.assertEqual(self.variants_asked_for(["600519.SS"]), ["tushare_cn"])

    def test_an_unknown_variant_is_refused_the_way_the_backtest_refuses_one(self):
        """The run path refuses an unknown variant exactly like the backtest path does."""
        with self.assertRaises(HTTPException) as run_error:
            self.api.create_runs(self.api.RunRequest(tickers=["AAPL"], variant="no_such_variant"))
        with mock.patch.object(self.api, "weekly_dates", return_value=["2024-01-05"]):
            with self.assertRaises(HTTPException) as backtest_error:
                self.api.create_backtest(self.api.BacktestRequest(
                    name="t", tickers=["AAPL"], start="2024-01-05", end="2024-02-02", budget_usd=1.0,
                    variant="no_such_variant"))
        self.assertEqual(run_error.exception.status_code, 400)
        self.assertEqual(run_error.exception.status_code, backtest_error.exception.status_code)
        self.assertEqual(run_error.exception.detail, backtest_error.exception.detail)
        self.manager.submit.assert_not_called()


class BacktestVariant(unittest.TestCase):
    """A backtest takes the same path a New run takes.

    A backtest runs every ticker through one variant, so the A-share path can
    only be applied when every ticker is an A-share.
    """

    def setUp(self):
        from deskapp import api

        self.api = api
        self.backtests = mock.Mock()
        self.backtests.create.return_value = {"id": "bt-1"}
        patcher = mock.patch.object(api, "backtests", self.backtests)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The trading calendar is fetched from Yahoo; the backtest's dates are
        # not what this test is about.
        dates = mock.patch.object(api, "weekly_dates", return_value=["2024-01-05", "2024-01-12"])
        dates.start()
        self.addCleanup(dates.stop)

    def _variant(self, tickers, variant=""):
        """The variant a backtest on these tickers was created with."""
        self.api.create_backtest(self.api.BacktestRequest(
            name="t", tickers=list(tickers), start="2024-01-05", end="2024-02-02",
            budget_usd=1.0, variant=variant))
        return self.backtests.create.call_args.kwargs.get("variant")

    def test_a_backtest_on_an_a_share_takes_the_tushare_path(self):
        """The same ticker must not behave differently in the two entry points.

        A backtest on 600519.SH with no variant of its own went to Yahoo and
        came back with nothing, while a New run on it took the Tushare path.
        """
        self.assertEqual(self._variant(["600519.SH"]), "tushare_cn")

    def test_a_vendor_that_cannot_answer_is_the_desks_message(self):
        """A vendor failure is an HTTP error with the reason, not a 500.

        The trading calendar is what the grid is made of, so a backtest
        cannot start without it -- but the caller is told why.
        """
        with mock.patch.object(self.api, "weekly_dates",
                               side_effect=VendorUnavailableError("the quota is spent")):
            with self.assertRaises(HTTPException) as caught:
                self.api.create_backtest(self.api.BacktestRequest(
                    name="t", tickers=["600519.SH"], start="2024-01-05", end="2024-02-02",
                    budget_usd=1.0))
        self.assertEqual(caught.exception.status_code, 502)
        self.assertIn("quota", str(caught.exception.detail))

    def test_the_prices_note_says_what_each_path_traded_on(self):
        """The replay's prices are named per path: an A-share replay is not Yahoo's."""
        from deskapp import api

        self.assertIn("Tushare", api._prices_note("tushare_cn"))
        self.assertIn("store", api._prices_note("tushare_cn"))
        self.assertIn("Yahoo", api._prices_note("prompt_pre1196"))

    def test_a_backtest_on_the_yahoo_shanghai_spelling_takes_the_tushare_path(self):
        self.assertEqual(self._variant(["600519.SS"]), "tushare_cn")

    def test_a_backtest_on_a_us_ticker_keeps_the_stock_framework(self):
        self.assertEqual(self._variant(["AAPL", "NVDA"]), "")

    def test_a_backtest_that_mixes_an_a_share_with_another_market_is_refused(self):
        """One vendor cannot serve both, so the backtest is refused rather than half-served."""
        with self.assertRaises(HTTPException) as caught:
            self._variant(["600519.SH", "AAPL"])
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("600519.SH", caught.exception.detail)
        self.backtests.create.assert_not_called()

    def test_a_named_variant_still_wins_on_the_backtest_path(self):
        """A named variant is the caller's choice, as it is on the New-run path."""
        self.assertEqual(self._variant(["600519.SH"], "units_labeled"), "units_labeled")


class OneClientPerModule(unittest.TestCase):
    """Every call in a vendor module goes through one client.

    The client paces the calls against the account's limit, and it does that by
    keeping the time of its last request: a client built per call has no last
    request, so it never waits and the pacing never runs.
    """

    def test_the_market_module_builds_one_client(self):
        with mock.patch.object(tushare_market, "_CLIENT", None), \
                mock.patch.object(tushare_market, "TushareClient") as client_class:
            client_class.return_value = _FakeMarket(
                daily=_weekday_bars(date(2024, 6, 10), 5),
                factors=_weekday_factors(date(2024, 6, 10), 5))
            tushare_market.get_tushare_stock("600519.SH", "2024-06-03", "2024-06-10")
            tushare_market.get_tushare_stock("600519.SH", "2024-06-03", "2024-06-10")
        self.assertEqual(client_class.call_count, 1, "the module built one client, not one per call")

    def test_the_statements_module_builds_one_client(self):
        with mock.patch.object(tushare_statements, "_CLIENT", None), \
                mock.patch.object(tushare_statements, "TushareClient") as client_class:
            client_class.return_value = _FakeStatements(
                income=[_report_row("20240331", "20240430", revenue=51_943_450_583.77)])
            tushare_statements.get_tushare_income_statement("600519.SH", "quarterly", "2024-06-10")
            tushare_statements.get_tushare_income_statement("600519.SH", "quarterly", "2024-06-10")
        self.assertEqual(client_class.call_count, 1, "the module built one client, not one per call")

    def test_the_news_module_builds_one_client_for_the_research_reports(self):
        with mock.patch.object(tushare_news, "_CLIENT", None), \
                mock.patch.object(tushare_news, "TushareClient") as client_class:
            client_class.return_value = _FakeNews(report_rc=[_report_rc_row("20251130", "贵州茅台")])
            tushare_news.get_tushare_news("600519.SH", "2025-11-01", "2025-11-30")
            tushare_news.get_tushare_news("600519.SH", "2025-11-01", "2025-11-30")
        self.assertEqual(client_class.call_count, 1, "the module built one client, not one per call")


class TushareReplay(unittest.TestCase):
    """The A-share replay runs on the prices the analysts saw, on one basis."""

    CODE = "600519.SH"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = tushare_store.TushareStore(root=self.root)
        patcher = mock.patch.object(tushare_client, "_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _client(self, answers):
        """A client whose transport answers per interface instead of going to Tushare."""
        calls = []

        def post(api_name, params, fields=""):
            calls.append((api_name, dict(params), fields))
            rows = answers.get(api_name, [])
            asked = [name for name in fields.split(",") if name]
            return _payload(asked, [[row.get(name) for name in asked] for row in rows])

        client = tushare_client.TushareClient(token="test-token")
        client._post = post
        return client, calls

    def _bars(self):
        """Six trading days of raw bars, and a factor that changes on 2024-01-08."""
        bars = [_bar(f"2024010{day}", 100.0) for day in (2, 3, 4, 5)]
        bars += [_bar("20240108", 100.0), _bar("20240109", 100.0)]
        factors = [_factor("20240102", 1.0), _factor("20240105", 1.0), _factor("20240108", 1.25)]
        return bars, factors

    def test_a_decision_entry_is_on_the_same_scale_as_the_replay_series(self):
        """The entry the trader gave and the series the replay trades on are one scale.

        The trader's price comes from the price table of their own date, which
        is on that date's as-of basis; the replay's series is on the
        backtest's basis. A factor change between the two would otherwise put
        the entry and the series on two different scales.
        """
        bars, factors = self._bars()
        client, calls = self._client({"daily": bars, "adj_factor": factors})

        with mock.patch.object(simulate, "_CLIENT", client):
            decisions = [
                # The trader of 2024-01-03 gave the entry that was that day's close.
                simulate.Decision("2024-01-03", "Buy", "run-1", entry=100.0, stop=90.0),
                simulate.Decision("2024-01-08", "Hold", "run-2", entry=100.0, stop=90.0),
            ]
            result = simulate.run_ticker(self.CODE, decisions, 10, variant="tushare_cn")

        closes = dict(zip(result["dates"], result["close"]))
        # The basis is the last decision's date, 2024-01-08, where the factor is 1.25.
        self.assertAlmostEqual(closes["2024-01-03"], 80.0, places=4,
                               msg="the replay's series is on the backtest's basis")
        self.assertAlmostEqual(result["decisions"][0]["entry"], 80.0, places=4,
                               msg="the entry is on the same scale as the series")
        self.assertAlmostEqual(result["decisions"][0]["stop"], 72.0, places=4,
                               msg="and so is the stop")

    def test_the_a_share_bars_come_from_the_store(self):
        """The replay's bars are the store's raw bars, not Yahoo's series."""
        bars, factors = self._bars()
        client, calls = self._client({"daily": bars, "adj_factor": factors})

        with mock.patch.object(simulate, "_CLIENT", client):
            loaded = simulate.load_bars(self.CODE, "20240101", basis="20240108", variant="tushare_cn")

        self.assertEqual(loaded.dates,
                         ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05",
                          "2024-01-08", "2024-01-09"])
        self.assertAlmostEqual(loaded.close[1], 80.0, places=4,
                               msg="the bars are restored to the basis")
        self.assertEqual([name for name, _, _ in calls if name != "stock_basic"],
                         ["daily", "adj_factor"])

    def test_the_a_share_grid_uses_the_chinese_trading_calendar(self):
        """A Chinese holiday is not a grid date: the run would have no prices for it.

        The Chinese New Year closed the market for a week the US market traded
        through, so the US calendar would put a date in the grid that has no
        A-share prices at all.
        """
        days = [f"202402{day:02d}" for day in range(1, 30)]
        calendar = []
        for day in days:
            iso = date(2024, 2, int(day[6:]))
            chinese_new_year = "20240212" <= day <= "20240216"
            open_ = 0 if iso.weekday() >= 5 or chinese_new_year else 1
            calendar.append({"exchange": "SSE", "cal_date": day, "is_open": open_,
                             "pretrade_date": day})
        # Another exchange in the same store: its rows are not this calendar's.
        calendar.append({"exchange": "SZSE", "cal_date": "20240214", "is_open": 1,
                         "pretrade_date": "20240213"})
        client, calls = self._client({"trade_cal": calendar})

        with mock.patch.object(simulate, "_CLIENT", client):
            grid = backtest.weekly_dates("2024-02-01", "2024-02-29", a_share=True)

        self.assertNotIn("2024-02-16", grid, "the market was closed that week")
        self.assertEqual(grid, ["2024-02-02", "2024-02-09", "2024-02-23", "2024-02-29"])

    def test_a_ticker_without_bars_says_so(self):
        """A missing A-share series is the desk's error, not Yahoo's."""
        client, calls = self._client({})

        with mock.patch.object(simulate, "_CLIENT", client):
            with self.assertRaises(ValueError) as caught:
                simulate.run_ticker(self.CODE, [simulate.Decision("20240103", "Buy")], 10,
                                    variant="tushare_cn")

        message = str(caught.exception)
        self.assertIn(self.CODE, message)
        self.assertNotIn("yfinance", message.lower())
        self.assertNotIn("no price data", message.lower())

    def test_a_missing_factor_says_so(self):
        """A series with no adjustment factor cannot be put on a basis."""
        bars, _ = self._bars()
        client, calls = self._client({"daily": bars})

        with mock.patch.object(simulate, "_CLIENT", client):
            with self.assertRaises(ValueError) as caught:
                simulate.load_bars(self.CODE, "20240101", basis="20240108", variant="tushare_cn")

        self.assertIn("factor", str(caught.exception).lower())

    def test_the_vendor_is_asked_for_dates_the_way_it_answers_them(self):
        """The vendor's dates are written YYYYMMDD, like every other call in the desk.

        An ISO date is not refused: the interface answers ``code=0`` with no
        rows, so the replay would say "no bars" and the real reason -- the
        spelling -- would be hidden behind an empty answer.
        """
        bars, factors = self._bars()
        client, calls = self._client({"daily": bars, "adj_factor": factors})

        with mock.patch.object(simulate, "_CLIENT", client):
            simulate.load_bars(self.CODE, "2024-01-01", basis="2024-01-08", variant="tushare_cn")

        for name in ("daily", "adj_factor"):
            asked = [params for api, params, _ in calls if api == name]
            self.assertTrue(asked, f"{name} was asked for")
            for params in asked:
                self.assertRegex(params["start_date"], r"^\d{8}$", params)
                self.assertRegex(params["end_date"], r"^\d{8}$", params)

    def test_the_calendar_is_asked_for_one_exchange(self):
        """One exchange, one calendar: the request says which."""
        days = [f"202402{day:02d}" for day in range(1, 30)]
        calendar = [{"exchange": "SSE", "cal_date": day, "is_open": 1, "pretrade_date": day}
                    for day in days]
        client, calls = self._client({"trade_cal": calendar})

        with mock.patch.object(simulate, "_CLIENT", client):
            backtest.weekly_dates("2024-02-01", "2024-02-29", a_share=True)

        asked = [params for name, params, _ in calls if name == "trade_cal"]
        self.assertEqual(asked[0]["exchange"], "SSE")
        self.assertRegex(asked[0]["start_date"], r"^\d{8}$", asked[0])

    def test_a_decision_before_the_first_factor_is_refused(self):
        """A decision with no factor to sit on is an error, not a silent 1.0.

        A factor of one would put the entry on a scale of its own, and the
        replay would trade it against a series on another -- the bug this
        whole path is about.
        """
        bars = [_bar("20240103", 100.0), _bar("20240108", 100.0)]
        factors = [_factor("20240108", 1.25)]  # the first factor is on the last day
        client, calls = self._client({"daily": bars, "adj_factor": factors})

        with mock.patch.object(simulate, "_CLIENT", client):
            with self.assertRaises(ValueError) as caught:
                simulate.run_ticker(self.CODE, [
                    simulate.Decision("2024-01-03", "Buy", "run-1", entry=100.0),
                    simulate.Decision("2024-01-08", "Hold", "run-2"),
                ], 10, variant="tushare_cn")

        self.assertIn("factor", str(caught.exception).lower())


if __name__ == "__main__":
    unittest.main()
