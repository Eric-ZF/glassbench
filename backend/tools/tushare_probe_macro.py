"""Probe: what the Chinese macro interfaces actually return.

The engine's macro tool asks for FRED's indicator names. Tushare has a different set, and one of
the Chinese ones (the government bond curve) needs a permission of its own — so the mapping table
has to know what is reachable before it can be written honestly.

Reads TUSHARE_TOKEN from the environment. Prints only shapes, never the token.
"""

from __future__ import annotations

import json
import os
import urllib.request

API = "https://api.tushare.pro"

CANDIDATES = [
    ("cn_gdp", {"start_q": "2019Q1", "end_q": "2025Q4"}),
    ("cn_cpi", {"start_m": "201901", "end_m": "202511"}),
    ("cn_cpi_monthly", {"start_m": "201901", "end_m": "202511"}),
    ("cn_ppi", {"start_m": "201901", "end_m": "202511"}),
    ("cn_m", {"start_m": "201901", "end_m": "202511"}),
    ("cn_m2", {"start_m": "201901", "end_m": "202511"}),
    ("cn_industrial_production", {"start_m": "201901", "end_m": "202511"}),
    ("cn_unemployment", {"start_m": "201901", "end_m": "202511"}),
    ("cn_retail_sales", {"start_m": "201901", "end_m": "202511"}),
    ("shibor", {"start_date": "20251101", "end_date": "20251128"}),
    ("yc_cb", {"ts_code": "1001.CB", "curve_type": "0", "start_date": "20251101", "end_date": "20251128"}),
]


def call(api_name: str, params: dict) -> tuple[list[dict] | None, str]:
    token = os.environ.get("TUSHARE_TOKEN", "")
    if not token:
        raise SystemExit("TUSHARE_TOKEN is not set")
    body = json.dumps({"api_name": api_name, "token": token, "params": params, "fields": ""}).encode()
    req = urllib.request.Request(API, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        out = json.loads(resp.read().decode())
    if out.get("code") != 0:
        return None, f"code={out.get('code')} {str(out.get('msg'))[:70]}"
    data = out.get("data") or {}
    fields, items = data.get("fields") or [], data.get("items") or []
    return [dict(zip(fields, i)) for i in items], ""


def main() -> None:
    for api_name, params in CANDIDATES:
        rows, err = call(api_name, params)
        if rows is None:
            print(f"\n  {api_name:16s} 不可用: {err}")
            continue
        if not rows:
            print(f"\n  {api_name:16s} 可调用但返回 0 行")
            continue
        print(f"\n  {api_name:16s} {len(rows)} 行, 字段 ({len(rows[0])}): {','.join(rows[0].keys())}")
        for row in rows[:2]:
            print(f"      {json.dumps(row, ensure_ascii=False)[:260]}")


if __name__ == "__main__":
    main()
