"""The memory settlement on the A-share path: China's own prices, and the CSI 300.

The engine settles a past decision once its holding window has traded, and it
takes the closes of the instrument and of the benchmark from Yahoo. An A-share
decision was therefore scored against SPY -- dollars, the US market -- and the
reflection went into the shared memory log, where every later A-share run
reads it.

The desk substitutes the two functions the engine calls. The tests are
offline: the prices come from a fake client, and the engine's own
implementation is watched to see whether it was called.
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

from deskapp import tushare_client, tushare_settlement, tushare_store


class SettlementSubstitution(unittest.TestCase):
    """The A-share settlement reads Tushare's store; every other symbol keeps Yahoo."""

    def setUp(self):
        from tradingagents.memory import settlement as engine_settlement

        self.engine = engine_settlement
        self.saved = (engine_settlement.get_closes, engine_settlement.resolve_benchmark)
        self.addCleanup(self._restore)

        # A probe on the engine's own implementation: the tests read what it
        # was called with, and whether it was called at all.
        self.engine_calls = []

        def probe(symbol, start_date, end_date):
            self.engine_calls.append((symbol, start_date, end_date))
            return pd.Series(dtype=float)

        engine_settlement.get_closes = probe
        engine_settlement.resolve_benchmark = lambda ticker, config: "SPY"

        self._tmp = tempfile.TemporaryDirectory()
        self.store = tushare_store.TushareStore(root=Path(self._tmp.name))
        patcher = mock.patch.object(tushare_client, "_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

        self.assertTrue(tushare_settlement.install_settlement_substitution())

    def _restore(self):
        self.engine.get_closes, self.engine.resolve_benchmark = self.saved

    def _client(self, answers):
        """A client whose transport answers each interface with the rows it was given."""
        calls = []

        def post(api_name, params, fields=""):
            calls.append((api_name, dict(params), fields))
            rows = answers.get(api_name, [])
            asked = [name for name in fields.split(",") if name]
            return {"code": 0, "msg": "ok",
                    "data": {"fields": asked, "items": [[row.get(name) for name in asked] for row in rows]}}

        client = tushare_client.TushareClient(token="test-token")
        client._post = post
        return client, calls

    def test_an_a_share_reads_its_closes_from_tushare(self):
        """The engine's own Yahoo closes are not touched for an A-share."""
        client, calls = self._client({
            "daily": [{"ts_code": "600519.SH", "trade_date": "20240102", "close": 100.0}],
            "adj_factor": [{"ts_code": "600519.SH", "trade_date": "20240102", "adj_factor": 1.0}],
        })

        with mock.patch.object(tushare_settlement, "_CLIENT", client):
            closes = self.engine.get_closes("600519.SH", "2024-01-01", "2024-01-10")

        self.assertEqual(self.engine_calls, [], "the engine's own closes were not asked for")
        asked = [name for name, _, _ in calls]
        self.assertIn("daily", asked)
        self.assertIn("adj_factor", asked)
        self.assertAlmostEqual(float(closes.iloc[-1]), 100.0)

    def test_a_us_share_keeps_the_engine_closes(self):
        """A US ticker is still priced by Yahoo, with the arguments it was given."""
        client, calls = self._client({})

        with mock.patch.object(tushare_settlement, "_CLIENT", client):
            self.engine.get_closes("NVDA", "2024-01-01", "2024-01-10")

        self.assertEqual(self.engine_calls, [("NVDA", "2024-01-01", "2024-01-10")])
        self.assertEqual(calls, [], "nothing was asked of Tushare")

    def test_an_a_share_is_scored_against_the_csi_300(self):
        """The engine's benchmark map has no Chinese suffix, so the A-share path names its own."""
        self.assertEqual(self.engine.resolve_benchmark("600519.SH", {}), "H00300.CSI")
        self.assertEqual(self.engine.resolve_benchmark("600519.SH", {"benchmark_map": {".SH": "SPY"}}),
                         "H00300.CSI", "the config does not decide the A-share benchmark")

    def test_a_us_share_keeps_the_engine_benchmark(self):
        """A US ticker is scored against the benchmark the engine picks."""
        self.assertEqual(self.engine.resolve_benchmark("NVDA", {"benchmark_map": {"": "SPY"}}), "SPY")

    def test_the_closes_are_a_series_on_ordered_dates(self):
        """The engine drops the closes that are not positive and asks the benchmark
        for the close on or before a date, so the shape has to be right."""
        client, _ = self._client({
            "daily": [{"ts_code": "600519.SH", "trade_date": "20240103", "close": 30.0},
                      {"ts_code": "600519.SH", "trade_date": "20240102", "close": 20.0}],
            "adj_factor": [{"ts_code": "600519.SH", "trade_date": "20240102", "adj_factor": 1.0}],
        })

        with mock.patch.object(tushare_settlement, "_CLIENT", client):
            closes = self.engine.get_closes("600519.SH", "2024-01-01", "2024-01-10")

        self.assertIsInstance(closes, pd.Series)
        self.assertTrue(isinstance(closes.index, pd.DatetimeIndex))
        self.assertTrue(closes.index.is_monotonic_increasing, "the dates are in order")
        self.assertTrue((closes > 0).all())
        self.assertEqual([d.date().isoformat() for d in closes.index], ["2024-01-02", "2024-01-03"])

    def test_no_data_gives_an_empty_series(self):
        """No prices means the decision stays pending, not a half window."""
        client, _ = self._client({})

        with mock.patch.object(tushare_settlement, "_CLIENT", client):
            closes = self.engine.get_closes("600519.SH", "2024-01-01", "2024-01-10")

        self.assertTrue(closes.empty)
        self.assertEqual(closes.dtype, float)

    def test_the_stock_closes_carry_the_adjustment(self):
        """The closes are the total-return series: the raw close times the factor."""
        client, _ = self._client({
            "daily": [{"ts_code": "600519.SH", "trade_date": "20240102", "close": 100.0}],
            "adj_factor": [{"ts_code": "600519.SH", "trade_date": "20240102", "adj_factor": 1.25}],
        })

        with mock.patch.object(tushare_settlement, "_CLIENT", client):
            closes = self.engine.get_closes("600519.SH", "2024-01-01", "2024-01-10")

        self.assertAlmostEqual(float(closes.iloc[-1]), 125.0, places=6)

    def test_the_index_closes_are_the_index_points(self):
        """An index carries no dividends, so there is nothing to adjust."""
        client, calls = self._client({
            "index_daily": [{"ts_code": "H00300.CSI", "trade_date": "20240102", "close": 4700.0}],
        })

        with mock.patch.object(tushare_settlement, "_CLIENT", client):
            closes = self.engine.get_closes("H00300.CSI", "2024-01-01", "2024-01-10")

        self.assertAlmostEqual(float(closes.iloc[-1]), 4700.0, places=6)
        self.assertEqual([name for name, _, _ in calls if name != "stock_basic"], ["index_daily"],
                         "the index is not a stock: no adjustment factor is asked for")

    def test_the_benchmark_is_the_total_return_index(self):
        """The benchmark has to be a total-return index.

        The stock's leg is a total-return series (the raw close times the
        factor), so a price index as the benchmark would make the excess
        return look better than it is -- by about the index's dividend yield.
        """
        self.assertEqual(tushare_settlement.TUSHARE_BENCHMARK, "H00300.CSI")
        self.assertEqual(self.engine.resolve_benchmark("600519.SH", {}), "H00300.CSI")

    def test_the_index_is_stored_under_its_own_code(self):
        """An index has a file of its own, and so a coverage of its own.

        The store's coverage is per file: two indices in one file would share
        one coverage, and the second one's history would never be fetched.
        """
        client, calls = self._client({
            "index_daily": [{"ts_code": "H00300.CSI", "trade_date": "20240102", "close": 4700.0}],
        })

        with mock.patch.object(tushare_settlement, "_CLIENT", client):
            self.engine.get_closes("H00300.CSI", "2024-01-01", "2024-01-10")

        self.assertTrue((self.store.dataset_dir("H00300.CSI") / "index_daily.csv").exists(),
                        "the index has a file of its own")

    def test_each_index_has_its_own_coverage(self):
        """Two indices, two coverages: the second one's history is fetched too."""
        self.store.merge("H00300.CSI", "index_daily",
                         [{"ts_code": "H00300.CSI", "trade_date": "20240102", "close": 4700.0}],
                         covered=("20240101", "20240131"))
        self.store.merge("000905.SH", "index_daily",
                         [{"ts_code": "000905.SH", "trade_date": "20240102", "close": 5000.0}],
                         covered=("20240102", "20240102"))

        self.assertEqual(self.store.covered("H00300.CSI", "index_daily"), [("20240101", "20240131")])
        self.assertEqual(self.store.covered("000905.SH", "index_daily"), [("20240102", "20240102")])

    def test_the_closes_are_the_benchmarks_own_rows(self):
        """A file that holds two indices answers with one of them.

        Two price levels for the same date would make the benchmark's close a
        coin toss, and the excess return would be computed across them.
        """
        self.store.merge("H00300.CSI", "index_daily", [
            {"ts_code": "H00300.CSI", "trade_date": "20240102", "close": 4700.0},
            {"ts_code": "000905.SH", "trade_date": "20240102", "close": 5000.0},
        ], covered=("20240101", "20240131"))
        client, _ = self._client({})

        with mock.patch.object(tushare_settlement, "_CLIENT", client):
            closes = self.engine.get_closes("H00300.CSI", "2024-01-01", "2024-01-10")

        self.assertEqual(len(closes), 1, "one index, one close a day")
        self.assertAlmostEqual(float(closes.iloc[0]), 4700.0, places=6)

    def test_a_price_with_no_value_is_the_desks_error(self):
        """A price that came back empty says which field was empty.

        The engine catches it and leaves the decision pending, but the log
        has to say what was wrong.
        """
        client, _ = self._client({
            "index_daily": [{"ts_code": "H00300.CSI", "trade_date": "20240102", "close": None}],
        })

        with mock.patch.object(tushare_settlement, "_CLIENT", client):
            with self.assertRaises(ValueError) as caught:
                self.engine.get_closes("H00300.CSI", "2024-01-01", "2024-01-10")

        self.assertIn("close", str(caught.exception).lower())

    def test_a_factor_with_no_value_is_the_desks_error(self):
        """An adjustment factor that came back empty says which field was empty."""
        client, _ = self._client({
            "daily": [{"ts_code": "600519.SH", "trade_date": "20240102", "close": 100.0}],
            "adj_factor": [{"ts_code": "600519.SH", "trade_date": "20240102", "adj_factor": None}],
        })

        with mock.patch.object(tushare_settlement, "_CLIENT", client):
            with self.assertRaises(ValueError) as caught:
                self.engine.get_closes("600519.SH", "2024-01-01", "2024-01-10")

        self.assertIn("adj_factor", str(caught.exception).lower())

    def test_the_vendor_installs_the_settlement(self):
        """The vendor's installation puts the settlement in place.

        The web app installs the vendor when it starts, so the A-share prices
        are in place before any run settles anything.
        """
        from deskapp import tushare_vendor

        # A fresh engine: the substitution carries its mark once it is in.
        self.engine.get_closes = lambda *a, **k: pd.Series(dtype=float)
        self.engine.resolve_benchmark = lambda ticker, config: "SPY"

        tushare_vendor.install_tushare_vendor()

        self.assertTrue(getattr(self.engine.get_closes, "_desk_tushare_settlement", False),
                        "the settlement was substituted")


if __name__ == "__main__":
    unittest.main()
