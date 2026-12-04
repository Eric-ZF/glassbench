"""The accumulating Tushare store: one directory per ticker, one file per dataset.

The client this replaces kept every answer under a hash of the query it was
asked, so two windows of the same ticker were two unrelated files and nothing
accumulated. This store keeps a ticker's data in one place:

    <STORE_ROOT>/600519.SH_贵州茅台/daily.csv
    <STORE_ROOT>/600519.SH_贵州茅台/daily.index.json
    <STORE_ROOT>/_market/major_news.csv
    <STORE_ROOT>/symbols.json

The CSV is written to be read: the header is the field names and the rows are
in date order. The index says which ranges the dataset holds in full, how many
rows it holds and what type every field has, so the caller can work out the
gap between what it has and what it wants without reading every row.

Five rules give the store its meaning:

* **A row is told apart by the dataset's own key** (see ``SPECS``). A report
  announced twice -- the original and the restatement -- has two keys, so both
  versions stay: a run dated before the restatement reads the figures that
  were knowable then, and a run dated after it reads the corrected ones.
* **A row that comes back narrower is laid over the one that is there.** A
  vendor that stops sending a column must not erase that column: the fields
  the new row carries take their new values, and the fields it does not carry
  keep the values that were stored.
* **Only raw data is stored.** The bars are raw and the adjustment factors are
  raw; the adjusted price is worked out per analysis date, because today's
  factor rewrites history.
* **What comes out is what went in.** A price that came in as a number comes
  back as a number, a date the vendor wrote as text comes back as text, and a
  value that was never there comes back as nothing.
* **A range is confirmed by a whole answer, not by the rows it brought.** The
  range the store covers is the range it asked for and got whole. The rows of
  a window are not the window: a trading window holds no bar for the weekend
  in it, so a store that read the span of the rows as the coverage would
  believe the history is short on every run and ask for the whole window
  again, and nothing would ever be saved. An answer that came back at the
  interface's row cap confirms nothing either -- it may have dropped rows --
  so that range is asked for again. Nor does an answer a row was left out of
  confirm anything: the store does not hold those rows, so it must not claim
  to hold the window. The datasets whose dropped rows can never be fetched
  again are the exception (see ``keep_short``): the headline feed keeps only
  its newest rows, so a row it drops comes back dropped every time. An answer
  with no rows at all confirms nothing either: it is not an answer about the
  data, it is an absence of one, and the window may fill up later.

The name in a directory is there for the reader's benefit only. The lookup is
by code, and the first write that knows a name fixes the directory for that
code, so a company that is renamed later keeps one directory instead of
growing a second one.

The store knows nothing about HTTP, tokens or vendor functions: it takes rows
and puts them in a file.
"""

from __future__ import annotations

import csv
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from tradingagents.dataflows.files import locked, replace_file

from .settings import ENGINE_STATE_DIR

log = logging.getLogger("deskapp.tushare_store")

# Where the store keeps its data: a directory under the engine's state
# directory, beside the other caches the desk keeps there.
STORE_ROOT = ENGINE_STATE_DIR / "tushare_store"

# The directory for the data that belongs to no ticker: the market-wide
# headline feed and the Chinese macro series.
MARKET_DIR = "_market"

# The file that says which directory a ticker's data is in.
SYMBOLS_FILE = "symbols.json"

# The characters that may not be in a directory name: the ones Windows refuses,
# and the ones that would otherwise be read as a path.
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

# The types a field's values can have. The index records the type of every
# field, so a value that goes into the file comes back out as it went in.
TYPE_STR = "str"
TYPE_INT = "int"
TYPE_FLOAT = "float"
TYPE_BOOL = "bool"
TYPE_NONE = "none"

# The order the types widen in: a field that holds both a bool and a float is
# a float field, a field that holds a number and a string is a string field
# (the text of a number is never read as a number again).
_TYPE_ORDER = (TYPE_BOOL, TYPE_INT, TYPE_FLOAT, TYPE_STR)


@dataclass(frozen=True)
class DatasetSpec:
    """What a dataset is: how its rows are told apart, and how fresh they must be.

    ``key`` names the fields that make a row unique: a row with a key the
    dataset already holds is laid over it, and a row with a new key is added.
    ``date_field`` is the field that says when the row belongs to; the covered
    range is computed from it. ``refresh`` says how much of a window the store
    may answer on its own: ``"tail"`` keeps the last ``tail_days`` days of the
    window open, so a restatement of the newest rows reaches the store, and
    ``"always"`` asks for the whole window every time, which is what a
    statement needs.

    ``keep_short`` says whether an answer that came back at the interface's
    row cap confirms the range it was asked for. It does for the headline
    feed, and only for it: the feed keeps only its newest rows, so the rows
    it dropped are the old end of the window, and a later request can never
    bring them back. Asking for that range again is a wasted call on the
    account's tightest quota. Every other dataset asks again, because its
    rows may be the rows that are missing.
    """

    name: str
    key: tuple[str, ...]
    date_field: str
    refresh: str
    tail_days: int = 5
    keep_short: bool = False


SPECS: dict[str, DatasetSpec] = {
    "daily": DatasetSpec("daily", ("trade_date",), "trade_date", "tail"),
    "adj_factor": DatasetSpec("adj_factor", ("trade_date",), "trade_date", "tail"),
    "daily_basic": DatasetSpec("daily_basic", ("trade_date",), "trade_date", "tail"),
    "income": DatasetSpec("income", ("end_date", "ann_date"), "ann_date", "always"),
    "balancesheet": DatasetSpec("balancesheet", ("end_date", "ann_date"), "ann_date", "always"),
    "cashflow": DatasetSpec("cashflow", ("end_date", "ann_date"), "ann_date", "always"),
    # The window of fina_indicator bounds the report period, not the announcement
    # date (measured; see docs/tushare-field-map.md), so its coverage is dated
    # by the period. The key still carries the announcement date: that is what
    # tells two versions of one report apart.
    "fina_indicator": DatasetSpec("fina_indicator", ("end_date", "ann_date"), "end_date", "always"),
    "report_rc": DatasetSpec(
        "report_rc",
        ("report_date", "org_name", "report_title", "quarter"),
        "report_date",
        "tail",
    ),
    "major_news": DatasetSpec(
        "major_news",
        ("title", "src", "pub_time"),
        "pub_time",
        "tail",
        # The feed keeps only its newest rows, so the old end of a window can
        # never be fetched again: it is not fetched again, and a short answer
        # keeps the range it was asked for.
        tail_days=0,
        keep_short=True,
    ),
    # The Chinese macro series: one period is one row, and the date the store
    # keeps is the end of the period (the macro vendor normalises it there,
    # because the publication lag is counted from the end).
    "cn_cpi": DatasetSpec("cn_cpi", ("date",), "date", "tail"),
    "cn_ppi": DatasetSpec("cn_ppi", ("date",), "date", "tail"),
    "cn_gdp": DatasetSpec("cn_gdp", ("date",), "date", "tail"),
    "cn_m": DatasetSpec("cn_m", ("date",), "date", "tail"),
    "shibor": DatasetSpec("shibor", ("date",), "date", "tail"),
    # The Chinese trading calendar: one row per exchange per calendar day.
    # Shanghai and Shenzhen close on the same days, so one calendar serves both.
    "trade_cal": DatasetSpec("trade_cal", ("exchange", "cal_date"), "cal_date", "always"),
    # The Chinese index series: the CSI 300, the benchmark the A-share decisions
    # are scored against. An index carries no dividends, so it has no
    # adjustment factor.
    "index_daily": DatasetSpec("index_daily", ("ts_code", "trade_date"), "trade_date", "tail"),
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
        benefit only. A lookup changes nothing -- it makes no directory and
        fixes no name -- so it can be called as often as one likes. Once the
        ticker has been written, both forms answer the same directory; before
        that, the name says which directory the first write will make.
        """
        code = _code(ts_code)
        if not code:
            return self._root / MARKET_DIR
        return self._root / self._resolve(code, name)

    # --- what the store holds ------------------------------------------------
    def name_of(self, ts_code: str) -> str | None:
        """The name in the directory a ticker's data is in, or None when it has none.

        The name is there for the reader's benefit only: it is what the
        directory is called after the code. A ticker that was never written,
        or whose directory is the code alone, has no name to give.
        """
        code = _code(ts_code)
        if not code:
            return None
        directory = self._resolve(code, None)
        prefix = f"{_safe(code)}_"
        if not directory.startswith(prefix):
            return None
        return directory[len(prefix):] or None

    def covered(self, ts_code: str, dataset: str) -> list[tuple[str, str]]:
        """The ranges the dataset holds in full.

        A range is here because an answer came back whole for it: the vendor
        was asked for it and did not come back at its row cap, so the rows for
        that range are all the rows there are. The rows the dataset holds may
        reach outside these ranges -- an answer that was cut short still brings
        rows -- but only a whole answer confirms a range. An answer a row was
        left out of is not whole either, so it confirms nothing: the store
        does not hold that row, and a range it claims to hold is a range it
        will never ask for again. The datasets whose dropped rows can never be
        fetched again are the exception (see ``keep_short``).

        The range is the one that was asked for, not the span of the rows that
        came back. A trading window has no bar for the weekend in it, so the
        span of the rows is shorter than the window, and a store that read the
        span as the coverage would ask for the whole window again on the next
        run and never save a call.
        """
        return [(start.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
                for start, end in self._covered_days(ts_code, dataset)]

    def _covered_days(self, ts_code: str, dataset: str) -> list[tuple[date, date]]:
        """The ranges the dataset covers in full, as days."""
        spec = _spec(dataset)
        entry = _read_index(self.dataset_dir(ts_code) / f"{spec.name}.index.json")
        return _ranges_of(entry)

    def read(self, ts_code: str, dataset: str, start: str | None = None,
             end: str | None = None) -> list[dict]:
        """The rows a ticker has for a dataset, in date order.

        The values are the ones the file holds, with the types they were
        merged in with: a price that came in as a number is a number again, a
        date the vendor wrote as text is text again, and a value that was
        never there is None.

        With a window, only the rows that fall in it are returned: the store
        holds everything that was ever fetched for the ticker, and a caller
        that asked for a window wants that window.
        """
        spec = _spec(dataset)
        rows = _read_dataset(self.dataset_dir(ts_code), spec)
        if start is None and end is None:
            return rows
        window_start = _parse_date(start) if start else None
        window_end = _parse_date(end) if end else None
        return [row for row in rows if _in_window(row, spec, window_start, window_end)]

    # --- what goes in --------------------------------------------------------
    def merge(self, ts_code: str, dataset: str, rows: list[dict], name: str | None = None,
              covered: tuple[str, str] | None = None) -> list[dict]:
        """Add rows to a dataset and return what the dataset holds afterwards.

        A row whose key the dataset already holds is laid over the one that is
        there: the fields the new row carries take their new values and the
        fields it does not carry keep the values that were stored. A row with a
        new key is added.

        ``covered`` names the range the answer came back whole for, and that
        range is confirmed: the store can answer it without asking the vendor
        again. An answer that came back at the interface's row cap confirms
        nothing -- the range may hold rows that were dropped -- so it is left
        out, and the range is asked for again.

        A row that cannot be told apart -- it has no key field -- is left out
        with a warning, and the rows around it are stored: one malformed row
        from the vendor must not cost the whole answer. It does not land
        either, because it would be keyed on an empty string, where it would
        collide with every other row that has no key. A row whose date
        cannot be read is a different thing: the answer's date column is
        broken, so the answer as a whole cannot be placed in the dataset's
        timeline, and the batch is refused.

        An answer a row was left out of is not a whole answer, so it confirms
        nothing either: the store does not hold that row, and a range it
        claims to hold is a range it will never ask for again. The datasets
        whose dropped rows can never be fetched again are the exception (see
        ``keep_short``): the headline feed keeps only its newest rows, so a
        row it drops comes back dropped every time, and asking again buys
        nothing. The cost of that trade is a permanently malformed row making
        its range fetched again and again -- more calls, but no lost data.

        The write is a read-merge-replace under a lock, so two runs writing
        the same ticker at once lose nothing and leave a file that still
        parses. The index is written from what the file holds rather than
        from what was meant to be written: a write that is refused (a file
        held open by another reader, on Windows) leaves the index describing
        the file that really is there, so the rows that did not land are
        fetched again.
        """
        spec = _spec(dataset)
        incoming, dropped = _placeable(rows, spec)
        directory = self._write_directory(ts_code, name)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{spec.name}.csv"
        index_path = directory / f"{spec.name}.index.json"
        with locked(path):
            merged = _merge_rows(_read_dataset(directory, spec), incoming, spec)
            if merged:
                _write_csv(path, merged)
                if not _file_holds(path, merged):
                    return _read_dataset(directory, spec)
            ranges = _ranges_of(_read_index(index_path))
            # A range is confirmed by a whole answer. An answer a row was left
            # out of is not whole: the rows that were dropped may be exactly
            # the rows the range was asked for, so the range is not confirmed
            # and it is asked for again. The datasets whose dropped rows can
            # never be fetched again are the exception -- the headline feed
            # keeps only its newest rows, so a row it dropped comes back
            # dropped every time, and confirming it saves a call every time.
            # The cost of that trade is a permanently malformed row making its
            # range fetched again and again: more calls, but no lost data.
            #
            # An answer with no rows at all confirms nothing either: it is not
            # an answer about the data, it is an absence of one. The window
            # may fill up later -- today's bar is not published yet, a
            # suspension ends, the answer was a glitch -- and a range the
            # store claims to hold is a range it will never ask for again.
            if covered and incoming and not (dropped and not spec.keep_short):
                window = (_parse_date(covered[0]), _parse_date(covered[1]))
                if window[0] is not None and window[1] is not None and window[0] <= window[1]:
                    ranges = _with(ranges, (window[0], window[1]))
            _write_index(index_path, merged, spec, ranges)
            return _read_dataset(directory, spec)

    # --- what is missing -----------------------------------------------------
    def gap(self, ts_code: str, dataset: str, start: str, end: str) -> tuple[str, str] | None:
        """The part of a window the store cannot answer, or None when there is none.

        The gap is the part of the window the store has not confirmed, plus the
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

        pieces = _missing(window_start, window_end, self._covered_days(ts_code, dataset))
        if spec.tail_days > 0:
            tail_start = max(window_start, window_end - timedelta(days=spec.tail_days - 1))
            pieces = _with(pieces, (tail_start, window_end))
        if not pieces:
            return None
        first = min(piece[0] for piece in pieces)
        last = max(piece[1] for piece in pieces)
        return (_format(first, start), _format(last, end))

    # --- the code to directory table -----------------------------------------
    def _write_directory(self, ts_code: str, name: str | None) -> Path:
        """The directory a write goes to, fixed for that code from now on.

        The decision is made under the lock that guards the symbols map, so
        two runs writing the same ticker for the first time cannot make two
        directories: the second one finds the directory the first one fixed.
        """
        code = _code(ts_code)
        if not code:
            return self._root / MARKET_DIR
        path = self._root / SYMBOLS_FILE
        self._root.mkdir(parents=True, exist_ok=True)
        with locked(path):
            symbols = _read_symbols(path)
            known = symbols.get(code)
            if known is None:
                known = _directory_name(code, name)
                symbols[code] = known
                replace_file(path, lambda temp: Path(temp).write_text(
                    json.dumps(symbols, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                ))
        return self._root / known

    def _resolve(self, code: str, name: str | None) -> str:
        """The name of the directory a code's data is in.

        The directory that was fixed for the code when it was first written
        wins; a code that has not been written yet gets the directory its
        first write will make.
        """
        known = self._known_directory(code)
        if known is not None:
            return known
        return _directory_name(code, name)

    def _known_directory(self, code: str) -> str | None:
        """The directory a code's data is in, when it is known."""
        return _read_symbols(self._root / SYMBOLS_FILE).get(code)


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


def _directory_name(code: str, name: str | None) -> str:
    """The directory a code's data goes in, when none has been fixed for it yet."""
    return f"{_safe(code)}_{_safe(name)}" if name else _safe(code)


def _cell(value: object) -> str:
    """A value as it is written in the CSV: nothing for a value that is not there."""
    return "" if value is None else str(value)


def _value_type(value: object) -> str:
    """The type a value keeps when it goes through the file."""
    if value is None:
        return TYPE_NONE
    if isinstance(value, bool):
        return TYPE_BOOL
    if isinstance(value, int):
        return TYPE_INT
    if isinstance(value, float):
        return TYPE_FLOAT
    return TYPE_STR


def _wider(left: str, right: str) -> str:
    """The type that holds both kinds of value."""
    return left if _TYPE_ORDER.index(left) >= _TYPE_ORDER.index(right) else right


def _types_of(rows: list[dict]) -> tuple[dict[str, str], list[str]]:
    """The type of every field, and the fields that are missing in some row."""
    types: dict[str, str] = {}
    missing: set[str] = set()
    for row in rows:
        for field, value in row.items():
            kind = _value_type(value)
            if kind == TYPE_NONE:
                missing.add(field)
                if field not in types:
                    types[field] = TYPE_NONE
                continue
            known = types.get(field)
            if known is None or known == TYPE_NONE:
                types[field] = kind
            elif known != kind:
                types[field] = _wider(known, kind)
    return types, sorted(missing)


def _decode(cell: str, kind: str) -> object:
    """The value a cell holds, in the type its field was written with."""
    if kind == TYPE_BOOL:
        return cell == "True"
    if kind == TYPE_INT:
        try:
            return int(cell)
        except ValueError:
            return _decode(cell, TYPE_FLOAT)
    if kind == TYPE_FLOAT:
        try:
            return float(cell)
        except ValueError:
            return cell
    return cell


def _typed(rows: list[dict], index: dict) -> list[dict]:
    """The rows of a dataset, with the types the index records."""
    types = index.get("types")
    if not isinstance(types, dict):
        return list(rows)
    nullable = index.get("nullable")
    nullable = set(nullable) if isinstance(nullable, list) else set()
    typed: list[dict] = []
    for row in rows:
        values: dict[str, object] = {}
        for field, cell in row.items():
            kind = str(types.get(field, TYPE_STR))
            if cell == "":
                values[field] = None if kind == TYPE_NONE or field in nullable else ""
            else:
                values[field] = _decode(cell, kind)
        typed.append(values)
    return typed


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


def _placeable(rows: list[dict], spec: DatasetSpec) -> tuple[list[dict], int]:
    """The rows that can be placed in the dataset, and how many were left out.

    A row that cannot be told apart -- it has none of the key fields -- has
    no identity: it is left out, and the rows around it are stored. It must
    not land on an empty key, where it would collide with every other row
    that has no key either.

    A row whose day cannot be read is a different thing: the answer's date
    column is broken, and the answer as a whole cannot be placed in the
    dataset's timeline. That refuses the batch, and the caller turns the
    refusal into the engine's "the vendor could not answer".

    The rows left out are said out loud once for the whole batch: how many,
    and why the first one was left out. Fifty malformed rows are one
    problem, not fifty, and the row itself is not logged -- it may hold the
    vendor's whole answer in it.
    """
    placeable = []
    dropped = 0
    reason = ""
    for row in rows:
        missing = _missing_keys(row, spec)
        if missing:
            dropped += 1
            reason = reason or ", ".join(missing)
            continue
        _row_date(row, spec)  # a row with no day cannot be placed
        placeable.append(row)
    if dropped:
        log.warning("Tushare store: %d of the %s rows were left out: the first has no %s",
                    dropped, spec.name, reason)
    return placeable, dropped


def _missing_keys(row: dict, spec: DatasetSpec) -> list[str]:
    """The key fields the row does not carry: without them it cannot be told apart."""
    return [field for field in spec.key if not _cell(row.get(field)).strip()]


def _row_key(row: dict, spec: DatasetSpec) -> tuple[str, ...]:
    """The fields that tell a row apart from its neighbours.

    A row that has none of them cannot be told apart from any other row that
    has none of them, so it is left out rather than keyed on an empty
    string: two such rows would quietly become one.
    """
    key: list[str] = []
    for field in spec.key:
        value = _cell(row.get(field)).strip()
        if not value:
            raise ValueError(f"a {spec.name} row has no {field}: {row!r}")
        key.append(value)
    return tuple(key)


def _row_date(row: dict, spec: DatasetSpec) -> date:
    """The day a row belongs to."""
    day = _parse_date(row.get(spec.date_field))
    if day is None:
        raise ValueError(f"a {spec.name} row has no readable {spec.date_field}: {row!r}")
    return day


def _merge_rows(existing: list[dict], new: list[dict], spec: DatasetSpec) -> list[dict]:
    """The rows of a dataset: the old ones, with the new ones laid over their own key.

    A new row that has the key of a row that is already there is laid over it:
    the fields it carries take their new values, and the fields it does not
    carry keep the values that were stored.

    Every row ends up carrying every field the dataset has, so that a field a
    row does not have is a value that is not there -- and not the empty text
    that the CSV cell of a missing value looks like.
    """
    merged: dict[tuple[str, ...], dict] = {}
    for row in existing:
        merged[_row_key(row, spec)] = row
    for row in new:
        key = _row_key(row, spec)
        stored = merged.get(key)
        merged[key] = dict(row) if stored is None else {**stored, **row}
    fields = _fields(list(merged.values()))
    rows = [{field: row.get(field) for field in fields} for row in merged.values()]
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
    """The rows of a dataset file as the file holds them.

    A file that is not there holds no rows. A file that is there and cannot be
    read is a different thing: it holds rows that cannot be seen right now. A
    caller that took it for an empty file would write its own rows over them
    and the accumulated history would be gone, so a read that fails is raised
    rather than answered with an empty dataset.
    """
    try:
        handle = path.open("r", encoding="utf-8", newline="")
    except FileNotFoundError:
        return []
    with handle:
        reader = csv.DictReader(handle)
        fields = reader.fieldnames or []
        return [{name: _cell(row.get(name)) for name in fields} for row in reader]


def _read_dataset(directory: Path, spec: DatasetSpec) -> list[dict]:
    """The rows a dataset holds, with the types the index records."""
    rows = _read_csv(directory / f"{spec.name}.csv")
    index = _read_index(directory / f"{spec.name}.index.json")
    return _typed(rows, index)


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


def _file_holds(path: Path, rows: list[dict]) -> bool:
    """Whether the file holds the rows it was given.

    A write can be refused -- the file is held open by another reader, on
    Windows -- and the index must not describe rows that are not there: a
    range the store believes it covers is a range it will never fetch again.
    A file that cannot be read confirms nothing, so the answer is no.
    """
    fields = _fields(rows)
    expected = [{field: _cell(row.get(field)) for field in fields} for row in rows]
    try:
        return _read_csv(path) == expected
    except OSError:
        return False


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


def _write_index(path: Path, rows: list[dict], spec: DatasetSpec,
                 ranges: list[tuple[date, date]]) -> None:
    """Write the index: the ranges the dataset covers in full, how many rows it holds,
    and the type of every field."""
    types, nullable = _types_of(rows)
    entry = {
        "covered": [[start.strftime("%Y%m%d"), end.strftime("%Y%m%d")] for start, end in ranges],
        "rows": len(rows),
        "types": types,
        "nullable": nullable,
    }
    replace_file(path, lambda temp: Path(temp).write_text(
        json.dumps(entry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    ))


def _ranges_of(index: dict) -> list[tuple[date, date]]:
    """The ranges an index records, as days and in order."""
    raw = index.get("covered")
    if not isinstance(raw, list):
        return []
    ranges: list[tuple[date, date]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        start, end = _parse_date(item[0]), _parse_date(item[1])
        if start is not None and end is not None and start <= end:
            ranges.append((start, end))
    return sorted(ranges)


def _with(ranges: list[tuple[date, date]], extra: tuple[date, date]) -> list[tuple[date, date]]:
    """The ranges with one more in them, the ones that meet merged into one."""
    merged: list[tuple[date, date]] = []
    for start, end in sorted(ranges + [extra]):
        if merged and start <= merged[-1][1] + timedelta(days=1):
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _missing(start: date, end: date, ranges: list[tuple[date, date]]) -> list[tuple[date, date]]:
    """The parts of a window that none of the ranges covers."""
    pieces: list[tuple[date, date]] = []
    cursor = start
    for covered_start, covered_end in ranges:
        if covered_end < cursor:
            continue
        if covered_start > end:
            break
        if covered_start > cursor:
            pieces.append((cursor, covered_start - timedelta(days=1)))
        cursor = max(cursor, covered_end + timedelta(days=1))
        if cursor > end:
            break
    if cursor <= end:
        pieces.append((cursor, end))
    return pieces


def _in_window(row: dict, spec: DatasetSpec, start: date | None, end: date | None) -> bool:
    """Whether a row falls inside a window.

    A row whose day cannot be read is not in the window: the store refuses
    such a row when it is written, so a row that cannot be read is one that
    came from somewhere else.
    """
    day = _parse_date(row.get(spec.date_field))
    if day is None:
        return False
    if start is not None and day < start:
        return False
    if end is not None and day > end:
        return False
    return True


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
