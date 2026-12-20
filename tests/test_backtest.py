import copy
import unittest

from amagent.backtest import Backtester, Series
from amagent.config import load_config
from amagent.history import HOUR_MS

BASE = load_config(learned=False)
T0 = 1_700_000_000_000 // (4 * HOUR_MS) * (4 * HOUR_MS)  # 4h aligned


def make_series(sym, closes, qv=5e7, funding=None, onboard=None):
    k = []
    prev = closes[0]
    for i, c in enumerate(closes):
        o = prev
        k.append([T0 + i * HOUR_MS, o, max(o, c) * 1.001, min(o, c) * 0.999, c, 0, 0, qv])
        prev = c
    return Series.from_raw(sym, k, onboard, funding or [], [])


def cfg_loose():
    cfg = copy.deepcopy(BASE)
    cfg["universe"]["min_quote_volume_usd"] = 1e6
    cfg["scoring"]["volume_gate_usd"] = 1e6
    cfg["risk"]["trade_verdicts"] = ["STRONG_CANDIDATE", "CANDIDATE"]
    cfg["scoring"]["candidate_score"] = 3
    cfg["paper"]["slippage_bps"] = 5.0
    return cfg


class BacktestTests(unittest.TestCase):
    def test_no_lookahead_and_pnl_identity(self):
        n = 500
        up = [100 * (1.004 ** i) for i in range(n)]
        down = [100 * (0.998 ** i) for i in range(n)]
        flat = [100 + (i % 3) * 0.1 for i in range(n)]
        funding = [{"t": T0 + h * HOUR_MS, "r": 0.0001} for h in range(8, n, 8)]
        series = {"UPUSDT": make_series("UPUSDT", up, funding=funding),
                  "DNUSDT": make_series("DNUSDT", down, funding=funding),
                  "FLUSDT": make_series("FLUSDT", flat)}
        start = T0 + 200 * HOUR_MS
        bt = Backtester(cfg_loose(), series, start, T0 + n * HOUR_MS)
        rep = bt.run()
        self.assertGreater(rep["result"]["trades"], 0)
        self.assertEqual(rep["checks"]["entries_before_signal"], 0)
        self.assertAlmostEqual(rep["checks"]["balance_identity_gap"], 0.0, places=6)
        self.assertEqual(rep["checks"]["open_positions_left"], 0)
        for e in bt.entry_log:
            self.assertEqual(e["entry_ms"], e["signal_ms"])  # next bar open, never earlier
        self.assertNotEqual(rep["result"]["funding_total"], 0.0)

    def test_gap_through_stop_fills_at_open(self):
        closes = [100.0] * 30
        s = make_series("XUSDT", closes)
        # bar 25 opens far below the stop
        s.o[25], s.l[25], s.h[25], s.c[25] = 90.0, 89.0, 91.0, 90.5
        cfg = cfg_loose()
        cfg["paper"]["slippage_bps"] = 0.0
        cfg["paper"]["taker_fee"] = 0.0
        bt = Backtester(cfg, {"XUSDT": s}, T0 + 24 * HOUR_MS, T0 + 30 * HOUR_MS)
        bt.broker.open("XUSDT", "LONG", 1.0, 100.0, 2, 96.0)
        bt._bar(T0 + 25 * HOUR_MS)
        closed = bt.store.data["closed"][-1]
        self.assertEqual(closed["exit"], 90.0)
        self.assertAlmostEqual(closed["realized"], -10.0)

    def test_stop_inside_bar_fills_at_stop(self):
        s = make_series("XUSDT", [100.0] * 30)
        s.o[25], s.l[25], s.h[25], s.c[25] = 99.0, 95.0, 99.5, 97.0
        cfg = cfg_loose()
        cfg["paper"]["slippage_bps"] = 0.0
        cfg["paper"]["taker_fee"] = 0.0
        bt = Backtester(cfg, {"XUSDT": s}, T0 + 24 * HOUR_MS, T0 + 30 * HOUR_MS)
        bt.broker.open("XUSDT", "LONG", 1.0, 100.0, 2, 96.0)
        bt._bar(T0 + 25 * HOUR_MS)
        self.assertEqual(bt.store.data["closed"][-1]["exit"], 96.0)

    def test_funding_charged_to_long(self):
        funding = [{"t": T0 + 26 * HOUR_MS, "r": 0.001}]
        s = make_series("XUSDT", [100.0] * 30, funding=funding)
        cfg = cfg_loose()
        cfg["paper"]["slippage_bps"] = 0.0
        cfg["paper"]["taker_fee"] = 0.0
        bt = Backtester(cfg, {"XUSDT": s}, T0 + 24 * HOUR_MS, T0 + 30 * HOUR_MS)
        bt.broker.open("XUSDT", "LONG", 2.0, 100.0, 2, 90.0)
        before = bt.store.data["balance"]
        bt._bar(T0 + 25 * HOUR_MS)  # funding at 26:00 falls in (25:00, 26:00]
        self.assertAlmostEqual(bt.store.data["balance"] - before, -0.2)

    def test_features_match_definitions(self):
        closes = [100 + i for i in range(400)]
        s = make_series("XUSDT", closes)
        f = s.features(399)
        self.assertAlmostEqual(f.chg_24h_pct, (499 / 475 - 1) * 100)
        self.assertAlmostEqual(f.chg_7d_pct, (499 / 331 - 1) * 100)
        self.assertAlmostEqual(f.quote_volume_usd, 24 * 5e7)
        self.assertAlmostEqual(f.velocity_ratio, 1.0)
        self.assertEqual(len(f.trend_4h), 3)
        self.assertTrue(all(x == 1 for x in f.trend_4h))


if __name__ == "__main__":
    unittest.main()
