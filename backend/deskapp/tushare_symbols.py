"""The Tushare ts_code for a user-typed symbol.

Tushare spells Shanghai ``.SH`` and Shenzhen ``.SZ``; Yahoo spells Shanghai
``.SS`` (see the engine's symbols.py). The two spellings name the same
instrument, and the desk must not serve one instrument from two vendors -- the
prices of the two paths are not the same numbers -- so this module rewrites
Yahoo's Shanghai spelling into Tushare's and passes everything else through as
it was typed.

It is not a canonicalisation in the general sense: a bare six-digit code is
passed through untouched, because Tushare cannot infer the exchange from it
either.
"""

from __future__ import annotations

# Yahoo's spelling of a Shanghai listing, and Tushare's spelling of the same.
YAHOO_SHANGHAI_SUFFIX = ".SS"
TUSHARE_SHANGHAI_SUFFIX = ".SH"


def tushare_symbol(raw: str) -> str:
    """Return the Tushare ``ts_code`` for a user-typed symbol."""
    if not isinstance(raw, str) or not raw.strip():
        return raw
    symbol = raw.strip().upper()
    if symbol.endswith(YAHOO_SHANGHAI_SUFFIX):
        return symbol[: -len(YAHOO_SHANGHAI_SUFFIX)] + TUSHARE_SHANGHAI_SUFFIX
    return symbol
