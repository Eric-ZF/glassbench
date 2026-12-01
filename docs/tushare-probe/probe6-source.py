"""P0 probe #6: does daily_basic accept a date window, or only a single
trade_date? Decides whether the fundamentals tool needs N single-day calls."""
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


def show(label, api_name, params):
    r = call(api_name, params)
    if r.get("code") != 0:
        print(f"  {label:46s} code={r.get('code')} {str(r.get('msg'))[:60]}")
        return
    d = r.get("data") or {}
    fs, items = d.get("fields") or [], d.get("items") or []
    print(f"  {label:46s} rows={len(items)} fields({len(fs)})")
    if items:
        row = dict(zip(fs, items[0]))
        keys = [k for k in ("ts_code", "trade_date", "pe_ttm", "pb", "total_mv", "circ_mv") if k in row]
        print("      ", json.dumps({k: row[k] for k in keys}, ensure_ascii=False))
        if "trade_date" in row:
            dates = [dict(zip(fs, x)).get("trade_date") for x in items]
            print(f"       trade_date 范围: {min(d for d in dates if d)} .. {max(d for d in dates if d)}")


print("=== daily_basic: 单日 vs 日期区间 ===")
show("daily_basic trade_date=20251125", "daily_basic", {"ts_code": "600519.SH", "trade_date": "20251125"})
show("daily_basic start=20251120 end=20251128", "daily_basic",
     {"ts_code": "600519.SH", "start_date": "20251120", "end_date": "20251128"})
show("daily_basic start=20250101 end=20251128", "daily_basic",
     {"ts_code": "600519.SH", "start_date": "20250101", "end_date": "20251128"})

print()
print("=== daily_basic 无 ts_code + 日期区间 (全市场?) ===")
show("daily_basic 全市场 start=end=20251125", "daily_basic", {"trade_date": "20251125"})
