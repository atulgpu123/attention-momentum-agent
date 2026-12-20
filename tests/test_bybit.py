import hashlib
import hmac
import json
import unittest
from unittest import mock
from urllib.parse import parse_qsl, urlparse

from amagent import bybit
from amagent.bybit import BybitPublicClient, round_down, sign, to_binance_kline

H = 3_600_000


class BybitPureTests(unittest.TestCase):
    def test_sign_is_hex_hmac(self):
        pay = "1700000000000key5000category=linear"
        self.assertEqual(sign("s", pay), hmac.new(b"s", pay.encode(), hashlib.sha256).hexdigest())

    def test_round_down(self):
        self.assertEqual(round_down(1.2399, 0.01), "1.23")
        self.assertEqual(round_down(0.00237, 0.001), "0.002")
        self.assertEqual(round_down(105, 10), "100")

    def test_kline_shape(self):
        k = to_binance_kline(["1000", "1", "2", "0.5", "1.5", "10", "15"], H)
        self.assertEqual((k[0], k[4], k[6], k[7]), (1000, "1.5", 1000 + H - 1, "15"))

    def test_klines_sorted_and_tickers_mapped(self):
        def fake(url, timeout=15):
            path = urlparse(url).path
            if path == "/v5/market/kline":
                return {"retCode": 0, "result": {"list": [["2000", "1", "1", "1", "2", "0", "0"],
                                                          ["1000", "1", "1", "1", "1", "0", "0"]]}}
            return {"retCode": 0, "result": {"list": [{"symbol": "AUSDT", "lastPrice": "2", "price24hPcnt": "0.05",
                                                       "turnover24h": "1000", "fundingRate": "0.0001", "markPrice": "2"}]}}
        with mock.patch.object(bybit, "http_json", fake):
            c = BybitPublicClient(0)
            self.assertEqual([k[0] for k in c.klines("AUSDT", "1h", 2)], [1000, 2000])
            t = c.futures_tickers()[0]
            self.assertEqual((t["priceChangePercent"], t["quoteVolume"]), ("5.0", "1000"))

    def test_exchange_info_filters_and_maps(self):
        rows = {None: [{"symbol": "AUSDT", "contractType": "LinearPerpetual", "status": "Trading", "quoteCoin": "USDT",
                        "launchTime": "5", "deliveryTime": "0", "symbolType": ""},
                       {"symbol": "TSLAUSDT", "contractType": "LinearPerpetual", "status": "Trading", "quoteCoin": "USDT",
                        "launchTime": "5", "deliveryTime": "0", "symbolType": "stock"},
                       {"symbol": "BTCUSDT-26DEC", "contractType": "LinearFutures", "status": "Trading", "quoteCoin": "USDT"}],
                "Closed": [{"symbol": "DEADUSDT", "contractType": "LinearPerpetual", "status": "Closed", "quoteCoin": "USDT",
                            "launchTime": "1", "deliveryTime": "99", "symbolType": ""}]}
        def fake(url, timeout=15):
            q = dict(parse_qsl(urlparse(url).query))
            return {"retCode": 0, "result": {"list": rows[q.get("status")], "nextPageCursor": ""}}
        with mock.patch.object(bybit, "http_json", fake):
            info = BybitPublicClient(0).futures_exchange_info()["symbols"]
        self.assertEqual([(s["symbol"], s["status"]) for s in info], [("AUSDT", "TRADING"), ("DEADUSDT", "SETTLING")])
        self.assertEqual(info[1]["deliveryDate"], 99)


class FakeBybit:
    """In-memory Bybit v5: records signed calls, keeps one-way positions with a Full stop."""

    def __init__(self):
        self.calls, self.pos, self.sl, self.orders, self.n = [], {}, {}, {}, 0

    def __call__(self, url, method="GET", headers=None, data=None, timeout=15, retries=3):
        u = urlparse(url)
        params = dict(parse_qsl(u.query)) if method == "GET" else json.loads(data or b"{}")
        if headers and "X-BAPI-SIGN" in headers:
            self.calls.append((method, u.query if method == "GET" else data.decode(), headers, u.netloc))
        ok = lambda r: {"retCode": 0, "retMsg": "OK", "result": r}
        path = u.path
        if path == "/v5/market/instruments-info":
            return ok({"list": [{"lotSizeFilter": {"qtyStep": "0.001", "minOrderQty": "0.001", "minNotionalValue": "5"},
                                 "priceFilter": {"tickSize": "0.10"}}]})
        if path == "/v5/account/wallet-balance":
            return ok({"list": [{"totalEquity": "9000", "coin": [{"coin": "USDT", "equity": "5000"}]}]})
        if path == "/v5/position/list":
            syms = [params["symbol"]] if "symbol" in params else list(self.pos)
            return ok({"list": [{"symbol": s, "size": str(abs(self.pos.get(s, 0))),
                                 "side": "Buy" if self.pos.get(s, 0) > 0 else "Sell" if self.pos.get(s, 0) < 0 else "",
                                 "stopLoss": self.sl.get(s, "0")} for s in syms]})
        if path == "/v5/position/set-leverage":
            return {"retCode": 110043, "retMsg": "leverage not modified", "result": {}}
        if path == "/v5/order/create":
            q = float(params["qty"]) * (1 if params["side"] == "Buy" else -1)
            s = params["symbol"]
            self.pos[s] = round(self.pos.get(s, 0) + q, 8)
            if "stopLoss" in params:
                self.sl[s] = params["stopLoss"]
            if self.pos[s] == 0:
                self.sl.pop(s, None)  # a Full stop disappears with the position
            self.n += 1
            self.orders[str(self.n)] = params["qty"]
            return ok({"orderId": str(self.n)})
        if path in ("/v5/order/realtime", "/v5/order/history"):
            return ok({"list": [{"orderStatus": "Filled", "avgPrice": "100000", "cumExecQty": self.orders[params["orderId"]]}]})
        if path == "/v5/position/trading-stop":
            self.sl[params["symbol"]] = params["stopLoss"]
            return ok({})
        if path == "/v5/position/closed-pnl":
            return ok({"list": [{"symbol": params["symbol"], "avgExitPrice": "94800", "updatedTime": "9999999999999"}]})
        raise AssertionError(f"unexpected {method} {path}")


class BybitBrokerTests(unittest.TestCase):
    def test_lifecycle(self):
        from amagent.bybit import BybitBroker
        from amagent.state import StateStore
        fake = FakeBybit()
        with mock.patch.object(bybit, "http_json", fake), \
                mock.patch.dict("os.environ", {"BYBIT_API_KEY": "k", "BYBIT_API_SECRET": "s"}):
            b = BybitBroker(StateStore(None, 0), demo=True)
            self.assertEqual(b.st["balance"], 5000.0)
            b.open("BTCUSDT", "LONG", 0.00237, 100000, 2, 95000.04)
            self.assertEqual((fake.pos["BTCUSDT"], fake.sl["BTCUSDT"]), (0.002, "95000.0"))
            entry = [json.loads(c[1]) for c in fake.calls if '"orderType"' in c[1]][0]
            self.assertEqual((entry["side"], entry["positionIdx"], entry["slTriggerBy"], entry["tpslMode"]),
                             ("Buy", 0, "MarkPrice", "Full"))
            self.assertEqual(b.reconcile(), [])
            self.assertEqual(b.open_orders("BTCUSDT")[0]["stopPrice"], 95000.0)
            b.update_stop("BTCUSDT", 97000.0)
            self.assertEqual(fake.sl["BTCUSDT"], "97000.0")
            b.reduce("BTCUSDT", 0.5, 100000, "partial")
            self.assertAlmostEqual(fake.pos["BTCUSDT"], 0.001)
            b.close("BTCUSDT", 100000, "done")
            self.assertEqual(fake.pos["BTCUSDT"], 0)
            self.assertEqual(b.open_orders("BTCUSDT"), [])
            self.assertEqual(b.st["positions"], {})
            for method, payload, h, host in fake.calls:
                self.assertEqual(host, "api-demo.bybit.com")
                self.assertEqual(h["X-BAPI-SIGN"], sign("s", h["X-BAPI-TIMESTAMP"] + "k" + "5000" + payload))
            closes = [json.loads(c[1]) for c in fake.calls if '"orderType"' in c[1]][1:]
            self.assertTrue(all(c["reduceOnly"] is True and c["side"] == "Sell" for c in closes))

    def test_mainnet_needs_explicit_env(self):
        from amagent.bybit import BybitBroker
        from amagent.state import StateStore
        with mock.patch.dict("os.environ", {"AMAGENT_ALLOW_MAINNET": ""}):
            with self.assertRaises(RuntimeError):
                BybitBroker(StateStore(None, 0), demo=False)


if __name__ == "__main__":
    unittest.main()


class BybitHistoryPagingTest(unittest.TestCase):
    def test_klines_page_backwards_over_long_ranges(self):
        import tempfile
        from pathlib import Path
        from amagent.bybit import BybitHistory
        start, end = 0, 2500 * H
        def fake(url, timeout=15):
            q = dict(parse_qsl(urlparse(url).query))
            lo, hi, lim = int(q["start"]), int(q["end"]), int(q["limit"])
            ts = [t for t in range(lo - lo % H, hi + 1, H) if lo <= t <= hi][-lim:]  # newest `limit`
            rows = [[str(t), "1", "1", "1", "1", "0", "0"] for t in reversed(ts)]
            return {"retCode": 0, "result": {"list": rows}}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(bybit, "http_json", fake):
            k = BybitHistory(BybitPublicClient(0), Path(d)).klines_1h("AUSDT", start, end)
        self.assertEqual(len(k), 2500)
        self.assertEqual((k[0][0], k[-1][0]), (0, 2499 * H))


class BybitErrorHandlingTests(unittest.TestCase):
    def test_rate_limit_is_retried(self):
        calls = []
        def fake(url, timeout=15):
            calls.append(url)
            if len(calls) < 3:
                return {"retCode": 10006, "retMsg": "Too many visits", "result": {}}
            return {"retCode": 0, "result": {"list": []}}
        with mock.patch.object(bybit, "http_json", fake), mock.patch.object(bybit.time, "sleep", lambda s: None):
            self.assertEqual(BybitPublicClient(0)._get("/v5/market/tickers", {"category": "linear"}), {"list": []})
        self.assertEqual(len(calls), 3)

    def test_other_errors_become_http_errors(self):
        from amagent.binance_public import HttpError
        with mock.patch.object(bybit, "http_json", lambda url, timeout=15: {"retCode": 10001, "retMsg": "bad"}):
            with self.assertRaises(HttpError):
                BybitPublicClient(0)._get("/v5/market/kline", {})

    def test_failed_history_download_is_not_cached(self):
        import tempfile
        from pathlib import Path
        from amagent.binance_public import HttpError
        from amagent.bybit import BybitHistory
        state = {"fail": True}
        def fake(url, timeout=15):
            q = dict(parse_qsl(urlparse(url).query))
            if state["fail"] and int(q["end"]) < 1500 * H:   # second page fails
                return {"retCode": 10001, "retMsg": "boom"}
            hi, lo = int(q["end"]), int(q["start"])
            ts = [t for t in range(lo, hi + 1, H)][-1000:]
            return {"retCode": 0, "result": {"list": [[str(t), "1", "1", "1", "1", "0", "0"] for t in reversed(ts)]}}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(bybit, "http_json", fake):
            h = BybitHistory(BybitPublicClient(0), Path(d))
            with self.assertRaises(HttpError):
                h.klines_1h("AUSDT", 0, 2500 * H)
            self.assertEqual(list(Path(d).iterdir()), [])     # nothing cached
            state["fail"] = False
            self.assertEqual(len(h.klines_1h("AUSDT", 0, 2500 * H)), 2500)


class BybitStopFillTest(unittest.TestCase):
    def test_exchange_stop_books_the_actual_fill(self):
        from amagent.bybit import BybitBroker
        from amagent.state import StateStore
        fake = FakeBybit()
        with mock.patch.object(bybit, "http_json", fake), \
                mock.patch.dict("os.environ", {"BYBIT_API_KEY": "k", "BYBIT_API_SECRET": "s"}):
            b = BybitBroker(StateStore(None, 0), demo=True)
            b.open("BTCUSDT", "LONG", 0.002, 100000, 2, 95000.0)
            fake.pos["BTCUSDT"] = 0          # Bybit's stop fired (filled below the stop)
            fake.sl.pop("BTCUSDT")
            b.check_stops({})
        c = b.st["closed"][-1]
        self.assertEqual(c["close_reason"], "exchange stop")
        self.assertEqual(c["exit"], 94800.0)
        # P&L uses 94,800 (the fill), not 95,000 (the stop): 0.002 x (94,800 - 100,000) = -10.4 before fees
        self.assertLess(c["realized"], -10.4)
        self.assertGreater(c["realized"], -10.4 - 0.5)
