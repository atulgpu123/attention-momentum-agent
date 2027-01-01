"""Lana variants, quarterly walk-forward on cached series (the 'fixes' research).

    SERIES=series365.pkl DAYS=365 python3 research/lana_short_backtest.py            # short extensions
    CANDS_FILE=research/lana_candidates/fixes.json SERIES=seriesby.pkl DAYS=365 python3 research/lana_short_backtest.py

SERIES names a pickle in data/backtests/ (built on first use: 'seriesby*' from Bybit, else
Binance); END is fixed at 2026-12-20 so runs are comparable. $1000 pot, fees + funding."""
import copy, os, pickle, statistics, sys, multiprocessing as mp
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from amagent.config import load_config
from amagent.backtest import Backtester, DAY_MS

SER = os.environ.get("SERIES", "series365.pkl")
DAYS = int(os.environ.get("DAYS", "365"))
END = 1797768000000; START = END - DAYS * DAY_MS
NQ = DAYS // 91
Q = [(START + k * 91 * DAY_MS, START + (k + 1) * 91 * DAY_MS if k < NQ - 1 else END) for k in range(NQ)]
PK = str(ROOT / "data" / "backtests" / SER)
if os.path.exists(PK):
    series = pickle.load(open(PK, "rb"))
else:
    from amagent.backtest import load_series
    from amagent.config import DATA_DIR
    if SER.startswith("seriesby"):
        from amagent.bybit import BybitPublicClient, BybitHistory
        cl = BybitPublicClient(); hist = BybitHistory(cl, DATA_DIR / "history")
    else:
        from amagent.binance_public import PublicClient
        from amagent.history import History
        cl = PublicClient(0.3, 20); hist = History(cl, DATA_DIR / "history")
    series = load_series(load_config(learned=False), hist, cl, START, END)
    pickle.dump(series, open(PK, "wb"))
base = load_config(str(ROOT / "config" / "lana.json"), learned=False)
base["paper"]["taker_fee"] = float(os.environ.get("FEE", "0.0005"))

CANDS = {
    "A  long gainers (Lana now)":        {},
    "B  long gainers + short losers":    {"lana.short": "losers"},
    "C  short losers only":              {"lana.short": "losers", "lana.long": False},
    "D  short top gainers (fade)":       {"lana.short": "fade"},
    "E  A + BTC trend filter":           {"regime_filter.enabled": True, "regime_filter.sma_days": 20},
    "F  B + BTC trend filter":           {"lana.short": "losers", "regime_filter.enabled": True, "regime_filter.sma_days": 20},
}


import json
if os.environ.get("CANDS_FILE"): CANDS = json.load(open(os.environ["CANDS_FILE"]))

def apply(over):
    cfg = copy.deepcopy(base)
    for k, v in over.items():
        d = cfg; parts = k.split(".")
        for p in parts[:-1]: d = d.setdefault(p, {})
        d[parts[-1]] = v
    return cfg


def job(args):
    name, a, b = args
    bt = Backtester(apply(CANDS[name]), series, a, b); r = bt.run()["result"]
    cl = bt.store.data["closed"]
    sh = [c["realized"] for c in cl if c["direction"] == "SHORT"]
    lg = [c["realized"] for c in cl if c["direction"] == "LONG"]
    return name, (a, b), r, sum(lg), sum(sh), len(lg), len(sh), sorted(c["realized"] for c in cl)


if __name__ == "__main__":
    jobs = [(n, a, b) for n in CANDS for a, b in Q + [(START, END)]]
    with mp.get_context("fork").Pool(4) as pool:
        out = pool.map(job, jobs)
    res = {}
    for name, w, r, lg, sh, nl, ns, pnl in out:
        res.setdefault(name, {})[w] = (r, lg, sh, nl, ns, pnl)
    print(f"{SER} {DAYS}d, $1000 Lana sizing, fees+funding\n")
    print(f"{'variant':34s} " + " ".join(f"{'Q'+str(i+1):>6s}" for i in range(NQ))
          + f" | {'median':>6s} {'worst':>6s} | {'total%':>6s} {'dd%':>4s} {'trades':>6s} {'long$':>7s} {'short$':>7s} {'ex3%':>6s}")
    for name in CANDS:
        qs = [res[name][w][0]["return_pct"] for w in Q]
        r, lg, sh, nl, ns, pnl = res[name][(START, END)]
        ex3 = sum(pnl[:-3]) / 10 if len(pnl) > 3 else 0
        print(f"{name:34s} " + " ".join(f"{q:6.1f}" for q in qs)
              + f" | {statistics.median(qs):6.1f} {min(qs):6.1f} | {r['return_pct']:6.0f} {r['max_drawdown_pct']:4.0f} "
              f"{r['trades']:6d} {lg:7.0f} {sh:7.0f} {ex3:6.0f}", flush=True)
