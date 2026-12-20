"""A/B backtest of Nasdaq-100 CFD strategies (Capital.com 'US Tech 100' style costs).

Pure Python, no deps. Input: Yahoo chart JSON for ^NDX (1h ~730d, 1d ~15y).
Usage: python3 research/ndx_ab_backtest.py <ndx_1h.json> <ndx_1d.json>

Costs modelled: spread 1.8 index points round trip (scaled to price level),
overnight funding 7.5%/yr on notional for any position held past the close.
Fills: entries at bar close; stop is checked before target inside a bar.
"""
import json, math, sys
from datetime import datetime, timezone, timedelta

ET = timezone(timedelta(hours=-5))  # good enough for day bucketing
SPREAD_PTS, REF_PX = 1.8, 27800.0
FUND_YR = 0.075
LEV_CAP = 10.0


def load(path):
    r = json.load(open(path))["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    bars = []
    for i, t in enumerate(r["timestamp"]):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if None in (o, h, l, c):
            continue
        bars.append(dict(t=t, d=datetime.fromtimestamp(t, ET).date(), o=o, h=h, l=l, c=c))
    return bars


# ---------- indicators ----------
def sma(x, n):
    out, s = [None] * len(x), 0.0
    for i, v in enumerate(x):
        s += v
        if i >= n:
            s -= x[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(x, n):
    out, k, e = [None] * len(x), 2 / (n + 1), None
    for i, v in enumerate(x):
        e = v if e is None else e + k * (v - e)
        out[i] = e if i >= n - 1 else None
    return out


def rsi(c, n=14):
    out, ag, al = [None] * len(c), 0.0, 0.0
    for i in range(1, len(c)):
        ch = c[i] - c[i - 1]
        g, l = max(ch, 0), max(-ch, 0)
        if i <= n:
            ag += g / n; al += l / n
        else:
            ag = (ag * (n - 1) + g) / n; al = (al * (n - 1) + l) / n
        if i >= n:
            out[i] = 100 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def atr(b, n=14):
    tr = [b[0]["h"] - b[0]["l"]] + [max(b[i]["h"] - b[i]["l"], abs(b[i]["h"] - b[i - 1]["c"]), abs(b[i]["l"] - b[i - 1]["c"])) for i in range(1, len(b))]
    out, a = [None] * len(b), None
    for i, v in enumerate(tr):
        a = v if a is None else (a * (n - 1) + v) / n
        out[i] = a if i >= n else None
    return out


def adx(b, n=14):
    out = [None] * len(b)
    trs = pdm = ndm = 0.0; dx_s = None
    for i in range(1, len(b)):
        up, dn = b[i]["h"] - b[i - 1]["h"], b[i - 1]["l"] - b[i]["l"]
        p, m = (up if up > dn and up > 0 else 0), (dn if dn > up and dn > 0 else 0)
        tr = max(b[i]["h"] - b[i]["l"], abs(b[i]["h"] - b[i - 1]["c"]), abs(b[i]["l"] - b[i - 1]["c"]))
        trs, pdm, ndm = trs - trs / n + tr, pdm - pdm / n + p, ndm - ndm / n + m
        if i >= n and trs > 0:
            pdi, ndi = 100 * pdm / trs, 100 * ndm / trs
            dx = 0 if pdi + ndi == 0 else 100 * abs(pdi - ndi) / (pdi + ndi)
            dx_s = dx if dx_s is None else (dx_s * (n - 1) + dx) / n
            if i >= 2 * n:
                out[i] = dx_s
    return out


def std(x, n):
    out, m = [None] * len(x), sma(x, n)
    for i in range(n - 1, len(x)):
        out[i] = math.sqrt(sum((v - m[i]) ** 2 for v in x[i - n + 1:i + 1]) / n)
    return out


# ---------- daily regime (known at the prior close) ----------
def regimes(daily):
    c = [b["c"] for b in daily]
    s50, s200, ax, a14 = sma(c, 50), sma(c, 200), adx(daily), atr(daily)
    a100 = sma([v or 0 for v in a14], 100)
    reg = {}
    for i in range(1, len(daily)):
        j = i - 1
        if None in (s200[j], ax[j], a100[j]) or not a100[j]:
            continue
        if a14[j] > 1.5 * a100[j]:
            r = "panic"
        elif c[j] > s50[j] > s200[j] and ax[j] > 20:
            r = "up"
        elif c[j] < s50[j] and c[j] < s200[j] and ax[j] > 20:
            r = "down"
        else:
            r = "side"
        reg[daily[i]["d"]] = r
    return reg


# ---------- trade engine (one position at a time) ----------
def spread_cost(px):
    return SPREAD_PTS * px / REF_PX


def run_intraday(bars, reg, setups, p):
    c = [b["c"] for b in bars]
    e20, e50, r14, a14 = ema(c, 20), ema(c, 50), rsi(c), atr(bars)
    mid, sd = sma(c, 20), std(c, 20)
    eq, peak, trades, pos = 1.0, 1.0, [], None
    curve, or_hi, or_lo, or_day, or_done = [], None, None, None, False
    for i in range(51, len(bars)):
        b, pb = bars[i], bars[i - 1]
        day_first = b["d"] != pb["d"]
        last_bar = i + 1 >= len(bars) or bars[i + 1]["d"] != b["d"]
        rg = reg.get(b["d"])
        if day_first:
            or_hi, or_lo, or_day, or_done = b["h"], b["l"], b["d"], False
            if pos and pos["kind"] != "C":  # overnight funding on held notional
                gap = (b["d"] - pb["d"]).days
                eq -= pos["u"] * pb["c"] * FUND_YR / 365 * gap
        # --- manage open position ---
        if pos:
            s = pos["dir"]
            exit_px = None
            stop_hit = (b["l"] <= pos["stop"]) if s > 0 else (b["h"] >= pos["stop"])
            if stop_hit:
                exit_px = pos["stop"]
                if (s > 0 and b["o"] < pos["stop"]) or (s < 0 and b["o"] > pos["stop"]):
                    exit_px = b["o"]  # gapped through
            else:
                if pos.get("tp1") and not pos["half"] and ((b["h"] >= pos["tp1"]) if s > 0 else (b["l"] <= pos["tp1"])):
                    eq += pos["u"] / 2 * (pos["tp1"] - pos["e"]) * s
                    pos["u"] /= 2; pos["half"] = True; pos["stop"] = pos["e"]
                tgt = pos.get("tp")
                if tgt and ((b["h"] >= tgt) if s > 0 else (b["l"] <= tgt)):
                    exit_px = tgt
                elif pos["kind"] == "A" and p["trail"] and pos["half"] and ((b["c"] < e20[i]) if s > 0 else (b["c"] > e20[i])):
                    exit_px = b["c"]
                elif pos["kind"] == "B" and i - pos["i"] >= 14:
                    exit_px = b["c"]
                elif pos["kind"] == "C" and last_bar:
                    exit_px = b["c"]
            if exit_px is not None:
                eq += pos["u"] * (exit_px - pos["e"]) * s
                trades.append(dict(k=pos["kind"], pnl=eq / pos["eq0"] - 1, d=b["d"]))
                pos = None
        # --- entries ---
        if pos is None and rg and rg != "panic" and None not in (e50[i], a14[i], r14[i - 1], sd[i]):
            sig = None
            allow_long = rg in ("up", "side") if p["regime"] else True
            allow_short = rg in ("down", "side") if p["regime"] else True
            A, a = a14[i], p["stop_atr"]
            if "A" in setups and (rg in ("up", "down") or not p["regime"]):
                if (rg == "up" or not p["regime"]) and pb["l"] <= e20[i - 1] * 1.001 and 35 <= r14[i - 1] <= 55 and b["c"] > pb["h"] and b["c"] > e50[i]:
                    sig = ("A", 1, b["c"] - a * A)
                elif (rg == "down" or not p["regime"]) and pb["h"] >= e20[i - 1] * 0.999 and 45 <= r14[i - 1] <= 65 and b["c"] < pb["l"] and b["c"] < e50[i]:
                    sig = ("A", -1, b["c"] + a * A)
            if not sig and "B" in setups and (rg == "side" or not p["regime"]) and not last_bar:
                if b["c"] < mid[i] - 2 * sd[i] and r14[i] < 30:
                    sig = ("B", 1, b["c"] - A)
                elif b["c"] > mid[i] + 2 * sd[i] and r14[i] > 70:
                    sig = ("B", -1, b["c"] + A)
            if not sig and "C" in setups and not day_first and not or_done and not last_bar:
                if b["c"] > or_hi and allow_long:
                    sig = ("C", 1, (or_hi + or_lo) / 2)
                elif b["c"] < or_lo and allow_short:
                    sig = ("C", -1, (or_hi + or_lo) / 2)
                if sig:
                    or_done = True
            if sig:
                k, s, stop = sig
                dist = abs(b["c"] - stop)
                if dist > 0:
                    risk = p["risk"] * (0.5 if (k == "A" and s < 0 and p["regime"]) else 1)
                    risk *= 0.5 if eq < peak * 0.95 else 1  # drawdown brake
                    u = min(eq * risk / dist, eq * LEV_CAP / b["c"])
                    eq -= u * spread_cost(b["c"])
                    R = dist
                    pos = dict(kind=k, dir=s, e=b["c"], stop=stop, u=u, i=i, eq0=eq, half=False)
                    if k == "A":
                        pos["tp1"] = b["c"] + s * 1.5 * R
                        pos["tp"] = None if p["trail"] else b["c"] + s * 3 * R
                    elif k == "B":
                        pos["tp"] = mid[i]
                    else:
                        pos["tp"] = b["c"] + s * 2 * R
        peak = max(peak, eq)
        curve.append((b["d"], eq))
    return curve, trades


def run_daily(daily, rule):
    c = [b["c"] for b in daily]
    s50, s200 = sma(c, 50), sma(c, 200)
    a14 = atr(daily)
    eq, w, trades, curve, entry_eq = 1.0, 0.0, [], [], None
    for i in range(1, len(daily)):
        ret = c[i] / c[i - 1] - 1
        gap = (daily[i]["d"] - daily[i - 1]["d"]).days
        eq *= 1 + w * ret - w * FUND_YR / 365 * gap * (rule != "bh_etf")
        j = i
        if s200[j] is None:
            nw = 1.0 if rule.startswith("bh") else 0.0
        elif rule.startswith("bh"):
            nw = 1.0
        elif rule == "sma200":
            nw = 1.0 if c[j] > s200[j] else 0.0
        elif rule == "golden":
            nw = 1.0 if (s50[j] > s200[j] and c[j] > s50[j]) else 0.0
        elif rule == "golden_vt":  # vol-targeted: aim ~15%/yr vol, cap 2x
            vol = a14[j] / c[j] * math.sqrt(252) * 1.25
            nw = min(2.0, 0.15 / vol) if (s50[j] > s200[j] and c[j] > s50[j]) else 0.0
        if nw != w:
            eq -= abs(nw - w) * spread_cost(c[i]) / c[i] * eq / 2 * 2
            if w == 0 and nw > 0:
                entry_eq = eq
            if nw == 0 and w > 0 and entry_eq:
                trades.append(dict(k=rule, pnl=eq / entry_eq - 1, d=daily[i]["d"])); entry_eq = None
            w = nw
        curve.append((daily[i]["d"], eq))
    return curve, trades


# ---------- stats ----------
def stats(curve, trades):
    if not curve:
        return {}
    eqs = [e for _, e in curve]
    peak, mdd = eqs[0], 0.0
    for e in eqs:
        peak = max(peak, e); mdd = min(mdd, e / peak - 1)
    yrs = max((curve[-1][0] - curve[0][0]).days / 365.25, 1e-9)
    tot = eqs[-1] / eqs[0] - 1
    w = [t["pnl"] for t in trades if t["pnl"] > 0]; l = [t["pnl"] for t in trades if t["pnl"] <= 0]
    pf = sum(w) / -sum(l) if l and sum(l) < 0 else float("inf")
    best3 = sorted((t["pnl"] for t in trades), reverse=True)[:3]
    ex3 = (eqs[-1] / eqs[0]) / math.prod(1 + x for x in best3) - 1 if best3 else tot
    # daily-ish sharpe from curve by date
    byd = {}
    for d, e in curve:
        byd[d] = e
    v = list(byd.values()); rets = [v[i] / v[i - 1] - 1 for i in range(1, len(v))]
    mu = sum(rets) / len(rets) if rets else 0
    sdv = math.sqrt(sum((r - mu) ** 2 for r in rets) / len(rets)) if rets else 0
    return dict(ret=tot, cagr=(eqs[-1] / eqs[0]) ** (1 / yrs) - 1, mdd=mdd, n=len(trades),
                win=len(w) / len(trades) if trades else 0, pf=pf, ex3=ex3,
                sharpe=mu / sdv * math.sqrt(252) if sdv else 0)


def fmt(name, s):
    return (f"{name:<34} ret {s['ret']*100:7.1f}%  CAGR {s['cagr']*100:6.1f}%  maxDD {s['mdd']*100:6.1f}%  "
            f"sharpe {s['sharpe']:5.2f}  trades {s['n']:4d}  win {s['win']*100:4.0f}%  PF {s['pf']:4.2f}  ex-best3 {s['ex3']*100:6.1f}%")


def split(bars, frac=0.5):
    k = int(len(bars) * frac)
    return bars[:k], bars[k:]


if __name__ == "__main__":
    h1, d1 = load(sys.argv[1]), load(sys.argv[2])
    reg = regimes(d1)
    print(f"Hourly {h1[0]['d']} → {h1[-1]['d']} ({len(h1)} bars); daily {d1[0]['d']} → {d1[-1]['d']}")
    from collections import Counter
    print("Regime mix (hourly period):", dict(Counter(reg.get(b['d']) for b in h1 if b['d'] in reg)))
    print("Regime today:", reg.get(max(reg)))

    variants = {}
    for setups in ("A", "B", "C", "ABC"):
        for flt in (True, False):
            for sa in (1.5, 2.0):
                for trail in (True, False):
                    if setups in ("B", "C") and (trail is False or sa == 2.0):
                        continue  # trail / stop mult only affect setup A
                    variants[f"{setups} {'regime' if flt else 'noflt'} s{sa} {'trail' if trail else 'tp3R'}"] = (
                        setups, dict(regime=flt, stop_atr=sa, trail=trail, risk=0.01))
    train, test = split(h1)
    res = []
    for name, (st, p) in variants.items():
        s_tr = stats(*run_intraday(train, reg, st, p))
        s_te = stats(*run_intraday(test, reg, st, p))
        s_all = stats(*run_intraday(h1, reg, st, p))
        res.append((name, s_tr, s_te, s_all))
    print(f"\n=== INTRADAY (1h), 1% risk. Train {train[0]['d']}→{train[-1]['d']} | Test {test[0]['d']}→{test[-1]['d']} ===")
    for name, s_tr, s_te, s_all in sorted(res, key=lambda r: -r[1]["sharpe"]):
        print("TRAIN " + fmt(name, s_tr)); print("TEST  " + fmt(name, s_te)); print("ALL   " + fmt(name, s_all)); print()

    print("=== DAILY trend rules, 15y (CFD funding 7.5%/yr when long; bh_etf = no funding, for reference) ===")
    dtr, dte = split(d1)
    for rule in ("bh_etf", "bh_cfd", "sma200", "golden", "golden_vt"):
        print("TRAIN " + fmt(rule, stats(*run_daily(dtr, rule))))
        print("TEST  " + fmt(rule, stats(*run_daily(dte, rule))))
        print("ALL   " + fmt(rule, stats(*run_daily(d1, rule)))); print()
