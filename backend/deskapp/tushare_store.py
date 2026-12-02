"""The accumulating Tushare store: one directory per ticker, one file per dataset.

The client this replaces kept every answer under a hash of the query it was
asked, so two windows of the same ticker were two unrelated files and nothing
accumulated. This store keeps a ticker's data in one place:

    <STORE_ROOT>/600519.SH_贵州茅台/daily.csv
    <STORE_ROOT>/600519.SH_贵州茅台/daily.index.json
    <STORE_ROOT>/_market/major_news.csv
    <STORE_ROOT>/symbols.json

The CSV is written to be read: the header is the field names and the rows are
in date order. The index says which range the dataset covers and how many rows
it holds, so the caller can work out the gap between what it has and what it
wants without reading every row.

Two rules give the store its meaning:

* **A row is told apart by the dataset's own key** (see ``SPECS``). A report
  announced twice -- the original and the restatement -- has two keys, so both
  versions stay: a run dated before the restatement reads the figures that
  were knowable then, and a run dated after it reads the corrected ones.
* **Only raw data is stored.** The bars are raw and the adjustment factors are
  raw; the adjusted price is worked out per analysis date, because today's
  factor rewrites history.

The name in a directory is there for the reader's benefit only. The lookup is
by code, and the first call that knows a name fixes the directory for that
code, so a company that is renamed later keeps one directory instead of
growing a second one.

The store knows nothing about HTTP, tokens or vendor functions: it takes rows
and puts them in a file.
"""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from tradingagents.dataflows.files import locked, replace_file

from .settings import ENGINE_STATE_DIR

# Where the store keeps its data: a directory under the engine's state
# directory, beside the other caches (see TUSHARE_CACHE_DIR in
# tushare_client.py).
STORE_ROOT = ENGINE_STATE_DIR / "tushare_store"

# The directory for the data that belongs to no ticker: the market-wide
# headline feed and the Chinese macro series.
MARKET_DIR = "_market"

# The file that says which directory a ticker's data is in.
SYMBOLS_FILE = "symbols.json"

# The characters that may not be in a directory name: the ones Windows refuses,
# and the ones that would otherwise be read as a path.
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass(frozen=True)
class DatasetSpec:
    """What a dataset is: how its rows are told apart, and how fresh they must be.

    ``key`` names the fields that make a row unique: a row with a key the
    dataset already holds replaces it, and a row with a new key is added.
    ``date_field`` is the field that says when the row belongs to; the covered
    range is computed from it. ``refresh`` says how much of a window the store
    may answer on its own: ``"tail"`` keeps the last ``tail_days`` days of the
    window open, so a restatement of the newest rows reaches the store, and
    ``"always"`` asks for the whole window every time, which is what a
    statement needs.
    """

    name: str
    key: tuple[str, ...]
    date_field: str
    refresh: str
    tail_days: int = 5


SPECS: dict[str, DatasetSpec] = {
    "daily": DatasetSpec("daily", ("trade_date",), "trade_date", "tail"),
    "adj_factor": DatasetSpec("adj_factor", ("trade_date",), "trade_date", "tail"),
    "daily_basic": DatasetSpec("daily_basic", ("trade_date",), "trade_date", "tail"),
    "income": DatasetSpec("income", ("end_date", "ann_date"), "ann_date", "always"),
    "balancesheet": DatasetSpec("balancesheet", ("end_date", "ann_date"), "ann_date", "always"),
    "cashflow": DatasetSpec("cashflow", ("end_date", "ann_date"), "ann_date", "always"),
    "fina_indicator": DatasetSpec("fina_indicator", ("end_date", "ann_date"), "ann_date", "always"),
    "report_rc": DatasetSpec(
        "report_rc", ("report_date", "org_name", "report_title"), "report_date", "tail"
    ),
    "major_news": DatasetSpec("major_news", ("title", "src", "pub_time"), "pub_time", "tail"),
}


class TushareStore:
    """The data of one ticker, accumulated in one place.

    The store answers four questions about a ticker: where its data is, what it
    covers, what it holds, and what it is missing from a window it was asked
    for. It never talks to a vendor: the caller brings the rows.
    """

    def __init__(self, root: Path | None = None) -> None:
        self._root = Path(root) if root is not None else STORE_ROOT

    # --- where the data lives ------------------------------------------------
    def dataset_dir(self, ts_code: str, name: str | None = None) -> Path:
        """The directory a ticker's data is in.

        The lookup is by code: the name in the directory is for the reader's
        benefit only. The first call that knows a name fixes the directory for
        that code, so a company that is renamed later keeps one directory
        instead of growing a second one. A blank code is the market-wide data.
        """
        code = _code(ts_code)
        if not code:
            return self._root / MARKET_DIR
        known = self._known_directory(code)
        if known is not None:
            return self._root / known
        if name:
            directory = f"{_safe(code)}_{_safe(name)}"
            self._remember(code, directory)
            return self._root / directory
        return self._root / _safe(code)

    # --- what the store holds ------------------------------------------------
    def covered(self, ts_code: str, dataset: str) -> tuple[str, str] | None:
        """The range a ticker's dataset covers, or None when it covers nothing."""
        spec = _spec(dataset)
        entry = _read_index(self.dataset_dir(ts_code) / f"{spec.name}.index.json")
        covered = entry.get("covered")
        if not isinstance(covered, list) or len(covered) != 2:
            return None
        return (str(covered[0]), str(covered[1]))

    def read(self, ts_code: str, dataset: str) -> list[dict]:
        """The rows a ticker has for a dataset, in date order.

        The values are the ones the file holds, so they are the written form of
        the rows that were merged in.
        """
        spec = _spec(dataset)
        return _read_csv(self.dataset_dir(ts_code) / f"{spec.name}.csv")

    # --- what goes in --------------------------------------------------------
    def merge(self, ts_code: str, dataset: str, rows: list[dict], name: str | None = None) -> list[dict]:
        """Add rows to a dataset and return what the dataset holds afterwards.

        A row whose key the dataset already holds replaces it; a row with a new
        key is added. The rows are written in date order, and the index is
        updated with the range the dataset now covers. The write is a
        read-merge-replace under a lock, so two runs writing the same ticker
        at once lose nothing and leave a file that still parses.
        """
        spec = _spec(dataset)
        directory = self._write_directory(ts_code, name)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{spec.name}.csv"
        with locked(path):
            merged = _merge_rows(_read_csv(path), list(rows), spec)
            if merged:
                _write_csv(path, merged)
                _write_index(directory / f"{spec.name}.index.json", merged, spec)
        return _read_csv(path)

    # --- what is missing -----------------------------------------------------
    def gap(self, ts_code: str, dataset: str, start: str, end: str) -> tuple[str, str] | None:
        """The part of a window the store cannot answer, or None when there is none.

        The gap is the part of the window the store does not cover, plus the
        tail of the window for a dataset that refreshes it: the newest rows are
        fetched again, so a restatement of them reaches the store. A statement
        is fetched whole, every time, because the vendor may have restated it.

        One request carries one range. When the missing history and the tail
        are two separate pieces, the whole window is asked for, so that neither
        piece is left stale.
        """
        spec = _spec(dataset)
        window_start = _parse_date(start)
        window_end = _parse_date(end)
        if window_start is None or window_end is None:
            raise ValueError(f"the window {start!r}..{end!r} is not a pair of dates")
        if window_start > window_end:
            return None
        if spec.refresh == "always":
            return (start, end)

        pieces: list[tuple[date, date]] = []
        covered = self.covered(ts_code, dataset)
        if covered is None:
            pieces.append((window_start, window_end))
        else:
            covered_start = _parse_date(covered[0])
            covered_end = _parse_date(covered[1])
            if covered_start is not None and window_start < covered_start:
                pieces.append((window_start, covered_start - timedelta(days=1)))
            if covered_end is not None and window_end > covered_end:
                pieces.append((covered_end + timedelta(days=1), window_end))
        if spec.tail_days > 0:
            tail_start = max(window_start, window_end - timedelta(days=spec.tail_days - 1))
            pieces.append((tail_start, window_end))
        if not pieces:
            return None
        first = min(piece[0] for piece in pieces)
        last = max(piece[1] for piece in pieces)
        return (_format(first, start), _format(last, end))

    # --- the code to directory table -----------------------------------------
    def _write_directory(self, ts_code: str, name: str | None) -> Path:
        """The directory a write goes to, fixed for that code from now on.

        A write always fixes the directory, so the rows that are stored and the
        rows that are read back later are in the same place, whatever name the
        caller knew at the time.
        """
        code = _code(ts_code)
        if not code:
            return self._root / MARKET_DIR
        known = self._known_directory(code)
        if known is not None:
            return self._root / known
        directory = f"{_safe(code)}_{_safe(name)}" if name else _safe(code)
        self._remember(code, directory)
        return self._root / directory

    def _known_directory(self, code: str) -> str | None:
        """The directory a code's data is in, when it is known."""
        return _read_symbols(self._root / SYMBOLS_FILE).get(code)

    def _remember(self, code: str, directory: str) -> None:
        """Fix the directory a code's data is in, so a rename cannot make a second one."""
        path = self._root / SYMBOLS_FILE
        self._root.mkdir(parents=True, exist_ok=True)
        with locked(path):
            symbols = _read_symbols(path)
            symbols[code] = directory
            replace_file(path, lambda temp: Path(temp).write_text(
                json.dumps(symbols, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            ))


def _spec(dataset: str) -> DatasetSpec:
    """The spec of a dataset, or an error naming the ones the store knows."""
    try:
        return SPECS[dataset]
    except KeyError:
        raise ValueError(
            f"unknown dataset {dataset!r}; the store holds {', '.join(sorted(SPECS))}"
        ) from None


def _code(ts_code: str) -> str:
    """The code of a ticker, or an empty string for the market-wide data."""
    return str(ts_code or "").strip()


def _safe(text: str) -> str:
    """A name that can be a directory name."""
    return _ILLEGAL.sub("_", str(text).strip()).strip(". ")


def _cell(value: object) -> str:
    """A value as it is written in the CSV: nothing for a value that is not there."""
    return "" if value is None else str(value)


def _parse_date(value: object) -> date | None:
    """The day a value names, or None when it names none.

    The spelling is the vendor's own: ``20240102``, ``2024-01-02`` and
    ``2024-01-02 09:30:00`` all name a day.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%Y%m%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _format(day: date, template: str) -> str:
    """A day in the spelling the caller used."""
    return day.isoformat() if "-" in str(template) else day.strftime("%Y%m%d")


def _row_key(row: dict, spec: DatasetSpec) -> tuple[str, ...]:
    """The fields that tell a row apart from its neighbours."""
    return tuple(_cell(row.get(field)) for field in spec.key)


def _row_date(row: dict, spec: DatasetSpec) -> date:
    """The day a row belongs to."""
    day = _parse_date(row.get(spec.date_field))
    if day is None:
        raise ValueError(f"a {spec.name} row has no readable {spec.date_field}: {row!r}")
    return day


def _merge_rows(existing: list[dict], new: list[dict], spec: DatasetSpec) -> list[dict]:
    """The rows of a dataset: the old ones, with the new ones taking their own key."""
    merged: dict[tuple[str, ...], dict] = {}
    for row in existing + new:
        merged[_row_key(row, spec)] = row
    rows = list(merged.values())
    rows.sort(key=lambda row: (_row_date(row, spec), _row_key(row, spec)))
    return rows


def _fields(rows: list[dict]) -> list[str]:
    """The field names of a dataset: every one a row carries, in the order they appear."""
    fields: list[str] = []
    for row in rows:
        for name in row:
            if name not in fields:
                fields.append(name)
    return fields


def _read_csv(path: Path) -> list[dict]:
    """The rows of a dataset file, or none when the file is not there."""
    try:
        handle = path.open("r", encoding="utf-8", newline="")
    except OSError:
        return []
    with handle:
        reader = csv.DictReader(handle)
        fields = reader.fieldnames or []
        return [{name: _cell(row.get(name)) for name in fields} for row in reader]


def _write_csv(path: Path, rows: list[dict]) -> None:
    """Write a dataset: the field names as the header, the rows in date order."""
    fields = _fields(rows)
    replace_file(path, lambda temp: _write_csv_file(Path(temp), fields, rows))


def _write_csv_file(path: Path, fields: list[str], rows: list[dict]) -> None:
    """Write the rows themselves, to the file the caller was given."""
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({name: _cell(row.get(name)) for name in fields})


def _read_index(path: Path) -> dict:
    """The index of a dataset, or an empty one when it is not there."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        entry = json.loads(text)
    except ValueError:
        return {}
    return entry if isinstance(entry, dict) else {}


def _write_index(path: Path, rows: list[dict], spec: DatasetSpec) -> None:
    """Write the index: the range the dataset covers and how many rows it holds."""
    days = [_row_date(row, spec) for row in rows]
    entry = {
        "covered": [min(days).strftime("%Y%m%d"), max(days).strftime("%Y%m%d")] if days else [],
        "rows": len(rows),
    }
    replace_file(path, lambda temp: Path(temp).write_text(
        json.dumps(entry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    ))


def _read_symbols(path: Path) -> dict[str, str]:
    """The code to directory table, or an empty one when it is not there yet."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        symbols = json.loads(text)
    except ValueError:
        return {}
    if not isinstance(symbols, dict):
        return {}
    return {str(code): str(directory) for code, directory in symbols.items()}
