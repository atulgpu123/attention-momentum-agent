import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from amagent.agent import Agent
from amagent.attention import AttentionSignal, AttentionStore
from amagent.broker import PaperBroker
from amagent.config import DEFAULT_CONFIG, load_config
from amagent.risk import size_position, sizing_balance
from amagent.scoring import LONG, NONE, SHORT, STRONG, WATCHLIST, score_candidate
from amagent.state import StateStore
from tests.test_core import feat

LANA = str(Path(DEFAULT_CONFIG).parent / "lana.json")


class LanaSelectionTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(LANA)

    def test_config_merges_on_defaults(self):
        c = self.cfg
        self.assertEqual((c["scoring"]["profile"], c["exchange"], c["bybit"]["demo"]), ("lana", "bybit", True))
        self.assertEqual(c["instance"], "bybit-lana-demo")
        self.assertIn("volume_gate_usd", c["scoring"])          # defaults kept
        self.assertEqual(c["rescan"]["stage1_sell_frac"], 0.05)  # her staged take-profit

    def test_top3_gainer_is_bought_long_3x_with_20pct_stop(self):
        r = score_candidate(feat(chg_24h_pct=40.0), None, 2, self.cfg)
        self.assertEqual((r.verdict, r.direction, r.leverage, r.stop_pct), (STRONG, LONG, 3, 20.0))

    def test_outside_top3_or_not_a_gainer_is_skipped(self):
        for rank in (4, None):
            r = score_candidate(feat(), None, rank, self.cfg)
            self.assertEqual((r.verdict, r.direction, r.leverage), (WATCHLIST, NONE, 0))

    def test_never_short_even_when_falling(self):
        r = score_candidate(feat(chg_24h_pct=-5.0, chg_7d_pct=-30.0), None, 1, self.cfg)
        self.assertEqual(r.direction, NONE)

    def test_short_losers_extension(self):
        self.cfg["lana"]["short"] = "losers"
        r = score_candidate(feat(chg_24h_pct=-25.0), None, None, self.cfg, loser_rank=1)
        self.assertEqual((r.verdict, r.direction, r.leverage, r.stop_pct), (STRONG, SHORT, 3, 20.0))
        self.assertEqual(score_candidate(feat(chg_24h_pct=-25.0), None, None, self.cfg, loser_rank=4).direction, NONE)
        self.assertEqual(score_candidate(feat(chg_24h_pct=40.0), None, 1, self.cfg).direction, LONG)  # longs kept
        self.cfg["lana"]["long"] = False
        self.assertEqual(score_candidate(feat(chg_24h_pct=40.0), None, 1, self.cfg).direction, NONE)

    def test_fade_shorts_the_gainers(self):
        self.cfg["lana"]["short"] = "fade"
        r = score_candidate(feat(chg_24h_pct=40.0), None, 1, self.cfg)
        self.assertEqual((r.direction, r.stop_pct), (SHORT, 20.0))

    def test_chase_cap(self):
        self.cfg["lana"]["max_24h_pct"] = 40.0
        self.assertEqual(score_candidate(feat(chg_24h_pct=60.0), None, 1, self.cfg).direction, NONE)
        self.assertEqual(score_candidate(feat(chg_24h_pct=30.0), None, 1, self.cfg).direction, LONG)

    def test_v2_loss_rules(self):
        c = load_config(str(Path(DEFAULT_CONFIG).parent / "lana-v2.json"))
        r = score_candidate(feat(chg_24h_pct=40.0), None, 1, c)
        self.assertEqual((r.direction, r.leverage, r.stop_pct), (LONG, 3, None))
        for atr in (6.0, 20.0, 60.0):   # stop from volatility, clamped 5-20%; a stop-out costs ~$20
            s = size_position(sizing_balance(50_000.0, c["risk"]), 10.0, LONG, 3, c["risk"],
                              atr_pct=atr, stop_pct_override=r.stop_pct)
            self.assertTrue(8.0 <= s.stop_price <= 9.5)
            self.assertAlmostEqual(s.risk_usd, 20.0)
        self.assertEqual((c["rescan"]["time_stop_hours"], c["rescan"]["time_stop_min_peak_roe_pct"]), (24, 5.0))

    def test_losers_ignored_when_short_off(self):
        r = score_candidate(feat(chg_24h_pct=-25.0), None, None, self.cfg, loser_rank=1)
        self.assertEqual(r.direction, NONE)

    def test_attention_ranks_first(self):
        hot = AttentionSignal("A", ["coingecko_trending"], 0, 0)
        a = score_candidate(feat(), hot, 3, self.cfg)
        b = score_candidate(feat(), None, 1, self.cfg)
        self.assertGreater(a.score, b.score)
        bear = AttentionSignal("A", ["x"], 0, 1)
        self.assertLess(score_candidate(feat(), bear, 3, self.cfg).score, b.score)

    def test_sizing_uses_1000_of_the_demo_balance_in_three_slots(self):
        r = self.cfg["risk"]
        s = size_position(sizing_balance(50_000.0, r), 10.0, LONG, 3, r, stop_pct_override=20.0)
        self.assertAlmostEqual(s.margin, 330.0)
        self.assertAlmostEqual(s.notional, 990.0)
        self.assertAlmostEqual(s.stop_price, 8.0)
        self.assertAlmostEqual(s.risk_usd, 198.0)   # ~ her "fixed ~200U loss"


class FakeClient:
    def futures_prices(self):
        return {"AUSDT": 12.0}


class AgentLoopTests(unittest.TestCase):
    def make(self, stop_at=None):
        cfg = load_config(LANA)
        cfg["loop"]["stop_at"] = stop_at
        d = Path(tempfile.mkdtemp())
        store = StateStore(d / "state.json", 1000.0)
        broker = PaperBroker(store, 0.0005, 0)
        return Agent(cfg, FakeClient(), broker, AttentionStore(d / "att.json", 24), d / "reports"), broker

    def test_scheduled_end_closes_positions_and_returns(self):
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        agent, broker = self.make(past)
        broker.open("AUSDT", LONG, 10, 10.0, 3, 8.0)
        agent.run_forever()   # returns instead of looping forever
        self.assertEqual(agent.store.data["positions"], {})
        self.assertEqual(len(agent.store.data["closed"]), 1)
        self.assertGreater(agent.store.data["closed"][0]["realized"], 0)  # 10 -> 12

    def test_safety_check_kills_on_mismatch(self):
        agent, broker = self.make()
        broker.reconcile = lambda: ["AUSDT: agent thinks it is open, exchange has no position"]
        agent._safety_check()
        self.assertTrue(agent.store.data["killed"])

    def test_safety_check_leaves_trading_on_when_records_agree(self):
        agent, broker = self.make()
        agent._safety_check()
        self.assertFalse(agent.store.data.get("killed"))


if __name__ == "__main__":
    unittest.main()


class WakeTests(unittest.TestCase):
    def test_rescan_runs_right_after_a_long_gap(self):
        from unittest import mock
        agent, broker = AgentLoopTests().make()
        calls = {"rescan": 0}
        clock = {"t": 1_000_000.0}
        agent.rescan = lambda: calls.__setitem__("rescan", calls["rescan"] + 1) or []
        agent.scan = lambda: []
        agent.settle_funding = lambda: None
        steps = iter([0, 60, 3 * 3600])   # second tick 1 min later, third after a 3h sleep
        def fake_sleep(sec):
            try:
                clock["t"] += next(steps)
            except StopIteration:
                raise KeyboardInterrupt
        with mock.patch("amagent.agent.time.time", lambda: clock["t"]), \
                mock.patch("amagent.agent.time.sleep", fake_sleep):
            with self.assertRaises(KeyboardInterrupt):
                agent.run_forever()
        self.assertEqual(calls["rescan"], 2)   # at start, and immediately after the 3h gap
