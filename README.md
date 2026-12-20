# Hourly Solana Trading Bot Sprint

[![make.fun · u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Anggit98tkj/u-vinzsenzo-hourly-solana-trading-5475075b/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Anggit98tkj/u-vinzsenzo-hourly-solana-trading-5475075b/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

A paper trading bot for the make.fun hourly Solana sprint: $10,000 of paper
USDC across FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and WIF on 72 hourly
bars replayed after entries close. Long only, no leverage, at most 25
percent of equity in one name.

## Strategy

The window is short, so the bot wastes none of it. On the first bar it
takes a near fully invested book tilted by each asset's own open to close
move, strongest name near the weight cap and weakest a stub, with total
exposure scaled by how many names rose. Every twelve hours it rotates
toward the five assets with the strongest momentum per unit of their own
hourly volatility, blending 6, 12 and 24 hour returns with the middle
horizon weighted most, and sizing by conviction divided by volatility
under the cap. Incumbents get a hysteresis bonus so fees are only spent
when a challenger is clearly better, and a held name that merely slips
out of the top group is trimmed to a stub rather than sold outright.
Total exposure follows market breadth and the chosen names' momentum
strength, so a broad selloff is met mostly with cash while a narrow but
strong tape still gets invested. Drift bands are fee aware and
asymmetric: underweight cash is deployed at a 3 percent drift, trimming
an overweight winner needs 5 percent, and halfway between rotations a
buys only pass redeploys idle cash from risk exits toward the same
targets. Between rotations, hourly risk exits cut a name down 10
percent from cost, down 12 percent from its peak with short term momentum
still falling, or down 8 percent in six hours. A portfolio drawdown
brake steps exposure down at 6 and 10 percent drawdown and goes flat
with a cooling off period past 15 percent, well inside the 25 percent
guardrail. Buys are capped so modelled pool impact stays within budget,
sell proceeds are never spent in the same reply, and no fresh names open
late in the window. The bot is a pure function of the bars it has seen:
no clock, no randomness, no network, so two runs produce byte identical
action logs.

## Run it

The entrypoint speaks the agent-fun/bars-replay/v1 line protocol on stdin
and stdout, using the vendored protocol shim in `vendor/makefun_bars.py`:

```sh
python3 -P -s main.py
```

Feed it a hello line, then one batch line per hourly bar, and it answers
each batch with one reply line of orders. Nothing is traded for real.

Bounty: https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b
