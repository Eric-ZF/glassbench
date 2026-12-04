"""Backtest batch rules, checked with a fake runner: no LLM calls, no cost."""

import os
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

    def __init__(self, store: Store, cost: float = 0.04, outcomes: list[str] | None = None,
                 cost_cny: float = 0.0):
        self.store, self.cost, self.outcomes = store, cost, list(outcomes or [])
        self.cost_cny = cost_cny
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
            "cost_cny": self.cost_cny,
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
        manager.estimate_per_run = lambda analysts, depth, currency="USD", models=None: 0.04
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
        manager.estimate_per_run = lambda analysts, depth, currency="USD", models=None: 0.04
        bt = manager.create("t", ["600519.SH"], ["2024-06-07"], ["market"], 1,
                            "MiniMax-M4", "MiniMax-M3.1-Flash", None,
                            provider="minimax-cn", budget_cny=1.0)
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


class BudgetPerCurrency(unittest.TestCase):
    """A budget caps the currency it is in, and the other currency's spending is not it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "desk.db")
        self._version = bt_module.engine_version
        bt_module.engine_version = lambda: "test"

    def tearDown(self):
        bt_module.engine_version = self._version
        self.store._conn.close()
        self.tmp.cleanup()

    def _run(self, budget_usd=None, budget_cny=None, provider="minimax-cn", per_run=(0.04, 0.0)):
        """A backtest with one run, and the budget it was given."""
        runs = FakeRuns(self.store, cost=0.04, cost_cny=0.05)
        manager = BacktestManager(self.store, runs)
        manager.estimate_per_run = lambda analysts, depth, currency="USD", models=None: per_run[0] if currency == "USD" else per_run[1]
        bt = manager.create("t", ["AAPL"], ["2025-09-12", "2025-09-19"], ["market"], 1, "deep", "quick",
                            budget_usd, provider=provider, budget_cny=budget_cny)
        manager._stop[bt["id"]] = __import__("threading").Event()
        manager._loop(bt["id"])
        return manager.detail(bt["id"])

    def test_a_renminbi_budget_is_not_touched_by_dollar_spending(self):
        """The cap is in the currency of the provider.

        A run that spent 0.04 dollars has spent nothing in renminbi, so a
        renminbi budget is not reached.
        """
        detail = self._run(budget_cny=1.0)

        self.assertEqual(detail["status"], "finished", "the dollar spending did not stop it")
        self.assertEqual(detail["spent_usd"], 0.08, "two runs at 0.04 dollars")
        self.assertEqual(detail["spent_cny"], 0.10, "two runs at 0.05 renminbi")

    def test_a_dollar_budget_is_not_touched_by_renminbi_spending(self):
        """And the other way round: the dollars cap the dollars."""
        detail = self._run(budget_usd=0.01, provider="deepseek", per_run=(0.04, 0.0))

        self.assertEqual(detail["status"], "paused")
        self.assertIn("USD", detail["note"])

    def test_without_history_for_that_currency_the_estimate_is_unknown(self):
        """No renminbi runs yet: the estimate is unknown, and nothing is made up."""
        manager = BacktestManager(self.store, FakeRuns(self.store))

        self.assertIsNone(manager.estimate_per_run(["market"], 1, "CNY"))
        self.assertIsNotNone(manager.estimate_per_run(["market"], 1, "USD"))

    def test_without_an_estimate_the_cap_is_read_from_what_was_spent(self):
        """A renminbi budget with no estimate: the cap is what was spent."""
        detail = self._run(budget_cny=0.01, per_run=(0.04, None))

        self.assertEqual(detail["status"], "paused")
        self.assertIn("CNY", detail["note"])
        self.assertIn("no estimate", detail["note"])


class BudgetInTheRightCurrency(unittest.TestCase):
    """A budget in another currency is not a budget.

    Nothing is ever spent in the other currency, so its cap can never be
    reached: the backtest would run on with no ceiling at all. The rule is
    that the budget has to be in the currency the backtest is billed in, and
    a request that breaks it is refused.
    """

    def setUp(self):
        from fastapi.testclient import TestClient

        from deskapp import api
        from deskapp.backtest import BacktestManager

        self.api = api
        self.tmp = tempfile.TemporaryDirectory()
        scratch = Store(Path(self.tmp.name) / "desk.db")
        self._version = bt_module.engine_version
        bt_module.engine_version = lambda: "test"
        self.addCleanup(setattr, bt_module, "engine_version", self._version)
        self.runs = FakeRuns(scratch)
        patcher = mock.patch.multiple(api, manager=mock.Mock(), backtests=BacktestManager(scratch, self.runs),
                                      store=scratch)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        self.client = TestClient(api.app)

    def _body(self, **over):
        body = {
            "name": "t", "tickers": ["AAPL"], "start": "2024-01-01", "end": "2024-06-30",
            "analysts": ["market"], "depth": 1, "deep_model": "deep", "quick_model": "quick",
            "provider": "deepseek", "budget_usd": 5.0,
        }
        body.update(over)
        return body

    def _create(self, **over):
        with mock.patch.object(self.api, "weekly_dates", return_value=["2024-01-05", "2024-01-12"]):
            return self.client.post("/api/backtests", json=self._body(**over))

    def test_a_dollar_budget_for_a_renminbi_backtest_is_refused(self):
        """The backtest will be billed in renminbi, so it needs a renminbi budget."""
        res = self._create(provider="minimax-cn", deep_model="MiniMax-M4", quick_model="MiniMax-M3.1-Flash",
                           budget_usd=3.0, budget_cny=None)

        self.assertEqual(res.status_code, 400)
        detail = res.json()["detail"]
        self.assertIn("CNY", detail)
        self.assertIn("budget_cny", detail)

    def test_a_renminbi_budget_for_a_dollar_backtest_is_refused(self):
        """And the other way round."""
        res = self._create(provider="deepseek", budget_usd=None, budget_cny=2.0)

        self.assertEqual(res.status_code, 400)
        detail = res.json()["detail"]
        self.assertIn("USD", detail)
        self.assertIn("budget_usd", detail)

    def test_a_budget_in_a_third_currency_is_refused(self):
        """Both budgets given, but the backtest is billed in neither of them."""
        from deskapp import settings

        with mock.patch.dict(settings.PRICING, {"weird-model": {"in": 1.0, "out": 1.0, "currency": "EUR"}}):
            res = self._create(provider="minimax-cn", deep_model="weird-model", quick_model="weird-model",
                               budget_usd=3.0, budget_cny=2.0)

        self.assertEqual(res.status_code, 400)
        self.assertIn("EUR", res.json()["detail"])

    def test_the_budget_in_the_right_currency_is_accepted(self):
        """The rule refuses the mismatches, not the backtests."""
        renminbi = self._create(provider="minimax-cn", deep_model="MiniMax-M4", quick_model="MiniMax-M3.1-Flash",
                                budget_usd=None, budget_cny=30.0)
        dollars = self._create(provider="deepseek", budget_usd=5.0)

        self.assertEqual(renminbi.status_code, 200)
        self.assertEqual(dollars.status_code, 200)

    def test_a_backtest_without_any_budget_is_refused(self):
        """A backtest with no ceiling would run on and on: the ceiling is the point."""
        res = self._create(budget_usd=None, budget_cny=None)

        self.assertEqual(res.status_code, 400)
        self.assertIn("budget_usd", res.json()["detail"])

    def test_a_refused_backtest_costs_no_calendar_call(self):
        """The vendor's calendar is not fetched for a request that is refused."""
        with mock.patch.object(self.api, "weekly_dates", return_value=["2024-01-05"]) as calendar:
            res = self._create(provider="minimax-cn", deep_model="MiniMax-M4", quick_model="MiniMax-M3.1-Flash",
                               budget_usd=3.0, budget_cny=None)

        self.assertEqual(res.status_code, 400)
        calendar.assert_not_called()

    def test_the_preview_does_not_need_a_budget(self):
        """The preview's job is to price the backtest before the budget is chosen."""
        with mock.patch.object(self.api, "weekly_dates", return_value=["2024-01-05"]):
            res = self.client.post("/api/backtests/preview", json=self._body(budget_usd=None))

        self.assertEqual(res.status_code, 200)

    def test_a_stored_backtest_with_the_wrong_budget_cannot_be_started(self):
        """A record made before the rule refuses to start rather than run uncapped."""
        self.api.store.create_backtest({
            "id": "bt-old", "name": "t", "created_at": 1.0, "status": "ready",
            "config": {"tickers": ["AAPL"], "dates": ["2024-01-05"], "analysts": ["market"], "depth": 1,
                       "deep_model": "MiniMax-M4", "quick_model": "MiniMax-M3.1-Flash",
                       "memory": "off", "engine_version": "test", "provider": "minimax-cn"},
            "items": [], "budget_usd": 39.0, "note": None})

        with mock.patch.dict(os.environ, {"MINIMAX_CN_API_KEY": "test-key"}):
            res = self.client.post("/api/backtests/bt-old/start")

        self.assertEqual(res.status_code, 409)
        self.assertIn("CNY", res.json()["detail"])
        self.assertEqual(self.runs.submitted, [], "no run was submitted")

    def test_a_stored_backtest_with_the_right_budget_starts(self):
        """The rule refuses the mismatches, not the backtests."""
        self.api.store.create_backtest({
            "id": "bt-ok", "name": "t", "created_at": 1.0, "status": "ready",
            "config": {"tickers": ["AAPL"], "dates": ["2024-01-05"], "analysts": ["market"], "depth": 1,
                       "deep_model": "MiniMax-M4", "quick_model": "MiniMax-M3.1-Flash",
                       "memory": "off", "engine_version": "test", "provider": "minimax-cn"},
            "items": [], "budget_usd": None, "budget_cny": 39.0, "note": None})

        with mock.patch.dict(os.environ, {"MINIMAX_CN_API_KEY": "test-key"}):
            res = self.client.post("/api/backtests/bt-ok/start")

        self.assertEqual(res.status_code, 200)


class EstimateWithoutAPrice(unittest.TestCase):
    """A model the desk has no price for gets no estimate.

    A made-up number would be a made-up price, and a cap built on it would
    stop a backtest early for no reason: a local model is free, and a model
    the provider does not price costs nothing that is known here.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "desk.db")

    def tearDown(self):
        self.store._conn.close()
        self.tmp.cleanup()

    def test_an_unpriced_model_has_no_estimate(self):
        """Neither currency gets a made-up estimate for a model with no price."""
        manager = BacktestManager(self.store, FakeRuns(self.store))

        self.assertIsNone(manager.estimate_per_run(["market"], 1, "USD", ["llama3"]))
        self.assertIsNone(manager.estimate_per_run(["market"], 1, "CNY", ["MiniMax-M2.7"]))

    def test_a_priced_model_still_gets_an_estimate(self):
        """DeepSeek is priced, so it keeps its estimate."""
        manager = BacktestManager(self.store, FakeRuns(self.store))

        self.assertIsNotNone(manager.estimate_per_run(["market"], 1, "USD", ["deepseek-v4-pro"]))

    def test_a_backtest_on_an_unpriced_model_has_no_estimate(self):
        """The backtest's own estimate is empty, so the cap is read from what was spent."""
        manager = BacktestManager(self.store, FakeRuns(self.store))
        bt = manager.create("t", ["AAPL"], ["2025-09-12"], ["market"], 1, "llama3", "llama3", 5.0,
                            provider="ollama")

        detail = manager.detail(bt["id"])

        self.assertIsNone(detail["estimate_per_run_usd"])
        self.assertIsNone(detail["estimate_per_run_cny"])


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

    def test_a_renminbi_budget_is_accepted_on_its_own(self):
        """The budget may be given in renminbi only, and the preview says which currency."""
        grid = [f"2024-01-{day:02d}" for day in range(1, 11)]

        res, _ = self._preview(grid, budget_usd=None, budget_cny=30.0, provider="minimax-cn",
                               deep_model="MiniMax-M4", quick_model="MiniMax-M3.1-Flash")

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["currency"], "CNY")

    def test_a_currency_without_history_has_no_estimate(self):
        """No renminbi runs yet: the estimate is empty, not a made-up number."""
        grid = [f"2024-01-{day:02d}" for day in range(1, 11)]
        self.api.backtests.estimate_per_run.side_effect = (
            lambda analysts, depth, currency="USD", models=None: 0.04 if currency == "USD" else None)

        res, _ = self._preview(grid, provider="minimax-cn",
                               deep_model="MiniMax-M4", quick_model="MiniMax-M3.1-Flash")

        data = res.json()
        self.assertIsNone(data["estimate_per_run_cny"])
        self.assertIsNone(data["estimate_total_cny"])
        self.assertEqual(data["estimate_per_run_usd"], 0.04)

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


class ReuseAndReplay(unittest.TestCase):
    """A reused run must be the same run, and a replay must use the prices its decisions came from."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "desk.db")

    def tearDown(self):
        self.store._conn.close()
        self.tmp.cleanup()

    def _finished_run(self, provider: str) -> str:
        """A finished run with the given provider."""
        run_id = f"run-{provider}"
        self.store.create_run({
            "id": run_id, "ticker": "600519.SH", "trade_date": "2025-09-12",
            "analysts": ["market"], "depth": 1, "deep_model": "deep", "quick_model": "quick",
            "status": "finished", "created_at": time.time(), "started_at": time.time(),
            "finished_at": time.time(), "cost_usd": 0.04, "rating": "Hold",
            "engine_version": "test", "purpose": "backtest", "backtest_id": "bt-1",
            "memory": "off", "variant": "", "provider": provider,
        })
        return run_id

    def test_a_run_of_another_provider_is_not_reused(self):
        """minimax and minimax-cn suggest the same model ids.

        The reuse matched on everything but the provider, so a backtest on one
        endpoint took the decisions of another -- for free, and wrong.
        """
        run_id = self._finished_run("minimax")

        found = self.store.find_reusable_run(
            "600519.SH", "2025-09-12", ["market"], 1, "deep", "quick", "off", "test", "",
            provider="minimax",
        )
        self.assertIsNotNone(found, "the same provider's run is reused")
        self.assertEqual(found["id"], run_id)

        other = self.store.find_reusable_run(
            "600519.SH", "2025-09-12", ["market"], 1, "deep", "quick", "off", "test", "",
            provider="minimax-cn",
        )
        self.assertIsNone(other, "another provider's run is not reused")

    def test_a_run_without_a_provider_counts_as_deepseek(self):
        """The runs written before the provider column default to DeepSeek."""
        run_id = self._finished_run("deepseek")
        self.store._conn.execute("UPDATE runs SET provider = NULL WHERE id = ?", (run_id,))
        self.store._conn.commit()

        found = self.store.find_reusable_run(
            "600519.SH", "2025-09-12", ["market"], 1, "deep", "quick", "off", "test", "",
            provider="deepseek",
        )
        self.assertIsNotNone(found, "an old run is a DeepSeek run")

    def test_the_replay_follows_the_variant_of_the_decisions(self):
        """An A-share backtest on another variant replays on that variant's prices.

        The decisions came from the engine's US path, so the replay has to use
        the same prices: a Tushare factor cannot be applied to a Yahoo entry
        price.
        """
        import pandas as pd

        from deskapp import simulate

        frame = pd.DataFrame(
            {"Open": [1.0], "High": [1.0], "Low": [1.0], "Close": [1.0]},
            index=pd.to_datetime(["2025-09-12"]),
        )
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(simulate, "PRICES_DIR", Path(tmp)), \
                mock.patch("yfinance.Ticker") as ticker:
            ticker.return_value.history.return_value = frame
            simulate.run_ticker("600519.SH", [simulate.Decision("2025-09-12", "Buy")], 10,
                                variant="prompt_pre1196")

        self.assertTrue(ticker.return_value.history.called, "Yahoo answered, not the store")

    def test_the_prices_note_follows_the_variant(self):
        """The payload says which prices the replay traded on."""
        from deskapp import api

        self.assertIn("Tushare", api._prices_note("tushare_cn"))
        self.assertIn("Yahoo", api._prices_note("prompt_pre1196"))
        self.assertIn("that ticker's last decision date", api._prices_note("tushare_cn"))

    def test_the_siblings_compare_the_provider(self):
        """Two backtests that differ only in the provider are not a variant pair.

        The compare page says that only the framework variant differs, so a
        backtest on another provider must not sit beside this one.
        """
        from deskapp import api

        self.assertIn("provider", api.SIBLING_KEYS)

    def test_a_factor_with_no_value_is_the_desks_error(self):
        """A factor that came back empty is a vendor failure, not a crash.

        The store hands back a missing value as None, and reading it as a
        number would raise a TypeError -- which is not one of the engine's
        error types and would come out as a 500.
        """
        from deskapp import simulate

        with mock.patch.object(simulate, "_CLIENT") as client:
            client.call_stored.return_value = ([{"trade_date": "20240102", "adj_factor": None}], None)
            with self.assertRaises(ValueError) as caught:
                simulate.load_bars("600519.SH", "20240101", basis="20240108", variant="tushare_cn")

        self.assertIn("factor", str(caught.exception).lower())

    def test_a_price_with_no_value_is_the_desks_error(self):
        """A bar whose price came back empty is a vendor failure, not a crash.

        The same as the factor: the store hands back None, and reading it as a
        number raises a TypeError that would come out as a 500.
        """
        from deskapp import simulate

        def answer(api_name, params, spec, ts_code="", fields=""):
            """A daily bar with no open price and a factor that is there."""
            if api_name == "adj_factor":
                return ([{"trade_date": "20240102", "adj_factor": 1.0}], None)
            return ([{"trade_date": "20240102", "open": None, "high": 1.0,
                      "low": 1.0, "close": None}], None)

        with mock.patch.object(simulate, "_CLIENT") as client:
            client.call_stored.side_effect = answer
            with self.assertRaises(ValueError) as caught:
                simulate.load_bars("600519.SH", "20240101", basis="20240108", variant="tushare_cn")

        self.assertIn("open", str(caught.exception).lower())

    def test_a_backtest_without_a_provider_is_a_deepseek_sibling(self):
        """A backtest written before the provider was recorded is DeepSeek's.

        The compare page pairs the backtests that differ only by the framework
        variant, so the two are paired even when one of them has no provider
        key at all.
        """
        from deskapp import api

        config = {"tickers": ["600519.SH"], "dates": ["2025-09-12"], "analysts": ["market"], "depth": 1,
                  "deep_model": "deep", "quick_model": "quick", "memory": "off", "engine_version": "test",
                  "provider": "deepseek"}
        mine = {"id": "bt-1", "name": "new", "status": "ready", "spent_usd": 0.0,
                "config": config, "created_at": 1.0}
        older = {"id": "bt-2", "name": "old", "status": "ready", "spent_usd": 0.0,
                 "config": {k: v for k, v in config.items() if k != "provider"}, "created_at": 2.0}

        store = mock.Mock()
        store.get_backtest.return_value = mine
        store.list_backtests.return_value = [mine, older]
        manager = mock.Mock()
        manager.detail.return_value = {"counts": {"finished": 0}, "items": [], "spent_usd": 0.0,
                                       "spent_cny": 0.0, "currency": "USD"}
        with mock.patch.object(api, "store", store), mock.patch.object(api, "backtests", manager):
            siblings = api._siblings("bt-1")

        self.assertEqual([s["id"] for s in siblings], ["bt-1", "bt-2"],
                         "the backtest written before the provider existed is a pair")

    def test_a_missing_token_is_not_a_bad_request(self):
        """A vendor that is not configured is a vendor failure, not a bad request.

        VendorNotConfiguredError is also a ValueError, so it has to be caught
        before it: a missing token is not something the caller sent wrong.
        """
        from fastapi.testclient import TestClient

        from deskapp import api
        from tradingagents.dataflows.errors import VendorNotConfiguredError

        with mock.patch.object(api, "weekly_dates",
                               side_effect=VendorNotConfiguredError("TUSHARE_TOKEN is not set")):
            with TestClient(api.app) as client:
                res = client.post("/api/backtests", json={
                    "name": "t", "tickers": ["600519.SH"], "start": "2024-01-01", "end": "2024-06-30",
                    "analysts": ["market"], "depth": 1, "deep_model": "d", "quick_model": "q",
                    "provider": "deepseek", "budget_usd": 1.0,
                })

        self.assertEqual(res.status_code, 502)


if __name__ == "__main__":
    unittest.main()
