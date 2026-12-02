"""Probe: can the as-published version of a restated report be recovered?

Tushare's statement `report_type` values (doc_id=33):
  1 合并报表       the latest consolidated version (corrected, if the report was restated)
  5 调整前合并报表  the pre-correction original, kept when the data changed

The store is keyed by (report period, announcement date). Whether that can serve
the figure that was actually knowable on a past date depends on one thing: does
the original row carry the ORIGINAL announcement date, or the restatement's date?

  original ann_date earlier  -> the store can serve the as-published figure
  original ann_date the same -> the store can show the restatement but cannot
                                 recover what was published at the time

Reads TUSHARE_TOKEN from the environment; nothing is printed but the answer.
"""

from __future__ import annotations

import json
import os
import urllib.request

API = "https://api.tushare.pro"
FIELDS = "ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,update_flag,total_revenue,n_income_attr_p"
CODES = ("600519.SH", "000001.SZ", "300750.SZ", "601318.SH", "000858.SZ", "601398.SH", "002594.SZ")


def call(api_name: str, params: dict) -> tuple[list[dict] | None, str]:
    token = os.environ.get("TUSHARE_TOKEN", "")
    if not token:
        raise SystemExit("TUSHARE_TOKEN is not set")
    body = json.dumps({"api_name": api_name, "token": token, "params": params, "fields": FIELDS}).encode()
    req = urllib.request.Request(API, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as resp:
        out = json.loads(resp.read().decode())
    if out.get("code") != 0:
        return None, f"code={out.get('code')} {str(out.get('msg'))[:70]}"
    data = out.get("data") or {}
    fields, items = data.get("fields") or [], data.get("items") or []
    return [dict(zip(fields, i)) for i in items], ""


def main() -> None:
    print("=== report_type=1 (最新版) vs report_type=5 (调整前原版) ===")
    earlier = same = 0
    for code in CODES:
        per_type: dict[str, dict[str, dict]] = {}
        for rt in ("1", "5"):
            rows, err = call("income", {"ts_code": code, "start_date": "20200101",
                                        "end_date": "20261231", "report_type": rt})
            if rows is None:
                print(f"  {code} report_type={rt}: {err}")
                rows = []
            per_type[rt] = {r.get("end_date"): r for r in rows}
        latest, orig = per_type.get("1", {}), per_type.get("5", {})
        periods = sorted(set(latest) & set(orig))
        diffs = []
        for period in periods:
            a, b = latest[period], orig[period]
            if a.get("n_income_attr_p") != b.get("n_income_attr_p"):
                diffs.append((period, a, b))
        print(f"\n  {code}: 最新版 {len(latest)} 期, 原版 {len(orig)} 期, 两版都有 {len(periods)} 期, 数值不同 {len(diffs)} 期")
        for period, a, b in diffs[:4]:
            print(f"     报告期 {period}: 最新版 ann={a.get('ann_date')} f_ann={a.get('f_ann_date')} 值={a.get('n_income_attr_p')}")
            print(f"                 原版   ann={b.get('ann_date')} f_ann={b.get('f_ann_date')} 值={b.get('n_income_attr_p')}")
            if (b.get("ann_date") or "") < (a.get("ann_date") or ""):
                earlier += 1
                print("                 -> 原版的公告日更早：并存后可按公告日选中当时那版")
            else:
                same += 1
                print("                 -> 两版公告日相同：并存只能让重述可见，还原不了当时的值")
    print(f"\n=== 结论 ===\n  原版公告日更早的期数: {earlier}\n  两版公告日相同的期数: {same}")
    if earlier:
        print("  -> 存储以 (报告期, 公告日) 为键，能给出当时可见的数值。")
    else:
        print("  -> 公告日无法区分版本：并存可让重述可见，但取不到当时可见的数值。")


if __name__ == "__main__":
    main()
