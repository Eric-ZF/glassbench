"""The Tushare vendor: the engine's tool implementations, registered at runtime.

The TradingAgents clone is never edited (see deskapp/variants.py). This module
registers the Tushare implementations into the engine's VENDOR_METHODS, and a
run selects them through the ``tushare_cn`` variant's ``tool_vendors``.

The verification snapshot is not one of the router's methods: the engine's
market-analyst tool calls the snapshot builder directly, so the desk substitutes
the engine's own data helper instead (see deskapp/tushare_snapshot.py).
"""

from __future__ import annotations

from typing import Callable

from .tushare_macro import get_tushare_macro_data
from .tushare_market import get_tushare_indicators, get_tushare_stock
from .tushare_news import get_tushare_global_news, get_tushare_news
from .tushare_settlement import install_settlement_substitution
from .tushare_snapshot import install_snapshot_substitution
from .tushare_statements import (
    get_tushare_balance_sheet,
    get_tushare_cashflow,
    get_tushare_fundamentals,
    get_tushare_income_statement,
)

# The engine's tool methods this vendor serves, and the implementation behind each.
# The router looks an implementation up by method and vendor key
# (VENDOR_METHODS[method][vendor]), so a method named here needs an entry the engine
# already knows: one it cannot categorise is refused when the call is routed.
TUSHARE_METHODS: dict[str, Callable] = {
    "get_stock_data": get_tushare_stock,
    "get_indicators": get_tushare_indicators,
    "get_fundamentals": get_tushare_fundamentals,
    "get_balance_sheet": get_tushare_balance_sheet,
    "get_cashflow": get_tushare_cashflow,
    "get_income_statement": get_tushare_income_statement,
    "get_news": get_tushare_news,
    "get_global_news": get_tushare_global_news,
    "get_macro_indicators": get_tushare_macro_data,
}


def install_tushare_vendor() -> int:
    """Register the Tushare vendor into the engine's VENDOR_METHODS. Returns the count.

    The registration must happen before a run starts: the router reads the
    implementation out of VENDOR_METHODS when it routes a call, and refuses the call
    when the vendor is missing. Calling it again is harmless.
    """
    try:
        from tradingagents.dataflows import router as interface  # 0.5.1 renamed interface to router
    except ImportError:
        from tradingagents.dataflows import interface

    for method, fn in TUSHARE_METHODS.items():
        interface.VENDOR_METHODS.setdefault(method, {})["tushare"] = fn
    # The market analyst's verification snapshot is built by the engine itself, not
    # routed through the table above, so the desk substitutes the engine's data
    # helper for it. It is installed here, with the vendor, so it is in place
    # before any run can start.
    install_snapshot_substitution()
    # The memory settlement is the engine's own too: it reads the closes of the
    # instrument and of the benchmark. It is installed here because a run
    # settles the pending entries of every ticker in the shared log -- the
    # A-share decisions in it have to be settled on A-share prices, whichever
    # kind of run is doing the settling.
    install_settlement_substitution()
    return len(TUSHARE_METHODS)
