"""Canonical Tushare ts_code for a user-typed symbol.

Tushare spells Shanghai ``.SH`` and Shenzhen ``.SZ``; Yahoo spells Shanghai
``.SS`` (see the engine's symbols.py). This module keeps the Tushare spelling,
so ``600519.SH`` survives a round trip.
"""

from __future__ import annotations


def tushare_symbol(raw: str) -> str:
    """Return the Tushare ``ts_code`` for a user-typed symbol."""
    if not isinstance(raw, str) or not raw.strip():
        return raw
    return raw.strip().upper()
