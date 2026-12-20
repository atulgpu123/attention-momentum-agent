"""Backtest of 'Lana v1': buy the biggest futures gainers, long only, stop 20% below entry,
leverage L, isolated margin with liquidation modelled.

Square heat has no downloadable history, so the futures gainers list (24h change rank,
rebuilt hourly from candles) stands in. Fees 0.05%/side + 5 bps slippage, historical
funding, gap fills at the open, delisted coins included. Signal at an hourly close, fill at
the next hour's open. Also runs a fresh 100 USDT account from every day for 8 days, to test
the claimed 100 -> 48,000 USDT in 8 days.

    python3 research/lana_backtest.py                 # 365 days of Binance data (cached)
    python3 research/lana_backtest.py --days 180 --min-volume 10e6
"""
import argparse, logging, statistics, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from amagent.backtest import DAY_MS, HOUR_MS, load_series
from amagent.binance_public import PublicClient
from amagent.config import DATA_DIR, load_config
from amagent.history import History

HOUR = HOUR_MS; DAY = DAY_MS
series = {}; syms = []; grid = []; START = END = 0
FEE, SLIP, MM = 0.0005, 0.0005, 0.005

# per hour: list of (chg24, sym) for liquid coins, sorted desc  (computed at that hour's close)
def build_ranks(min_qv):
    ranks = {}
    for T in grid:
        rows = []
        for s in syms:
            S = series[s]; i = S.idx.get(T)
            if i is None or i < 24:
                continue
            if S.t[i - 24] != T - 24 * HOUR:
                continue
            if S.vol(i, 24) < min_qv:
                continue
            rows.append(((S.c[i] / S.c[i - 24] - 1) * 100, s))
        rows.sort(reverse=True)
        ranks[T] = rows
    return ranks


def sim(ranks, a, b, lev, slots, stop_pct, trail_pct=None, max_hold_h=None, start_eq=100.0, curve=False):
    cash = start_eq; pos = {}; eq_hist = []; peak_eq = start_eq; mdd = 0.0; trades = 0; liqs = 0
    T = a
    while T < b:
        # 1) manage open positions on bar T (open..close of the hour starting at T)
        for s in list(pos):
            p = pos[s]; S = series[s]; i = S.idx.get(T)
            if i is None:
                if T - p["last_t"] > DAY:  # delisted: close at last close
                    j = S.idx[p["last_t"]]; px = S.c[j] * (1 - SLIP)
                    cash += p["margin"] + p["qty"] * (px - p["entry"]) - p["qty"] * px * FEE; del pos[s]
                continue
            p["last_t"] = T
            for r in S.funding_between(T - HOUR, T):
                p["margin"] -= r * p["qty"] * S.o[i]
            o, h, l, c = S.o[i], S.h[i], S.l[i], S.c[i]
            liq = p["entry"] * (1 - 1 / lev + MM)
            trig = max(p["stop"], liq)
            if l <= trig:
                if liq >= p["stop"]:                       # liquidated before the stop
                    liqs += 1; del pos[s]; continue          # isolated margin lost
                px = min(o, p["stop"]) * (1 - SLIP)
                cash += max(0.0, p["margin"] + p["qty"] * (px - p["entry"]) - p["qty"] * px * FEE); del pos[s]; continue
            if max_hold_h and (T - p["t0"]) >= max_hold_h * HOUR:
                px = c * (1 - SLIP)
                cash += p["margin"] + p["qty"] * (px - p["entry"]) - p["qty"] * px * FEE; del pos[s]; continue
            p["peak"] = max(p["peak"], h)
            if trail_pct:
                p["stop"] = max(p["stop"], p["peak"] * (1 - trail_pct / 100))
        # 2) equity at close of T
        eq = cash
        for s, p in pos.items():
            S = series[s]; i = S.idx.get(T)
            px = S.c[i] if i is not None else p["entry"]
            eq += p["margin"] + p["qty"] * (px - p["entry"])
        peak_eq = max(peak_eq, eq); mdd = max(mdd, (1 - eq / peak_eq) * 100 if peak_eq > 0 else 0)
        if curve:
            eq_hist.append(eq)
        # 3) signal at close of T -> entries at open of T+1
        free = slots - len(pos)
        if free > 0 and eq > 1.0:
            nxt = T + HOUR
            for chg, s in ranks.get(T, [])[: slots]:
                if free <= 0:
                    break
                if s in pos:
                    continue
                S = series[s]; j = S.idx.get(nxt)
                if j is None:
                    continue
                margin = min(cash, eq / slots)
                if margin < 1.0:
                    break
                entry = S.o[j] * (1 + SLIP)
                qty = margin * lev / entry
                fee = qty * entry * FEE
                cash -= margin
                pos[s] = {"entry": entry, "qty": qty, "margin": margin - fee, "stop": entry * (1 - stop_pct / 100),
                          "peak": entry, "t0": nxt, "last_t": nxt}
                trades += 1; free -= 1
        T += HOUR
    eq = cash
    for s, p in pos.items():
        S = series[s]; i = S.idx.get(p["last_t"])
        eq += p["margin"] + p["qty"] * (S.c[i] - p["entry"])
    return {"final": eq, "mult": eq / start_eq, "mdd": mdd, "trades": trades, "liqs": liqs, "curve": eq_hist}


VARIANTS = {
    "v1 literal: top gainer, all-in, 20% stop, 3x":        dict(lev=3, slots=1, stop_pct=20),
    "v1 + 20% trailing stop, 3x":                         dict(lev=3, slots=1, stop_pct=20, trail_pct=20),
    "v1 + exit after 24h, 3x":                            dict(lev=3, slots=1, stop_pct=20, max_hold_h=24),
    "v1 + 20% trailing, 5x (liq ~ -19.5%)":               dict(lev=5, slots=1, stop_pct=20, trail_pct=20),
    "v1 + 20% trailing, 10x (=200U loss on 100U)":        dict(lev=10, slots=1, stop_pct=20, trail_pct=20),
    "v1 + 20% trailing, 20x":                             dict(lev=20, slots=1, stop_pct=20, trail_pct=20),
    "top 3 gainers, 20% stop + trailing, 3x":             dict(lev=3, slots=3, stop_pct=20, trail_pct=20),
    "top 3 gainers, 20% stop + trailing, 10x":            dict(lev=10, slots=3, stop_pct=20, trail_pct=20),
}

def main() -> None:
    global series, syms, grid, START, END
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--min-volume", type=float, default=20e6, help="24h quote volume for the gainers list")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    END = (int(__import__("time").time() * 1000) // HOUR) * HOUR
    START = END - args.days * DAY
    cfg = load_config()
    client = PublicClient(0.3, 20)
    series = load_series(cfg, History(client, DATA_DIR / "history"), client, START, END)
    syms = list(series)
    grid = list(range(START - 2 * DAY, END, HOUR))
    ranks = build_ranks(args.min_volume)
    days = [START + k * DAY for k in range(args.days - 8)]
    print(f"gainers with 24h volume >= ${args.min_volume/1e6:.0f}M; 100 USDT start; fees+slippage+funding; delisted coins included\n")
    print(f"{'variant':48s} {'period x':>9s} {'maxDD%':>7s} {'trades':>6s} {'liq':>4s} | 8-day windows from 100U ({len(days)}): "
          f"{'median':>7s} {'best':>8s} {'lost>50%':>8s} {'>=10x':>5s} {'>=480x':>6s}")
    for name, kw in VARIANTS.items():
        yr = sim(ranks, START, END, **kw)
        w = [sim(ranks, d, d + 8 * DAY, **kw)["mult"] for d in days]
        print(f"{name:48s} {yr['mult']:9.3f} {yr['mdd']:7.0f} {yr['trades']:6d} {yr['liqs']:4d} | "
              f"{'':36s}{statistics.median(w):7.2f} {max(w):8.2f} {sum(x < 0.5 for x in w):8d} "
              f"{sum(x >= 10 for x in w):5d} {sum(x >= 480 for x in w):6d}", flush=True)


if __name__ == "__main__":
    main()
