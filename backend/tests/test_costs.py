"""What a call cost, in the currency the provider bills in.

Two things are measured here rather than assumed: the cache is priced as the
cache, not as input (MiniMax counts the cached tokens inside the prompt
tokens), and the prices are in the currency the provider charges (a renminbi
model costs renminbi, and a backtest's budget is in the currency of the
provider it runs on).

The tests are offline: no provider is called.
"""

import unittest
from unittest import mock

from deskapp import capture, settings
from deskapp.store import Store


class EstimateCost(unittest.TestCase):
    """What one call cost, and in which currency."""

    def test_the_cache_is_priced_as_the_cache(self):
        """The cached tokens come out of the input before the input is priced.

        MiniMax counts the cached tokens inside the prompt tokens (measured:
        204 including 128 cached), so pricing the whole prompt as input would
        bill the cache twice.
        """
        cost, currency = settings.estimate_cost("MiniMax-M4", 204, 4, cached=128)

        expected = (204 - 128) * 5.00 + 128 * 0.30 + 4 * 20.00
        self.assertAlmostEqual(cost, expected / 1_000_000, places=12)
        self.assertEqual(currency, "CNY")

    def test_the_currency_is_the_providers_own(self):
        """A renminbi model costs renminbi; a dollar model costs dollars."""
        self.assertEqual(settings.estimate_cost("deepseek-v4-pro", 1000, 100)[1], "USD")
        self.assertEqual(settings.estimate_cost("MiniMax-M3.1-Flash", 1000, 100)[1], "CNY")

    def test_a_model_without_a_cache_price_bills_the_cache_as_input(self):
        """A model with no cache price has no cache discount."""
        cost, currency = settings.estimate_cost("deepseek-v4-pro", 1000, 100, cached=400)

        self.assertAlmostEqual(cost, 1000 * 0.435 / 1_000_000 + 100 * 0.87 / 1_000_000, places=12)
        self.assertEqual(currency, "USD")

    def test_an_unknown_model_has_no_price(self):
        self.assertIsNone(settings.estimate_cost("no-such-model", 100, 100))


class UsageCapture(unittest.TestCase):
    """A streamed call carries no usage unless the provider is asked for it."""

    class _FakeLLM:
        stream_usage = False

    class _FakeClient:
        def __init__(self, provider):
            self.provider = provider

        def get_llm(self):
            return UsageCapture._FakeLLM()

    def test_the_patch_covers_the_providers_that_were_measured(self):
        """MiniMax's streamed answers carry no usage unless stream_usage is on.

        Measured 2026-12-04: without it the usage is None, with it the
        input, the output and the cached tokens come back. Only the providers
        that were measured get it: a provider that does not take the option
        would fail the run.
        """
        from tradingagents.llm_clients import openai_client

        original = openai_client.OpenAIClient.get_llm
        self.addCleanup(setattr, openai_client.OpenAIClient, "get_llm", original)
        openai_client.OpenAIClient.get_llm = lambda self: UsageCapture._FakeLLM()

        installed = capture._LOCAL_USAGE_INSTALLED
        self.addCleanup(setattr, capture, "_LOCAL_USAGE_INSTALLED", installed)
        capture._LOCAL_USAGE_INSTALLED = False
        capture.install_local_usage()

        patched = openai_client.OpenAIClient.get_llm
        for provider, expected in (("ollama", True), ("minimax", True), ("minimax-cn", True),
                                   ("deepseek", False), ("qwen", False)):
            with self.subTest(provider=provider):
                llm = patched(self._FakeClient(provider))
                self.assertEqual(llm.stream_usage, expected)

    def test_the_cached_tokens_are_priced_as_the_cache(self):
        """The usage's cached tokens go into the price, not just into the log."""
        usage = {"input_tokens": 204, "output_tokens": 4,
                 "input_token_details": {"cache_read": 128}}
        with mock.patch.object(capture, "estimate_cost",
                               return_value=(1.0, "CNY")) as priced:
            capture._cost_of("MiniMax-M4", usage)

        self.assertEqual(priced.call_args.args[3], 128, "the cached tokens are priced")


class CurrencyColumns(unittest.TestCase):
    """The two new columns: old rows have none, new rows carry the amount."""

    def setUp(self):
        import tempfile
        from pathlib import Path

        self._tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self._tmp.name) / "desk.db")

    def tearDown(self):
        self.store._conn.close()
        self._tmp.cleanup()

    def _run(self, **extra):
        row = {"id": "r1", "ticker": "600519.SH", "trade_date": "2025-11-28",
               "analysts": ["market"], "depth": 1, "deep_model": "MiniMax-M4",
               "quick_model": "MiniMax-M3.1-Flash", "status": "finished",
               "created_at": 1.0, "started_at": 1.0, "finished_at": 2.0,
               "rating": "Hold", "decision": "{}", "tokens_in": 204, "tokens_out": 4,
               "cost_usd": 0.0, "llm_calls": 1, "tool_calls": 0, "flags": 0, "error": None}
        row.update(extra)
        self.store.create_run(row)
        return self.store.get_run("r1")

    def test_an_old_run_has_no_renminbi_cost(self):
        """The new column is empty for the runs that were written before it.

        Empty means "no such amount", not zero: a run that cost nothing and a
        run whose currency was not recorded are not the same fact.
        """
        row = self._run()
        self.assertIsNone(row["cost_cny"])

    def test_a_new_run_carries_its_renminbi_cost(self):
        row = self._run(cost_cny=1.25)
        self.assertEqual(row["cost_cny"], 1.25)
        self.assertEqual(row["cost_usd"], 0.0, "the old column is untouched")

    def test_an_old_backtest_has_no_renminbi_budget(self):
        self.store.create_backtest({"id": "bt-1", "name": "t", "created_at": 1.0, "status": "ready",
                                    "config": "{}", "items": "[]", "budget_usd": 5.0, "note": None})
        bt = self.store.get_backtest("bt-1")
        self.assertIsNone(bt["budget_cny"])
        self.assertEqual(bt["budget_usd"], 5.0, "the old column is untouched")


class ProviderModels(unittest.TestCase):
    """The models the Chinese endpoint serves."""

    def test_the_chinese_endpoint_serves_the_new_models(self):
        provider = settings.PROVIDERS["minimax-cn"]
        self.assertEqual(provider["quick"], ["MiniMax-M3.1-Flash"])
        self.assertEqual(provider["deep"], ["MiniMax-M4"])

    def test_the_international_endpoint_is_unchanged(self):
        provider = settings.PROVIDERS["minimax"]
        self.assertEqual(provider["quick"], ["MiniMax-M2.7-highspeed", "MiniMax-M3", "MiniMax-M2.5-highspeed"])
        self.assertEqual(provider["deep"], ["MiniMax-M2.7", "MiniMax-M3", "MiniMax-M2.5"])


class CurrencyInTheApi(unittest.TestCase):
    """The browser is told which currency a thing is in, so it never has to guess."""

    def test_a_run_row_says_which_currency_it_cost(self):
        """A renminbi run is labelled renminbi, a dollar run dollars."""
        from deskapp import api

        rows = [{"id": "r1", "status": "finished", "deep_model": "MiniMax-M4",
                 "quick_model": "MiniMax-M3.1-Flash", "provider": "minimax-cn"},
                {"id": "r2", "status": "finished", "deep_model": "deepseek-v4-pro",
                 "quick_model": "deepseek-v4-flash", "provider": "deepseek"}]
        store = mock.Mock()
        store.list_runs.return_value = rows
        with mock.patch.object(api, "store", store):
            runs = api.list_runs()["runs"]

        self.assertEqual([r["currency"] for r in runs], ["CNY", "USD"])

    def test_the_meta_says_which_currency_a_provider_bills_in(self):
        """The provider's currency comes from the price of its models."""
        from deskapp import api

        currencies = {p["id"]: p["currency"] for p in api.meta()["providers"]}

        self.assertEqual(currencies["minimax-cn"], "CNY")
        self.assertEqual(currencies["minimax"], "USD", "the international endpoint is untouched")
        self.assertEqual(currencies["deepseek"], "USD")


if __name__ == "__main__":
    unittest.main()
