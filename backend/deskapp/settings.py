"""Paths, model choices, pricing and the engine config Desk hands to TradingAgents."""

from __future__ import annotations

import copy
import os
from datetime import date
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
DESK_DIR = BACKEND_DIR.parent          # the repository root
REPO_DIR = DESK_DIR


def _first_existing(*candidates: Path) -> Path:
    for c in candidates:
        if c.exists():
            return c
    return candidates[0]


# The TradingAgents engine: GLASSBENCH_ENGINE_DIR, else ./TradingAgents inside the repo, else a sibling clone.
ENGINE_DIR = Path(os.environ["GLASSBENCH_ENGINE_DIR"]).resolve() if os.environ.get("GLASSBENCH_ENGINE_DIR") else _first_existing(REPO_DIR / "TradingAgents", REPO_DIR.parent / "TradingAgents")
WORKSPACE_DIR = ENGINE_DIR.parent

DATA_DIR = DESK_DIR / "data"
RUNS_DIR = DATA_DIR / "runs"
BACKTESTS_DIR = DATA_DIR / "backtests"
DB_PATH = DATA_DIR / "desk.db"
FRONTEND_DIST = DESK_DIR / "frontend" / "dist"

# Keys: GLASSBENCH_ENV, else .env in the repository root. Only the allowlist below is read; values never reach the browser.
KEYS_FILE = Path(os.environ["GLASSBENCH_ENV"]).resolve() if os.environ.get("GLASSBENCH_ENV") else REPO_DIR / ".env"
# LLM providers the engine supports (tradingagents.llm_clients), the env var that holds each key (None = no key)
# and suggested model ids. Any model id can be typed in the New run dialog; these are only the suggestions.
PROVIDERS = {
    "deepseek":   {"label": "DeepSeek",       "key": "DEEPSEEK_API_KEY",   "quick": ["deepseek-v4-flash"], "deep": ["deepseek-v4-pro"]},
    "openai":     {"label": "OpenAI",         "key": "OPENAI_API_KEY",     "quick": [], "deep": []},
    "anthropic":  {"label": "Anthropic",      "key": "ANTHROPIC_API_KEY",  "quick": [], "deep": []},
    "google":     {"label": "Google",         "key": "GOOGLE_API_KEY",     "quick": [], "deep": []},
    "xai":        {"label": "xAI",            "key": "XAI_API_KEY",        "quick": [], "deep": []},
    "qwen":       {"label": "Qwen",           "key": "DASHSCOPE_API_KEY",  "quick": [], "deep": []},
    "glm":        {"label": "GLM",            "key": "ZHIPU_API_KEY",      "quick": [], "deep": []},
    "minimax":    {"label": "MiniMax",        "key": "MINIMAX_API_KEY",    "quick": ["MiniMax-M2.7-highspeed", "MiniMax-M3", "MiniMax-M2.5-highspeed"], "deep": ["MiniMax-M2.7", "MiniMax-M3", "MiniMax-M2.5"]},
    "minimax-cn": {"label": "MiniMax (CN)",   "key": "MINIMAX_CN_API_KEY", "quick": ["MiniMax-M3.1-Flash"], "deep": ["MiniMax-M4"]},
    "mistral":    {"label": "Mistral",        "key": "MISTRAL_API_KEY",    "quick": [], "deep": []},
    "kimi":       {"label": "Kimi",           "key": "MOONSHOT_API_KEY",   "quick": [], "deep": []},
    "groq":       {"label": "Groq",           "key": "GROQ_API_KEY",       "quick": [], "deep": []},
    "openrouter": {"label": "OpenRouter",     "key": "OPENROUTER_API_KEY", "quick": [], "deep": []},
    "ollama":     {"label": "Ollama (local)", "key": None,                 "quick": [], "deep": []},
}
KEY_ALLOWLIST = ("DEEPSEEK_API_KEY", "FRED_API_KEY", "ALPACA_API_KEY", "ALPACA_SECRET_KEY", "SEC_EDGAR_EMAIL", "OLLAMA_BASE_URL",
                 "FINANCIAL_DATASETS_API_KEY", "TYPESAFE_API_KEY", "TUSHARE_TOKEN") + tuple(
    p["key"] for p in PROVIDERS.values() if p["key"] and p["key"] != "DEEPSEEK_API_KEY")

# Engine cache and the decision memory log (shared with a CLI install of TradingAgents if you point both here).
ENGINE_STATE_DIR = Path(os.environ["GLASSBENCH_STATE_DIR"]).resolve() if os.environ.get("GLASSBENCH_STATE_DIR") else REPO_DIR / "state"

HOST = "127.0.0.1"
PORT = 8765
MAX_CONCURRENT_RUNS = 2

MODELS = {
    "quick": ["deepseek-v4-flash", "deepseek-v4-pro"],
    "deep": ["deepseek-v4-pro", "deepseek-v4-flash"],
}

# Price per 1M tokens, with the currency the provider bills in. The cache-read
# price is what a cached input token costs; a model without one bills the cached
# part at the input price. Estimates: edit here when a provider changes prices.
PRICING = {
    "deepseek-v4-flash": {"in": 0.14, "out": 0.28, "currency": "USD"},
    "deepseek-v4-pro": {"in": 0.435, "out": 0.87, "currency": "USD"},
    "deepseek-flash": {"in": 0.14, "out": 0.28, "currency": "USD"},  # the id AI Hedge Fund sends, and the name DeepSeek serves for v4 flash
    "jev-1.13.0": {"in": 0.042, "out": 0.0, "currency": "USD"},  # TypeSafe bills input tokens only
    "MiniMax-M4": {"in": 5.00, "out": 20.00, "cache_read": 0.30, "currency": "CNY"},
    "MiniMax-M3.1-Flash": {"in": 1.00, "out": 4.00, "cache_read": 0.10, "currency": "CNY"},
}

ANALYST_KEYS = ("market", "social", "news", "fundamentals")


def currency_of(models: list[str], provider: str = "") -> str:
    """The currency a provider bills in, read from the price of its models.

    The price table is the source of truth: it says what a model costs and in
    which currency, so a new provider only has to be priced there.
    """
    for model in models:
        price = PRICING.get(model)
        if price:
            return str(price["currency"])
    return "CNY" if str(provider or "").lower() == "minimax-cn" else "USD"


def estimate_cost(model: str, tokens_in: int, tokens_out: int, cached: int = 0) -> tuple[float, str] | None:
    """What a call cost, and in which currency.

    ``cached`` is the part of ``tokens_in`` that came from the provider's
    cache. MiniMax counts the cached tokens inside the prompt tokens (measured
    2026-12-04: 204 including 128 cached), so they are taken out of the
    input before the input is priced, and priced at the cache-read price.
    """
    price = PRICING.get(model)
    if price is None:
        return None
    cached = max(0, min(int(cached or 0), int(tokens_in or 0)))
    billable_in = int(tokens_in or 0) - cached
    cache_price = price.get("cache_read", price["in"])
    amount = (billable_in * price["in"] + cached * cache_price + int(tokens_out or 0) * price["out"]) / 1_000_000
    return amount, price["currency"]


_ENGINE_VERSION: str | None = None


def engine_version() -> str:
    """Package version plus the clone's commit, e.g. 0.4.0+be952b8, so two runs on different commits never share a label."""
    global _ENGINE_VERSION
    if _ENGINE_VERSION is None:
        import subprocess

        try:
            from importlib.metadata import version

            pkg = version("tradingagents")
        except Exception:
            pkg = "unknown"
        sha = ""
        try:
            sha = subprocess.run(["git", "-C", str(ENGINE_DIR), "rev-parse", "--short", "HEAD"],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        _ENGINE_VERSION = f"{pkg}+{sha}" if sha else pkg
    return _ENGINE_VERSION


_ENGINE_BUILDS: dict[str, dict] = {}


def engine_build(version: str) -> dict:
    """Is this engine commit a TradingAgents release, or the release plus Desk's own changes?

    A commit that upstream's main branch contains is the framework as released. Anything else is
    the fork, shown as "adjusted", with the commits that set it apart so a run never passes for stock.
    """
    if version in _ENGINE_BUILDS:
        return _ENGINE_BUILDS[version]
    import subprocess

    sha = version.split("+", 1)[1] if "+" in version else ""
    build = {"version": version.split("+", 1)[0], "commit": sha, "adjusted": False, "changes": []}
    if sha:
        repo = ["git", "-C", str(ENGINE_DIR)]
        try:
            inside = subprocess.run(repo + ["merge-base", "--is-ancestor", sha, "upstream/main"], capture_output=True, timeout=5)
            if inside.returncode == 1:
                log = subprocess.run(repo + ["log", "--format=%s", f"upstream/main..{sha}"], capture_output=True, text=True, timeout=5)
                build["adjusted"] = True
                build["changes"] = [line for line in log.stdout.splitlines() if line.strip()]
        except (OSError, subprocess.SubprocessError):
            pass  # no git or no upstream remote: nothing can be claimed, so the release label stays
    _ENGINE_BUILDS[version] = build
    return build


def default_trade_date() -> str:
    # Today: Yahoo only returns recent articles, so a past date runs with an empty news feed.
    return date.today().isoformat()


def engine_config(depth: int, deep_model: str, quick_model: str, memory_log_path: Path | None = None, variant: str = "",
                  provider: str = "deepseek") -> dict:
    from tradingagents.default_config import DEFAULT_CONFIG

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg.update(
        llm_provider=provider,
        deep_think_llm=deep_model,
        quick_think_llm=quick_model,
        backend_url=None,
        # MiniMax's reasoning models spend much of the budget on thinking and the
        # budget is shared with the answer. Measured: at 8192 the market analyst's
        # report came back at 523 characters, and at 32768 the same run with the
        # same models produced 22022 — the budget, not the vendor, was cutting the
        # answer short. The other providers write their answer directly.
        max_tokens=32768 if provider in ("minimax", "minimax-cn") else 8192,
        llm_max_retries=4,
        max_debate_rounds=depth,
        max_risk_discuss_rounds=depth,
        # The agents write their prose in this language; the machine-read lines the
        # format asks for ("**Rating**:", "FINAL TRANSACTION PROPOSAL:") stay in
        # English, because the rating extractor only matches those labels.
        output_language="Chinese",
        checkpoint_enabled=False,
        results_dir=str(DATA_DIR / "engine_logs"),
        data_cache_dir=str(ENGINE_STATE_DIR / "cache"),
        memory_log_path=str(memory_log_path or ENGINE_STATE_DIR / "trading_memory.md"),
    )
    if variant in ("pit_valuation", "edgar_statements", "edgar_valuation"):
        # Statements as they were filed (upstream's sec_edgar vendor, v0.5.0+), Yahoo as the fallback for non-US filers.
        tools = dict(cfg.get("tool_vendors") or {})
        for tool in ("get_balance_sheet", "get_income_statement", "get_cashflow"):
            tools[tool] = "sec_edgar,yfinance"
        if variant == "edgar_valuation":
            # Valuation as of the run date, served by the engine itself (fork branch desk/edgar-valuation).
            tools["get_fundamentals"] = "sec_edgar,yfinance"
        cfg["tool_vendors"] = tools
    if variant == "tushare_cn":
        # The A-share path: prices, indicators, statements, fundamentals and news all come from Tushare.
        from .tushare_vendor import TUSHARE_METHODS
        cfg["tool_vendors"] = {m: "tushare" for m in TUSHARE_METHODS}
    return cfg


# ---------------------------------------------------------------------------
# AI Hedge Fund (virattt/ai-hedge-fund): its own clone and virtual environment, driven as a subprocess,
# because it pins other LangChain versions than TradingAgents.
AIHF_ENGINE = "ai_hedge_fund"
# The clone: GLASSBENCH_AIHF_DIR, else ./ai-hedge-fund inside the repo, else a sibling clone (same rule as the engine).
AIHF_DIR = Path(os.environ["GLASSBENCH_AIHF_DIR"]).resolve() if os.environ.get("GLASSBENCH_AIHF_DIR") else _first_existing(REPO_DIR / "ai-hedge-fund", REPO_DIR.parent / "ai-hedge-fund")
AIHF_PYTHON = AIHF_DIR / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
AIHF_DRIVER = BACKEND_DIR / "drivers" / "aihf_driver.py"
AIHF_DEFAULT_MODEL = "deepseek-flash"
# Financial Datasets bills per request; its responses are cached here and reused, so nothing is fetched twice.
AIHF_DATA_CACHE = DATA_DIR / "aihf_data_cache"
# Raw vendor responses and the prompts that quote them, one folder per run. Never published: the data licence
# allows sharing derived outputs (signals, reasoning, weights), not the underlying data.
AIHF_PRIVATE_DIR = DATA_DIR / "aihf_private"

_AIHF_VERSION: str | None = None


def aihf_version() -> str:
    """Package version plus the clone's commit, e.g. 2.4.0+e4079a6, read from the clone without importing it."""
    global _AIHF_VERSION
    if _AIHF_VERSION is None:
        import re
        import subprocess

        pkg = "unknown"
        try:
            m = re.search(r'^version\s*=\s*"([^"]+)"', (AIHF_DIR / "pyproject.toml").read_text(encoding="utf-8"), re.M)
            pkg = m.group(1) if m else pkg
        except OSError:
            pass
        sha = ""
        try:
            sha = subprocess.run(["git", "-C", str(AIHF_DIR), "rev-parse", "--short", "HEAD"],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        _AIHF_VERSION = f"{pkg}+{sha}" if sha else pkg
    return _AIHF_VERSION


# ---------------------------------------------------------------------------
# Vibe-Trading (HKUDS/Vibe-Trading): its own clone and virtual environment, driven as a subprocess like AI Hedge Fund.
VT_ENGINE = "vibe_trading"
# The clone: GLASSBENCH_VT_DIR, else ./Vibe-Trading inside the repo, else a sibling clone (same rule as the engine).
VT_DIR = Path(os.environ["GLASSBENCH_VT_DIR"]).resolve() if os.environ.get("GLASSBENCH_VT_DIR") else _first_existing(REPO_DIR / "Vibe-Trading", REPO_DIR.parent / "Vibe-Trading")
VT_PYTHON = VT_DIR / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
VT_DRIVER = BACKEND_DIR / "drivers" / "vt_driver.py"
VT_MAX_ITERATIONS = 25   # the agent's ReAct loop; Vibe-Trading's own default is 50

_VT_VERSION: str | None = None


def vt_version() -> str:
    """Package version plus the clone's commit, e.g. 0.1.18+bff6e76, read from the clone without importing it."""
    global _VT_VERSION
    if _VT_VERSION is None:
        import re
        import subprocess

        pkg = "unknown"
        try:
            m = re.search(r'^version\s*=\s*"([^"]+)"', (VT_DIR / "pyproject.toml").read_text(encoding="utf-8"), re.M)
            pkg = m.group(1) if m else pkg
        except OSError:
            pass
        sha = ""
        try:
            sha = subprocess.run(["git", "-C", str(VT_DIR), "rev-parse", "--short", "HEAD"],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        _VT_VERSION = f"{pkg}+{sha}" if sha else pkg
    return _VT_VERSION
