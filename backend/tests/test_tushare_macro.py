"""Tushare's Chinese macro series, and the rule that says when each was published.

An A-share run must not read America's CPI: the macro face of the analysis has
to be China's own. Tushare carries five Chinese macro series, and none of them
says when its numbers were published -- so the desk carries the publication
rule itself, and a period that had not been published by the as-of date is not
in the answer.

The tests are offline: the rows are made up here, nothing is fetched.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tradingagents.dataflows.errors import VendorUnavailableError

from deskapp import tushare_client, tushare_macro, tushare_store


def _payload(fields, items):
    """A successful Tushare answer: the field names and the rows that go with them."""
    return {"code": 0, "msg": "ok", "data": {"fields": fields, "items": items}}


class _Transport:
    """A stand-in for the network: every interface answers with its own rows.

    The rows are answered in the columns the vendor asked for; a column a row
    does not carry is answered as missing rather than as a zero.
    """

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, api_name, params, fields=""):
        self.calls.append((api_name, dict(params), fields))
        rows = self.answers.get(api_name, [])
        asked = [name for name in fields.split(",") if name]
        return _payload(asked, [[row.get(name) for name in asked] for row in rows])


def _cpi_row(month, yoy):
    """One CPI row, shaped like Tushare's: the national index and its rates."""
    return {"month": month, "nt_val": 100.0, "nt_yoy": yoy, "nt_mom": 0.1, "nt_accu": 0.5}


class TushareMacro(unittest.TestCase):
    """The macro vendor serves China's own series, and says which ones it has not."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = tushare_store.TushareStore(root=self.root)
        patcher = mock.patch.object(tushare_macro, "_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _client(self, answers):
        """A client whose transport answers per interface instead of going to Tushare."""
        transport = _Transport(answers)
        client = tushare_client.TushareClient(token="test-token")
        client._post = transport
        return client, transport

    def _macro(self, client, indicator="cpi", as_of="2025-11-30", look_back=None):
        """The macro answer, with the real client standing in for the network."""
        with mock.patch.object(tushare_macro, "_client", return_value=client):
            return tushare_macro.get_tushare_macro_data(indicator, as_of, look_back)

    def test_cpi_serves_the_chinese_cpi(self):
        """The engine's "cpi" is China's CPI, not America's."""
        client, transport = self._client({"cn_cpi": [_cpi_row("202510", 11.111)]})

        text = self._macro(client, "cpi")

        self.assertIn("China CPI", text)
        self.assertIn("11.111", text)
        self.assertEqual([name for name, _, _ in transport.calls], ["cn_cpi"],
                         "China's own CPI interface answered")

    def test_the_cpi_window_is_asked_for_in_the_interface_s_own_spelling(self):
        """The macro interfaces name their dates by period, not by date."""
        client, transport = self._client({"cn_cpi": [_cpi_row("202510", 11.111)]})

        self._macro(client, "cpi", as_of="2025-11-30", look_back=365)

        asked = [params for name, params, _ in transport.calls if name == "cn_cpi"]
        self.assertEqual(asked[0]["start_m"], "202411")
        self.assertEqual(asked[0]["end_m"], "202511")
        self.assertNotIn("start_date", asked[0])

    def test_core_pce_says_it_has_no_chinese_equivalent(self):
        """A measure only the United States publishes is not answered with a guess."""
        client, transport = self._client({})

        text = self._macro(client, "core_pce")

        self.assertIn("has no Chinese equivalent", text)
        self.assertEqual(transport.calls, [], "nothing was asked for")
        self.assertNotIn("CPIAUCSL", text)
        self.assertNotIn("PCEPILFE", text)

    def test_fed_funds_rate_serves_shibor(self):
        """The policy rate China has is the interbank rate."""
        client, transport = self._client({
            "shibor": [{"date": "20251128", "on": 1.301, "1w": 1.437, "2w": 1.529,
                        "1m": 1.52, "3m": 1.58, "6m": 1.62, "9m": 1.64, "1y": 1.65}],
        })

        text = self._macro(client, "fed_funds_rate")

        self.assertIn("SHIBOR", text)
        self.assertIn("1.301", text)
        self.assertEqual([name for name, _, _ in transport.calls], ["shibor"])

    def test_10y_treasury_says_the_interface_needs_a_permission(self):
        """The China government bond curve is a separately licensed interface."""
        client, transport = self._client({})

        text = self._macro(client, "10y_treasury")

        self.assertIn("has no Chinese equivalent", text)
        self.assertIn("separately licensed permission", text)
        self.assertEqual(transport.calls, [], "nothing was asked for")

    def test_a_period_that_was_not_published_yet_is_not_in_the_answer(self):
        """The month's figures are published in the middle of the next month.

        A period that had not been published by the as-of date is not knowable
        then, so it is not in the answer -- it is in the store, though, because
        it is published by now.
        """
        client, transport = self._client({"cn_cpi": [
            _cpi_row("202510", 11.111),
            _cpi_row("202511", 22.222),
        ]})

        text = self._macro(client, "cpi", as_of="2025-11-30")

        self.assertIn("11.111", text, "the published period is served")
        self.assertNotIn("22.222", text, "the period that was not published yet is not")
        stored = [row["date"] for row in self.store.read("", "cn_cpi")]
        self.assertIn("20251130", stored, "the store keeps it: it is published by now")

    def test_the_answer_says_when_each_period_was_published(self):
        """A reader must be able to judge whether a figure was knowable then."""
        client, transport = self._client({"cn_cpi": [_cpi_row("202510", 11.111)]})

        text = self._macro(client, "cpi", as_of="2025-11-30")

        self.assertIn("2025-10-31", text, "the period is in the table")
        self.assertIn("2025-11-15", text, "and so is the day it was published")
        self.assertIn("publication", text.lower())

    def test_the_quarterly_lag_is_twenty_days(self):
        """A quarter's figures are published weeks after the quarter ends.

        The monthly lag is pinned by the CPI test; the quarterly one is a
        different number, and a wrong one is weeks of future information.
        """
        client, transport = self._client({"cn_gdp": [
            {"quarter": "2025Q4", "gdp": 1401879.2, "gdp_yoy": 5.0, "pi": 1.0, "pi_yoy": 1.0,
             "si": 2.0, "si_yoy": 2.0, "ti": 3.0, "ti_yoy": 3.0},
        ]})

        text = self._macro(client, "gdp", as_of="2026-02-01")

        self.assertIn("2025-12-31", text, "the period is in the table")
        self.assertIn("2026-01-20", text, "and it was published twenty days after it ended")

    def test_the_daily_lag_is_one_day(self):
        """The interbank rate for a day is published the next morning."""
        client, transport = self._client({"shibor": [
            {"date": "20251128", "on": 1.301, "1w": 1.437, "2w": 1.529, "1m": 1.52,
             "3m": 1.58, "6m": 1.62, "9m": 1.64, "1y": 1.65},
        ]})

        text = self._macro(client, "fed_funds_rate", as_of="2025-11-29")

        self.assertIn("2025-11-28", text, "the day is in the table")
        self.assertIn("2025-11-29", text, "and it was published the next day")

    def test_a_short_answer_confirms_nothing(self):
        """A truncated answer may have dropped rows, so its range is asked again.

        The macro interfaces have no known row cap today, so the rule is
        unreachable in production -- which is exactly why it needs a test:
        nothing else would hold it in place.
        """
        client, transport = self._client({"cn_cpi": [_cpi_row("202510", 11.111)]})

        with mock.patch.dict(tushare_client.ROW_CAPS, {"cn_cpi": 1}):
            self._macro(client, "cpi", as_of="2025-11-30")
            self.assertEqual(self.store.covered("", "cn_cpi"), [],
                             "a short answer confirms nothing")
            asked_before = len(transport.calls)
            self._macro(client, "cpi", as_of="2025-11-30")
            self.assertEqual(len(transport.calls), asked_before + 1,
                             "the range is asked for again")

    def test_a_row_with_no_period_is_left_out_and_the_range_is_not_confirmed(self):
        """A row the store cannot key must not vanish before the store sees it.

        If the macro path drops such a row itself, the store never learns
        that the answer lost one, and it confirms a range it does not hold --
        and the row is gone for good.
        """
        client, transport = self._client({"cn_cpi": [
            _cpi_row("202510", 11.111),
            {"month": None, "nt_val": 100.0, "nt_yoy": 99.999, "nt_mom": 0.0, "nt_accu": 0.0},
        ]})

        self._macro(client, "cpi", as_of="2025-11-30")

        self.assertEqual(self.store.covered("", "cn_cpi"), [],
                         "an answer a row was left out of confirms nothing")
        stored = [str(row.get("nt_yoy")) for row in self.store.read("", "cn_cpi")]
        self.assertNotIn("99.999", stored, "the row that could not be keyed is not stored")

    def test_a_period_that_cannot_be_read_is_the_engine_s_error(self):
        """A month of thirteen is a broken answer, not a crash.

        The normalisation runs before the store is called, so its failure
        would otherwise leave the vendor as a bare exception -- and the engine
        knows three error types and nothing else.
        """
        client, transport = self._client({"cn_cpi": [
            {"month": "202513", "nt_val": 100.0, "nt_yoy": 1.0, "nt_mom": 0.0, "nt_accu": 0.0},
        ]})

        with self.assertRaises(VendorUnavailableError):
            self._macro(client, "cpi", as_of="2025-11-30")

    def test_the_aliases_are_recognised(self):
        """Every alias the engine asks for is answered, one way or the other."""
        for alias, expected in (("money_supply", "cn_m"),
                                ("federal_funds_rate", "shibor"),
                                ("ppi", "cn_ppi"),
                                ("unemployment_rate", None),
                                ("core_cpi", None)):
            with self.subTest(alias=alias):
                client, transport = self._client({})
                text = self._macro(client, alias)
                if expected is None:
                    self.assertIn("has no Chinese equivalent", text)
                else:
                    self.assertNotIn("has no Chinese equivalent", text)

    def test_an_unknown_indicator_returns_the_usage(self):
        """An indicator name this vendor does not know is answered, not raised."""
        client, transport = self._client({})

        text = self._macro(client, "bank of japan policy rate")

        self.assertIn("not a macro indicator this vendor serves", text)
        self.assertIn("cpi", text)
        self.assertEqual(transport.calls, [], "nothing was asked for")

    def test_the_macro_data_lands_in_the_market_directory(self):
        """The macro series belong to no ticker, so they live in the market directory."""
        client, transport = self._client({"cn_cpi": [_cpi_row("202510", 11.111)]})

        self._macro(client, "cpi")

        self.assertTrue((self.root / "_market" / "cn_cpi.csv").exists(),
                        "the rows are in the market directory")

    def test_the_period_is_stored_as_the_end_of_the_period(self):
        """The publication lag is counted from the end of the period.

        A date at the start of the month would put the number thirty days
        early, and a number that is early is a number the analyst could not
        have seen.
        """
        client, transport = self._client({"cn_cpi": [_cpi_row("202510", 11.111)]})

        self._macro(client, "cpi")

        stored = self.store.read("", "cn_cpi")
        self.assertEqual(stored[0]["date"], "20251031")
        self.assertEqual(stored[0]["month"], "202510", "the period is kept as it came")

    def test_the_macro_tool_is_registered_for_the_vendor(self):
        """The engine reaches the macro vendor through the same table as the rest."""
        from deskapp.tushare_vendor import TUSHARE_METHODS

        self.assertIn("get_macro_indicators", TUSHARE_METHODS)
        self.assertIs(TUSHARE_METHODS["get_macro_indicators"],
                      tushare_macro.get_tushare_macro_data)

    def test_the_variant_routes_the_macro_tool_to_tushare(self):
        """An A-share run reads China's macro, not America's."""
        from deskapp.settings import engine_config

        cfg = engine_config(1, "deepseek-v4-pro", "deepseek-v4-flash", variant="tushare_cn")

        self.assertEqual(cfg["tool_vendors"]["get_macro_indicators"], "tushare")

    def test_the_signature_matches_the_engine_fred_vendor(self):
        """The router passes the arguments positionally, so the names must line up."""
        import inspect

        from tradingagents.dataflows.vendors.fred import get_macro_data as fred

        self.assertEqual(
            list(inspect.signature(tushare_macro.get_tushare_macro_data).parameters),
            list(inspect.signature(fred).parameters),
        )


if __name__ == "__main__":
    unittest.main()
