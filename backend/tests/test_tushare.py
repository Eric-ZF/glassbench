"""Tushare symbol normalization: the ts_code spelling the API expects, offline.

Tushare spells Shanghai ``.SH`` and Shenzhen ``.SZ``; the engine's symbols.py rewrites
``.SH`` to Yahoo's ``.SS``. The vendor keeps the Tushare spelling, so a Shanghai code
survives a round trip, and a bare six-digit code is passed through untouched because
Tushare cannot infer the exchange from it.
"""

from __future__ import annotations

import unittest

from deskapp import tushare_symbols


class TushareSymbols(unittest.TestCase):
    def test_shanghai_code_keeps_the_sh_suffix(self):
        self.assertEqual(tushare_symbols.tushare_symbol("600519.sh"), "600519.SH")

    def test_shenzhen_code_keeps_the_sz_suffix(self):
        self.assertEqual(tushare_symbols.tushare_symbol("000001.sz"), "000001.SZ")

    def test_a_bare_six_digit_code_is_returned_as_typed(self):
        """Tushare cannot infer the exchange from a bare code; the caller decides."""
        self.assertEqual(tushare_symbols.tushare_symbol("600519"), "600519")

    def test_a_us_ticker_is_upper_cased_and_unchanged(self):
        self.assertEqual(tushare_symbols.tushare_symbol(" nvda "), "NVDA")


if __name__ == "__main__":
    unittest.main()
