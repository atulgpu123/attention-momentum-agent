"""Command line: python -m amagent <command>"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import List, Optional

from .agent import Agent
from .attention import AttentionStore
from .binance_public import PublicClient
from .broker import FuturesBroker, PaperBroker
from .config import DATA_DIR, load_config
from .notify import build_notifier
from .rescan import roe_pct
from .state import StateStore


def _table(rows: List[dict], cols: List[str]) -> str:
    if not rows:
        return "(nothing to show)"
    widths = {c: max(len(c), *(len(str(r.get(c, ""))) for r in rows)) for c in cols}
    line = "  ".join(c.ljust(widths[c]) for c in cols)
    body = ["  ".join(str(r.get(c, "")).ljust(widths[c]) for c in cols) for r in rows]
    return "\n".join([line, "-" * len(line)] + body)


def _exchange(args: argparse.Namespace, cfg: dict) -> str:
    return (getattr(args, "exchange", None) or cfg.get("exchange", "binance")).lower()


def build(args: argparse.Namespace) -> Agent:
    cfg = load_config(args.config)
    ex = _exchange(args, cfg)
    if ex == "bybit":
        demo = cfg["bybit"]["demo"]
        tag = ("bybit-demo" if demo else "bybit-LIVE") if args.live else "bybit-paper"
        data = DATA_DIR / tag
    else:
        if args.live:
            tag = "testnet" if cfg["live"]["testnet"] else "LIVE"
        else:
            tag = "paper"
        data = DATA_DIR / ("live" if args.live and not cfg["live"]["testnet"] else
                           "testnet" if args.live else "paper")
    if cfg.get("instance"):  # a separate experiment: its own state, journal and alert tag
        tag = cfg["instance"]
        data = DATA_DIR / cfg["instance"]
    store = StateStore(data / "state.json", cfg["paper"]["starting_balance"],
                       notifier=build_notifier(cfg["alerts"], tag))
    if ex == "bybit":
        from .bybit import BybitBroker, BybitPublicClient
        client = BybitPublicClient(cfg["http"]["delay_seconds"], cfg["http"]["timeout_seconds"])
        if args.live:
            broker = BybitBroker(store, demo=cfg["bybit"]["demo"], taker_fee=cfg["bybit"]["taker_fee"])
        else:
            broker = PaperBroker(store, cfg["bybit"]["taker_fee"], cfg["paper"]["slippage_bps"])
    else:
        client = PublicClient(cfg["http"]["delay_seconds"], cfg["http"]["timeout_seconds"])
        if args.live:
            broker = FuturesBroker(store, testnet=cfg["live"]["testnet"], taker_fee=cfg["paper"]["taker_fee"])
        else:
            broker = PaperBroker(store, cfg["paper"]["taker_fee"], cfg["paper"]["slippage_bps"])
    attention = AttentionStore(DATA_DIR / "attention.json", cfg["attention"]["ttl_hours"])
    return Agent(cfg, client, broker, attention, data / "reports", use_llm=getattr(args, "llm", False))


def cmd_scan(args: argparse.Namespace) -> None:
    agent = build(args)
    results = agent.scan()
    rows = [r.summary() for r in results]
    for row in rows:
        row["attention"] = ",".join(row["attention"])
    print(_table(rows, ["symbol", "score", "verdict", "direction", "leverage", "chg_7d_pct",
                        "funding_pct", "oi_48h_pct", "velocity", "gainer_rank", "attention"]))
    if args.why:
        for r in results[: args.why]:
            print(f"\n{r.symbol} ({r.score}): " + "; ".join(r.reasons))
    if args.trade:
        opened = agent.act(results, dry_run=args.dry_run)
        print(f"\nopened: {opened or 'none'}")


def cmd_run(args: argparse.Namespace) -> None:
    build(args).run_forever(dry_run=args.dry_run)


def cmd_rescan(args: argparse.Namespace) -> None:
    for row in build(args).rescan():
        print(f"{row['symbol']}: {row['action']} - {row['reason']}")


def cmd_status(args: argparse.Namespace) -> None:
    agent = build(args)
    st = agent.store.data
    prices = agent.client.futures_prices() if st["positions"] else {}
    print(f"broker={agent.broker.name} balance=${st['balance']:.2f} equity=${agent.broker.equity(prices):.2f} "
          f"trades={st.get('total_trades', 0)} killed={st.get('killed')} paused_until={st.get('paused_until')}")
    rows = []
    for p in st["positions"].values():
        px = prices.get(p["symbol"], p["entry"])
        rows.append({"symbol": p["symbol"], "dir": p["direction"], "qty": f"{p['qty']:.6g}",
                     "entry": f"{p['entry']:.6g}", "price": f"{px:.6g}", "lev": p["leverage"],
                     "stop": f"{p['stop']:.6g}", "roe%": f"{roe_pct(p, px):.1f}",
                     "realized": f"{p['realized']:.2f}"})
    if rows:
        print(_table(rows, list(rows[0].keys())))
    closed = st["closed"][-10:]
    if closed:
        print("\nlast closed:")
        for p in closed:
            print(f"  {p['symbol']} {p['direction']} realized=${p['realized']:.2f} ({p['close_reason']})")


def cmd_kill(args: argparse.Namespace) -> None:
    build(args).kill()
    print("all positions closed; trading disabled until `resume`")


def cmd_resume(args: argparse.Namespace) -> None:
    build(args).resume()
    print("trading re-enabled")


def cmd_backtest(args: argparse.Namespace) -> None:
    import time as _time
    from datetime import datetime, timezone
    from .backtest import Backtester, buy_and_hold, load_series, HOUR_MS, DAY_MS
    from .history import History

    cfg = load_config(args.config)
    if args.days:
        cfg["backtest"]["days"] = args.days
    if args.top:
        cfg["backtest"]["universe_top_n"] = args.top
    end_ms = (int(_time.time() * 1000) // HOUR_MS) * HOUR_MS
    start_ms = end_ms - cfg["backtest"]["days"] * DAY_MS
    if _exchange(args, cfg) == "bybit":
        from .bybit import BybitHistory, BybitPublicClient
        client = BybitPublicClient(cfg["backtest"]["delay_seconds"], cfg["http"]["timeout_seconds"])
        history = BybitHistory(client, DATA_DIR / "history")
        cfg["paper"]["taker_fee"] = cfg["bybit"]["taker_fee"]
    else:
        client = PublicClient(cfg["backtest"]["delay_seconds"], cfg["http"]["timeout_seconds"])
        history = History(client, DATA_DIR / "history")
    syms = [x.strip().upper() for x in args.symbols.split(",")] if args.symbols else None
    series = load_series(cfg, history, client, start_ms, end_ms, syms)
    bt = Backtester(cfg, series, start_ms, end_ms)
    report = bt.run()
    if "BTCUSDT" in series:
        report["benchmark_btc_buy_hold_pct"] = buy_and_hold(series["BTCUSDT"], start_ms, end_ms)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = DATA_DIR / "backtests" / (stamp + ("-bybit" if _exchange(args, cfg) == "bybit" else ""))
    bt.write(out, report)
    print(json.dumps(report, indent=2))
    print(f"\nwritten to {out}")


def cmd_tune(args: argparse.Namespace) -> None:
    from .config import LEARNED_FILE
    from .notify import send_text
    if args.revert:
        if LEARNED_FILE.exists():
            LEARNED_FILE.unlink()
            print("learned settings removed: back to config/default.json (restart the agent)")
        else:
            print("no learned settings")
        return
    if args.show:
        print(LEARNED_FILE.read_text() if LEARNED_FILE.exists() else "no learned settings (using defaults)")
        return
    from .tuner import summary, tune
    cfg = load_config(args.config)
    if args.days:
        cfg["tuning"]["days"] = args.days
    report = tune(cfg, dry_run=args.dry_run)
    print(f"{'candidate':42s} {'median':>7s} {'worst':>7s} {'total':>6s} {'dd':>4s} {'ex3':>5s}  verdict")
    for r in report["results"]:
        verdict = "current" if r["name"] == "current" else ("PASS" if not r["fails"] else r["fails"][0])
        print(f"{r['name']:42s} {r['median_q']:7.1f} {r['worst_q']:7.1f} {r['total']:6.0f} "
              f"{r['max_dd']:4.0f} {r['ex_best3']:5.0f}  {verdict}")
    text = summary(report)
    print("\n" + text)
    if not args.dry_run:
        send_text(text)
        out = DATA_DIR / "tuning" / (report["time"].replace(":", "") + ".json")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=1, default=str))
    if report["adopted"] and not args.dry_run:
        sys.exit(3)   # tells the weekly job to restart the paper agent


def cmd_smoke(args: argparse.Namespace) -> None:
    from .smoke import run_smoke_test
    ex = _exchange(args, load_config(args.config))
    print("Bybit demo smoke test:" if ex == "bybit" else "testnet smoke test:")
    run_smoke_test(DATA_DIR / ("smoke-bybit" if ex == "bybit" else "smoke") / "state.json", args.symbol, ex)
    print("all steps passed")


def cmd_attention(args: argparse.Namespace) -> None:
    cfg = load_config(args.config)
    store = AttentionStore(DATA_DIR / "attention.json", cfg["attention"]["ttl_hours"])
    if args.action == "add":
        for sym in args.symbols:
            e = store.add(sym, args.source, args.sentiment, args.note or "", cfg["universe"]["quote_asset"])
            print(f"added {e.symbol} ({e.source}, {e.sentiment})")
    elif args.action == "clear":
        store.clear()
        print("attention list cleared")
    else:
        for sym, sig in sorted(store.signals().items()):
            print(f"{sym}: sources={sorted(set(sig.sources))} sentiment={sig.sentiment}")


def main(argv: Optional[List[str]] = None) -> None:
    p = argparse.ArgumentParser(prog="amagent", description="Attention-first momentum agent")
    p.add_argument("--config", help="JSON file overriding config/default.json")
    p.add_argument("--live", action="store_true",
                   help="use the futures broker (testnet unless config live.testnet=false)")
    p.add_argument("--exchange", choices=["binance", "bybit"],
                   help="exchange to scan and trade on (default: config 'exchange')")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="score candidates and print a ranked table")
    s.add_argument("--why", type=int, default=0, metavar="N", help="print scoring reasons for the top N")
    s.add_argument("--trade", action="store_true", help="open positions for qualifying candidates")
    s.add_argument("--dry-run", action="store_true", help="with --trade: log what would be opened")
    s.add_argument("--llm", action="store_true", help="let Claude veto candidates before trading")
    s.set_defaults(func=cmd_scan)

    r = sub.add_parser("run", help="run the scan/rescan loop")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--llm", action="store_true")
    r.set_defaults(func=cmd_run)

    sub.add_parser("rescan", help="run one position rescan").set_defaults(func=cmd_rescan)
    sub.add_parser("status", help="balance, open positions, recent closes").set_defaults(func=cmd_status)
    sub.add_parser("kill", help="close everything and disable trading").set_defaults(func=cmd_kill)
    sub.add_parser("resume", help="re-enable trading after kill/pause").set_defaults(func=cmd_resume)

    b = sub.add_parser("backtest", help="replay the strategy on historical data")
    b.add_argument("--days", type=int, help="history length (default config backtest.days)")
    b.add_argument("--top", type=int, help="universe size by current volume")
    b.add_argument("--symbols", help="comma-separated explicit universe")
    b.set_defaults(func=cmd_backtest)

    t = sub.add_parser("tune", help="weekly self-test: adopt a better exit/entry setting if the backtest proves it")
    t.add_argument("--dry-run", action="store_true", help="test and report, change nothing")
    t.add_argument("--days", type=int, help="history length (default config tuning.days)")
    t.add_argument("--show", action="store_true", help="print the settings learned so far")
    t.add_argument("--revert", action="store_true", help="drop all learned settings")
    t.set_defaults(func=cmd_tune)

    sm = sub.add_parser("smoke-test", help="order lifecycle check on Binance testnet or Bybit demo (needs test keys)")
    sm.add_argument("--symbol", default="BTCUSDT")
    sm.set_defaults(func=cmd_smoke)

    a = sub.add_parser("attention", help="manage the attention watchlist")
    a.add_argument("action", choices=["add", "list", "clear"])
    a.add_argument("symbols", nargs="*")
    a.add_argument("--source", default="manual", help="e.g. square, x, telegram, news")
    a.add_argument("--sentiment", default="neutral", choices=["bull", "bear", "neutral"])
    a.add_argument("--note")
    a.set_defaults(func=cmd_attention)

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        args.func(args)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
