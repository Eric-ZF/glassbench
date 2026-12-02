"""The accumulating store: one directory per ticker, one file per dataset.

The client this replaces cached every answer under a hash of the query, so two
windows of the same ticker were two unrelated files and nothing accumulated.
The store keeps a ticker's data in one place: a directory per ticker, one CSV
per dataset, and a small index that says which range each dataset covers.

The tests are offline: the rows are made up here, nothing is fetched.
"""

from __future__ import annotations

import csv
import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from deskapp.tushare_store import SPECS, TushareStore

CODE = "600519.SH"
NAME = "贵州茅台"


def _daily(trade_date: str, close: str = "10.00") -> dict:
    """One daily bar."""
    return {
        "ts_code": CODE,
        "trade_date": trade_date,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "vol": "1234.0",
    }


def _statement(end_date: str, ann_date: str, revenue: str) -> dict:
    """One report row: a report period and the day it was announced."""
    return {
        "ts_code": CODE,
        "end_date": end_date,
        "ann_date": ann_date,
        "revenue": revenue,
    }


class StoreTestCase(unittest.TestCase):
    """A store on a temporary directory, so nothing touches the real one."""

    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = TushareStore(root=self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def directories(self) -> list[str]:
        """The names of the ticker's directories under the store root."""
        return sorted(p.name for p in self.root.iterdir() if p.is_dir())


class Layout(StoreTestCase):
    """Where a ticker's data lives, and what happens when it is renamed."""

    def test_a_ticker_is_found_by_its_code(self):
        self.store.merge(CODE, "daily", [_daily("20240102")], name=NAME)

        directory = self.store.dataset_dir(CODE)

        self.assertTrue(directory.is_dir(), "the directory the rows went to")
        self.assertEqual(directory.name, f"{CODE}_{NAME}")
        self.assertTrue((directory / "daily.csv").exists())

    def test_a_rename_keeps_one_directory(self):
        self.store.merge(CODE, "daily", [_daily("20240102")], name=NAME)
        self.store.merge(CODE, "daily", [_daily("20240103")], name="贵州茅台酒")

        directories = [name for name in self.directories() if name.startswith(CODE)]

        self.assertEqual(len(directories), 1, "a renamed ticker must not get a second directory")
        rows = self.store.read(CODE, "daily")
        self.assertEqual([row["trade_date"] for row in rows], ["20240102", "20240103"],
                         "both windows' rows are in the one file")

    def test_two_codes_with_one_name_keep_separate_directories(self):
        self.store.merge(CODE, "daily", [_daily("20240102")], name=NAME)
        self.store.merge("900901.SH", "daily", [_daily("20240103")], name=NAME)

        self.assertEqual(self.directories(), ["600519.SH_贵州茅台", "900901.SH_贵州茅台"])
        self.assertEqual(len(self.store.read(CODE, "daily")), 1)
        self.assertEqual(len(self.store.read("900901.SH", "daily")), 1)

    def test_data_without_a_ticker_lives_under_the_market_directory(self):
        headline = {"title": "零跑董事长回应一汽入股", "src": "凤凰财经", "pub_time": "2025-11-27 23:58:13"}

        self.store.merge("", "major_news", [headline])

        self.assertTrue((self.root / "_market" / "major_news.csv").exists())
        self.assertEqual(self.store.read("", "major_news")[0]["title"], headline["title"])

    def test_an_unknown_dataset_is_refused(self):
        with self.assertRaises(ValueError):
            self.store.read(CODE, "not_a_dataset")


class Merging(StoreTestCase):
    """What a merge does to the rows it already holds."""

    def test_a_row_with_the_same_key_replaces_the_old_one(self):
        self.store.merge(CODE, "daily", [_daily("20240102", "10.00")])

        self.store.merge(CODE, "daily", [_daily("20240102", "11.00")])

        rows = self.store.read(CODE, "daily")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["close"], "11.00", "the newer row wins")

    def test_a_restatement_keeps_both_versions(self):
        self.store.merge(CODE, "income", [_statement("20240930", "20241025", "100")])

        self.store.merge(CODE, "income", [_statement("20240930", "20241126", "90")])

        rows = self.store.read(CODE, "income")
        self.assertEqual(len(rows), 2, "both announcement dates are kept")
        self.assertEqual([row["ann_date"] for row in rows], ["20241025", "20241126"])

    def test_the_rows_are_stored_in_date_order(self):
        self.store.merge(CODE, "daily", [_daily("20240103"), _daily("20240101"), _daily("20240102")])

        rows = self.store.read(CODE, "daily")

        self.assertEqual([row["trade_date"] for row in rows], ["20240101", "20240102", "20240103"])

    def test_the_csv_reads_back(self):
        self.store.merge(CODE, "daily", [_daily("20240102")])

        rows = self.store.read(CODE, "daily")

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["trade_date"], "20240102")
        self.assertEqual(rows[0]["ts_code"], CODE)

    def test_the_csv_is_readable_by_a_person(self):
        self.store.merge(CODE, "daily", [_daily("20240103"), _daily("20240101")])

        text = (self.store.dataset_dir(CODE) / "daily.csv").read_text(encoding="utf-8")
        lines = text.splitlines()

        self.assertEqual(lines[0], "ts_code,trade_date,open,high,low,close,vol", "the header is the field names")
        self.assertEqual(lines[1].split(",")[1], "20240101", "the rows are in date order")
        self.assertEqual(lines[2].split(",")[1], "20240103")

    def test_a_merge_returns_the_rows_it_stored(self):
        merged = self.store.merge(CODE, "daily", [_daily("20240102")])

        self.assertEqual([row["trade_date"] for row in merged], ["20240102"])


class Coverage(StoreTestCase):
    """The index: which range a dataset covers, and how many rows it holds."""

    def test_covered_grows_with_the_rows(self):
        self.store.merge(CODE, "daily", [_daily("20240105"), _daily("20240101")])

        self.assertEqual(self.store.covered(CODE, "daily"), ("20240101", "20240105"))

    def test_the_index_file_says_what_the_store_holds(self):
        self.store.merge(CODE, "daily", [_daily("20240105"), _daily("20240101")])

        index = json.loads((self.store.dataset_dir(CODE) / "daily.index.json").read_text(encoding="utf-8"))

        self.assertEqual(index["covered"], ["20240101", "20240105"])
        self.assertEqual(index["rows"], 2)

    def test_nothing_is_covered_before_anything_is_stored(self):
        self.assertIsNone(self.store.covered(CODE, "daily"))


class Gap(StoreTestCase):
    """The gap between what the store holds and what a run asks for."""

    def test_gap_is_the_whole_window_when_nothing_is_covered(self):
        self.assertEqual(self.store.gap(CODE, "daily", "20240101", "20240110"), ("20240101", "20240110"))

    def test_gap_for_a_tail_dataset_keeps_the_tail_of_the_window(self):
        for day in range(1, 11):
            self.store.merge(CODE, "daily", [_daily(f"202401{day:02d}")])

        # daily refreshes its tail: the last five days are fetched again, so a
        # restatement of the newest bars reaches the store.
        self.assertEqual(self.store.gap(CODE, "daily", "20240101", "20240110"), ("20240106", "20240110"))

    def test_gap_for_a_tail_dataset_is_the_days_the_store_does_not_have(self):
        self.store.merge(CODE, "daily", [_daily("20240101"), _daily("20240110")])

        self.assertEqual(self.store.gap(CODE, "daily", "20240101", "20240120"), ("20240111", "20240120"))

    def test_gap_for_a_tail_dataset_is_the_whole_window_when_the_history_is_missing(self):
        self.store.merge(CODE, "daily", [_daily("20240601"), _daily("20240610")])

        # The window reaches back before the store does, so the missing history
        # and the tail are two separate pieces. One request cannot carry both,
        # so the whole window is asked for.
        self.assertEqual(self.store.gap(CODE, "daily", "20240101", "20240610"), ("20240101", "20240610"))

    def test_gap_for_an_always_dataset_is_the_whole_window(self):
        self.store.merge(CODE, "income", [
            _statement("20240101", "20240101", "100"),
            _statement("20241231", "20241231", "200"),
        ])

        # A statement is refetched every time: the vendor may have restated it.
        # A tail dataset would answer with the last five days of the window.
        self.assertEqual(self.store.gap(CODE, "income", "20240101", "20241231"), ("20240101", "20241231"))

    def test_gap_keeps_the_spelling_of_the_window(self):
        for day in range(1, 11):
            self.store.merge(CODE, "daily", [_daily(f"202401{day:02d}")])

        self.assertEqual(self.store.gap(CODE, "daily", "2024-01-01", "2024-01-10"), ("2024-01-06", "2024-01-10"))


class Concurrency(StoreTestCase):
    """Two runs writing the same ticker at once."""

    def test_two_threads_merging_at_once_lose_no_row(self):
        self.store.merge(CODE, "daily", [_daily("20240101")], name=NAME)
        path = self.store.dataset_dir(CODE) / "daily.csv"
        start = threading.Barrier(2)

        def merge_rows(first: int) -> None:
            start.wait()
            self.store.merge(CODE, "daily", [_daily(f"202401{day:02d}") for day in range(first, first + 5)])

        threads = [threading.Thread(target=merge_rows, args=(first,)) for first in (2, 7)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        rows = self.store.read(CODE, "daily")
        self.assertEqual(len(rows), 11, "no row was lost")
        self.assertEqual([row["trade_date"] for row in rows], [f"202401{day:02d}" for day in range(1, 12)])
        with path.open("r", encoding="utf-8", newline="") as handle:
            self.assertEqual(len(list(csv.DictReader(handle))), 11, "the file still parses")


class Specs(unittest.TestCase):
    """The dataset table the callers use."""

    def test_the_specs_say_how_each_dataset_is_told_apart(self):
        self.assertEqual(SPECS["daily"].key, ("trade_date",))
        self.assertEqual(SPECS["daily"].date_field, "trade_date")
        self.assertEqual(SPECS["daily"].refresh, "tail")
        self.assertEqual(SPECS["income"].key, ("end_date", "ann_date"))
        self.assertEqual(SPECS["income"].date_field, "ann_date")
        self.assertEqual(SPECS["income"].refresh, "always")
        self.assertEqual(SPECS["fina_indicator"].key, ("end_date", "ann_date"))
        self.assertEqual(SPECS["report_rc"].key, ("report_date", "org_name", "report_title"))
        self.assertEqual(SPECS["major_news"].key, ("title", "src", "pub_time"))
        self.assertEqual(SPECS["major_news"].date_field, "pub_time")


if __name__ == "__main__":
    unittest.main()
