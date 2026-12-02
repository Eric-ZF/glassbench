"""Probe: does the accumulating store work against the real Tushare API?

Everything about the store is tested offline, with rows made up in the test
file. That proves the rules, not the plumbing: whether the columns the vendor
asks for come back with the types it expects, whether a ticker's Chinese name
finds its way into the directory, whether the second call for a window really
asks only for the tail.

So this probe asks the real API for a small window of one ticker and checks
those things. It writes to a temporary directory, so the real store is
untouched, and it prints shapes and counts -- never the token.

Reads TUSHARE_TOKEN from the environment and stops with a clear message when
it is not set.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deskapp import tushare_client, tushare_store  # noqa: E402
from deskapp.tushare_store import SPECS, TushareStore  # noqa: E402

CODE = "600519.SH"
WINDOW = {"ts_code": CODE, "start_date": "20251101", "end_date": "20251128"}


def main() -> None:
    if not os.environ.get("TUSHARE_TOKEN"):
        raise SystemExit("TUSHARE_TOKEN is not set")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        store = TushareStore(root=root)
        tushare_client._store = lambda: store          # the client's store, pointed at the temp one

        client = tushare_client.TushareClient()
        asked: list[tuple[str, dict]] = []
        real_post = client._post

        def post(api_name, params, fields=""):
            asked.append((api_name, dict(params)))
            return real_post(api_name, params, fields)

        client._post = post

        rows, cap = client.call_stored("daily", dict(WINDOW), SPECS["daily"], CODE,
                                       fields="ts_code,trade_date,open,high,low,close,vol")
        print(f"\n=== 第一次取数 ===")
        print(f"  返回 {len(rows)} 行, cap={cap}")
        print(f"  请求过: {[p for name, p in asked if name == 'daily']}")

        directory = store.dataset_dir(CODE)
        print(f"\n=== 存储 ===")
        print(f"  目录名: {directory.name}")
        print(f"  名字: {store.name_of(CODE)!r}")
        print(f"  确认区间: {store.covered(CODE, 'daily')}")

        csv_path = directory / "daily.csv"
        if csv_path.exists():
            head = csv_path.read_text(encoding="utf-8").splitlines()[:2]
            print(f"  CSV 表头: {head[0] if head else '(空)'}")
            print(f"  CSV 第二行: {head[1] if len(head) > 1 else '(空)'}")

        first = rows[0] if rows else {}
        print(f"\n=== 类型往返 ===")
        for field in ("trade_date", "close", "vol"):
            value = first.get(field)
            print(f"  {field}: {value!r} ({type(value).__name__})")

        asked.clear()
        rows2, cap2 = client.call_stored("daily", dict(WINDOW), SPECS["daily"], CODE,
                                         fields="ts_code,trade_date,open,high,low,close,vol")
        print(f"\n=== 第二次取同一窗口 ===")
        print(f"  返回 {len(rows2)} 行, cap={cap2}")
        print(f"  请求过: {[p for name, p in asked if name == 'daily']}")
        print(f"  确认区间: {store.covered(CODE, 'daily')}")

        print(f"\n=== 结论 ===")
        daily_asked = [p for name, p in asked if name == "daily"]
        if daily_asked and (daily_asked[0]["start_date"], daily_asked[0]["end_date"]) != (
            WINDOW["start_date"], WINDOW["end_date"]
        ):
            print("  第二次只请求了缺口，不是整个窗口 ✓")
        elif cap is None and not daily_asked:
            print("  第二次一个请求都没发：整个窗口本地已有 ✓")
        else:
            print("  第二次仍然请求了整个窗口（第一段回答是完整的吗？）")
        if store.name_of(CODE):
            print("  目录带股票中文名 ✓")
        else:
            print("  目录没有中文名（stock_basic 没取到？）")


if __name__ == "__main__":
    main()
