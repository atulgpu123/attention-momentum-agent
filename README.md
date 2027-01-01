# attention-momentum-agent

An attention-first momentum trading agent for USDT-margined perpetual futures.

It looks for tokens that are **getting attention** (social buzz you feed it, the 24h gainers list,
open interest piling in), checks them against **live market data** (momentum, liquidity, funding,
volume velocity), scores them, and opens trades with **hard risk limits**. Open positions are
re-evaluated every 15 minutes: winners are held while the trend favours them and scaled out of
gradually when it turns.

> **Paper trading by default.** Live orders go to the Binance futures **testnet** unless you
> explicitly switch to mainnet *and* set an environment flag. This is an experiment, not financial
> advice. Leveraged futures can lose more than you expect, fast.

## How it works

```
 attention list (you)  ─┐
 24h gainers list      ─┼─► candidates ─► features ─► score ─► direction + leverage
 OI divergence scan    ─┘                                      │
                                                               ▼
                         (optional) Claude veto ─► risk guard ─► size ─► open (+ exchange stop)
                                                                               │
                         every 15 min: rescan ─► HOLD / scale out / close ◄────┘
```

### 1. Discovery
| Source | Why |
|---|---|
| **Attention list** — tokens you flag from Binance Square, X, Telegram, news (`attention add`) | Attention leads price for small/new coins. Two independent sources count more than one. Entries expire after 24h. |
| **24h gainers** among liquid perps | Coins already being pushed tend to keep moving: "protect your stop and ride". |
| **OI divergence** | Open interest up sharply while price is flat = positioning before a move. |

The agent does not scrape social sites; you (or another tool) feed the attention list.

### 2. Scoring (`amagent/scoring.py`)
| Signal | Points |
|---|---|
| Attention (1 / 2+ sources) | +1 / +2 |
| Gainers list (top 5 / top N) | +3 / +2 |
| OI divergence (OI ≥ +20% / 48h, price within ±5%) · OI rising with price | +3 · +1 |
| 7d momentum in trade direction | +2 / +1 / −2 |
| Futures 24h volume (heavy / adequate / thin → **gated**) | +2 / +1 / −1 |
| Funding paid to us (extreme / mild) · against us | +2 / +1 · −1 |
| Volume velocity (last 15m vs normal) moving our way · dead | +2 / +1 · −1 |
| Young listing (≤180d) or high ATR | +1 |
| Pullback inside an uptrend | +1 |

`≥11` → STRONG_CANDIDATE (5x), `≥7` → CANDIDATE (3x), else WATCHLIST. Thin volume or no clear
direction always caps at WATCHLIST. By default only STRONG candidates are traded.

**Direction:** strongly negative funding (shorts paying) → LONG; falling 7d with crowded longs, or
falling with bearish attention → SHORT; otherwise follow the 7d trend.

### 3. Risk (`amagent/risk.py`)
- Max 5x leverage; the **first trade ever is capped at 3x**.
- Stop on the exchange at entry (survives the process dying).
- Two stop modes: `percent` (default, 4% from entry) or `fixed` (size the trade so hitting the
  stop loses a fixed dollar amount).
- Coins listed < 7 days get a 1.75x wider stop (new listings whipsaw).
- Max 20% of balance as margin per trade, max 5 concurrent positions, max 10 trades/day.
- Daily loss ≥ 10% → pause until tomorrow. Weekly drawdown ≥ 20% → pause 7 days + review.
- `kill` closes everything and disables trading until `resume`.

### 4. Rescan (`amagent/rescan.py`)
Every 15 minutes per position, using the last three closed 4h candles:
- Trend still in our favour (2 of 3) → **hold**, ratcheting the stop: breakeven at +5% ROE,
  entry+3% at +10%, 5% trailing at +20%.
- In profit but the trend turned → **sell a slice**: 5% / 10% / 15% depending on the profit stage.
- ROE fell from ≥20% to <10% between scans → sell 50%.
- Runner with three 4h candles against it → close.
- Within 30% of the liquidation distance → close.
- Losing but above the stop → hold; the stop does its job.

### 5. Optional Claude review (`--llm`)
Before opening trades, Claude can review the picked candidates and **veto** any that look like a
late, exhausted or manipulated move. It can only remove trades, never add them or raise size.
Requires `pip install anthropic` and credentials: `ant auth login` (or set `ANTHROPIC_API_KEY`).
Uses `claude-opus-5-5` at low effort with server-side refusal fallback; change in `config`.

## Quick start

Python 3.9+, no required dependencies.

```bash
# score the market right now (read-only, public data)
python3 -m amagent scan --why 5

# feed attention you saw on social feeds
python3 -m amagent attention add PEPE WIF --source square --sentiment bull
python3 -m amagent attention add WIF --source x --sentiment bull
python3 -m amagent attention list

# paper trade once, then look
python3 -m amagent scan --trade            # or --trade --dry-run
python3 -m amagent status
python3 -m amagent rescan

# run continuously (scan every 30m, rescan every 15m, stop checks every minute)
python3 -m amagent run

# emergency
python3 -m amagent kill
python3 -m amagent resume
```

Paper state, journal and scan reports live in `data/paper/` (testnet: `data/testnet/`, mainnet: `data/live/`; all git-ignored).

## Backtest

```bash
python3 -m amagent backtest                 # 180 days, 150 most-traded perps (config: backtest.*)
python3 -m amagent backtest --days 90 --top 80
python3 -m amagent backtest --symbols BTCUSDT,ETHUSDT,SOLUSDT
```

Replays the scanner, risk guard and rescan hour by hour on real Binance history
(hourly candles, actual funding settlements, open interest where still available).
Signals use data up to a bar's close and fill at the **next** bar's open; stops are checked
against each bar's high/low and gaps fill at the open; fees, slippage and funding are charged.
Output (`data/backtests/<time>/`): `report.json`, `trades.csv`, `equity.csv`.
The report includes self-checks: PnL identity (balance = start + sum of trade PnL) and
look-ahead (no entry before its signal). History is cached in `data/history/`.

Known gaps vs live: no attention signal (no historical data exists), hourly rescan instead of
15-minute, velocity from 1h bars, OI only for the last ~30 days, and the universe is *today's*
most-traded coins, so coins that collapsed and were delisted are missing (survivorship bias makes
results look better than reality).

### One-year walk-forward (365 days to 2026-12-20, 200 most-traded perps + 73 delisted, $1,000 start)

Each quarter is run on its own, so one lucky quarter cannot hide the others. Returns in %.
"Without best 3" removes the three most profitable trades; the 90% range is a bootstrap over trades.

| Setup | Q1 | Q2 | Q3 | Q4 | Year | Worst drawdown | Trades | Without best 3 | 90% range |
|---|---|---|---|---|---|---|---|---|---|
| Previous defaults | -11.0 | +4.1 | +15.0 | +62.6 | +72 | 26 | 184 | +1 | -22 … +173 |
| BTC trend filter (20-day average) | -1.4 | -9.6 | +18.2 | +11.9 | +17 | 20 | 82 | -13 | -21 … +58 |
| Skip coins up >10% in 24h | +16.8 | +13.7 | -8.6 | -2.1 | +19 | 14 | 84 | -13 | -23 … +67 |
| Let winners run (no partial sells, 10% trailing stop) | +8.1 | -1.7 | +19.9 | +33.8 | +76 | 24 | 168 | -3 | -22 … +187 |
| Skip coins up >20% in 24h | +1.7 | -2.4 | +52.4 | +27.4 | +91 | 34 | 317 | +6 | -37 … +227 |
| **New defaults: let winners run + skip >20%** | **-1.1** | **+5.1** | **+53.2** | **+26.9** | **+109** | 30 | 283 | -7 | -46 … +283 |
| Same at 1% risk per trade | -1.6 | +2.4 | +24.8 | +16.2 | +48 | 17 | 283 | +4 | -15 … +119 |

Also tested, no effect or worse: time stops (24h/72h), 3 or 8 max positions, BTC 50-day filter,
wider or tighter volatility stops.

**Verdict: good enough for paper and demo trading, not for real money.** The new defaults have the
best middle quarter and the mildest worst quarter, but every version still depends on a few large
winners (removing the best three trades leaves roughly zero), and the 90% range includes a 46% loss.
Run it on paper or demo money for at least 4–8 weeks and compare live results with these numbers
before risking anything; if you do go live, start at 1% risk per trade (`risk.risk_per_trade_pct`).

### Trailing stop (tested 2026-12-21) and weekly self-tuning

Fourteen trailing-stop settings were compared over 3 years (Binance, 12 quarters), and the
leaders re-checked on Bybit and against neighbouring settings. New default: **trail 7.5% below
the best price, starting from +20% ROE, without the "sell half after a give-back" rule.**

| Setting | Median quarter | Worst quarter | 3 years | Worst drawdown | Without best 3 | Bybit 1y (median / worst / dd) |
|---|---|---|---|---|---|---|
| Old: trail 10% from +40% ROE | +3.9 | -15.9 | +143 | 31 | +60 | +12.4 / -17.1 / 27 |
| **New: trail 7.5% from +20% ROE** | **+7.9** | **-11.4** | **+196** | **25** | **+93** | **+12.3 / -13.7 / 24** |
| Trail 15% from +40% | +6.9 | -11.5 | +219 | 30 | +93 | +21.7 / -22.2 / 35 (fails Bybit) |
| Trail 5% (too tight) | +4.5 | -14.3 | +101 | 31 | +34 | — |
| Trail 25% (too loose) | +4.6 | -16.8 | +120 | 36 | -6 | — |

The gain is mostly in the bad times (worst quarter, drawdown); the good quarters are similar.

Backtest quarters move by up to ~10 points when the window shifts by a day, so the choice was
re-checked on four 3-year windows ending 0-3 days apart. The new trail won on all four
(median quarter +6.5…+7.9 vs +2.7…+4.7, worst quarter -11.4…-15.7 vs -15.9…-21.9,
drawdown 25 vs 31 every time). The weekly tuner now judges every candidate on three windows
shifted by 0, 24 and 48 hours and needs it to pass on all three.

**Weekly self-tuning** (`amagent/tuner.py`, `python3 -m amagent tune`, scheduled by
`deploy/install-tuner-macos.sh` for Sundays 04:00): re-tests the current settings against
one-step changes to the trail, when it starts, the breakeven point, the stop width and the
no-chase filter on the latest year, and adopts at most one change, only if it raises the
median quarter by 1 point or more without worsening the worst quarter, the drawdown, the
profit without the best three trades or the total. The best one or two then have to be confirmed, no
worse on every check, on 3 years of Binance data and on a year of Bybit data: the first live
run adopted a looser no-chase filter that looked great over the latest year but had worse
bad quarters over 3 years and on Bybit, so it was reverted and this step added. It never
touches risk per trade, leverage or position count. Adopted settings live in `data/learned.json` (`tune --show`,
`tune --revert`), every run is logged in `data/learned_history.jsonl` and sent to Telegram,
along with how much of their best profit the backtest's and the paper agent's trades kept.
The Lana forward test ignores learned settings.

### Three-year walk-forward (Binance, 1,095 days to 2026-12-20, 12 quarters run separately)

| Setup | Median quarter | Worst quarter | Losing quarters | 3 years | Worst drawdown | Without best 3 | 90% range |
|---|---|---|---|---|---|---|---|
| **1% risk per trade (default)** | +3.9 | -15.9 | 4 of 12 | +143 | 31 | +60 | -19 … +307 |
| 2% risk per trade | +8.6 | -26.0 | 5 of 12 | +394 | 48 | +101 | -122 … +916 |

Quarterly returns at 1% risk: +29.6, +2.2, +10.0, -1.8, +0.5, -15.9, +59.3, -6.8, -4.7, +5.7, +29.0, +9.1.
Unlike the one-year test, the profit no longer depends on a few trades (+60% without the best
three), which is the best evidence so far that the edge is real. 1% stays the default: 2% roughly
triples the return but its bad-case range goes past a total loss.

Funding carry (short perp + hold spot while funding is rich) over the same three years: +12%,
almost all in the first year's hot market, worst drawdown under 1%. Not worth running in quiet
markets like 2026.

### Bybit check (same year, Bybit prices, funding and open interest, 0.055% taker fee)

| Setup | Q1 | Q2 | Q3 | Q4 | Year | Worst drawdown | Without best 3 | 90% range |
|---|---|---|---|---|---|---|---|---|
| Let winners run + skip >20%, 2% risk | +90.8 | +31.6 | +23.7 | -23.2 | +126 | 44 | +14 | -130 … +384 |
| Lana's staged take-profit | +49.9 | -1.1 | +23.3 | -21.5 | +40 | 48 | -32 | -101 … +191 |
| Hold through drawdowns (15% trail) | +66.2 | +113.8 | +6.9 | -33.9 | +139 | 52 | -174 | -259 … +618 |
| **Same at 1% risk (current default)** | **+51.7** | **+13.9** | **+10.8** | **-17.1** | **+55** | **27** | **+5** | **-43 … +158** |

**Default since 2026-12-20: 1% risk per trade.** On both exchanges it is the only setup that
stays profitable without its three best trades and has the smallest bad-case range (Binance:
+48%/yr, worst drawdown 17%; Bybit: +55%/yr, 27%). The last quarter lost money on Bybit for
every setup, so keep paper/demo trading before real money.

### Earlier results (180 days to 2026-12-20, 150 most-traded perps, $1,000 start)

| Setup | Return | Worst drawdown | Trades | Without best 3 trades |
|---|---|---|---|---|
| Original rules (4% stop, 5x, chase every gainer) | **-49%** | 69% | 179 | — |
| **Current defaults** (volatility stop, 2% risk/trade, 2x, skip coins up >15% in 24h) | **+54%** | 15% | 83 | +0.4% |
| Scoring profile v2 (tiered momentum scoring, 5x) | **-84%** | 86% | 1,219 | -97% |
| BTC buy-and-hold, same window | -26% | | | |

How the defaults were chosen: settings were tuned on the first 120 days only and checked on
the last 60 days, which the tuning never saw (in-sample +19% / out-of-sample +30%).

**Read this before trusting it:** almost all of the profit comes from a handful of runners
(without the best three trades the result is flat), $94 of it is funding received, there are only
83 trades, and the universe has survivorship bias. Treat it as "the risk controls work and there
may be an edge", not as proof. Paper-trade or testnet it for weeks before any real money.

## Scoring profiles
- `v1` (default): the signal families described above, with the no-chase filter.
- `v2`: tiered momentum-continuation scoring (short-term movers, entry timing on 5m/1m,
  micro/macro volume velocity, tiered 5/8/12% stops; see `amagent/scoring_v2.py`). Select it with
  `{"scoring": {"profile": "v2"}}`. It marks most gainers as strong and lost money in the backtest.
  It is kept for research, not for trading.

## Safeguards
- **Capital cap:** `risk.max_capital_usd` limits the balance used for sizing, whatever the
  account holds.
- **Startup consistency check:** with `--live`, `run` compares exchange positions with the local
  records and refuses to start if they disagree.
- **No naked positions:** if the exchange stop cannot be placed, the new position is closed at once.
- **Pauses never extend themselves:** a daily/weekly pause runs its course once.
- **Paper realism:** slippage (`paper.slippage_bps`), taker fees and 8-hourly funding are applied.

## Alerts (Telegram)
Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` and the agent sends opens, closes, pauses,
kill/resume, reconcile problems and loop errors (`alerts.events`). Create a bot with @BotFather,
message it once, then read your chat id from `https://api.telegram.org/bot<TOKEN>/getUpdates`.

## Run it 24/7
- **macOS:** `./deploy/install-macos.sh` (paper) or `./deploy/install-macos.sh --live` with keys
  exported. macOS blocks background services from reading ~/Downloads, so the installer copies the
agent to `~/.amagent/app` and runs it from there (state and logs in `~/.amagent/app/data/`;
check it with `cd ~/.amagent/app && python3 -m amagent status`). Re-run the installer after
code changes. Remove with `./deploy/uninstall-macos.sh`. A sleeping Mac pauses
  the agent; exchange stops still protect live positions.
- **Linux server:** `deploy/amagent.service` (systemd).
- **Docker:** `docker build -t amagent . && docker run -d --restart=always -v $PWD/data:/app/data --env-file .env amagent run`

## Live trading (testnet first)

```bash
export BINANCE_API_KEY=... BINANCE_API_SECRET=...   # testnet keys
python3 -m amagent --live smoke-test                # open, stop, move stop, scale out, close, verify
```


```bash
export BINANCE_API_KEY=...     # testnet keys from testnet.binancefuture.com
export BINANCE_API_SECRET=...
python3 -m amagent --live scan --trade --dry-run
python3 -m amagent --live run
```

Mainnet requires **both** `"live": {"testnet": false}` in a config override **and**
`AMAGENT_ALLOW_MAINNET=1`. Use a dedicated sub-account with only the capital you can lose,
futures-only API permissions and no withdrawal rights.

## Bybit (USDT perpetuals)

The same strategy runs on Bybit with `--exchange bybit` (or `"exchange": "bybit"` in a config
override). Scanner, scoring, risk and rescan are shared; only market data and the broker differ
(`amagent/bybit.py`, Bybit API v5).

```bash
python3 -m amagent --exchange bybit scan --why 3          # public data, no keys
python3 -m amagent --exchange bybit run                   # paper, state in data/bybit-paper/
python3 -m amagent --exchange bybit backtest --days 365   # Bybit's own prices, funding and OI
```

Demo trading (Bybit's simulated money, host `api-demo.bybit.com`):

1. In Bybit, switch to **Demo Trading** and create an API key there: Contracts orders and
   positions only, no withdrawals, IP whitelist on.
2. `./deploy/set-bybit.sh` asks for the key and secret with hidden input, saves them to
   `~/.amagent/bybit.env` (mode 600) and makes read-only checks.
3. `python3 -m amagent --exchange bybit --live smoke-test` runs open, stop, move stop,
   scale out and close with the minimum size, then checks nothing is left behind.
4. `python3 -m amagent --exchange bybit --live run` trades demo money (`data/bybit-demo/`).

Notes:
- Bybit publishes a year of hourly open-interest history and lists closed (delisted) perps,
  so Bybit backtests include OI and dead coins.
- Stock, ETF, commodity and forex perps are excluded.
- Taker fee 0.055% (`bybit.taker_fee`). Orders use one-way mode; the stop loss is attached to
  the entry order itself (position-level, mark price), so a position never exists without one.
- Real money needs `"bybit": {"demo": false}` **and** `AMAGENT_ALLOW_MAINNET=1`.

### Forward test: "Lana v1" on Bybit demo

`config/lana.json` + `amagent/scoring_lana.py` reproduce the rules from the photographed repo:
top 3 futures gainers, long only, 3x, stop 20% below entry, attention only ranks candidates,
her staged take-profit in the 15-minute rescan. 1,000 USDT of the demo balance, three slots.

```bash
./deploy/install-lana-macos.sh 10      # own service (com.amagent.lana), ends itself after 10 days
cd ~/.amagent/app && python3 -m amagent --config ~/.amagent/lana-run.json --live status
./deploy/uninstall-lana-macos.sh       # stop early (positions stay open; use `kill` to close)
```

Lana v2 (`config/lana-v2.json`) keeps her entries but sizes by risk: stop from volatility
(5-20%), each stop-out costs 2% of the pot (~$20 instead of ~$200), plus a 24h time stop.
Schedule any Lana config as its own demo or paper run:

```bash
./deploy/install-lana-run-macos.sh lana-v2-paper config/lana-v2.json paper 10 2026-12-30T18:20:00Z
./deploy/install-lana-run-macos.sh lana-v2-demo  config/lana-v2.json demo  10   # waits for com.amagent.lana to stop
```

Results so far (demo forward test, loss-fix backtests, v1 vs v2): [research/LANA.md](research/LANA.md).

Backtested, these rules lost 95-100% over the year and on her own dates (3-11 Apr 2026);
the forward test checks that on live prices. Don't share the demo account with other runs:
the agent refuses to start if Bybit holds positions it doesn't know about.

## Configuration

Everything (thresholds, limits, intervals) is in `config/default.json`. Override any subset:

```bash
python3 -m amagent --config my.json scan
```
```json
{ "risk": { "stop_mode": "fixed", "fixed_loss_usd": 15, "trade_verdicts": ["STRONG_CANDIDATE", "CANDIDATE"] } }
```

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

## Limitations
- Attention comes from what you feed it; there is no social scraping or sentiment NLP.
- OI-divergence pre-scan uses 24h price change as the "price hasn't moved" proxy.
- The rescan model is a simple trend heuristic, not a calibrated probability model.
- Paper fills ignore slippage and funding payments.
- The liquidation estimate ignores maintenance margin; real liquidation comes earlier.
- No backtester yet: paper-trade for a while before trusting any of this.
