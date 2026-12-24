# The "Lana" strategy: rules, tests and verdict

## Where it comes from

Screenshots of another project's strategy notes describe an AI-run account ("Lana") that
reportedly grew 100 USDT to 48,000 USDT in 8 days (3–11 April 2026) and to ~300,000 USDT
by day 14. The only evidence of those numbers is the trader's own social media posts. The
notes themselves never measured profit and loss; "compute hypothetical PnL" was still on
their to-do list.

Notes worth keeping in mind when reading the claim:
- the notes say she traded on someone else's futures account
- the AI asked for phone screenshots because they look "more believable" to retail traders
- growing a follower count was part of the plan from the first day
- the trader herself credits most of the result to luck

## The rules (v1, as documented)

| Rule | v1 | Later versions |
|---|---|---|
| What to buy | coins hot on Binance Square **and** on the futures gainers list | same |
| Direction | long only, follow the trend, never flip | same |
| Stop loss | 20% below entry, set at entry | a fixed ~200 USDT loss per trade |
| Leverage | maximum | maximum |
| Exits | none specified | 15-minute rescan; staged take-profit (sell 5% / 10% / 15% per cycle as profit grows, stop to breakeven, then +3%, 5% trailing stop as a runner; sell half if profit falls from >20% to <10%) |
| New coins | — | wider stops for coins listed under 7 days |

Square heat has no history anyone can download, so it can't be backtested. The gainers list
can: it is every perp ranked by its 24h change, rebuilt here for every past hour from candles.
Square's "Most Searched" and "Rapid Riser" coins are mostly the ones already pumping.

## Code in this repo

| File | What it is |
|---|---|
| `amagent/scoring_lana.py` | the selection rules as a scoring profile (`"profile": "lana"`) |
| `config/lana.json` | full Lana setup: top 3 gainers, long, 3x, 20% stop, staged take-profit, 1,000 USDT in 3 slots |
| `research/lana_backtest.py` | standalone backtest of v1 and its variants, plus every-8-day-window test |
| `deploy/install-lana-macos.sh` | runs the forward test as its own service, ends itself after N days |
| `tests/test_lana.py` | selection, sizing, scheduled end, safety stop |

Why 3x and not "maximum": with a 20% stop, any leverage above ~5x is liquidated before the
stop is reached (the backtest models this). 3 slots of ~330 USDT margin at 3x put ~198 USDT
at risk per stop, close to her "fixed ~200U" version.

## Backtest 1: v1 rules over a year (Binance, 365 days to 2026-12-20)

100 USDT start, fees + slippage + funding, liquidations, 73 delisted coins included, gainers
with at least $20M of 24h volume. "8-day windows" start a fresh 100 USDT account on each of
357 days and run it for 8 days.

| Variant | Year | Best 8 days | Median 8 days | 8-day runs that lost >50% | Runs ≥ 480x |
|---|---|---|---|---|---|
| Top gainer, all-in, 20% stop, 3x (v1 as written) | −99.4% | 14.6x | 0.50x | 177 / 357 | 0 |
| + 20% trailing stop | −99% | 35.9x | 0.34x | 213 | 0 |
| + exit after 24h | −99% | 64.7x | 0.17x | 251 | 0 |
| + trailing, 5x | −100% | 13.4x | 0.01x | 280 | 0 |
| + trailing, 10x (her "200U loss" version) | −100% | 48.0x | 0.00x | 344 | 0 |
| Top 3 gainers, 20% stop + trailing, 3x | −87% | 9.8x | 0.70x | 107 | 0 |

On her own dates (3–11 April 2026) the same rules turned 100 USDT into 0–4.55 USDT, except
the top-3 version (295 USDT, 2.95x). No version reached 480x in any 8-day window of the year.

## Backtest 2: her take-profit spec inside our strategy (quarterly walk-forward)

Same year, our selection and sizing, only the exits changed (returns in %):

| Setup | Q1 | Q2 | Q3 | Q4 | Year | Worst drop | Without best 3 trades |
|---|---|---|---|---|---|---|---|
| Our defaults (let winners run, 10% trail) | −1.1 | +5.1 | +53.2 | +26.9 | +109 | 30 | −7 |
| Her staged take-profit spec | +1.7 | −2.4 | +52.4 | +27.4 | +91 | 34 | +6 |
| "Hold through drawdowns" (15% trail, no panic sell) | +15.0 | +39.1 | +27.7 | 0.0 | +108 | 32 | −24 |
| Our defaults at 1% risk per trade | −1.6 | +2.4 | +24.8 | +16.2 | +48 | 17 | +4 |

Her exit rules are reasonable; her entry rules (chase the top gainer at high leverage) are
what lose the money.

## Forward test (running)

Lana v1 with her staged take-profit, on Bybit **demo** money: 20 Dec 2026 18:04 UTC to
30 Dec 2026 18:04 UTC. Telegram alerts on every open and close, and a summary at the end.

```bash
cd ~/.amagent/app && python3 -m amagent --config ~/.amagent/lana-run.json --live status
```

Results go in the table below when it ends.

| | |
|---|---|
| Trades | (pending) |
| Realized P&L on 1,000 USDT | (pending) |
| Worst drop | (pending) |

## Verdict so far

The 480x claim does not survive testing: the documented rules lose almost everything over a
year and on the claimed dates, and never come close to 480x in any 8-day window. A few lucky
trades at maximum leverage, or selective posting, explain the claim better than a repeatable
edge. The forward test checks this on live prices.

## Short extension (tested 25 Dec 2026)

`lana.short = "losers"` also shorts the top-3 24h losers; `"fade"` shorts the top gainers;
`lana.long = false` drops longs. Same sizing ($1000, 3 slots, 3x, 20% stop, her staged exits),
quarterly walk-forward, `research/lana_short_backtest.py`. Full-period return / worst quarter:

| variant | Binance 1y | Bybit 1y | Binance 3y |
|---|---|---|---|
| A long gainers (Lana v1) | -99 / -110 | +643 / -106 | -100 / -99 |
| B long gainers + short losers | -70 / -99 | -103 / -103 | -93 / -99 |
| C short losers only | -99 / -99 | -99 / -100 | -99 / -100 |
| D short top gainers (fade) | -100 / -100 | -101 / -104 | -100 / -102 |
| E A + BTC 20d trend filter | -94 / -99 | -105 / -95 | -100 / -99 |
| F B + BTC 20d trend filter | +140 / -99 | -101 / -100 | -100 / -100 |

Verdict: shorts do not rescue it. Every variant wipes out its capital in at least one quarter
on every dataset; the losses come from the 20% stop at 3x against small staged profits, not
from the direction. Off by default.
