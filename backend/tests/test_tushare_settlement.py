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
        self.assertEqual(self.engine.resolve_benchmark("600519.SH", {}), "000300.SH")
        self.assertEqual(self.engine.resolve_benchmark("600519.SH", {"benchmark_map": {".SH": "SPY"}}),
                         "000300.SH", "the config does not decide the A-share benchmark")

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
            "index_daily": [{"ts_code": "000300.SH", "trade_date": "20240102", "close": 3500.0}],
        })

        with mock.patch.object(tushare_settlement, "_CLIENT", client):
            closes = self.engine.get_closes("000300.SH", "2024-01-01", "2024-01-10")

        self.assertAlmostEqual(float(closes.iloc[-1]), 3500.0, places=6)
        self.assertEqual([name for name, _, _ in calls], ["index_daily"],
                         "the index is not a stock: no adjustment factor is asked for")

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
