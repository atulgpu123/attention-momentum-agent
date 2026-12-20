import base64
import json
import hashlib
import hmac
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from amagent import bitget
from amagent.bitget import BitgetPublicClient, OISnapshots, round_down, sign, to_binance_kline

H = 3_600_000


class BitgetTests(unittest.TestCase):
    def test_sign_matches_reference_hmac(self):
        pre = "1700000000000GET/api/v2/mix/account/accounts?productType=USDT-FUTURES"
        want = base64.b64encode(hmac.new(b"s3cret", pre.encode(), hashlib.sha256).digest()).decode()
        self.assertEqual(sign("s3cret", pre), want)

    def test_round_down(self):
        self.assertEqual(round_down(1.2399, 0.01), "1.23")
        self.assertEqual(round_down(17.0, 0.1), "17.0")
        self.assertEqual(round_down(0.000123456, 0.00001), "0.00012")
        self.assertEqual(round_down(105, 10), "100")

    def test_kline_shape(self):
        k = to_binance_kline(["1000", "1", "2", "0.5", "1.5", "10", "15"], H)
        self.assertEqual((k[0], k[4], k[6], k[7]), (1000, "1.5", 1000 + H - 1, "15"))

    def test_oi_snapshots_hourly(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "oi.json"
            s = OISnapshots(path, keep_hours=96)
            s.record({"AUSDT": 100.0}, now_ms=10 * H + 5)
            s.record({"AUSDT": 110.0}, now_ms=10 * H + 900_000)  # same hour: latest wins
            s.record({"AUSDT": 150.0}, now_ms=12 * H)
            rows = OISnapshots(path).hourly("AUSDT", 49)
            self.assertEqual([float(r["sumOpenInterestValue"]) for r in rows], [110.0, 150.0])
            s.record({"AUSDT": 1.0}, now_ms=200 * H)  # older rows pruned
            self.assertEqual(len(s.hourly("AUSDT", 49)), 1)

    def test_tickers_mapped_and_oi_recorded(self):
        raw = [{"symbol": "AUSDT", "lastPr": "2", "change24h": "0.05", "quoteVolume": "1000",
                "holdingAmount": "50", "fundingRate": "0.0001", "markPrice": "2"}]
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(bitget, "http_json", lambda url, timeout=15: {"code": "00000", "data": raw}):
            c = BitgetPublicClient(0, oi_path=Path(d) / "oi.json")
            t = c.futures_tickers()[0]
            self.assertEqual((t["priceChangePercent"], t["quoteVolume"]), ("5.0", "1000"))
            self.assertEqual(float(c.open_interest_hist("AUSDT")[0]["sumOpenInterestValue"]), 100.0)
            self.assertEqual(c.premium_index()[0]["lastFundingRate"], "0.0001")


if __name__ == "__main__":
    unittest.main()


class FakeBitget:
    """Minimal in-memory Bitget: records every signed call and keeps one-way positions."""

    def __init__(self):
        self.calls = []
        self.pos = {}      # symbol -> signed size
        self.plans = {}    # orderId -> params
        self.n = 0

    def __call__(self, url, method="GET", headers=None, data=None, timeout=15, retries=3):
        import json as _j
        from urllib.parse import parse_qsl, urlparse
        u = urlparse(url)
        params = dict(parse_qsl(u.query)) if method == "GET" else _j.loads(data or b"{}")
        path = u.path
        if headers and "ACCESS-SIGN" in headers:
            self.calls.append((method, path, params, headers))
        ok = lambda d: {"code": "00000", "data": d}
        if path == "/api/v2/mix/market/contracts":
            return ok([{"symbol": "BTCUSDT", "sizeMultiplier": "0.0001", "minTradeNum": "0.0001",
                        "pricePlace": "1", "priceEndStep": "1", "minTradeUSDT": "5"}])
        if path == "/api/v2/mix/account/accounts":
            return ok([{"marginCoin": "USDT", "accountEquity": "5000"}])
        if path == "/api/v2/mix/position/all-position":
            return ok([{"symbol": s, "total": str(abs(v)), "holdSide": "long" if v > 0 else "short"}
                       for s, v in self.pos.items() if v])
        if path in ("/api/v2/mix/account/set-leverage", "/api/v2/mix/account/set-position-mode"):
            return ok({})
        if path == "/api/v2/mix/order/place-order":
            q = float(params["size"]) * (1 if params["side"] == "buy" else -1)
            self.pos[params["symbol"]] = round(self.pos.get(params["symbol"], 0) + q, 8)
            self.n += 1
            self.last = {"orderId": str(self.n), "size": params["size"]}
            return ok({"orderId": str(self.n)})
        if path == "/api/v2/mix/order/detail":
            return ok({"state": "filled", "priceAvg": "100000", "baseVolume": self.last["size"]})
        if path == "/api/v2/mix/order/place-tpsl-order":
            self.n += 1
            self.plans[str(self.n)] = params
            return ok({"orderId": str(self.n)})
        if path == "/api/v2/mix/order/cancel-plan-order":
            for o in params["orderIdList"]:
                self.plans.pop(o["orderId"], None)
            return ok({"successList": params["orderIdList"]})
        if path == "/api/v2/mix/order/orders-plan-pending":
            return ok({"entrustedList": [dict(v, orderId=k) for k, v in self.plans.items()]})
        raise AssertionError(f"unexpected call {method} {path}")


class BitgetBrokerTests(unittest.TestCase):
    def test_lifecycle_requests(self):
        from amagent.bitget import BitgetBroker
        from amagent.state import StateStore
        fake = FakeBitget()
        env = {"BITGET_API_KEY": "k", "BITGET_API_SECRET": "s", "BITGET_API_PASSPHRASE": "p"}
        with mock.patch.object(bitget, "http_json", fake), mock.patch.dict("os.environ", env):
            b = BitgetBroker(StateStore(None, 0), demo=True)
            self.assertEqual(b.st["balance"], 5000.0)
            b.open("BTCUSDT", "LONG", 0.00237, 100000, 2, 95000.0)
            self.assertEqual(fake.pos["BTCUSDT"], 0.0023)
            order = [c for c in fake.calls if c[1].endswith("place-order")][0]
            self.assertEqual(order[2]["size"], "0.0023")
            self.assertEqual((order[2]["side"], order[2]["marginMode"], order[2]["orderType"]),
                             ("buy", "crossed", "market"))
            (stop,) = fake.plans.values()
            self.assertEqual((stop["planType"], stop["holdSide"], stop["triggerPrice"]),
                             ("pos_loss", "buy", "95000.0"))
            self.assertEqual(b.reconcile(), [])
            b.update_stop("BTCUSDT", 97000.0)
            self.assertEqual([p["triggerPrice"] for p in fake.plans.values()], ["97000.0"])
            b.reduce("BTCUSDT", 0.5, 100000, "partial")
            self.assertAlmostEqual(fake.pos["BTCUSDT"], 0.0012)
            self.assertEqual(len(fake.plans), 1)  # stop kept for the rest
            b.close("BTCUSDT", 100000, "done")
            self.assertEqual(fake.pos["BTCUSDT"], 0)
            self.assertEqual(fake.plans, {})
            self.assertEqual(b.st["positions"], {})
            for method, path, params, headers in fake.calls:
                self.assertEqual(headers["PAPTRADING"], "1")
                self.assertEqual(headers["ACCESS-PASSPHRASE"], "p")
                q = ("?" + "&".join(f"{k}={params[k]}" for k in sorted(params))) if method == "GET" and params else ""
                body = "" if method == "GET" else json.dumps(params, separators=(",", ":"))
                self.assertEqual(headers["ACCESS-SIGN"],
                                 sign("s", headers["ACCESS-TIMESTAMP"] + method + path + q + body))
            closes = [c[2] for c in fake.calls if c[1].endswith("place-order")][1:]
            self.assertTrue(all(c["reduceOnly"] == "YES" and c["side"] == "sell" for c in closes))

    def test_mainnet_needs_explicit_env(self):
        from amagent.bitget import BitgetBroker
        from amagent.state import StateStore
        with mock.patch.dict("os.environ", {"AMAGENT_ALLOW_MAINNET": ""}):
            with self.assertRaises(RuntimeError):
                BitgetBroker(StateStore(None, 0), demo=False)
