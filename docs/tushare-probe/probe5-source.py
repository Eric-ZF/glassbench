"""P0 probe #5: when a response is capped, which rows survive?

For a point-in-time news query the newest rows matter most, so if the cap
keeps the OLDEST rows a wide window would silently lose them.
"""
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


print("=== major_news 截断保留哪一段 ===")
for a, b in (("20251120", "20251128"), ("20251020", "20251128"), ("20250101", "20251128")):
    r = call("major_news", {"start_date": a, "end_date": b})
    items = ((r.get("data") or {}).get("items")) or []
    fs = ((r.get("data") or {}).get("fields")) or []
    if not items:
        print(f"  {a}..{b} -> 0 rows")
        continue
    times = [dict(zip(fs, x)).get("pub_time") for x in items]
    times = [t for t in times if t]
    print(f"  {a}..{b} -> rows={len(items)} 最早={min(times)} 最晚={max(times)}")

print()
print("=== report_rc 截断保留哪一段 (需要大范围才能撞上限) ===")
for a, b in (("20250101", "20251130"), ("20240101", "20251130")):
    r = call("report_rc", {"ts_code": "600519.SH", "start_date": a, "end_date": b})
    items = ((r.get("data") or {}).get("items")) or []
    fs = ((r.get("data") or {}).get("fields")) or []
    dates = [dict(zip(fs, x)).get("report_date") for x in items]
    dates = [d for d in dates if d]
    print(f"  {a}..{b} -> rows={len(items)} 最早={min(dates) if dates else None} 最晚={max(dates) if dates else None}")
