"""Command line: `python -m deskapp serve` or `python -m deskapp run NVDA [--date YYYY-MM-DD]`."""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time


def main() -> int:
    parser = argparse.ArgumentParser(prog="deskapp")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="start the Glassbench web app")
    serve.add_argument("--port", type=int, default=None)

    run = sub.add_parser("run", help="run one ticker headless and print events")
    run.add_argument("ticker")
    run.add_argument("--date", default=None)
    run.add_argument("--analysts", default="market,social,news,fundamentals")
    run.add_argument("--depth", type=int, default=1)
    run.add_argument("--provider", default="deepseek", help="the provider that serves the models")
    run.add_argument("--deep-model", default="deepseek-v4-pro", help="the model the two managers call")
    run.add_argument("--quick-model", default="deepseek-v4-flash", help="the model that reads and debates")

    args = parser.parse_args()
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8")

    if args.command == "serve":
        import uvicorn

        from .settings import HOST, PORT

        port = args.port or PORT
        print(f"Glassbench running at http://{HOST}:{port}  (Ctrl+C to stop)")
        uvicorn.run("deskapp.api:app", host=HOST, port=port, log_level="warning")
        return 0

    from .events import EventBus
    from .keys import load_keys
    from .runner import RunManager
    from .settings import ANALYST_KEYS, DB_PATH, PROVIDERS, default_trade_date
    from .store import Store
    from .tushare_symbols import is_a_share
    from .variants import TUSHARE_VARIANT

    # The command line is a way into the desk, so it makes the same choices
    # the web app makes: an unknown provider or analyst is refused here, before
    # anything is queued.
    provider = PROVIDERS.get(args.provider)
    if provider is None:
        print(f"Unknown provider {args.provider!r}. Choose one of: {', '.join(PROVIDERS)}.",
              file=sys.stderr)
        return 2
    analysts = [name.strip() for name in args.analysts.split(",") if name.strip()]
    unknown = [name for name in analysts if name not in ANALYST_KEYS]
    if not analysts or unknown:
        print(f"Unknown analyst(s): {', '.join(unknown) or '(none given)'}. "
              f"Choose from: {', '.join(ANALYST_KEYS)}.", file=sys.stderr)
        return 2

    load_keys()
    # The key is checked when the run is submitted on the web, and it is
    # checked here: a provider whose key is not loaded would fail inside the
    # engine, long after the run was queued.
    if provider["key"] and not os.environ.get(provider["key"]):
        print(f"{provider['key']} is missing. Put it in .env at the repository root, "
              f"then restart Glassbench.", file=sys.stderr)
        return 2

    # The memory settlement is the engine's own: it reads the closes of the
    # instrument and of the benchmark. It is installed for every run, because
    # a run settles the pending entries of every ticker in the shared log, and
    # an A-share decision in there has to be settled on A-share prices.
    from .tushare_settlement import install_settlement_substitution

    install_settlement_substitution()

    # An A-share ticker takes the Tushare path, as it does on the web app: the
    # engine's US path would read a price table rewritten by today's
    # dividends, which is the one thing the local store exists to prevent.
    variant = TUSHARE_VARIANT if is_a_share(args.ticker) else ""
    if variant:
        from .tushare_vendor import install_tushare_vendor

        # The web app installs the vendor in its lifespan; the command line has
        # to do it itself.
        install_tushare_vendor()

    store = Store(DB_PATH)
    bus = EventBus(store)
    manager = RunManager(store, bus, workers=1)
    run_id = manager.submit(args.ticker, args.date or default_trade_date(), analysts, args.depth,
                            args.deep_model, args.quick_model, provider=args.provider, variant=variant)
    print(f"run {run_id}")
    seen = 0
    done = threading.Event()
    while not done.is_set():
        for event in store.events_since(run_id, seen):
            seen = event["seq"]
            if event["type"] != "llm.delta":
                p = event["payload"]
                detail = p.get("tool") or p.get("model") or p.get("label") or p.get("rating") or p.get("error") or ""
                print(f"{time.strftime('%H:%M:%S', time.localtime(event['ts']))} {event['type']:<20} {event['agent'] or '':<18} {detail}")
            if event["type"] in ("run.finished", "run.failed", "run.cancelled"):
                done.set()
        time.sleep(0.5)
    manager.pool.shutdown(wait=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
