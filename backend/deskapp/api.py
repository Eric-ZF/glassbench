"""HTTP API: runs, live events (Server-Sent Events with replay), files, metadata."""

from __future__ import annotations

import os

import asyncio
import csv
import threading
import io
from datetime import datetime
import json
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from tradingagents.dataflows.errors import VendorError

from . import __version__, adapter, aihf, brokers, vibe, vibe_import
from .events import TERMINAL_EVENTS, EventBus
from .keys import key_status, load_keys
from . import simulate as sim
from .backtest import BUDGET_COLUMNS, BacktestManager, BudgetMismatch, sample_evenly, weekly_dates
from .runner import RunManager
from .frameworks import frameworks as framework_sheets
from .variants import TUSHARE_VARIANT, VARIANTS
from .settings import AIHF_DEFAULT_MODEL, AIHF_ENGINE, AIHF_PRIVATE_DIR, ANALYST_KEYS, DB_PATH, FRONTEND_DIST, MODELS, PRICING, PROVIDERS, RUNS_DIR, VT_ENGINE, currency_of, default_trade_date, engine_build, engine_version
from .store import TERMINAL_STATUSES, Store
from .tushare_symbols import A_SHARE_SUFFIXES
from .tushare_vendor import install_tushare_vendor

store = Store(DB_PATH)
bus = EventBus(store)
manager: RunManager | None = None
backtests: BacktestManager | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global manager, backtests
    load_keys()
    # The engine routes a call by method and vendor key, so the Tushare vendor must be
    # registered before any run starts: a run that asks for it without it is refused.
    install_tushare_vendor()
    bus.loop = asyncio.get_running_loop()
    store.mark_interrupted()
    store.pause_interrupted_backtests()
    manager = RunManager(store, bus)
    backtests = BacktestManager(store, manager)
    threading.Thread(target=aihf.describe, name="aihf-describe", daemon=True).start()  # warm the cache for /api/meta
    yield
    manager.pool.shutdown(wait=False, cancel_futures=True)


app = FastAPI(title="Desk", version=__version__, lifespan=lifespan)


class RunRequest(BaseModel):
    tickers: list[str] = Field(min_length=1, max_length=30)
    trade_date: str = Field(default_factory=default_trade_date, pattern=r"^\d{4}-\d{2}-\d{2}$")
    analysts: list[str] = Field(default_factory=lambda: list(ANALYST_KEYS), min_length=1)
    depth: int = Field(default=1, ge=1, le=5)
    deep_model: str = "deepseek-v4-pro"
    quick_model: str = "deepseek-v4-flash"
    provider: str = "deepseek"
    # AI Hedge Fund runs: engine="ai_hedge_fund", then a library strategy or a custom set of analysts, and one model.
    engine: str = "tradingagents"
    strategy: str | None = None
    aihf_analysts: list[str] | None = None
    aihf_model: str = AIHF_DEFAULT_MODEL
    # financial-datasets is AI Hedge Fund's own data; yahoo is Glassbench's free adapter (Yahoo Finance + SEC EDGAR).
    aihf_data: Literal["financial-datasets", "yahoo"] = "financial-datasets"
    # Vibe-Trading runs: engine="vibe_trading", its investment committee (default) or one research agent.
    vt_mode: Literal["committee", "single"] = "committee"
    # The framework variant this run uses ("" is the stock framework). A run with no variant of its own
    # on an A-share ticker takes the Tushare path; see _run_variant.
    variant: str = ""

    @field_validator("tickers")
    @classmethod
    def clean_tickers(cls, value: list[str]) -> list[str]:
        cleaned = []
        for t in value:
            t = t.strip().upper()
            if (not t or len(t) > 15 or not all(c.isalnum() or c in ".-^=/" for c in t)
                    or ".." in t or t[0] in "./"):  # dots and slashes appear in real symbols, never as a path
                raise ValueError(f"Ticker '{t}' is not a valid symbol")
            if t not in cleaned:
                cleaned.append(t)
        return cleaned

    @field_validator("analysts")
    @classmethod
    def known_analysts(cls, value: list[str]) -> list[str]:
        unknown = [a for a in value if a not in ANALYST_KEYS]
        if unknown:
            raise ValueError(f"Unknown analysts: {', '.join(unknown)}")
        return [a for a in ANALYST_KEYS if a in value]


# --- metadata ---------------------------------------------------------------
@app.get("/api/meta")
def meta():
    return {
        "version": __version__,
        "stages": adapter.STAGES,
        "agents": [{k: a[k] for k in ("id", "label", "name", "stage", "role", "reads")} | {"analyst_key": a.get("analyst_key")} for a in adapter.AGENTS],
        "analysts": list(ANALYST_KEYS),
        "models": MODELS,
        "providers": [{"id": pid, "label": p["label"], "key": p["key"], "present": bool(os.environ.get(p["key"])) if p["key"] else True,
                       "quick": p["quick"], "deep": p["deep"],
                       # The currency this provider bills in, so the browser never has to guess it.
                       "currency": currency_of(p["quick"] + p["deep"], pid)} for pid, p in PROVIDERS.items()],
        "pricing": {m: {"input": p["in"], "output": p["out"], "currency": p["currency"],
                        **({"cache_read": p["cache_read"]} if "cache_read" in p else {})}
                    for m, p in PRICING.items()},
        "default_trade_date": default_trade_date(),
        "engine_version": engine_version(),
        "engine_builds": {v: engine_build(v) for v in {engine_version(), *store.engine_versions()}},
        "variants": VARIANTS,
        "keys": key_status(),
        "engines": {AIHF_ENGINE: aihf.meta_for_ui(), VT_ENGINE: vibe.meta_for_ui()},
    }


@app.get("/api/frameworks")
def list_frameworks():
    counts: dict[str, int] = {}
    for run in store.list_runs(100_000):
        key = "tradingagents" if (run.get("engine") or "tradingagents") == "tradingagents" else run["engine"]
        counts[key] = counts.get(key, 0) + 1
    return {"frameworks": framework_sheets(counts)}


# --- runs -------------------------------------------------------------------
# An A-share ticker ends in .SH (Shanghai), .SZ (Shenzhen) or .SS (Yahoo's spelling of Shanghai).
# A run on one with no variant of its own takes the Tushare path: its prices, statements,
# indicators and reports come from the vendor that serves A-share data. The .SS spelling is routed
# the same way as .SH, because the two name the same instrument: serving one of them from Yahoo
# and the other from Tushare would hand the analyst two different sets of numbers for one company.
# The suffixes themselves live with the symbol rules (deskapp/tushare_symbols.py).


def _is_a_share(ticker: str) -> bool:
    """Whether a ticker names an A-share listing."""
    return ticker.upper().endswith(A_SHARE_SUFFIXES)


def _run_variant(ticker: str, requested: str) -> str:
    """The variant one run uses: the one the caller named, or the A-share path for an A-share ticker."""
    if requested:
        return requested
    return TUSHARE_VARIANT if _is_a_share(ticker) else ""


def _backtest_variant(tickers: list[str], requested: str) -> str:
    """The variant a backtest uses: the one the caller named, or the A-share path.

    A backtest runs every ticker through one variant, so the A-share path can
    only be applied when every ticker is an A-share. A backtest that mixes an
    A-share with another market is refused rather than quietly served: one
    vendor cannot serve both, and the stock framework's answer for an A-share
    is a different vintage of the same company.
    """
    if requested:
        return requested
    a_shares = [ticker for ticker in tickers if _is_a_share(ticker)]
    if not a_shares:
        return ""
    if len(a_shares) < len(tickers):
        raise HTTPException(
            400,
            "A backtest runs every ticker through one vendor, so it cannot mix an A-share "
            f"({', '.join(a_shares)}) with another market: split the A-share tickers into "
            "their own backtest, or name a variant for all of them.",
        )
    return TUSHARE_VARIANT


@app.post("/api/runs")
def create_runs(req: RunRequest):
    if req.variant not in VARIANTS:
        raise HTTPException(400, f"Unknown variant '{req.variant}'")
    if req.engine == AIHF_ENGINE:
        return _create_aihf_runs(req)
    if req.engine == VT_ENGINE:
        return _create_vibe_runs(req)
    if req.engine != "tradingagents":
        raise HTTPException(400, f"Unknown framework {req.engine!r}. Choose tradingagents, {AIHF_ENGINE} or {VT_ENGINE}.")
    provider = PROVIDERS.get(req.provider)
    if provider is None:
        raise HTTPException(400, f"Unknown provider {req.provider!r}. Choose one of: {', '.join(PROVIDERS)}.")
    if provider["key"] and not os.environ.get(provider["key"]):
        raise HTTPException(400, f"{provider['key']} is missing. Put it in .env at the repository root, then restart Glassbench.")
    if not req.deep_model.strip() or not req.quick_model.strip():
        raise HTTPException(400, "Both model ids are required: the quick model reads and debates, the deep model decides.")
    ids = [manager.submit(t, req.trade_date, req.analysts, req.depth, req.deep_model.strip(), req.quick_model.strip(),
                          provider=req.provider, variant=_run_variant(t, req.variant))
           for t in req.tickers]
    return {"run_ids": ids}


def _create_vibe_runs(req: RunRequest) -> dict:
    if not vibe.installed():
        raise HTTPException(400, "Vibe-Trading is not installed: clone it next to Glassbench (./Vibe-Trading) with its own .venv, "
                                 "or point GLASSBENCH_VT_DIR at the clone, then restart Glassbench.")
    key = vibe.PROVIDERS.get(req.provider, "unsupported")
    if key == "unsupported":
        raise HTTPException(400, f"Vibe-Trading runs on {', '.join(vibe.PROVIDERS)} for now, not {req.provider!r}.")
    if key and not os.environ.get(key):
        raise HTTPException(400, f"{key} is missing. Put it in .env at the repository root, then restart Glassbench.")
    if not req.quick_model.strip():
        raise HTTPException(400, "A model id is required: Vibe-Trading runs one agent on one model.")
    try:
        ids = [manager.submit_vibe(t, req.trade_date, req.quick_model.strip(), provider=req.provider, mode=req.vt_mode)
               for t in req.tickers]
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"run_ids": ids}


class VibeImport(BaseModel):
    kind: Literal["session", "swarm"]
    id: str = Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9_.\-]+$")


@app.get("/api/vibe-trading/sessions")
def vibe_sessions():
    """Sessions and swarm runs found in Vibe-Trading's own home folder, and which are already imported."""
    return vibe_import.list_sessions(store)


@app.post("/api/vibe-trading/import")
def vibe_import_one(req: VibeImport):
    try:
        run_id = (vibe_import.import_session if req.kind == "session" else vibe_import.import_swarm)(manager, req.id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"run_id": run_id}


def _create_aihf_runs(req: RunRequest) -> dict:
    info = aihf.describe()
    if not info.get("installed"):
        raise HTTPException(400, f"AI Hedge Fund is not available: {info.get('error')}")
    if req.aihf_data == "financial-datasets" and not os.environ.get("FINANCIAL_DATASETS_API_KEY"):
        raise HTTPException(400, "FINANCIAL_DATASETS_API_KEY is missing. AI Hedge Fund reads all its data from financialdatasets.ai "
                                 "(the key is free, the data needs prepaid credits, about 2 cents a request): put it in .env at the repository root, "
                                 "then restart Glassbench. Or pick the free Yahoo Finance data.")
    model = req.aihf_model.strip()
    key = aihf.model_key(model)
    if key and not os.environ.get(key):
        raise HTTPException(400, f"{key} is missing for model {model}. Put it in .env at the repository root, then restart Glassbench.")
    try:
        ids = [manager.submit_aihf(t, req.trade_date, req.strategy, req.aihf_analysts, model, data_source=req.aihf_data)
               for t in req.tickers]
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"run_ids": ids}


def _run_currency(run: dict) -> str:
    """The currency a run's models are billed in.

    The price table decides: a run on a renminbi model cost renminbi. The
    provider is only the fallback for a model that is not priced.
    """
    return currency_of([run.get("deep_model") or "", run.get("quick_model") or ""], run.get("provider") or "")


@app.get("/api/runs")
def list_runs(limit: int = 200):
    runs = store.list_runs(limit)
    for run in runs:
        run["currency"] = _run_currency(run)
        if run["status"] in ("running", "queued"):
            order, state = store.agent_progress(run["id"])
            run["progress"] = {"order": order, "state": state}
    return {"runs": runs}


EXPORT_COLUMNS = [
    "id", "ticker", "trade_date", "status", "purpose", "backtest_id", "memory", "variant", "data_source", "models_served", "engine", "engine_version", "engine_adjusted", "provider", "rating", "research_recommendation", "trader_action", "entry_price",
    "stop_loss", "price_target", "time_horizon", "analysts", "debate_rounds", "quick_model", "deep_model",
    "started_at", "duration_s", "llm_calls", "tool_calls", "tokens_in", "tokens_out", "currency", "cost_usd_est", "cost_cny_est", "flags", "error",
]


def _export_row(run: dict) -> dict:
    d = run.get("decision") or {}
    research, trader, pm = d.get("research") or {}, d.get("trader") or {}, d.get("portfolio") or {}
    started = run.get("started_at")
    return {
        "id": run["id"], "ticker": run["ticker"], "trade_date": run["trade_date"], "status": run["status"],
        "purpose": run.get("purpose") or "live", "backtest_id": run.get("backtest_id") or "", "memory": run.get("memory") or "shared",
        "variant": run.get("variant") or "", "data_source": run.get("data_source") or "", "models_served": " ".join(run.get("models_served") or []),
        "engine": run.get("engine") or "", "engine_version": run.get("engine_version") or "", "engine_adjusted": engine_build(run.get("engine_version") or "")["adjusted"], "provider": run.get("provider") or "",
        "rating": run.get("rating") or "", "research_recommendation": research.get("recommendation") or "",
        "trader_action": trader.get("action") or "", "entry_price": trader.get("entry_price") or "",
        "stop_loss": trader.get("stop_loss") or "", "price_target": pm.get("price_target") or "",
        "time_horizon": pm.get("time_horizon") or "", "analysts": " ".join(run.get("analysts") or []),
        "debate_rounds": run["depth"], "quick_model": run["quick_model"], "deep_model": run["deep_model"],
        "started_at": datetime.fromtimestamp(started).isoformat(timespec="seconds") if started else "",
        "duration_s": round(run["finished_at"] - started) if started and run.get("finished_at") else "",
        "llm_calls": run["llm_calls"], "tool_calls": run["tool_calls"], "tokens_in": run["tokens_in"],
        "tokens_out": run["tokens_out"],
        # Both amounts, and the currency the run was billed in: the two are never one number.
        "currency": _run_currency(run),
        "cost_usd_est": round(run["cost_usd"] or 0, 6), "cost_cny_est": round(run.get("cost_cny") or 0, 6), "flags": run["flags"],
        "error": run.get("error") or "",
    }


@app.get("/api/search")
def search_logs(q: str, limit: int = 300):
    """Full-text search inside run logs. One entry per run with up to 3 snippets."""
    hits = store.search(q, limit)
    by_run: dict[str, dict] = {}
    for h in hits:
        entry = by_run.setdefault(h["run_id"], {"run_id": h["run_id"], "hits": 0, "snippets": []})
        entry["hits"] += 1
        if len(entry["snippets"]) < 3:
            entry["snippets"].append({"agent": h["agent"], "type": h["type"], "seq": h["seq"], "snippet": h["snippet"]})
    return {"query": q, "runs": list(by_run.values()), "total_hits": len(hits)}


@app.get("/api/runs.csv")
def export_runs():
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=EXPORT_COLUMNS)
    writer.writeheader()
    for run in store.list_runs(100_000):
        writer.writerow(_export_row(run))
    name = f"desk_runs_{datetime.now():%Y%m%d_%H%M}.csv"
    return StreamingResponse(iter([buffer.getvalue()]), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/api/runs/{run_id}")
def get_run(run_id: str):
    run = store.get_run(run_id)
    if run is None:
        raise HTTPException(404, "Run not found")
    run["currency"] = _run_currency(run)
    return run


@app.post("/api/runs/{run_id}/cancel")
def cancel_run(run_id: str):
    run = store.get_run(run_id)
    if run is None:
        raise HTTPException(404, "Run not found")
    if run["status"] in TERMINAL_STATUSES:
        raise HTTPException(409, f"Run already {run['status']}")
    manager.cancel(run_id)
    return {"cancelling": True, "note": "Stops after the current agent step finishes"}


@app.get("/api/runs/{run_id}/events")
async def run_events(run_id: str, request: Request, after: int = 0):
    run = store.get_run(run_id)
    if run is None:
        raise HTTPException(404, "Run not found")
    last_event_id = request.headers.get("last-event-id")
    if last_event_id and last_event_id.isdigit():
        after = max(after, int(last_event_id))

    async def stream():
        queue = bus.subscribe(run_id)
        last = after
        try:
            for event in store.events_since(run_id, after):
                last = event["seq"]
                yield _sse(event)
            current = store.get_run(run_id)
            if current and current["status"] in TERMINAL_STATUSES:
                yield "event: end\ndata: {}\n\n"
                return
            while True:
                if await request.is_disconnected():
                    return
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                if event["seq"] <= last:
                    continue
                last = event["seq"]
                yield _sse(event)
                if event["type"] in TERMINAL_EVENTS:
                    yield "event: end\ndata: {}\n\n"
                    return
        finally:
            bus.unsubscribe(run_id, queue)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _sse(event: dict) -> str:
    return f"id: {event['seq']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"


# --- backtests ----------------------------------------------------------------
class BacktestRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    tickers: list[str] = Field(min_length=1, max_length=30)
    start: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    end: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    sample: int | None = Field(default=None, ge=1, le=520, description="Spread this many dates evenly over the weekly grid (pilot)")
    analysts: list[str] = Field(default_factory=lambda: ["market", "fundamentals"], min_length=1)
    depth: int = Field(default=1, ge=1, le=5)
    deep_model: str = "deepseek-v4-pro"
    quick_model: str = "deepseek-v4-flash"
    budget_usd: float | None = Field(default=None, gt=0, le=200)
    budget_cny: float | None = Field(default=None, gt=0)
    variant: str = ""
    provider: str = "deepseek"

    _tickers = field_validator("tickers")(RunRequest.clean_tickers.__func__)
    _analysts = field_validator("analysts")(RunRequest.known_analysts.__func__)


def _check_a_budget(req: BacktestRequest) -> None:
    """The budget has to be in the currency this backtest will be billed in.

    A budget in the other currency is not a budget: nothing is ever spent in
    it, so the cap could never be reached and the backtest would run on
    without a ceiling. The message names the currency, so the caller knows
    which field to fill.
    """
    currency = currency_of([req.deep_model, req.quick_model], req.provider)
    field = BUDGET_COLUMNS.get(currency)
    if field is None:
        raise HTTPException(400, f"This backtest will be billed in {currency}, and there is no budget field for {currency}.")
    if getattr(req, field) is None:
        raise HTTPException(400, f"This backtest will be billed in {currency}: give {field}.")


@app.post("/api/backtests")
def create_backtest(req: BacktestRequest):
    if req.end <= req.start:
        raise HTTPException(400, "End date must be after start date")
    if req.variant not in VARIANTS:
        raise HTTPException(400, f"Unknown variant '{req.variant}'")
    # A backtest on an A-share ticker takes the Tushare path, as a New run does:
    # the same ticker must not behave differently in the two entry points. The
    # variant is settled before the trading calendar is fetched, so a refused
    # backtest costs no request.
    variant = _backtest_variant(req.tickers, req.variant)
    provider = PROVIDERS.get(req.provider)
    if provider is None:
        raise HTTPException(400, f"Unknown provider '{req.provider}'. Choose one of: {', '.join(PROVIDERS)}.")
    # The budget is checked before the calendar is fetched: a request that is
    # refused costs no request to the vendor.
    _check_a_budget(req)
    # The key is checked when the batch's runs are submitted, not here: a backtest
    # is created before it is started, and the run manager is where a missing key
    # belongs.
    try:
        # An A-share backtest is gridded on the Chinese trading calendar: a date
        # the market was closed has no prices, and the run for it would fail.
        grid = weekly_dates(req.start, req.end, a_share=variant == TUSHARE_VARIANT)
    except VendorError as exc:
        # The vendor could not answer: the calendar is what the grid is made of,
        # so the backtest cannot start. Say so, with the vendor's own reason.
        # A vendor error is also a ValueError, so it is caught first: a missing
        # token is not a bad request.
        raise HTTPException(502, f"The trading calendar could not be fetched: {exc}")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    dates = sample_evenly(grid, req.sample) if req.sample else grid
    return backtests.create(req.name, req.tickers, dates, req.analysts, req.depth, req.deep_model, req.quick_model,
                            req.budget_usd, grid={"frequency": "weekly", "start": req.start, "end": req.end,
                                                  "grid_size": len(grid), "sample": req.sample}, variant=variant,
                            provider=req.provider, budget_cny=req.budget_cny)


@app.post("/api/backtests/preview")
def preview_backtest(req: BacktestRequest):
    """What this backtest would run: how many dates, how many runs, what it would cost.

    Nothing is created and no run is started: the preview only counts, so a
    budget can be set before anything is spent. The budget is fixed when the
    backtest is created and cannot be changed afterwards, so it has to be right
    the first time.

    No budget is asked for: the preview is what the budget is chosen from, so
    demanding one here would be a circle.
    """
    if req.end <= req.start:
        raise HTTPException(400, "End date must be after start date")
    if req.variant not in VARIANTS:
        raise HTTPException(400, f"Unknown variant '{req.variant}'")
    variant = _backtest_variant(req.tickers, req.variant)
    try:
        grid = weekly_dates(req.start, req.end, a_share=variant == TUSHARE_VARIANT)
    except VendorError as exc:
        # A vendor error is also a ValueError, so it is caught first: a missing
        # token is not a bad request.
        raise HTTPException(502, f"The trading calendar could not be fetched: {exc}")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    dates = sample_evenly(grid, req.sample) if req.sample else grid
    currency = currency_of([req.deep_model, req.quick_model], req.provider)
    models = [req.deep_model, req.quick_model]
    per_run_usd = backtests.estimate_per_run(req.analysts, req.depth, "USD", models)
    per_run_cny = backtests.estimate_per_run(req.analysts, req.depth, "CNY", models)
    runs = len(dates) * len(req.tickers)
    return {"grid_size": len(grid), "dates": len(dates), "runs": runs, "currency": currency,
            "estimate_per_run_usd": per_run_usd, "estimate_total_usd": per_run_usd * runs
            if per_run_usd is not None else None,
            "estimate_per_run_cny": per_run_cny, "estimate_total_cny": per_run_cny * runs
            if per_run_cny is not None else None}


@app.get("/api/backtests")
def list_backtests():
    return {"backtests": [backtests.detail(b["id"]) for b in store.list_backtests()]}


def _backtest_action(bt_id: str, action):
    try:
        return action(bt_id)
    except KeyError:
        raise HTTPException(404, "Backtest not found")
    except BudgetMismatch as exc:
        # The record's budget is in another currency, so it caps nothing.
        raise HTTPException(409, str(exc))


@app.get("/api/backtests/{bt_id}")
def get_backtest(bt_id: str):
    return _backtest_action(bt_id, backtests.detail)


_results_cache: dict[tuple, dict] = {}
SIBLING_KEYS = ("dates", "analysts", "depth", "deep_model", "quick_model", "memory", "engine_version", "provider")


def _sibling_value(cfg: dict, key: str):
    """The value two backtests must agree on to be a variant pair.

    The provider is read with the same fallback as everywhere else: the
    backtests written before the provider was recorded are DeepSeek's, and
    they are paired with the ones that say ``deepseek``.
    """
    if key == "provider":
        return cfg.get("provider") or "deepseek"
    return cfg.get(key)


def _siblings(bt_id: str) -> list[dict]:
    """Backtests on the same stocks, dates, analysts and models that differ only by framework variant."""
    me = store.get_backtest(bt_id)
    if me is None:
        return []
    mine = me["config"]
    out = []
    for bt in store.list_backtests():
        cfg = bt["config"]
        if (sorted(cfg["tickers"]) == sorted(mine["tickers"])
                and all(_sibling_value(cfg, k) == _sibling_value(mine, k) for k in SIBLING_KEYS)):
            detail = backtests.detail(bt["id"])
            out.append({"id": bt["id"], "name": bt["name"], "variant": cfg.get("variant", ""), "status": bt["status"],
                        "finished": detail["counts"]["finished"], "total": len(detail["items"]), "spent_usd": detail["spent_usd"],
                        "spent_cny": detail["spent_cny"], "currency": detail["currency"],
                        "created_at": bt["created_at"]})
    order = {"": 0, "prompt_pre1196": 1, "pit_valuation": 2, "edgar_statements": 3, "edgar_valuation": 4}
    return sorted(out, key=lambda s: (order.get(s["variant"], 9), s["created_at"]))


@app.get("/api/backtests/{bt_id}/compare")
def compare_variants(bt_id: str, cost_bps: float = 10):
    """Headline numbers for every variant of this backtest, per stock and combined."""
    rows = []
    for sib in _siblings(bt_id):
        if sib["finished"] == 0:
            rows.append({**sib, "views": {}})
            continue
        res = backtest_results(sib["id"], cost_bps)
        views = {}
        for view in res["tickers"] + ([res["combined"]] if res["combined"] else []):
            get = {s["key"]: s["metrics"] for s in view["strategies"]}
            ratings = [d["rating"] or d["status"] for d in view.get("decisions") or []]
            if view["ticker"] == "Combined":
                ratings = [d["rating"] or d["status"] for t in res["tickers"] for d in t["decisions"]]
            views[view["ticker"]] = {
                "ratings": {r: ratings.count(r) for r in dict.fromkeys(ratings)},
                "levels": get.get("agents_levels"), "rating_only": get.get("agents_rating"),
                "buy_hold": (get.get("buy_hold") or {}).get("total_return"),
            }
        rows.append({**sib, "views": views})
    return {"backtest_id": bt_id, "cost_bps": cost_bps, "variants": rows}


def _prices_note(variant: str) -> str:
    """What the replay traded on, said per path.

    A Tushare replay runs on the store's raw bars and raw adjustment
    factors, put on one basis -- the as-of basis of that ticker's last
    decision date. Every other replay runs on Yahoo's adjusted series, which
    is on today's factors. The path follows the decisions: the replay of a
    decision made on one path has to use that path's prices.
    """
    if variant == TUSHARE_VARIANT:
        return ("Tushare daily bars and adjustment factors from the local store, on the as-of basis "
                "of that ticker's last decision date")
    return "Yahoo daily, adjusted for splits and dividends (same basis as the engine)"


@app.get("/api/backtests/{bt_id}/results")
def backtest_results(bt_id: str, cost_bps: float = 10):
    """Positions, returns, benchmarks and placebo from the saved decisions. Free: replays stored ratings only."""
    if not 0 <= cost_bps <= 200:
        raise HTTPException(400, "cost_bps must be between 0 and 200")
    detail = _backtest_action(bt_id, backtests.detail)
    runs = store.runs_by_ids([it["run_id"] for it in detail["items"] if it["run_id"]])
    key = (bt_id, cost_bps, sim.date.today().isoformat(), tuple((it["run_id"], it["status"]) for it in detail["items"]))
    if key in _results_cache:
        return {**_results_cache[key], "siblings": _siblings(bt_id)}
    tickers = []
    for ticker in detail["config"]["tickers"]:
        decisions = []
        for it in detail["items"]:
            if it["ticker"] != ticker or it["status"] in ("pending", "queued", "running"):
                continue
            run = runs.get(it["run_id"]) or {}
            trader = ((run.get("decision") or {}).get("trader") or {})
            rating = run.get("rating") if it["status"] == "finished" else None
            decisions.append(sim.Decision(it["date"], rating, it["run_id"], trader.get("entry_price"), trader.get("stop_loss"), it["status"]))
        if not decisions:
            continue
        try:
            tickers.append(sim.run_ticker(ticker, decisions, cost_bps,
                                        variant=detail["config"].get("variant", "")))
        except VendorError as exc:
            # The vendor could not answer: the prices are what the replay
            # trades on, so there is nothing to replay. A vendor error is also
            # a ValueError, so it is caught first: a missing token is not a
            # bad request.
            raise HTTPException(502, f"The prices could not be fetched: {exc}")
        except ValueError as exc:
            raise HTTPException(502, str(exc))
    if not tickers:
        raise HTTPException(409, "No finished decisions to replay yet")
    combined = sim.combine(tickers) if len(tickers) > 1 else None
    for t in tickers:
        t.pop("placebo_curves", None)
    # The prices the replay traded on, said per path: an A-share replay runs on
    # the store's raw bars and raw factors, put on one basis; a US replay runs
    # on Yahoo's adjusted series.
    prices = _prices_note(detail["config"].get("variant", ""))
    result = {
        "backtest_id": bt_id, "name": detail["name"], "config": detail["config"], "spent_usd": detail["spent_usd"],
        "spent_cny": detail["spent_cny"], "currency": detail["currency"],
        "tickers": tickers, "combined": combined,
        "assumptions": {"cost_bps": cost_bps, "fill": "next session open", "cash_return": 0.0, "hold_add": sim.HOLD_ADD,
                        "prices": prices,
                        "placebo_sims": sim.PLACEBO_SIMS, "ma": [sim.MA_FAST, sim.MA_SLOW], "risk_free": 0.0},
    }
    if len(_results_cache) >= 12:
        _results_cache.pop(next(iter(_results_cache)))
    _results_cache[key] = result
    return {**result, "siblings": _siblings(bt_id)}


@app.post("/api/backtests/{bt_id}/start")
def start_backtest(bt_id: str):
    """Start a batch. The runs go to the provider the batch names.

    The key checked is that provider's: the check used to be DeepSeek's,
    whatever the batch had been created with, so an account without a
    DeepSeek key could not start any backtest at all.
    """
    bt = store.get_backtest(bt_id)
    if bt is None:
        raise HTTPException(404, f"No backtest {bt_id}")
    provider = PROVIDERS.get((bt.get("config") or {}).get("provider") or "deepseek")
    if provider is None:
        raise HTTPException(400, "The backtest names a provider that does not exist.")
    if provider["key"] and not os.environ.get(provider["key"]):
        raise HTTPException(400, f"{provider['key']} is missing. Put it in .env at the repository root, then restart Glassbench.")
    return _backtest_action(bt_id, backtests.start)


@app.post("/api/backtests/{bt_id}/pause")
def pause_backtest(bt_id: str):
    return _backtest_action(bt_id, backtests.pause)


@app.post("/api/backtests/{bt_id}/cancel")
def cancel_backtest(bt_id: str):
    return _backtest_action(bt_id, backtests.cancel)


# --- settings: broker --------------------------------------------------------
class IbkrConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(default=4002, ge=1, le=65535)
    client_id: int = Field(default=17, ge=0, le=999)


class BrokerSettings(BaseModel):
    broker: str
    ibkr: IbkrConfig | None = None


@app.get("/api/settings")
def get_settings():
    return {**brokers.load_settings(), "brokers": brokers.BROKERS}


@app.put("/api/settings")
def put_settings(body: BrokerSettings):
    try:
        saved = brokers.save_settings(body.broker, body.ibkr.model_dump() if body.ibkr else None)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {**saved, "brokers": brokers.BROKERS}


@app.post("/api/broker/check")
def broker_check(body: BrokerSettings):
    return brokers.check_connection(body.broker, body.ibkr.model_dump() if body.ibkr else None)


# --- files ------------------------------------------------------------------
def _run_dir(run_id: str) -> Path:
    if store.get_run(run_id) is None:
        raise HTTPException(404, "Run not found")
    return RUNS_DIR / run_id


LABELS = {
    "reports/1_analysts/market.md": "Market analyst report",
    "reports/1_analysts/sentiment.md": "Sentiment analyst report",
    "reports/1_analysts/news.md": "News analyst report",
    "reports/1_analysts/fundamentals.md": "Fundamentals analyst report",
    "reports/2_research/bull.md": "Bull argument",
    "reports/2_research/bear.md": "Bear argument",
    "reports/2_research/manager.md": "Research manager plan",
    "reports/3_trading/trader.md": "Trader proposal",
    "reports/4_risk/aggressive.md": "Aggressive argument",
    "reports/4_risk/conservative.md": "Conservative argument",
    "reports/4_risk/neutral.md": "Neutral argument",
    "reports/5_portfolio/decision.md": "Portfolio manager decision",
    "reports/complete_report.md": "Complete report",
    "state.json": "Final state (JSON)",
    "events.jsonl": "Event log (JSONL)",
    "record.json": "Cycle record (JSON)",
    "aihf.log": "AI Hedge Fund log",
}


@app.get("/api/runs/{run_id}/files")
def list_files(run_id: str):
    base = _run_dir(run_id)
    files = []
    if base.exists():
        for path in sorted(base.rglob("*")):
            if path.is_file():
                rel = path.relative_to(base).as_posix()
                group = "tool_outputs" if rel.startswith("tool_outputs/") else "prompts" if rel.startswith("prompts/") else "artifacts"
                files.append({"path": rel, "label": LABELS.get(rel), "bytes": path.stat().st_size, "group": group})
    private = AIHF_PRIVATE_DIR / run_id  # AI Hedge Fund's raw vendor data: shown locally, never published
    if private.exists():
        for path in sorted(private.rglob("*")):
            if path.is_file():
                rel = path.relative_to(private).as_posix()
                group = "tool_outputs" if rel.startswith("tool_outputs/") else "prompts" if rel.startswith("prompts/") else "artifacts"
                files.append({"path": "private/" + rel, "label": None, "bytes": path.stat().st_size, "group": group})
    order = list(LABELS)
    files.sort(key=lambda f: (f["group"] != "artifacts", order.index(f["path"]) if f["path"] in order else len(order), f["path"]))
    return {"files": files}


@app.get("/api/runs/{run_id}/files/{file_path:path}")
def get_file(run_id: str, file_path: str, download: bool = False):
    base = _run_dir(run_id).resolve()
    if file_path.startswith("private/"):
        base, file_path = (AIHF_PRIVATE_DIR / run_id).resolve(), file_path.removeprefix("private/")
    target = (base / file_path).resolve()
    if base not in target.parents or not target.is_file():
        raise HTTPException(404, "File not found")
    media = "text/plain; charset=utf-8" if target.suffix in (".md", ".txt", ".jsonl", ".log") else None
    return FileResponse(target, media_type=media, filename=target.name if download else None,
                        content_disposition_type="attachment" if download else "inline")


@app.get("/api/runs/{run_id}/bundle.zip")
def bundle(run_id: str):
    base = _run_dir(run_id)
    run = store.get_run(run_id)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in base.rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(base).as_posix())
        private = AIHF_PRIVATE_DIR / run_id
        if private.exists():
            for path in private.rglob("*"):
                if path.is_file():
                    zf.write(path, "private/" + path.relative_to(private).as_posix())
        zf.writestr("run.json", json.dumps(run, indent=2))
    buffer.seek(0)
    name = f"{run['ticker']}_{run['trade_date']}_{run_id[-4:]}.zip"
    return StreamingResponse(buffer, media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="{name}"'})


# --- frontend -----------------------------------------------------------------
if FRONTEND_DIST.exists():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str):
        base = FRONTEND_DIST.resolve()
        candidate = (base / full_path).resolve()
        if full_path and base in candidate.parents and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(base / "index.html")
else:
    @app.get("/", include_in_schema=False)
    def no_frontend():
        return HTMLResponse("<p>Desk API is running. Build the frontend with <code>npm run build</code> in desk/frontend.</p>")
