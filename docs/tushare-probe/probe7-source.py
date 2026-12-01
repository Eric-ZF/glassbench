"""P0 probe #7: exact field count of report_rc under a capped response vs a
narrow one, plus which rows survive the cap. Read-only; token from .env."""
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
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode())


def show(label, api_name, params, date_field=None):
    r = call(api_name, params)
    if r.get("code") != 0:
        print(f"  {label:46s} code={r.get('code')} {str(r.get('msg'))[:60]}")
        return
    d = r.get("data") or {}
    fs, items = d.get("fields") or [], d.get("items") or []
    print(f"  {label:46s} rows={len(items)} fields({len(fs)})={','.join(fs)}")
    if items and date_field:
        dates = [dict(zip(fs, x)).get(date_field) for x in items]
        dates = [x for x in dates if x]
        if dates:
            print(f"       {date_field} min={min(dates)} max={max(dates)}")


print("=== report_rc: capped (no window) vs narrow window ===")
show("report_rc ts_code only (capped)", "report_rc", {"ts_code": "600519.SH"}, "report_date")
show("report_rc ts_code + 20251101..20251130", "report_rc",
     {"ts_code": "600519.SH", "start_date": "20251101", "end_date": "20251130"}, "report_date")
show("report_rc ts_code + 20250101..20251130", "report_rc",
     {"ts_code": "600519.SH", "start_date": "20250101", "end_date": "20251130"}, "report_date")

print()
print("=== major_news: which rows survive the 800-row cap ===")
for a, b in (("20251120", "20251128"), ("20251020", "20251128"), ("20250101", "20251128")):
    r = call("major_news", {"start_date": a, "end_date": b})
    d = r.get("data") or {}
    fs, items = d.get("fields") or [], d.get("items") or []
    times = [dict(zip(fs, x)).get("pub_time") for x in items]
    times = [t for t in times if t]
    print(f"  major_news {a}..{b} -> rows={len(items)} 最早={min(times) if times else None} 最晚={max(times) if times else None}")
