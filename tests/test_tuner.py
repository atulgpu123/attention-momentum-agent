import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from amagent import config as config_mod
from amagent import tuner
from amagent.config import load_config
from amagent.history import HOUR_MS
from tests.test_backtest import T0, cfg_loose, make_series

ROOT = Path(__file__).resolve().parents[1]


class CandidateTests(unittest.TestCase):
    def test_one_step_moves_inside_bounds_and_never_risk(self):
        cfg = load_config(learned=False)
        c = tuner.candidates(cfg)
        self.assertIn("current", c)
        for name, over in c.items():
            self.assertLessEqual(len(over), 1, name)
            for k, v in over.items():
                self.assertNotIn(k, tuner.NEVER)
                if k in tuner.SEARCH and v is not None:
                    lo, hi, step = tuner.SEARCH[k]
                    self.assertTrue(lo <= v <= hi, name)
                    self.assertAlmostEqual(abs(v - float(tuner._get(cfg, k))), step)
        self.assertIn("rescan.trail_pct 7.5 -> 5", c)
        self.assertIn("rescan.trail_pct 7.5 -> 10", c)
        self.assertIn("rescan.emergency_from_roe_pct None -> 20.0", c)

    def test_bounds_stop_the_search(self):
        cfg = load_config(learned=False)
        cfg["rescan"]["trail_pct"] = 5.0
        names = tuner.candidates(cfg)
        self.assertNotIn("rescan.trail_pct 5 -> 2.5", names)
        self.assertIn("rescan.trail_pct 5 -> 7.5", names)

    def test_breakeven_never_after_profit_lock(self):
        cfg = load_config(learned=False)
        cfg["rescan"]["stage1_roe_pct"] = 20.0
        cfg["rescan"]["stage2_roe_pct"] = 20.0
        self.assertFalse(any(n.startswith("rescan.stage1_roe_pct 20 -> 25") for n in tuner.candidates(cfg)))


class AdoptionRuleTests(unittest.TestCase):
    T = {"min_gain_pct": 1.0, "max_dd_increase_pct": 1.0}
    CUR = {"median_q": 5.0, "worst_q": -10.0, "max_dd": 25.0, "ex_best3": 50.0, "total": 100.0}

    def test_clear_improvement_passes(self):
        c = dict(self.CUR, median_q=7.0, worst_q=-9.0, max_dd=24.0, ex_best3=60.0, total=120.0)
        self.assertEqual(tuner.passes(c, self.CUR, self.T), [])

    def test_each_check_can_block(self):
        good = dict(self.CUR, median_q=7.0)
        for change in ({"median_q": 5.5}, {"worst_q": -10.5}, {"max_dd": 26.5},
                       {"ex_best3": 49.0}, {"total": 99.0}):
            self.assertNotEqual(tuner.passes(dict(good, **change), self.CUR, self.T), [], change)


    def test_must_pass_on_every_shifted_window(self):
        good = dict(self.CUR, median_q=7.0)
        cur = {"windows": [self.CUR, self.CUR, self.CUR]}
        self.assertEqual(tuner.passes_all({"windows": [good, good, good]}, cur, self.T), [])
        fails = tuner.passes_all({"windows": [good, dict(good, worst_q=-12.0), good]}, cur, self.T)
        self.assertEqual(len(fails), 1)
        self.assertTrue(fails[0].startswith("window 2:"))


class LearnedConfigTests(unittest.TestCase):
    def test_layering_and_lana_opt_out(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "learned.json"
            f.write_text(json.dumps({"rescan": {"trail_pct": 12.5}}))
            with mock.patch.object(config_mod, "LEARNED_FILE", f):
                self.assertEqual(load_config()["rescan"]["trail_pct"], 12.5)
                self.assertEqual(load_config(learned=False)["rescan"]["trail_pct"], 7.5)
                lana = load_config(str(ROOT / "config" / "lana.json"))
                self.assertEqual(lana["rescan"]["trail_pct"], 5.0)        # her rules, untouched
                user = Path(d) / "u.json"
                user.write_text(json.dumps({"rescan": {"trail_pct": 9.0}}))
                self.assertEqual(load_config(str(user))["rescan"]["trail_pct"], 9.0)  # user wins
            with mock.patch.object(config_mod, "LEARNED_FILE", Path(d) / "missing.json"):
                self.assertEqual(load_config()["rescan"]["trail_pct"], 7.5)


class GivebackTests(unittest.TestCase):
    def test_share_of_best_profit_kept(self):
        trades = [
            {"direction": "LONG", "entry": 100, "exit": 104, "leverage": 5, "peak_roe": 40.0},   # kept 20/40
            {"direction": "SHORT", "entry": 100, "exit": 97, "leverage": 5, "peak_roe": 20.0},  # kept 15/20
            {"direction": "LONG", "entry": 100, "exit": 99, "leverage": 5, "peak_roe": 2.0},    # ignored
        ]
        g = tuner.giveback(trades)
        self.assertEqual(g["trades"], 2)
        self.assertAlmostEqual(g["median_share_kept"], 0.625, delta=0.006)


class TuneRunTests(unittest.TestCase):
    def run_tune(self, force_pass=None, fail_confirm=False):
        n = 24 * 60
        series = {
            "UPUSDT": make_series("UPUSDT", [100 * (1.003 ** i) * (1 + 0.02 * ((i // 30) % 2)) for i in range(n)]),
            "DNUSDT": make_series("DNUSDT", [100 * (0.999 ** i) for i in range(n)]),
            "FLUSDT": make_series("FLUSDT", [100 + (i % 7) * 0.3 for i in range(n)]),
        }
        cfg = cfg_loose()
        cfg["tuning"].update(days=40, quarters=4, confirm=[
            {"exchange": "binance", "days": 50, "quarters": 5}, {"exchange": "bybit", "days": 40, "quarters": 4}])
        end = T0 + n * HOUR_MS
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            with mock.patch.object(tuner, "DATA_DIR", d), \
                    mock.patch.object(tuner, "LEARNED_FILE", d / "learned.json"), \
                    mock.patch.object(tuner, "HISTORY_FILE", d / "hist.jsonl"), \
                    mock.patch.object(tuner, "load_series", lambda *a, **k: series), \
                    mock.patch.object(tuner.time, "time", lambda: end / 1000):
                if force_pass:
                    real = tuner.passes_all
                    def patched(c, cur, t):
                        if c["name"] != force_pass:
                            return real(c, cur, t) or ["x"]
                        confirming = t["min_gain_pct"] == 0.0
                        return ["worse on the longer test"] if (confirming and fail_confirm) else []
                    with mock.patch.object(tuner, "passes_all", patched):
                        rep = tuner.tune(cfg, workers=1)
                else:
                    rep = tuner.tune(cfg, workers=1)
                learned = json.loads((d / "learned.json").read_text()) if (d / "learned.json").exists() else None
                hist = (d / "hist.jsonl").read_text().splitlines()
        return rep, learned, hist

    def test_full_run_reports_every_candidate(self):
        rep, learned, hist = self.run_tune()
        names = {r["name"] for r in rep["results"]}
        self.assertIn("current", names)
        self.assertEqual(len(names), len(tuner.candidates(cfg_loose())))
        for r in rep["results"]:
            self.assertEqual(len(r["quarters"]), 4)
            self.assertEqual(len(r["windows"]), 3)          # shifts 0 / 24 / 48 h
        self.assertEqual(len(hist), 1)
        if rep["adopted"] is None:
            self.assertIsNone(learned)
        self.assertIn("Weekly strategy check", tuner.summary(rep))

    def test_adopts_exactly_one_change(self):
        rep, learned, _ = self.run_tune(force_pass="rescan.trail_pct 7.5 -> 10")
        self.assertEqual(rep["adopted"], "rescan.trail_pct 7.5 -> 10")
        self.assertEqual(learned, {"rescan": {"trail_pct": 10.0}})
        self.assertIn("ADOPTED", tuner.summary(rep))


    def test_confirmation_can_veto(self):
        rep, learned, hist = self.run_tune(force_pass="rescan.trail_pct 7.5 -> 10", fail_confirm=True)
        self.assertIsNone(rep["adopted"])
        self.assertIsNone(learned)
        self.assertTrue(rep["confirmations"])
        self.assertIn("rejected", tuner.summary(rep))

    def test_confirmation_runs_on_both_windows(self):
        rep, learned, _ = self.run_tune(force_pass="rescan.trail_pct 7.5 -> 10")
        self.assertEqual([c["window"]["exchange"] for c in rep["confirmations"]], ["binance", "bybit"])


if __name__ == "__main__":
    unittest.main()
