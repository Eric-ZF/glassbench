"""Backtest batch rules, checked with a fake runner: no LLM calls, no cost."""

import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from deskapp import backtest as bt_module
from deskapp.backtest import BacktestManager, sample_evenly
from deskapp.store import Store


class FakeRuns:
    """Stands in for RunManager: each submitted run finishes at once with a fixed cost and outcome."""

    def __init__(self, store: Store, cost: float = 0.04, outcomes: list[str] | None = None):
        self.store, self.cost, self.outcomes = store, cost, list(outcomes or [])
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.submitted: list[tuple[str, str]] = []
        self.providers: list[str] = []

    def submit(self, ticker, trade_date, analysts, depth, deep_model, quick_model, purpose="live", backtest_id=None, memory="shared", variant="", provider="deepseek"):
        run_id = f"run-{len(self.submitted)}-{ticker}-{trade_date}"
        status = self.outcomes.pop(0) if self.outcomes else "finished"
        self.store.create_run({
            "id": run_id, "ticker": ticker, "trade_date": trade_date, "analysts": analysts, "depth": depth,
            "deep_model": deep_model, "quick_model": quick_model, "status": status, "created_at": time.time(),
            "started_at": time.time(), "finished_at": time.time(), "cost_usd": self.cost, "rating": "Hold",
            "engine_version": "test", "purpose": purpose, "backtest_id": backtest_id, "memory": memory, "variant": variant,
        })
        self.submitted.append((ticker, trade_date))
        self.providers.append(provider)
        return run_id

    def cancel(self, run_id):
        return True


class BacktestRules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "desk.db")
        self._version = bt_module.engine_version
        bt_module.engine_version = lambda: "test"

    def tearDown(self):
        bt_module.engine_version = self._version
        self.store._conn.close()
        self.tmp.cleanup()

    def run_batch(self, runs, dates, budget, tickers=("AAPL", "NVDA")):
        manager = BacktestManager(self.store, runs)
        manager.estimate_per_run = lambda analysts, depth: 0.04
        bt = manager.create("t", list(tickers), dates, ["fundamentals", "market"], 1, "deep", "quick", budget)
        manager._stop[bt["id"]] = __import__("threading").Event()
        manager._loop(bt["id"])
        return manager.detail(bt["id"])

    def test_sample_keeps_first_and_last(self):
        grid = [f"d{i:02d}" for i in range(53)]
        picked = sample_evenly(grid, 4)
        self.assertEqual(len(picked), 4)
        self.assertEqual((picked[0], picked[-1]), ("d00", "d52"))
        self.assertEqual(sample_evenly(grid[:3], 10), grid[:3])

    def test_the_backtest_runs_on_the_provider_it_was_given(self):
        """A backtest on a provider without a key must not silently use another.

        The backtest used to be hardwired to DeepSeek: on an account that has
        no DeepSeek key, every backtest was refused before it began.
        """
        runs = FakeRuns(self.store)
        manager = BacktestManager(self.store, runs)
        manager.estimate_per_run = lambda analysts, depth: 0.04
        bt = manager.create("t", ["600519.SH"], ["2024-06-07"], ["market"], 1,
                            "MiniMax-M2.7", "MiniMax-M2.7-highspeed", 1.0,
                            provider="minimax-cn")
        manager._stop[bt["id"]] = __import__("threading").Event()
        manager._loop(bt["id"])

        self.assertEqual(runs.providers, ["minimax-cn"],
                         "the run went to the provider the backtest named")

    def test_runs_all_items_in_date_order_and_tags_them(self):
        runs = FakeRuns(self.store)
        detail = self.run_batch(runs, ["2026-01-09", "2025-09-12"], budget=1.0)
        self.assertEqual(detail["status"], "finished")
        self.assertEqual(runs.submitted, [("AAPL", "2025-09-12"), ("NVDA", "2025-09-12"), ("AAPL", "2026-01-09"), ("NVDA", "2026-01-09")])
        stored = self.store.list_runs()
        self.assertTrue(all(r["purpose"] == "backtest" and r["memory"] == "off" and r["backtest_id"] == detail["id"] for r in stored))
        self.assertAlmostEqual(detail["spent_usd"], 0.16)

    def test_budget_cap_stops_before_overspending(self):
        runs = FakeRuns(self.store)
        detail = self.run_batch(runs, ["2025-09-12", "2026-01-09"], budget=0.10)  # room for 2 runs at $0.04
        self.assertEqual(len(runs.submitted), 2)
        self.assertEqual(detail["status"], "paused")
        self.assertIn("Budget cap", detail["note"])
        self.assertLessEqual(detail["spent_usd"], 0.10)

    def test_finished_runs_are_reused_not_paid_twice(self):
        first = FakeRuns(self.store)
        self.run_batch(first, ["2025-09-12"], budget=1.0)
        second = FakeRuns(self.store)
        detail = self.run_batch(second, ["2025-09-12", "2026-01-09"], budget=1.0)
        self.assertEqual(second.submitted, [("AAPL", "2026-01-09"), ("NVDA", "2026-01-09")])
        self.assertEqual(sum(1 for it in detail["items"] if it["reused"]), 2)
        self.assertAlmostEqual(detail["spent_usd"], 0.08)  # reused runs cost this backtest nothing

    def test_failed_run_retried_once_then_left_failed(self):
        runs = FakeRuns(self.store, outcomes=["failed", "failed"])
        detail = self.run_batch(runs, ["2025-09-12"], budget=1.0, tickers=("AAPL",))
        self.assertEqual(len(runs.submitted), 2)
        self.assertEqual(detail["items"][0]["status"], "failed")
        self.assertEqual(detail["items"][0]["attempts"], 2)
        self.assertIsNone(detail["items"][0]["rating"])


class BacktestPreview(unittest.TestCase):
    """The preview counts what a backtest would run; it creates nothing."""

    def setUp(self):
        from fastapi.testclient import TestClient

        from deskapp import api

        self.api = api
        self.tmp = tempfile.TemporaryDirectory()
        scratch = Store(Path(self.tmp.name) / "desk.db")
        saved = (api.manager, api.backtests, api.bus.loop)
        self.addCleanup(self._restore, saved)
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.multiple(api, manager=mock.Mock(), backtests=mock.Mock(), store=scratch)
        patcher.start()
        self.addCleanup(patcher.stop)
        api.backtests.estimate_per_run.return_value = 0.04
        self.client = TestClient(api.app)

    def _restore(self, saved):
        self.api.manager, self.api.backtests, self.api.bus.loop = saved

    def _body(self, **over):
        """A backtest request, the way the form sends it."""
        body = {
            "name": "t", "tickers": ["AAPL"], "start": "2024-01-01", "end": "2024-06-30",
            "analysts": ["market"], "depth": 1, "deep_model": "deep", "quick_model": "quick",
            "provider": "deepseek", "budget_usd": 5.0,
        }
        body.update(over)
        return body

    def _preview(self, grid, **over):
        """The preview's answer, with the calendar mocked."""
        with mock.patch.object(self.api, "weekly_dates", return_value=grid) as calendar:
            res = self.client.post("/api/backtests/preview", json=self._body(**over))
        return res, calendar

    def test_the_preview_counts_dates_times_tickers(self):
        """The preview says how many runs this backtest would make."""
        grid = [f"2024-01-{day:02d}" for day in range(1, 11)]

        res, _ = self._preview(grid, tickers=["AAPL", "NVDA"])

        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["grid_size"], 10)
        self.assertEqual(data["dates"], 10)
        self.assertEqual(data["runs"], 20, "ten dates for each of two tickers")

    def test_the_preview_estimates_the_cost(self):
        """The estimate is what the runs would cost, so a budget can be set from it."""
        grid = [f"2024-01-{day:02d}" for day in range(1, 11)]

        res, _ = self._preview(grid, tickers=["AAPL", "NVDA"])

        data = res.json()
        self.assertEqual(data["estimate_per_run_usd"], 0.04)
        self.assertAlmostEqual(data["estimate_total_usd"], 0.04 * 20)

    def test_the_sample_shortens_the_grid(self):
        """A pilot runs fewer dates, and the preview says so."""
        grid = [f"2024-01-{day:02d}" for day in range(1, 21)]

        res, _ = self._preview(grid, sample=4)

        data = res.json()
        self.assertEqual(data["grid_size"], 20, "the whole grid is still counted")
        self.assertEqual(data["dates"], 4, "but only the sample would run")
        self.assertEqual(data["runs"], 4)

    def test_the_preview_creates_nothing(self):
        """A preview is a count, not a backtest: nothing is built and no run starts."""
        before = len(self.api.store.list_backtests())

        res, _ = self._preview(["2024-01-05"])

        self.assertEqual(res.status_code, 200)
        self.assertEqual(len(self.api.store.list_backtests()), before, "no backtest was created")
        self.api.backtests.create.assert_not_called()

    def test_an_a_share_preview_uses_the_chinese_calendar(self):
        """An A-share backtest is gridded on the Chinese trading calendar."""
        res, calendar = self._preview(["2024-01-05"], tickers=["600519.SH"])

        self.assertEqual(res.status_code, 200)
        self.assertTrue(calendar.call_args.kwargs.get("a_share"),
                        "the A-share calendar, not the US one")

    def test_a_calendar_the_vendor_cannot_answer_is_the_desks_message(self):
        """A vendor failure is an HTTP error with the reason, not a 500."""
        from tradingagents.dataflows.errors import VendorUnavailableError

        with mock.patch.object(self.api, "weekly_dates",
                               side_effect=VendorUnavailableError("the quota is spent")):
            res = self.client.post("/api/backtests/preview", json=self._body(tickers=["600519.SH"]))

        self.assertEqual(res.status_code, 502)
        self.assertIn("quota", res.json()["detail"])


if __name__ == "__main__":
    unittest.main()
