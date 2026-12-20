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

Paper state, journal and scan reports live in `data/paper/` (git-ignored).

## Live trading (testnet first)

```bash
export BINANCE_API_KEY=...     # testnet keys from testnet.binancefuture.com
export BINANCE_API_SECRET=...
python3 -m amagent --live scan --trade --dry-run
python3 -m amagent --live run
```

Mainnet requires **both** `"live": {"testnet": false}` in a config override **and**
`AMAGENT_ALLOW_MAINNET=1`. Use a dedicated sub-account with only the capital you can lose,
futures-only API permissions and no withdrawal rights.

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
