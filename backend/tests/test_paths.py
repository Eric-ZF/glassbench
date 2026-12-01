"""File routes must never serve anything outside the frontend build or a run's own folder.

The client these tests use starts the application, and the application's lifespan
marks every run that is still in flight as failed. That is right for the desk and
wrong for a test: the store the module holds is the production database, so the
suite would fail every live run and write "Desk stopped before the run finished"
on it. The bogus error stays on the record after the run finishes normally, so a
reader of the runs table sees a finished run carrying an error that says the desk
stopped mid-run. The client below therefore runs against a throwaway database,
and the module's own attributes are put back afterwards.
"""

import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from deskapp import api
from deskapp.store import Store

SPA_MARKER = '<div id="root">'

# The error the lifespan writes on a run that was still in flight (store.py).
INTERRUPTED = "Desk stopped before the run finished"


def _run(run_id: str, status: str) -> dict:
    """One run row, shaped like the store's own."""
    return {
        "id": run_id, "ticker": "AAPL", "trade_date": "2024-06-10",
        "analysts": ["market"], "depth": 1, "deep_model": "deep", "quick_model": "quick",
        "status": status, "created_at": time.time(),
    }


@contextmanager
def _desk_client():
    """A client whose lifespan writes to a throwaway database, never to the production one.

    The store is replaced for as long as the client is open, and the managers are
    replaced with it: they are handed the store, and the run manager would carry on
    from it. The attributes the lifespan overwrites are put back afterwards, whether
    the client closed cleanly or not, so the patch cannot leak into the tests that
    run after this one.
    """
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Store(Path(tmp) / "desk.db")
        # A run in flight, so the lifespan has the work it does to do.
        scratch.create_run(_run("test-run", "running"))
        saved = (api.manager, api.backtests, api.bus.loop)
        try:
            with mock.patch.object(api, "store", scratch), \
                    mock.patch.object(api, "RunManager"), \
                    mock.patch.object(api, "BacktestManager"):
                with TestClient(api.app) as client:
                    yield client
        finally:
            api.manager, api.backtests, api.bus.loop = saved


class PathContainment(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctx = _desk_client()
        cls.client = cls.ctx.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.ctx.__exit__(None, None, None)

    def test_spa_routes_serve_index(self):
        for path in ("/", "/runs", "/runs/some-id"):
            res = self.client.get(path)
            self.assertEqual(res.status_code, 200)
            self.assertIn(SPA_MARKER, res.text)

    def test_spa_traversal_falls_back_to_index(self):
        for path in ("/..%2f..%2fbackend%2fdeskapp%2fsettings.py", "/%2e%2e/%2e%2e/.gitignore", "/..\\..\\README.md"):
            res = self.client.get(path)
            self.assertNotIn("KEYS_FILE", res.text)
            self.assertNotIn(".venv/", res.text)
            if res.status_code == 200:
                self.assertIn(SPA_MARKER, res.text)

    def test_run_files_traversal_blocked(self):
        runs = self.client.get("/api/runs").json()["runs"]
        if not runs:
            self.skipTest("no runs recorded yet")
        run_id = runs[0]["id"]
        for path in ("..%2f..%2fdesk.db", "../../desk.db", "..%5c..%5cdesk.db"):
            res = self.client.get(f"/api/runs/{run_id}/files/{path}")
            self.assertIn(res.status_code, (404, 400))


class ProductionDatabaseLeftAlone(unittest.TestCase):
    """The suite must leave the production database alone.

    Entering the client starts the application, and the application's lifespan
    marks every run that is still in flight as failed. That is right for the desk
    and wrong for a test: the store the module holds is the production database,
    so a suite that starts the client without replacing it fails every live run
    and writes "Desk stopped before the run finished" on it. The bogus error stays
    on the record after the run finishes normally, so a reader of the runs table
    sees a finished run carrying an error that says the desk stopped mid-run.
    """

    def test_the_client_does_not_mark_a_run_in_flight_as_failed(self):
        """The lifespan must not write to the store the module holds.

        The stand-in below is the production database for the length of the test: it
        holds a run that is in flight, and the lifespan marks a run in flight as
        failed -- so the row would change if the lifespan wrote to it.
        """
        with tempfile.TemporaryDirectory() as tmp:
            production = Store(Path(tmp) / "production.db")
            production.create_run(_run("run-in-flight", "running"))
            # The module now holds the stand-in instead of the production store.
            with mock.patch.object(api, "store", production):
                PathContainment.setUpClass()
                try:
                    used = api.store
                    marked = used.get_run("test-run") or {}
                    row = production.get_run("run-in-flight")
                finally:
                    PathContainment.tearDownClass()
        # The lifespan did its work: the run in flight on the store it used is now
        # failed, with the error the lifespan writes.
        self.assertEqual(marked.get("status"), "failed",
                         "the client's lifespan did not mark the run in flight as failed")
        self.assertEqual(marked.get("error"), INTERRUPTED)
        # And it did that work on the throwaway, not on the production database:
        # the store the module held is not the one the lifespan wrote to, and the
        # run in flight on it is untouched.
        self.assertIsNot(used, production,
                         "the client's lifespan used the store the module held")
        self.assertEqual(row["status"], "running",
                         "the client's lifespan marked a run in flight as failed")
        self.assertIsNone(row["error"],
                          "the client's lifespan wrote an error onto a run in flight")


if __name__ == "__main__":
    unittest.main()
