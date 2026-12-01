"""The verification snapshot, on the A-share path.

The engine's market analyst is an LLM that can confabulate exact numbers, so the
engine hands it a deterministic snapshot — the latest OHLCV row on or before the
analysis date, common indicators, recent closes — and tells it to treat that as the
source of truth for any exact claim. The engine builds the snapshot itself, from a
module-level helper in ``vendors/yahoo/snapshot.py``, and renders it with a fixed
indicator set and a fixed table: the analyst's instructions, and any comparison
between two runs, assume that one shape.

So the desk substitutes the helper rather than rendering a second snapshot of its
own. An A-share run gets the engine's own rendering, built from the Tushare
vendor's prices on the as-of basis; every other run gets the engine's own
snapshot, byte for byte.

The decision is per run and is read from the run's config — the context variable
the desk already uses for exactly this (see ``runconfig.py``). The desk runs two
runs at a time and compares them, so a global flag would leak one run's data into
the other.
"""

from __future__ import annotations

import functools
import logging

import pandas as pd

from tradingagents.dataflows.errors import NoMarketDataError

from .runconfig import CURRENT_CONFIG
from .tushare_client import clamp_as_of
from .tushare_market import get_tushare_snapshot_rows
from .tushare_symbols import tushare_symbol

log = logging.getLogger("deskapp.tushare_snapshot")

# The engine reads the rows for its snapshot through this private name in
# ``vendors/yahoo/snapshot.py``. It belongs to the engine, so upstream may rename
# it: the desk checks for it and keeps the engine's behaviour when it is gone.
ENGINE_ROWS_HELPER = "_verified_rows"

# The engine's price tool. The snapshot is built from the price vendor, so a run is
# on the A-share path when its price tool is routed to Tushare.
PRICE_METHOD = "get_stock_data"


def run_uses_tushare(config: dict | None) -> bool:
    """Whether this run's config routes the price tool to Tushare.

    The engine's router reads the same key the same way (a method's vendor chain,
    comma-separated), so the desk and the engine agree on what the A-share path is.
    """
    if not config:
        return False
    chain = str((config.get("tool_vendors") or {}).get(PRICE_METHOD) or "")
    return "tushare" in [vendor.strip() for vendor in chain.split(",")]


def _tushare_rows(symbol: str, as_of_date: str) -> pd.DataFrame:
    """The Tushare rows, in the shape the engine's helper returns.

    The vendor's frame carries the same bars as the price table's, on the as-of
    basis; this is the normalisation the engine's own helper does, so the engine's
    renderer sees exactly what it would have seen on the Yahoo path.
    """
    frame = get_tushare_snapshot_rows(symbol, as_of_date).copy()
    frame["Date"] = pd.to_datetime(frame["Date"], errors="coerce")
    frame = frame.dropna(subset=["Date"])
    frame = frame[frame["Date"] <= pd.to_datetime(clamp_as_of(as_of_date))].sort_values("Date")
    if frame.empty:
        raise NoMarketDataError(symbol, tushare_symbol(symbol), f"no price rows on or before {as_of_date}")
    return frame


def install_snapshot_substitution() -> bool:
    """Point the engine's verification snapshot at the Tushare vendor, per run.

    True when the substitution is in place. False, and a line in the log, when the
    engine no longer has the helper to substitute: the desk then keeps the engine's
    own behaviour rather than breaking every run.
    """
    try:
        from tradingagents.dataflows.vendors.yahoo import snapshot as engine_snapshot
    except ImportError:
        log.warning("the engine has no yahoo snapshot module; the A-share snapshot keeps the engine's own behaviour")
        return False

    original = getattr(engine_snapshot, ENGINE_ROWS_HELPER, None)
    if original is None:
        log.warning(
            "the engine's snapshot no longer has %r; the A-share snapshot keeps the engine's own behaviour",
            ENGINE_ROWS_HELPER,
        )
        return False
    if getattr(original, "_desk_tushare_snapshot", False):
        return True  # already substituted

    @functools.wraps(original)
    def verified_rows(symbol, as_of_date, *args, **kwargs):
        """The snapshot's rows: Tushare's on the A-share path, the engine's own otherwise."""
        if run_uses_tushare(CURRENT_CONFIG.get()):
            return _tushare_rows(symbol, as_of_date)
        return original(symbol, as_of_date, *args, **kwargs)

    verified_rows._desk_tushare_snapshot = True
    setattr(engine_snapshot, ENGINE_ROWS_HELPER, verified_rows)
    log.info("the verified market snapshot reads the Tushare vendor on the runs that route prices to it")
    return True
