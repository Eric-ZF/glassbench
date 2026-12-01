"""P0 probe #3: which research-report interface actually works, and does
ts_code filtering work? Read-only; token from the environment."""
import json
import os
import urllib.request

API = "https://api.tushare.pro"
TOKEN = (os.environ.get("TUSHARE_API_TOKEN") or os.environ.get("TUSHARE_TOKEN") or "").strip()
if not TOKEN:
    raise SystemExit("TUSHARE_TOKEN is not set: export it and run this again")


def call(api_name, params=None):
    body = json.dumps({"api_name": api_name, "token": TOKEN,
                       "params": params or {}, "fields": ""}).encode()
    req = urllib.request.Request(API, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def show(name, params, keys, label=""):
    r = call(name, params)
    if r.get("code") != 0:
        print(f"  {label or name:44s} code={r.get('code')} {str(r.get('msg'))[:70]}")
        return
    d = r.get("data") or {}
    fs, items = d.get("fields") or [], d.get("items") or []
    print(f"  {label or name:44s} rows={len(items)} fields={','.join(fs[:16])}")
    for row in items[:2]:
        d0 = dict(zip(fs, row))
        print("      ", json.dumps({k: d0.get(k) for k in keys if k in d0}, ensure_ascii=False)[:400])


print("=== research_report (文档化的券商研报接口, 带摘要) ===")
RK = ["trade_date", "ts_code", "name", "title", "abstr", "report_type", "inst_csname", "author", "url"]
show("research_report", {"ts_code": "600519.SH"}, RK, "research_report ts_code=600519.SH")
show("research_report", {"ts_code": "600519.SH", "start_date": "20251101", "end_date": "20251130"},
     RK, "research_report ts_code + 日期区间")
show("research_report", {"start_date": "20251120", "end_date": "20251128"}, RK,
     "research_report 全市场 + 日期区间")

print()
print("=== report_rc (券商盈利预测, 之前测到的那个) ===")
PK = ["ts_code", "name", "report_date", "report_title", "report_type", "classify",
      "org_name", "author_name", "quarter", "op_rt", "op_pr", "tp", "np", "eps"]
show("report_rc", {"ts_code": "600519.SH"}, PK, "report_rc ts_code=600519.SH")
show("report_rc", {"ts_code": "600519.SH", "start_date": "20251101", "end_date": "20251130"}, PK,
     "report_rc ts_code + 日期区间")

print()
print("=== major_news (已购权限) 带日期区间 ===")
show("major_news", {"start_date": "20251120", "end_date": "20251128"},
     ["title", "pub_time", "src", "url"], "major_news 日期区间")
