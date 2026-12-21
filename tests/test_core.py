import copy
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from amagent.attention import AttentionSignal, AttentionStore
from amagent.broker import PaperBroker
from amagent.config import load_config
from amagent.features import Features, atr_pct, oi_change, velocity_ratio
from amagent.rescan import CLOSE, HOLD, TAKE_PROFIT, assess
from amagent.risk import RiskGuard, size_position
from amagent.scoring import CANDIDATE, LONG, SHORT, STRONG, WATCHLIST, score_candidate
from amagent.state import StateStore

CFG = load_config(learned=False)


def feat(**kw):
    base = dict(symbol="TESTUSDT", last_price=1.0, chg_24h_pct=10.0, chg_7d_pct=30.0,
                quote_volume_usd=150e6, spot_quote_volume_usd=50e6, funding_rate=-0.0002,
                oi_change_48h_pct=25.0, price_change_48h_pct=2.0, velocity_ratio=1.8,
                chg_1h_pct=1.2, drawdown_from_7d_high_pct=8.0, atr_pct=9.0,
                listing_age_days=90.0, trend_4h=[1, 1, 0])
    base.update(kw)
    return Features(**base)


def kline(o, h, l, c, qv):
    return [0, str(o), str(h), str(l), str(c), "0", 0, str(qv)]


class ScoringTests(unittest.TestCase):
    def test_strong_long(self):
        att = AttentionSignal("TESTUSDT", ["square", "x"], 2, 0)
        s = score_candidate(feat(), att, 2, CFG)
        self.assertEqual(s.direction, LONG)
        self.assertEqual(s.verdict, STRONG)
        self.assertEqual(s.leverage, CFG["risk"]["max_leverage"])

    def test_volume_gate_caps_verdict(self):
        att = AttentionSignal("TESTUSDT", ["square", "x"], 2, 0)
        s = score_candidate(feat(quote_volume_usd=5e6), att, 1, CFG)
        self.assertTrue(s.gated)
        self.assertEqual(s.verdict, WATCHLIST)
        self.assertEqual(s.leverage, 0)

    def test_short_when_falling_and_longs_crowded(self):
        s = score_candidate(feat(chg_7d_pct=-30, funding_rate=0.0006, chg_1h_pct=-1.0,
                                 price_change_48h_pct=-8.0), None, None, CFG)
        self.assertEqual(s.direction, SHORT)

    def test_funding_squeeze_forces_long(self):
        s = score_candidate(feat(chg_7d_pct=-5, funding_rate=-0.002), None, None, CFG)
        self.assertEqual(s.direction, LONG)

    def test_weak_setup_is_watchlist(self):
        s = score_candidate(feat(chg_7d_pct=2, oi_change_48h_pct=0, velocity_ratio=0.3,
                                 funding_rate=0.0, atr_pct=3, listing_age_days=900,
                                 drawdown_from_7d_high_pct=1), None, None, CFG)
        self.assertIn(s.verdict, (WATCHLIST, CANDIDATE))
        self.assertLess(s.score, CFG["scoring"]["strong_score"])


class FeatureTests(unittest.TestCase):
    def test_velocity_ratio(self):
        rows = [kline(1, 1, 1, 1, 100)] * 45 + [kline(1, 1, 1, 1, 300)] * 3
        self.assertAlmostEqual(velocity_ratio(rows), 3.0)

    def test_oi_change(self):
        hist = [{"sumOpenInterestValue": str(100 + i)} for i in range(49)]
        self.assertAlmostEqual(oi_change(hist, 48), 48.0)

    def test_atr_pct(self):
        rows = [kline(100, 110, 90, 100, 0)] * 15
        self.assertAlmostEqual(atr_pct(rows), 20.0)


class RiskTests(unittest.TestCase):
    def test_fixed_dollar_sizing(self):
        risk = dict(CFG["risk"], stop_mode="fixed", fixed_loss_usd=50.0, stop_pct=4.7,
                    max_position_pct=100.0)
        sz = size_position(10_000, 170.0, LONG, 3, risk)
        self.assertAlmostEqual(sz.risk_usd, 50.0, places=6)
        self.assertAlmostEqual(sz.stop_price, 170 * (1 - 0.047))

    def test_fixed_dollar_capped_by_max_position(self):
        risk = dict(CFG["risk"], stop_mode="fixed", fixed_loss_usd=500.0, max_position_pct=10.0)
        sz = size_position(1000, 100.0, LONG, 5, risk)
        self.assertAlmostEqual(sz.margin, 100.0)
        self.assertLess(sz.risk_usd, 500.0)

    def test_percent_sizing_and_new_listing_wider_stop(self):
        risk = dict(CFG["risk"], stop_mode="percent")
        sz = size_position(1000, 10.0, SHORT, 5, risk, new_listing=True)
        self.assertAlmostEqual(sz.margin, 200.0)
        self.assertAlmostEqual(sz.stop_price, 10 * (1 + 0.04 * 1.75))

    def test_atr_sizing_risks_fixed_fraction(self):
        risk = dict(CFG["risk"], stop_mode="atr", atr_stop_mult=0.5, stop_pct=4.0,
                    max_stop_pct=15.0, risk_per_trade_pct=2.0, max_position_pct=20.0)
        sz = size_position(1000, 10.0, LONG, 5, risk, atr_pct=20.0)   # 10% stop
        self.assertAlmostEqual(sz.stop_price, 9.0)
        self.assertAlmostEqual(sz.risk_usd, 20.0)                     # 2% of 1000
        wild = size_position(1000, 10.0, LONG, 5, risk, atr_pct=80.0)  # clamped to 15%
        self.assertAlmostEqual(wild.stop_price, 8.5)
        calm = size_position(1000, 10.0, LONG, 2, risk, atr_pct=2.0)   # floor 4%, margin cap binds
        self.assertAlmostEqual(calm.stop_price, 9.6)
        self.assertAlmostEqual(calm.margin, 200.0)
        self.assertLess(calm.risk_usd, 20.0)

    def test_chase_filter_blocks_extended_move(self):
        cfg = copy.deepcopy(CFG)
        cfg["scoring"]["max_chase_24h_pct"] = 15.0
        f = feat(chg_24h_pct=40.0)
        s = score_candidate(f, None, 1, cfg)
        self.assertEqual(s.verdict, "WATCHLIST")
        self.assertTrue(any("no chase" in r for r in s.reasons))

    def test_guard_limits(self):
        g = RiskGuard(CFG["risk"])
        now = datetime(2026, 1, 5, 12, tzinfo=timezone.utc)
        st = {"positions": {}, "total_trades": 0}
        self.assertTrue(g.can_open(st, "AUSDT", 1000, now)[0])
        self.assertEqual(g.leverage_for(st, 5), CFG["risk"]["first_trade_leverage"])
        ok, why = g.can_open(st, "AUSDT", 880, now)  # 12% daily loss
        self.assertFalse(ok)
        self.assertIn("daily loss", why)
        later = now + timedelta(days=1, hours=1)
        st["day_start_equity"] = 880
        self.assertTrue(g.can_open(st, "AUSDT", 880, later)[0])
        st["killed"] = True
        self.assertFalse(g.can_open(st, "AUSDT", 880, later)[0])


class PauseTests(unittest.TestCase):
    def test_weekly_pause_is_not_extended(self):
        g = RiskGuard(CFG["risk"])
        t = datetime(2026, 1, 5, 1, tzinfo=timezone.utc)  # Monday
        st = {"positions": {}}
        g.check_limits(st, 1000, t)
        g.check_limits(st, 1000, t + timedelta(hours=20))   # next day, new day baseline
        reason = g.check_limits(st, 790, t + timedelta(days=1, hours=1))
        self.assertIn("weekly", reason)
        first = st["paused_until"]
        g.check_limits(st, 780, t + timedelta(days=2))
        self.assertEqual(st["paused_until"], first)


class RescanTests(unittest.TestCase):
    def pos(self, **kw):
        p = dict(symbol="TESTUSDT", direction=LONG, entry=100.0, leverage=5, stop=96.0, qty=1.0)
        p.update(kw)
        return p

    def test_hold_while_trend_favours(self):
        p = self.pos()
        d = assess(p, 103.0, [1, 1, -1], CFG)  # ROE 15%
        self.assertEqual(d.action, HOLD)
        self.assertGreaterEqual(d.new_stop, 100.0)  # at least breakeven

    def test_scale_out_when_trend_turns(self):
        cfg = copy.deepcopy(CFG)  # staged scale-out settings (off in the defaults since 2026-12)
        cfg["rescan"].update(stage1_roe_pct=5.0, stage1_sell_frac=0.3, stage2_roe_pct=15.0,
                             stage2_sell_frac=0.3, stage3_roe_pct=30.0, stage3_sell_frac=0.4)
        d = assess(self.pos(), 101.5, [-1, -1, 1], cfg)  # ROE 7.5% -> stage 1
        self.assertEqual(d.action, TAKE_PROFIT)
        self.assertAlmostEqual(d.sell_fraction, 0.3)

    def test_emergency_give_back(self):
        cfg = copy.deepcopy(CFG)  # optional rule, off in the defaults since 2026-12-21
        cfg["rescan"]["emergency_from_roe_pct"] = 20.0
        p = self.pos(peak_roe=30.0)
        d = assess(p, 101.0, [1, 1, 1], cfg)  # ROE 5% after 30% peak
        self.assertEqual(d.action, TAKE_PROFIT)
        self.assertAlmostEqual(d.sell_fraction, 0.5)

    def test_emergency_give_back_off_by_default(self):
        d = assess(self.pos(peak_roe=30.0), 101.0, [1, 1, 1], CFG)
        self.assertEqual(d.action, HOLD)

    def test_trail_starts_at_20pct_roe(self):
        # 5x, entry 100, price 105 -> ROE 25%; best price 106 -> trail 7.5% below = 98.05,
        # lock entry +3% = 103 is tighter, so 103 wins; at best 120 the trail (111) wins
        d = assess(self.pos(best_price=106.0), 105.0, [1, 1, 1], CFG)
        self.assertAlmostEqual(d.new_stop, 103.0)
        d = assess(self.pos(best_price=120.0), 118.0, [1, 1, 1], CFG)
        self.assertAlmostEqual(d.new_stop, 111.0)

    def test_near_liquidation_closes(self):
        d = assess(self.pos(), 82.0, [-1, -1, -1], CFG)  # liq ~80
        self.assertEqual(d.action, CLOSE)

    def test_losing_position_holds(self):
        d = assess(self.pos(), 98.0, [-1, -1, -1], CFG)
        self.assertEqual(d.action, HOLD)

    def test_short_runner_trailing_stop(self):
        p = self.pos(direction=SHORT, entry=100.0, stop=104.0)
        d = assess(p, 94.0, [-1, -1, 0], CFG)  # ROE 30% short
        self.assertEqual(d.action, HOLD)
        # stage-2 lock (entry -3% = 97) is tighter than the 5% trail (98.7), so it wins
        self.assertAlmostEqual(d.new_stop, 97.0)


class PaperBrokerTests(unittest.TestCase):
    def test_open_scale_out_and_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "s.json", 1000.0)
            b = PaperBroker(store, taker_fee=0.0)
            b.open("XUSDT", LONG, 10.0, 10.0, 5, 9.6)
            b.reduce("XUSDT", 0.5, 11.0, "tp")
            self.assertAlmostEqual(store.data["balance"], 1005.0)
            b.check_stops({"XUSDT": 9.5})
            self.assertNotIn("XUSDT", store.data["positions"])
            # price gapped through the 9.6 stop to 9.5: fills at the worse price
            self.assertAlmostEqual(store.data["balance"], 1005.0 - 2.5)
            store.save()
            self.assertTrue((Path(tmp) / "s.json").exists())


class AttentionTests(unittest.TestCase):
    def test_add_merge_and_expire(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = AttentionStore(Path(tmp) / "a.json", ttl_hours=1)
            st.add("$enj", "square", "bull")
            st.add("ENJUSDT", "x", "bull")
            sig = st.signals()["ENJUSDT"]
            self.assertEqual(sig.strength, 2)
            self.assertEqual(sig.sentiment, "bull")
            future = datetime.now(timezone.utc) + timedelta(hours=2)
            self.assertEqual(st.signals(future), {})


if __name__ == "__main__":
    unittest.main()


class ScoringV2Tests(unittest.TestCase):
    def cfg(self):
        c = copy.deepcopy(CFG)
        c["scoring"]["profile"] = "v2"
        return c

    def test_mover_on_gainers_is_strong_long(self):
        f = feat(chg_7d_pct=25.0, chg_24h_pct=8.0, last3_1h_pct=4.0, last3_4h_pct=6.0,
                 entry_changes=[0.5, 0.3], micro_vol_vs_avg=2.5, oi_value_usd=80e6,
                 funding_rate=-0.0002)
        s = score_candidate(f, None, 3, self.cfg())
        self.assertEqual(s.direction, LONG)
        self.assertEqual(s.verdict, STRONG)
        self.assertTrue(any("short-term mover" in r for r in s.reasons))
        self.assertEqual(s.stop_pct, 5.0)

    def test_short_needs_bearish_attention(self):
        f = feat(chg_7d_pct=-20.0, chg_24h_pct=-6.0, funding_rate=0.001)
        self.assertNotEqual(score_candidate(f, None, None, self.cfg()).direction, SHORT)
        bear = AttentionSignal("TESTUSDT", ["a", "b"], 0, 2)
        self.assertEqual(score_candidate(f, bear, None, self.cfg()).direction, SHORT)

    def test_volatile_coin_gets_wide_stop_and_thin_volume_is_gated(self):
        f = feat(chg_7d_pct=80.0, quote_volume_usd=2e6, spot_quote_volume_usd=0.0,
                 last3_1h_pct=5.0)
        s = score_candidate(f, None, 1, self.cfg())
        self.assertEqual(s.stop_pct, 12.0)
        self.assertTrue(s.gated)
        self.assertEqual(s.verdict, WATCHLIST)


class ImprovementOptionTests(unittest.TestCase):
    def test_regime_filter(self):
        from amagent.risk import regime_allows
        cfg = {"regime_filter": {"enabled": True, "sma_days": 3}}
        self.assertTrue(regime_allows("LONG", [10, 10, 10, 12], cfg))
        self.assertFalse(regime_allows("SHORT", [10, 10, 10, 12], cfg))
        self.assertFalse(regime_allows("LONG", [12, 12, 12, 9], cfg))
        self.assertTrue(regime_allows("LONG", [12, 12, 12, 9], {"regime_filter": {"enabled": False}}))

    def test_time_stop_closes_stale_trade(self):
        cfg = copy.deepcopy(CFG)
        cfg["rescan"]["time_stop_hours"] = 24
        cfg["rescan"]["time_stop_min_peak_roe_pct"] = 5.0
        opened = datetime(2026, 1, 1, tzinfo=timezone.utc)
        pos = dict(symbol="T", direction=LONG, entry=100.0, leverage=2, stop=95.0, qty=1.0,
                   opened=opened.isoformat(), peak_roe=2.0, best_price=101.0)
        self.assertEqual(assess(pos, 100.5, [0, 0, 0], cfg, opened + timedelta(hours=30)).action, CLOSE)
        pos["peak_roe"] = 2.0
        self.assertNotEqual(assess(pos, 100.5, [0, 0, 0], cfg, opened + timedelta(hours=10)).action, CLOSE)


class AutoAttentionTests(unittest.TestCase):
    def test_set_source_replaces_only_that_feed(self):
        with tempfile.TemporaryDirectory() as d:
            st = AttentionStore(Path(d) / "a.json")
            st.add("ENJ", "manual", "bull")
            st.set_source("coingecko_trending", ["VVV", "SOL"])
            st.set_source("coingecko_trending", ["SOL", "PONS"])
            sig = st.signals()
            self.assertEqual(set(sig), {"ENJUSDT", "SOLUSDT", "PONSUSDT"})
            self.assertEqual(sig["ENJUSDT"].sources, ["manual"])



class HttpRetryTests(unittest.TestCase):
    def test_read_timeout_is_retried(self):
        import socket
        from unittest import mock
        from amagent import binance_public as bp
        calls = {"n": 0}
        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"ok": 1}'
        def fake(req, timeout=0):
            calls["n"] += 1
            if calls["n"] < 3:
                raise socket.timeout("The read operation timed out")
            return Resp()
        with mock.patch.object(bp.urllib.request, "urlopen", fake), mock.patch.object(bp.time, "sleep", lambda s: None):
            self.assertEqual(bp.http_json("https://example.invalid/x"), {"ok": 1})
        self.assertEqual(calls["n"], 3)

    def test_no_retry_when_retries_zero(self):
        import socket
        from unittest import mock
        from amagent import binance_public as bp
        calls = {"n": 0}
        def fake(req, timeout=0):
            calls["n"] += 1
            raise socket.timeout("timed out")
        with mock.patch.object(bp.urllib.request, "urlopen", fake), mock.patch.object(bp.time, "sleep", lambda s: None):
            with self.assertRaises(OSError):
                bp.http_json("https://example.invalid/order", method="POST", retries=0)
        self.assertEqual(calls["n"], 1)
