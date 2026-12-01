"""Probe the live Tushare API and print the real response shapes.

A read-only developer tool: it only queries the API and prints field names and
sample values. The token comes from the TUSHARE_TOKEN environment variable and
is never printed -- every string this script emits is scrubbed of it first.

Usage:
    TUSHARE_TOKEN=... python3 -I backend/tools/tushare_probe.py

The output is the raw material for docs/tushare-field-map.md.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from typing import Any

API = "https://api.tushare.pro"
TS_CODE = "600519.SH"

_TOKEN = ""


def token() -> str:
    """Return the Tushare token, or exit when the environment carries none."""
    global _TOKEN
    if not _TOKEN:
        _TOKEN = (os.environ.get("TUSHARE_TOKEN") or "").strip()
        if not _TOKEN:
            raise SystemExit("TUSHARE_TOKEN not set")
    return _TOKEN


def scrub(text: str) -> str:
    """Return the text with the token masked, so no error path can print it."""
    if _TOKEN and _TOKEN in text:
        return text.replace(_TOKEN, "***")
    return text


def call(api_name: str, params: dict[str, Any] | None = None, fields: str = "") -> dict[str, Any]:
    """POST one Tushare call and return the parsed body plus an ``_ms`` timing."""
    body = json.dumps(
        {"api_name": api_name, "token": token(), "params": params or {}, "fields": fields}
    ).encode()
    req = urllib.request.Request(API, data=body, headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            out = json.loads(resp.read().decode())
    except (OSError, ValueError) as exc:  # URLError and HTTPError are OSError subclasses
        raise SystemExit(f"tushare call {api_name} failed: {scrub(str(exc))}")
    out["_ms"] = int((time.time() - t0) * 1000)
    return out


def rows_of(response: dict[str, Any]) -> tuple[list[str], list[list[Any]]]:
    """Return the (field names, item rows) carried by a successful response."""
    data = response.get("data") or {}
    return list(data.get("fields") or []), list(data.get("items") or [])


def show(api_name: str, params: dict[str, Any], n_rows: int = 1) -> None:
    """Print the field list and the first rows of an endpoint."""
    response = call(api_name, params)
    if response.get("code") != 0:
        msg = scrub(str(response.get("msg")))
        print(f"  {api_name:16s} ERROR code={response.get('code')} msg={msg}")
        return
    fields, items = rows_of(response)
    print(f"  {api_name:16s} OK rows={len(items)} fields({len(fields)})={scrub(','.join(fields))}")
    for item in items[:n_rows]:
        row = dict(zip(fields, item))
        sample = json.dumps({k: row[k] for k in list(row)[:14]}, ensure_ascii=False)
        print(f"      sample: {scrub(sample)}")


def show_keys(
    label: str, api_name: str, params: dict[str, Any], keys: list[str], n_rows: int = 6
) -> None:
    """Print selected fields of the first rows of an endpoint, with the timing."""
    response = call(api_name, params)
    if response.get("code") != 0:
        msg = scrub(str(response.get("msg"))[:70])
        print(f"  {label:52s} ERROR code={response.get('code')} msg={msg}")
        return
    fields, items = rows_of(response)
    print(f"  {label:52s} rows={len(items)} ({response['_ms']}ms)")
    for item in items[:n_rows]:
        row = dict(zip(fields, item))
        picked = json.dumps({k: row.get(k) for k in keys if k in row}, ensure_ascii=False)
        print("      ", scrub(picked))


def section_field_map() -> None:
    """Section 1: the real field names of every endpoint the vendor uses.

    The statement endpoints are asked with the report-period window on purpose:
    ``income``/``balancesheet``/``cashflow`` read those dates as an announcement
    window, so this query returns zero rows for them and one row for
    ``fina_indicator``.
    """
    print("=== 1) 接口字段映射 / endpoint field map (600519.SH) ===")
    show("stock_basic", {"ts_code": TS_CODE})
    show("trade_cal", {"exchange": "SSE", "start_date": "20251120", "end_date": "20251125"})
    show("daily", {"ts_code": TS_CODE, "start_date": "20251120", "end_date": "20251128"})
    show("adj_factor", {"ts_code": TS_CODE, "start_date": "20251120", "end_date": "20251128"})
    show("daily_basic", {"ts_code": TS_CODE, "trade_date": "20251125"})
    show("fina_indicator", {"ts_code": TS_CODE, "start_date": "20250930", "end_date": "20250930"})
    show("income", {"ts_code": TS_CODE, "start_date": "20250930", "end_date": "20250930"})
    show("balancesheet", {"ts_code": TS_CODE, "start_date": "20250930", "end_date": "20250930"})
    show("cashflow", {"ts_code": TS_CODE, "start_date": "20250930", "end_date": "20250930"})
    show("announcement", {"ts_code": TS_CODE, "start_date": "20251101", "end_date": "20251128"})
    show("news", {"start_date": "20251120", "end_date": "20251122"})


def section_statement_semantics() -> None:
    """Section 2: what the statement date parameters mean, and where rows repeat."""
    income_keys = [
        "end_date", "ann_date", "f_ann_date", "report_type", "comp_type",
        "total_revenue", "n_income", "n_income_attr_p", "update_flag",
    ]
    print("=== 2) 报表参数语义与重复行 / statement semantics and duplicate rows ===")
    print("=== A) income 的查询参数语义 ===")
    show_keys("income period=20250930", "income", {"ts_code": TS_CODE, "period": "20250930"}, income_keys)
    show_keys(
        "income start=20250101 end=20251231",
        "income", {"ts_code": TS_CODE, "start_date": "20250101", "end_date": "20251231"}, income_keys,
    )
    show_keys("income ann_date=20251030", "income", {"ts_code": TS_CODE, "ann_date": "20251030"}, income_keys)
    show_keys(
        "income start=end=20251030",
        "income", {"ts_code": TS_CODE, "start_date": "20251030", "end_date": "20251030"}, income_keys,
    )
    show_keys("income period=20250630", "income", {"ts_code": TS_CODE, "period": "20250630"}, income_keys)
    show_keys("income period=20250331", "income", {"ts_code": TS_CODE, "period": "20250331"}, income_keys)

    print()
    print("=== B) 追溯调整: 同一 end_date 是否有多行 (原始 vs 修订) ===")
    for period in ("20250630", "20250930", "20241231"):
        show_keys(
            f"income period={period} + 公告日宽窗",
            "income",
            {"ts_code": TS_CODE, "period": period, "start_date": "20250101", "end_date": "20261231"},
            income_keys,
        )

    print()
    print("=== C) fina_indicator / balancesheet / cashflow 的日期语义 ===")
    fina_keys = ["end_date", "ann_date", "roe", "roe_dt", "grossprofit_margin", "debt_to_assets"]
    show_keys(
        "fina_indicator start=20250101 end=20251231",
        "fina_indicator", {"ts_code": TS_CODE, "start_date": "20250101", "end_date": "20251231"}, fina_keys,
    )
    show_keys("fina_indicator period=20250930", "fina_indicator", {"ts_code": TS_CODE, "period": "20250930"}, fina_keys)
    balance_keys = ["end_date", "ann_date", "total_assets", "total_liab", "total_hldr_eqy_exc_min_int"]
    show_keys("balancesheet period=20250930", "balancesheet", {"ts_code": TS_CODE, "period": "20250930"}, balance_keys)
    show_keys(
        "balancesheet start=20250101 end=20251231",
        "balancesheet", {"ts_code": TS_CODE, "start_date": "20250101", "end_date": "20251231"}, balance_keys,
    )
    cash_keys = ["end_date", "ann_date", "n_cashflow_act", "n_cash_flows_fnc_act"]
    show_keys("cashflow period=20250930", "cashflow", {"ts_code": TS_CODE, "period": "20250930"}, cash_keys)

    print()
    print("=== D) 公告/新闻接口探测 (哪些存在且有权限) ===")
    candidates = [
        ("anns", {"ts_code": TS_CODE}),
        ("anns_d", {"ts_code": TS_CODE}),
        ("announcement_d", {"ts_code": TS_CODE}),
        ("major_news", {"start_date": "20251101", "end_date": "20251128"}),
        ("cctv_news", {"date": "20251120"}),
        ("report_rc", {"ts_code": TS_CODE}),
        ("irm_qa_sh", {"ts_code": TS_CODE}),
        ("news_sentiment", {"start_date": "20251101", "end_date": "20251128"}),
        ("stock_news", {"ts_code": TS_CODE}),
        ("announcement", {"ts_code": TS_CODE}),
    ]
    for name, params in candidates:
        response = call(name, params)
        code, msg = response.get("code"), response.get("msg")
        fields, items = rows_of(response)
        if code == 0:
            print(f"  {name:20s} OK rows={len(items)} fields={scrub(','.join(fields))}")
        else:
            print(f"  {name:20s} code={code} {scrub(str(msg))[:80]}")


def section_point_in_time() -> None:
    """Section 3: whether an as-of filter on ``ann_date`` is even accepted."""
    print("=== 3) point-in-time: 同一报告期, 不同 as_of 过滤 ===")
    for as_of in ("20251001", "20251101", "20251231"):
        response = call(
            "income", {"ts_code": TS_CODE, "period": "20250930", "ann_date": f"<= {as_of}"}
        )
        if response.get("code") != 0:
            msg = scrub(str(response.get("msg")))
            print(f"  ann_date<= {as_of}: ERROR code={response.get('code')} msg={msg}")
            continue
        fields, items = rows_of(response)
        print(f"  ann_date<= {as_of}: {len(items)} row(s)")
        for item in items[:3]:
            row = dict(zip(fields, item))
            keys = [
                "end_date", "ann_date", "f_ann_date", "report_type", "comp_type",
                "revenue", "n_income", "n_income_attr_p",
            ]
            picked = json.dumps({k: row.get(k) for k in keys if k in row}, ensure_ascii=False)
            print("      ", scrub(picked))


def section_rate_limit() -> None:
    """Section 4: how long a call takes and what the rate limit does."""
    print("=== 4) 限流与延迟 / rate limit and latency ===")
    print("  -- 连续 daily 调用 (30 次) --")
    t0 = time.time()
    codes = []
    for _ in range(30):
        response = call(
            "daily", {"ts_code": TS_CODE, "start_date": "20251120", "end_date": "20251128"}
        )
        codes.append(response.get("code"))
    elapsed = time.time() - t0
    print(f"  30 次调用耗时 {elapsed:.2f}s -> {30 / elapsed:.1f} 次/秒, 返回码集合={set(codes)}")
    print("  说明: code=40003 表示触发频率限制")

    print("  -- 单次调用延迟 (10 次 daily) --")
    latencies = []
    for _ in range(10):
        response = call(
            "daily", {"ts_code": TS_CODE, "start_date": "20251120", "end_date": "20251128"}
        )
        latencies.append(response["_ms"])
    print(f"  延迟 ms: {latencies}")
    print(f"  中位 {sorted(latencies)[len(latencies) // 2]}ms  均值 {sum(latencies) // len(latencies)}ms")


def section_us_ticker() -> None:
    """Section 5: how a US ticker behaves, so the vendor can report no data."""
    print("=== 5) 美股标的的行为 (确认干净地报无数据) ===")
    response = call("daily", {"ts_code": "NVDA", "start_date": "20251120", "end_date": "20251128"})
    _, items = rows_of(response)
    print(
        f"  daily NVDA -> code={response.get('code')} msg={scrub(str(response.get('msg')))} "
        f"rows={len(items)}"
    )
    response = call("stock_basic", {"ts_code": "NVDA"})
    print(f"  stock_basic NVDA -> code={response.get('code')} msg={scrub(str(response.get('msg')))}")


def main() -> None:
    """Run every probe section in one pass."""
    token()  # fail fast when the environment carries no token
    section_field_map()
    print()
    section_statement_semantics()
    print()
    section_point_in_time()
    print()
    section_rate_limit()
    print()
    section_us_ticker()


if __name__ == "__main__":
    main()
