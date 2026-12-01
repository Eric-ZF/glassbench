"""P0 probe #4b: does report_rc need an explicit `fields` request for the
rating and target prices? Reads the token from .env at runtime; never prints it."""
import json
import pathlib
import urllib.request

API = "https://api.tushare.pro"

TOKEN = ""
for _line in (pathlib.Path(__file__).resolve().parents[2] / ".env").read_text(encoding="utf-8").splitlines():
    if _line.startswith("TUSHARE_TOKEN="):
        TOKEN = _line.split("=", 1)[1].strip().strip('"')
        break
if not TOKEN:
    raise SystemExit("no token in .env")


def call(api_name, params=None, fields=""):
    body = json.dumps({"api_name": api_name, "token": TOKEN,
                       "params": params or {}, "fields": fields}).encode()
    req = urllib.request.Request(API, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def show(label, params, fields=""):
    r = call("report_rc", params, fields)
    if r.get("code") != 0:
        print(f"  {label:44s} code={r.get('code')} {str(r.get('msg'))[:70]}")
        return
    d = r.get("data") or {}
    fs, items = d.get("fields") or [], d.get("items") or []
    print(f"  {label:44s} rows={len(items)} fields={','.join(fs)}")
    for row in items[:2]:
        print("      ", json.dumps(dict(zip(fs, row)), ensure_ascii=False)[:520])


P = {"ts_code": "600519.SH", "start_date": "20251101", "end_date": "20251130"}
show("report_rc 默认字段", P)
show("report_rc 显式请求 rating/目标价", P,
     "ts_code,name,report_date,report_title,org_name,quarter,rating,max_price,min_price,eps,pe,roe,ev_ebitda,op_rt,op_pr,tp,np")

print()
print("=== major_news 单次条数上限 (加窄日期区间) ===")
for a, b in (("20251120", "20251121"), ("20251120", "20251125"), ("20251120", "20251128")):
    r = call("major_news", {"start_date": a, "end_date": b})
    n = len(((r.get("data") or {}).get("items")) or [])
    print(f"  major_news {a}..{b} -> rows={n}")
