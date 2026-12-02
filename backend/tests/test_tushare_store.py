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
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from deskapp import tushare_store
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


def _report(report_date: str, report_title: str, quarter: str) -> dict:
    """One research report row: a report, a broker and one forecast quarter."""
    return {
        "ts_code": CODE,
        "report_date": report_date,
        "report_title": report_title,
        "org_name": "招商证券",
        "quarter": quarter,
        "eps": "73.49",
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

    def index(self, dataset: str, ts_code: str = CODE) -> dict:
        """The index the store wrote for a dataset."""
        path = self.store.dataset_dir(ts_code) / f"{dataset}.index.json"
        return json.loads(path.read_text(encoding="utf-8"))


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

    def test_a_lookup_changes_nothing(self):
        self.store.dataset_dir(CODE, NAME)

        self.assertFalse((self.root / "symbols.json").exists(),
                         "a lookup must not fix the ticker's directory")
        self.assertEqual(self.directories(), [], "a lookup must not make a directory")

    def test_both_lookups_answer_the_same_directory(self):
        self.store.merge(CODE, "daily", [_daily("20240102")], name=NAME)

        self.assertEqual(self.store.dataset_dir(CODE), self.store.dataset_dir(CODE, NAME))
        self.assertEqual(self.store.dataset_dir(CODE), self.store.dataset_dir(CODE, "贵州茅台酒"))

    def test_the_named_lookup_points_at_the_directory_the_rows_land_in(self):
        directory = self.store.dataset_dir(CODE, NAME)

        self.store.merge(CODE, "daily", [_daily("20240102")], name=NAME)

        self.assertTrue((directory / "daily.csv").exists(),
                        "the lookup named the directory the rows went to")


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

    def test_two_forecast_quarters_of_one_report_both_survive(self):
        title = "贵州茅台：新起点，目标理性进取"

        self.store.merge(CODE, "report_rc", [_report("20251130", title, "2026Q4")])

        self.store.merge(CODE, "report_rc", [_report("20251130", title, "2027Q4")])

        rows = self.store.read(CODE, "report_rc")
        self.assertEqual(len(rows), 2, "one report is one row per forecast quarter")
        self.assertEqual([row["quarter"] for row in rows], ["2026Q4", "2027Q4"])
        self.assertEqual(self.index("report_rc")["rows"], 2, "the index counts both quarters")

    def test_the_rows_are_stored_in_date_order(self):
        self.store.merge(CODE, "daily", [_daily("20240103"), _daily("20240101"), _daily("20240102")])

        rows = self.store.read(CODE, "daily")

        self.assertEqual([row["trade_date"] for row in rows], ["20240101", "20240102", "20240103"])

    def test_a_whole_answer_confirms_the_range_it_was_asked_for(self):
        # The rows of a window are not the window: a trading window has no
        # rows for the weekend in it. What the store confirms is the range it
        # asked for and got whole.
        self.store.merge(CODE, "daily", [_daily("20240105")], covered=("20240101", "20240107"))

        self.assertEqual(self.store.covered(CODE, "daily"), [("20240101", "20240107")])

    def test_an_answer_that_was_cut_short_confirms_nothing(self):
        self.store.merge(CODE, "daily", [_daily("20240105")], covered=None)

        self.assertEqual(self.store.covered(CODE, "daily"), [],
                         "an answer that may be short must not be taken for the whole range")

    def test_two_ranges_that_meet_are_one_range(self):
        self.store.merge(CODE, "daily", [_daily("20240105")], covered=("20240101", "20240107"))
        self.store.merge(CODE, "daily", [_daily("20240108")], covered=("20240108", "20240114"))

        self.assertEqual(self.store.covered(CODE, "daily"), [("20240101", "20240114")])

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

    def test_read_can_be_limited_to_a_window(self):
        self.store.merge(CODE, "daily", [_daily("20240101"), _daily("20240105"), _daily("20240110")])

        rows = self.store.read(CODE, "daily", "20240102", "20240109")

        self.assertEqual([row["trade_date"] for row in rows], ["20240105"])

    def test_a_narrower_row_keeps_the_columns_it_does_not_carry(self):
        wide = {
            "ts_code": CODE,
            "trade_date": "20240102",
            "close": "10.00",
            "vol": "1234.0",
            "amount": "5678.0",
        }
        narrow = {"ts_code": CODE, "trade_date": "20240102", "close": "11.00"}
        self.store.merge(CODE, "daily", [wide])

        self.store.merge(CODE, "daily", [narrow])

        rows = self.store.read(CODE, "daily")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["close"], "11.00", "the field the new row carries takes its new value")
        self.assertEqual(rows[0]["vol"], "1234.0", "a field the new row does not carry keeps its value")
        self.assertEqual(rows[0]["amount"], "5678.0", "a field the new row does not carry keeps its value")
        header = (self.store.dataset_dir(CODE) / "daily.csv").read_text(encoding="utf-8")
        self.assertIn("vol", header.splitlines()[0].split(","), "the column is still in the header")
        self.assertIn("amount", header.splitlines()[0].split(","), "the column is still in the header")

    def test_a_field_a_row_does_not_carry_reads_back_as_missing(self):
        wide = {"ts_code": CODE, "trade_date": "20240101", "close": "10.00", "vol": "1234.0"}
        narrow = {"ts_code": CODE, "trade_date": "20240102", "close": "11.00"}

        self.store.merge(CODE, "daily", [wide, narrow])

        rows = self.store.read(CODE, "daily")
        self.assertEqual(rows[0]["vol"], "1234.0", "the row that carries the field keeps it")
        self.assertIsNone(rows[1]["vol"], "a field the row does not carry is not an empty string")

    def test_the_values_keep_their_types(self):
        row = {
            "ts_code": CODE,
            "trade_date": "20240102",
            "close": 1450.5,           # a number
            "ann_date": "20251030",    # text that looks like a number
            "vol": None,               # a value that is not there
        }
        self.store.merge(CODE, "daily", [row])

        stored = self.store.read(CODE, "daily")[0]

        self.assertIsInstance(stored["close"], float, "a number comes back a number")
        self.assertEqual(stored["close"], 1450.5)
        self.assertIsInstance(stored["ann_date"], str, "a date the vendor wrote as text stays text")
        self.assertEqual(stored["ann_date"], "20251030")
        self.assertIsNone(stored["vol"], "a value that was not there is still not there")
        types = self.index("daily")["types"]
        self.assertEqual(types["close"], "float")
        self.assertEqual(types["ann_date"], "str")


class Refusing(StoreTestCase):
    """Rows the store cannot take: the ones it can place are stored anyway."""

    def test_a_row_without_a_key_field_is_left_out(self):
        """A row that cannot be told apart is skipped; the rows around it are stored.

        One malformed row from the vendor must not cost the whole answer: the
        rows around it are good, and they are stored. The bad row does not
        land either -- it would be keyed on an empty string, where it would
        collide with every other row that has no key.
        """
        good = _statement("20240930", "20241025", "100")
        bad = {"ts_code": CODE, "ann_date": "20241025", "revenue": "100"}

        with self.assertLogs("deskapp.tushare_store", level="WARNING") as logs:
            self.store.merge(CODE, "income", [good, bad])

        rows = self.store.read(CODE, "income")
        self.assertEqual(len(rows), 1, "the good row was stored")
        self.assertEqual(rows[0]["ann_date"], "20241025")
        self.assertTrue(any("income" in line for line in logs.output),
                        "the row that was left out is said out loud")

    def test_a_report_row_without_a_forecast_quarter_is_left_out(self):
        row = {
            "ts_code": CODE,
            "report_date": "20251130",
            "report_title": "贵州茅台：新起点",
            "org_name": "招商证券",
        }
        good = _report("20251130", "贵州茅台：新起点", "2026Q4")

        with self.assertLogs("deskapp.tushare_store", level="WARNING"):
            self.store.merge(CODE, "report_rc", [good, row])

        rows = self.store.read(CODE, "report_rc")
        self.assertEqual(len(rows), 1, "the good row was stored")
        self.assertEqual(rows[0]["quarter"], "2026Q4")

    def test_the_rows_left_out_are_said_out_loud_once(self):
        """One batch, one warning: how many, and why the first one was left out.

        Fifty malformed rows are one problem, not fifty, and a row may hold
        the vendor's whole answer in it -- so the row itself is not logged.
        """
        bad = [{"ts_code": CODE, "ann_date": "", "revenue": "100"},
               {"ts_code": CODE, "ann_date": "", "revenue": "200"},
               {"ts_code": CODE, "ann_date": "", "revenue": "300"}]

        with self.assertLogs("deskapp.tushare_store", level="WARNING") as logs:
            self.store.merge(CODE, "income", bad)

        self.assertEqual(len(logs.output), 1, "the batch is said out loud once")
        self.assertIn("3", logs.output[0], "the warning says how many rows were left out")
        self.assertIn("end_date", logs.output[0], "and why the first one was")
        self.assertNotIn("revenue", logs.output[0], "the row itself is not in the log")

    def test_a_row_with_an_unreadable_date_is_refused_and_writes_nothing(self):
        row = {"ts_code": CODE, "trade_date": "not a day", "close": "10.00"}

        with self.assertRaises(ValueError):
            self.store.merge(CODE, "daily", [row])

        directory = self.store.dataset_dir(CODE, NAME)
        self.assertFalse((directory / "daily.csv").exists(), "no rows were written")
        self.assertFalse((directory / "daily.index.json").exists(), "no index was written")


class Unreadable(StoreTestCase):
    """A file that cannot be read: the rows in it are still there."""

    def test_a_file_that_cannot_be_read_is_not_taken_for_an_empty_one(self):
        self.store.merge(CODE, "daily", [_daily("20240101")], name=NAME)
        path = self.store.dataset_dir(CODE) / "daily.csv"
        before = path.read_text(encoding="utf-8")
        real_open = Path.open

        def refuse(this, *args, **kwargs):
            # What happens when another process holds the file open.
            if this.name == "daily.csv":
                raise PermissionError("held open")
            return real_open(this, *args, **kwargs)

        with mock.patch.object(Path, "open", refuse):
            with self.assertRaises(OSError):
                self.store.merge(CODE, "daily", [_daily("20240102")], name=NAME)

        self.assertEqual(path.read_text(encoding="utf-8"), before,
                         "the rows that were there are still there")


class Coverage(StoreTestCase):
    """The index: which range a dataset covers, and how many rows it holds."""

    def test_covered_grows_with_the_rows(self):
        self.store.merge(CODE, "daily", [_daily("20240105"), _daily("20240101")],
                         covered=("20240101", "20240105"))

        self.assertEqual(self.store.covered(CODE, "daily"), [("20240101", "20240105")])

    def test_the_index_file_says_what_the_store_holds(self):
        self.store.merge(CODE, "daily", [_daily("20240105"), _daily("20240101")],
                         covered=("20240101", "20240105"))

        index = self.index("daily")

        self.assertEqual(index["covered"], [["20240101", "20240105"]])
        self.assertEqual(index["rows"], 2)

    def test_nothing_is_covered_before_anything_is_stored(self):
        self.assertEqual(self.store.covered(CODE, "daily"), [])

    def test_a_range_the_answer_had_no_rows_for_is_not_confirmed(self):
        # An empty answer is not an answer about the data: the window may fill
        # up later (today's bar is not published yet, a suspension that ends,
        # a glitch), and a range the store claims to hold is a range it will
        # never ask for again.
        self.store.merge(CODE, "daily", [], covered=("20240101", "20240110"))

        self.assertEqual(self.store.covered(CODE, "daily"), [],
                         "an answer with no rows confirms nothing")

    def test_an_empty_answer_leaves_the_window_open(self):
        self.store.merge(CODE, "daily", [], covered=("20240101", "20240110"))

        self.assertEqual(self.store.gap(CODE, "daily", "20240101", "20240110"),
                         ("20240101", "20240110"),
                         "the window is asked for again")

    def test_an_empty_answer_confirms_nothing_even_over_rows_the_store_holds(self):
        self.store.merge(CODE, "daily", [_daily("20240110")], covered=("20240110", "20240110"))

        self.store.merge(CODE, "daily", [], covered=("20240101", "20240110"))

        self.assertEqual(self.store.covered(CODE, "daily"), [("20240110", "20240110")],
                         "the empty answer confirmed nothing")

    def test_an_answer_a_row_was_left_out_of_does_not_confirm_the_range(self):
        """A range is confirmed by a whole answer; an answer that lost a row is not whole.

        The rows that were dropped may be exactly the rows the range was
        asked for, so the range is not confirmed and it is asked for again.
        """
        bad = {"ts_code": CODE, "trade_date": "", "close": "10.00"}

        with self.assertLogs("deskapp.tushare_store", level="WARNING"):
            self.store.merge(CODE, "daily", [_daily("20240105"), bad],
                             covered=("20240101", "20240110"))

        self.assertEqual(self.store.covered(CODE, "daily"), [],
                         "the range was not confirmed: a row was left out of the answer")
        self.assertEqual(len(self.store.read(CODE, "daily")), 1, "the good row was stored")

    def test_the_headline_feed_confirms_a_range_even_when_a_row_was_left_out(self):
        """The feed keeps only its newest rows: the row it dropped can never come back.

        Asking for that range again would cost a call every time and buy
        nothing, so the range is confirmed even though a row was left out.
        """
        headline = {"title": "零跑董事长回应一汽入股", "src": "凤凰财经",
                    "pub_time": "2025-11-27 23:58:13"}
        bad = {"title": "", "src": "凤凰财经", "pub_time": "2025-11-27 23:58:13"}

        with self.assertLogs("deskapp.tushare_store", level="WARNING"):
            self.store.merge("", "major_news", [headline, bad],
                             covered=("20251123", "20251130"))

        self.assertEqual(self.store.covered("", "major_news"), [("20251123", "20251130")])
        self.assertEqual(len(self.store.read("", "major_news")), 1, "the good row was stored")

    def test_the_index_row_count_follows_the_file(self):
        self.store.merge(CODE, "daily", [_daily("20240101"), _daily("20240102")])

        self.store.merge(CODE, "daily", [_daily("20240102", "11.00")])

        self.assertEqual(self.index("daily")["rows"], 2, "a replacement adds no row")
        self.assertEqual(len(self.store.read(CODE, "daily")), 2)

    def test_the_index_describes_the_file_that_is_on_disk(self):
        real_replace = tushare_store.replace_file

        def refuse_the_csv(path, write):
            # What happens on Windows when another reader holds the file open:
            # the write is skipped and only a warning is logged.
            if path.name == "daily.csv":
                return
            real_replace(path, write)

        with mock.patch.object(tushare_store, "replace_file", refuse_the_csv):
            self.store.merge(CODE, "daily", [_daily("20240102")], name=NAME)

        self.assertEqual(self.store.covered(CODE, "daily"), [],
                         "the index must not cover rows that are not in the file")
        self.assertEqual(self.store.read(CODE, "daily"), [], "the rows did not land")


class Gap(StoreTestCase):
    """The gap between what the store holds and what a run asks for."""

    def test_gap_is_the_whole_window_when_nothing_is_covered(self):
        self.assertEqual(self.store.gap(CODE, "daily", "20240101", "20240110"), ("20240101", "20240110"))

    def test_gap_for_a_tail_dataset_keeps_the_tail_of_the_window(self):
        for day in range(1, 11):
            self.store.merge(CODE, "daily", [_daily(f"202401{day:02d}")],
                             covered=(f"202401{day:02d}", f"202401{day:02d}"))

        # daily refreshes its tail: the last five days are fetched again, so a
        # restatement of the newest bars reaches the store.
        self.assertEqual(self.store.gap(CODE, "daily", "20240101", "20240110"), ("20240106", "20240110"))

    def test_gap_for_a_tail_dataset_is_the_days_the_store_does_not_have(self):
        self.store.merge(CODE, "daily", [_daily("20240101"), _daily("20240110")],
                         covered=("20240101", "20240110"))

        self.assertEqual(self.store.gap(CODE, "daily", "20240101", "20240120"), ("20240111", "20240120"))

    def test_gap_for_a_tail_dataset_is_the_whole_window_when_the_history_is_missing(self):
        self.store.merge(CODE, "daily", [_daily("20240601"), _daily("20240610")],
                         covered=("20240601", "20240610"))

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
            self.store.merge(CODE, "daily", [_daily(f"202401{day:02d}")],
                             covered=(f"202401{day:02d}", f"202401{day:02d}"))

        self.assertEqual(self.store.gap(CODE, "daily", "2024-01-01", "2024-01-10"), ("2024-01-06", "2024-01-10"))

    def test_gap_of_a_window_that_ends_before_it_starts_is_nothing(self):
        self.assertIsNone(self.store.gap(CODE, "daily", "20240110", "20240101"))

    def test_a_window_that_reaches_back_before_the_rows_start_is_still_covered(self):
        # The rows of a trading window start after the window does: there is no
        # bar for the weekend. The store must not read that as a gap, or every
        # run asks for the whole window again and nothing is ever saved.
        self.store.merge(CODE, "daily", [_daily("20240108")], covered=("20240105", "20240112"))

        self.assertEqual(self.store.gap(CODE, "daily", "20240105", "20240112"), ("20240108", "20240112"))

    def test_a_covered_window_is_not_asked_for_again(self):
        self.store.merge(CODE, "daily", [_daily("20240108")], covered=("20240101", "20240131"))

        self.assertEqual(self.store.gap(CODE, "daily", "20240101", "20240131"), ("20240127", "20240131"))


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

    def test_two_threads_writing_a_code_for_the_first_time_make_one_directory(self):
        real_read = tushare_store._read_symbols

        def slow_read(path):
            # The two runs look the ticker's directory up at the same moment.
            time.sleep(0.05)
            return real_read(path)

        start = threading.Barrier(2)

        def merge_rows(name: str, day: str) -> None:
            start.wait()
            self.store.merge(CODE, "daily", [_daily(day)], name=name)

        with mock.patch.object(tushare_store, "_read_symbols", slow_read):
            threads = [
                threading.Thread(target=merge_rows, args=(name, day))
                for name, day in ((NAME, "20240101"), ("贵州茅台酒", "20240102"))
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        directories = [name for name in self.directories() if name.startswith(CODE)]
        self.assertEqual(len(directories), 1, "one code, one directory")
        rows = self.store.read(CODE, "daily")
        self.assertEqual([row["trade_date"] for row in rows], ["20240101", "20240102"],
                         "no row was left in another directory")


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
        self.assertEqual(SPECS["major_news"].key, ("title", "src", "pub_time"))
        self.assertEqual(SPECS["major_news"].date_field, "pub_time")

    def test_a_research_report_is_told_apart_by_its_forecast_quarter(self):
        # One report is one row per forecast quarter, so the quarter is part
        # of the key: without it the quarters of a report collapse into one.
        self.assertEqual(SPECS["report_rc"].key, ("report_date", "org_name", "report_title", "quarter"))
        self.assertEqual(SPECS["report_rc"].date_field, "report_date")

    def test_the_headline_feed_refreshes_no_tail_and_keeps_its_short_answer(self):
        """The headline feed keeps only its newest rows, so asking again cannot help.

        The rows it drops are the old end of the window, and a later request
        can never bring them back: asking again is a wasted call on the
        account's tightest quota. So the feed refreshes no tail of its window,
        and an answer that came back at its cap keeps the range it was asked
        for.
        """
        self.assertEqual(SPECS["major_news"].tail_days, 0)
        self.assertTrue(SPECS["major_news"].keep_short)

    def test_the_other_datasets_keep_their_own_rules(self):
        """A short answer confirms nothing anywhere else: only the feed knows better."""
        self.assertEqual(SPECS["daily"].tail_days, 5)
        self.assertFalse(SPECS["daily"].keep_short)
        self.assertFalse(SPECS["income"].keep_short)


if __name__ == "__main__":
    unittest.main()
