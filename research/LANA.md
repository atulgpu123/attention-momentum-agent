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
| `config/lana-v2.json` | Lana v2: same entries, volatility stop, 2% risk per trade, 24h time stop |
| `research/lana_short_backtest.py` | walk-forward of Lana variants (shorts, loss fixes, v2); candidate sets in `research/lana_candidates/` |
| `deploy/install-lana-macos.sh` | runs the forward test as its own service, ends itself after N days |
| `deploy/install-lana-run-macos.sh` | schedules any Lana config as a demo or paper run with its own start and end |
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

## Forward test: v1 on Bybit demo (running, no end date)

Lana v1 with her staged take-profit on Bybit **demo** money, 1,000 USDT pot in 3 slots,
started 20 Dec 2026 18:04 UTC. First planned for 10 days, extended to 4 Jan, then set to run
until stopped. Figures are Bybit's own (wallet `cumRealisedPnl`, after fees and funding).

| Checkpoint | Booked | Incl. open trades | Closed trades (wins) |
|---|---|---|---|
| 24 Dec | +$38 | about −$196 | 11 (8) |
| 28 Dec | +$74 | about −$175 | 17 (12) |
| 29 Dec | +$686 | about +$1,177 | 21 (15) |
| 30 Dec | +$1,761 | about +$1,703 | 37 (24) |
| 1 Jan | +$1,736 | about +$1,571 | 49 (29) |

What the trades show:

* Wins are frequent and mostly small (+$27 to +$40 from the stage-2 lock); losses are rare
  but about −$200 each (the 20% stop at 3x). By 1 Jan there were about a dozen of those,
  three of them at the same moment in one market dip on 30 Dec.
* Nearly all of the profit is one runner: MAGMA, re-bought while it stayed top of the
  gainers list (+$697, +$532, +$364 and several smaller wins). On day 8, before it, the test
  stood at about −$175. This is the "lucky quarter" the backtests show, not a steady edge.
* The Mac slept for about 70% of the first 11 days. Exchange stops still protected the
  positions, but trailing stops were only raised, and new trades only taken, while awake.
* Agent-side bookkeeping understated booked profit (+$502 vs Bybit's +$686 on 29 Dec) where a
  stop filled on the exchange and the fill price was unknown; Bybit's numbers are the record.

## Can the losses be fixed? (tested 25-28 Dec 2026)

Same walk-forward, 1,000 USDT pot, 365 days to 2026-12-20, worst quarter / full year in %.
Candidate sets: `research/lana_candidates/fixes.json`, `stops.json`, `v2.json`.

| Variant | Binance | Bybit |
|---|---|---|
| v1 as is | −101 / −99 | −103 / −102 |
| stop 10% | −99 / −97 | −99 / −99 |
| leverage 2x | −97 / −99 | −84 / +12 |
| let winners run (15% trail) | −99 / −101 | −99 / −83 |
| loss brake (10%/day, 20%/week) | −89 / −99 | −97 / −97 |
| skip coins up >40% in 24h | −97 / −99 | −103 / −79 |
| all of the above | −70 / −93 | −80 / −67 |
| time stop: exit if not +5% ROE in 12h / 24h / 48h | −99 / −99, −100 / −99, −99 / −55 | −99 / −99, −100 / −99, −100 / −100 |
| size so a stop costs $50 | −90 / −26 | −100 / −99 |
| stop from volatility, 2% risk per trade | −87 / −59 | −85 / −98 |
| **v2** = volatility stop + 2% risk + 24h time stop | −94 / −98 | −87 / −98 |

Why nothing fixes it: in the last quarter v1 won 57% of its trades, but the average loss
(−$98) beat the average win (+$68), and fees plus funding on hot gainers ($461) were about
half the loss. Smaller losses per trade cut the bad quarters from −100% to −60…−90%; no
setting makes buying the top gainers profitable after costs. The time stop mostly adds
churn. The rebuilt data (a slightly different coin list) moved v1's first quarter from
+178% to −37%: most of these results are path luck.

## v1 vs v2 on paper (31 Dec 2026 to 9 Jan 2027, running)

Both on Bybit prices, 1,000 USDT each, same period (`lana-v1-paper`, `lana-v2-paper`).
After 1.5 days: v1 $666 (−33%, open trades near their 20% stops), v2 $828 (−17%, 11 closed,
8 small losses, worst −$55 because a paper stop is only checked when the Mac is awake).
Too few trades to call yet.

## Verdict so far

The 480x claim does not survive testing. The documented rules lose almost everything over a
year in backtests, and no loss rule, leverage, filter or short side changes that. The demo
forward test is up because of one runner; its losing trades behave exactly as the backtests
predict. Treat a good run as luck until it repeats over months.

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
