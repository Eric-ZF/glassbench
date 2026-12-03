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

# The suffixes that name an A-share listing: Tushare's own spellings and
# Yahoo's Shanghai one. A symbol with one of them is served by the A-share
# path, which is a different data vendor and a different price basis.
A_SHARE_SUFFIXES = (TUSHARE_SHANGHAI_SUFFIX, ".SZ", YAHOO_SHANGHAI_SUFFIX)


def tushare_symbol(raw: str) -> str:
    """Return the Tushare ``ts_code`` for a user-typed symbol."""
    if not isinstance(raw, str) or not raw.strip():
        return raw
    symbol = raw.strip().upper()
    if symbol.endswith(YAHOO_SHANGHAI_SUFFIX):
        return symbol[: -len(YAHOO_SHANGHAI_SUFFIX)] + TUSHARE_SHANGHAI_SUFFIX
    return symbol


def is_a_share(raw: str) -> bool:
    """Whether a symbol names an A-share listing."""
    return isinstance(raw, str) and raw.strip().upper().endswith(A_SHARE_SUFFIXES)
