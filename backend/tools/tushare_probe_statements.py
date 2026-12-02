"""Probe: what a statement window by announcement date really answers.

The field map measured the statements one day at a time: a window of
`start_date=20250930, end_date=20250930` came back empty, and the same
period asked for by name came back with its row -- which is how we know
the window bounds the *announcement* date and not the report period.

What was never measured is a wide window. The store is going to ask for
six years of announcements in one call and keep every version it gets
back, so this probe measures what such an answer contains: how many rows
it holds, whether the announcement dates are inside the window, and
whether the report periods come back with them.

Reads TUSHARE_TOKEN from the environment; prints shapes and counts only.
"""

from __future__ import annotations

import json
import os
import urllib.request

API = "https://api.tushare.pro"
CODE = "600519.SH"
FIELDS = "ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,update_flag,total_revenue,n_income_attr_p"

# Six years of announcements, the window the store would ask for.
WINDOW = {"ts_code": CODE, "start_date": "20190101", "end_date": "20251231"}


def call(api_name: str, params: dict) -> tuple[list[dict] | None, str]:
    token = os.environ.get("TUSHARE_TOKEN", "")
    if not token:
        raise SystemExit("TUSHARE_TOKEN is not set")
    body = json.dumps({"api_name": api_name, "token": token, "params": params, "fields": FIELDS}).encode()
    req = urllib.request.Request(API, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        out = json.loads(resp.read().decode())
    if out.get("code") != 0:
        return None, f"code={out.get('code')} {str(out.get('msg'))[:70]}"
    data = out.get("data") or {}
    fields, items = data.get("fields") or [], data.get("items") or []
    return [dict(zip(fields, i)) for i in items], ""


def main() -> None:
    for api_name in ("income", "balancesheet", "cashflow", "fina_indicator"):
        params = dict(WINDOW)
        if api_name == "fina_indicator":
            # This interface's window bounds the report period, not the
            # announcement date.
            params["fields"] = "ts_code,ann_date,end_date,eps,roe,netprofit_margin"
        rows, err = call(api_name, params)
        if rows is None:
            print(f"\n  {api_name:16s} 不可用: {err}")
            continue
        if not rows:
            print(f"\n  {api_name:16s} 宽窗口返回 0 行")
            continue
        ann = sorted({str(r.get("ann_date") or "") for r in rows})
        end = sorted({str(r.get("end_date") or "") for r in rows})
        print(f"\n  {api_name:16s} {len(rows)} 行")
        print(f"     公告日 {ann[0]} .. {ann[-1]}  （窗口 {params['start_date']}..{params['end_date']}）")
        print(f"     报告期 {end[0]} .. {end[-1]}  （{len(end)} 个不同的报告期）")
        in_window = sum(1 for r in rows if params["start_date"] <= str(r.get("ann_date") or "") <= params["end_date"])
        print(f"     公告日在窗口内的行: {in_window}/{len(rows)}")
        # The same report period twice means two announcement dates: the
        # version that was published and the one that corrected it.
        periods: dict[str, set[str]] = {}
        for r in rows:
            periods.setdefault(str(r.get("end_date")), set()).add(str(r.get("ann_date")))
        doubled = {p: sorted(a) for p, a in periods.items() if len(a) > 1}
        print(f"     有两个公告日的报告期: {len(doubled)} 个" + (f"（例如 {list(doubled.items())[:2]}）" if doubled else ""))
        print(f"     样例: {json.dumps(rows[0], ensure_ascii=False)[:200]}")


if __name__ == "__main__":
    main()
