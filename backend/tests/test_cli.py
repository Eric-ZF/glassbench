"""The command line makes the same choices the web app makes.

The command line is a way into the desk, so an A-share ticker has to take
the Tushare path there as well: on the engine's US path the price table of
a past date is rewritten by today's dividends, which is the one thing the
local store exists to prevent.
"""

import contextlib
import io
import os
import sys
import unittest
from unittest import mock


class CommandLine(unittest.TestCase):
    """``python -m deskapp run`` routes an A-share to Tushare, and checks its arguments."""

    def _submit(self, argv):
        """The arguments one command-line run was submitted with."""
        from deskapp import __main__ as cli

        manager = mock.Mock()
        manager.submit.return_value = "run-1"
        store = mock.Mock()
        store.events_since.return_value = [
            {"seq": 1, "type": "run.finished", "agent": None, "payload": {}, "ts": 0.0}
        ]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-key"}), \
                mock.patch("deskapp.keys.load_keys"), \
                mock.patch("deskapp.runner.RunManager", return_value=manager), \
                mock.patch("deskapp.store.Store", return_value=store), \
                mock.patch("deskapp.events.EventBus"), \
                contextlib.redirect_stdout(io.StringIO()):
            cli.main()
        return manager.submit.call_args

    def test_an_a_share_run_goes_to_the_tushare_path(self):
        """An A-share run must not read the engine's US prices."""
        call = self._submit(["deskapp", "run", "600519.SH", "--date", "2025-11-28"])
        self.assertEqual(call.kwargs.get("variant"), "tushare_cn")

    def test_a_us_run_keeps_the_default_path(self):
        """A US ticker is not routed to Tushare."""
        call = self._submit(["deskapp", "run", "NVDA"])
        self.assertEqual(call.kwargs.get("variant"), "")

    def test_an_unknown_provider_is_refused_before_anything_is_queued(self):
        """The web app refuses an unknown provider; the command line does too."""
        from deskapp import __main__ as cli

        with mock.patch.object(sys, "argv", ["deskapp", "run", "NVDA", "--provider", "nope"]), \
                mock.patch("deskapp.runner.RunManager") as manager:
            code = cli.main()

        self.assertEqual(code, 2)
        manager.return_value.submit.assert_not_called()

    def test_an_unknown_analyst_is_refused_before_anything_is_queued(self):
        """The web app refuses an unknown analyst; the command line does too."""
        from deskapp import __main__ as cli

        with mock.patch.object(sys, "argv", ["deskapp", "run", "NVDA", "--analysts", "market,nope"]), \
                mock.patch("deskapp.runner.RunManager") as manager:
            code = cli.main()

        self.assertEqual(code, 2)
        manager.return_value.submit.assert_not_called()

    def test_a_provider_without_its_key_is_refused_before_anything_is_queued(self):
        """A provider whose key is not loaded is refused, as it is on the web.

        Left to the engine, the run would be queued and then fail in there,
        long after the command line said nothing was wrong.
        """
        from deskapp import __main__ as cli

        with mock.patch.dict(os.environ, {"MINIMAX_CN_API_KEY": ""}), \
                mock.patch("deskapp.keys.load_keys"), \
                mock.patch.object(sys, "argv", ["deskapp", "run", "NVDA", "--provider", "minimax-cn"]), \
                mock.patch("deskapp.runner.RunManager") as manager:
            code = cli.main()

        self.assertEqual(code, 2)
        manager.return_value.submit.assert_not_called()

    def test_a_run_installs_the_memory_settlement(self):
        """The settlement is installed for every run, not only for A-shares.

        The shared log holds the decisions of both markets, and a run settles
        the pending entries of every ticker in it -- so an A-share decision in
        there has to be settled on A-share prices, whichever kind of run is
        doing the settling.
        """
        import pandas as pd
        from tradingagents.memory import settlement as engine_settlement

        saved = engine_settlement.get_closes
        self.addCleanup(setattr, engine_settlement, "get_closes", saved)
        engine_settlement.get_closes = lambda *a, **k: pd.Series(dtype=float)

        self._submit(["deskapp", "run", "NVDA"])

        self.assertTrue(getattr(engine_settlement.get_closes, "_desk_tushare_settlement", False),
                        "the settlement was installed for a US run")


if __name__ == "__main__":
    unittest.main()
