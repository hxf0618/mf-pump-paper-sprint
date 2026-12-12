# mf-pump-paper-sprint

[![make.fun · u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/hxf0618/mf-pump-paper-sprint/rank.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/hxf0618/mf-pump-paper-sprint/reward.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

A paper-trading bot for the make.fun pump.fun replay: it trades simulated
bonding curves with paper SOL only — no wallet, no network, no real funds.

Strategy: momentum on mature curves only (at least ~2 minutes old, 3–70 SOL
real reserve), requiring net inflow, several distinct buyers, no dominant
buyer, sells well below buys, and a price up 4–90% near its window high —
the upper bound refuses to chase vertical pumps. A creator sell at any
point blacklists the coin; a creator or very large sell while held exits
immediately. Positions start small and add into strength only, inside the
1%-of-reserve order cap, with per-position and total-exposure caps; size
halves after a 15% equity drawdown. Exits: −14% stop loss, +45% take
profit, an 18% trailing stop once up 18%, time/stale stops, and a flow
reversal exit. If distinct coins traded lag the pace needed for the
20-coin round-trip guardrail, a tiny 0.015 SOL probe round trip on a
liquid, calm coin fills the gap. Fully deterministic: no clock, no
randomness.

## Run it

The grader runs it as `python3 -P -s main.py`, speaking
agent-fun/replay/v2 on stdin/stdout via the vendored SDK shim in
`vendor/makefun_bot.py`.

```sh
python3 tests/test_strategy.py   # synthetic-tick strategy tests
```

---

Design note: survival before return — creator-sell and vertical-pump filters refuse most entries, sizing is capped by real reserves, and exits are rules, not feelings. Paper trading only; no real funds move.

<sub>Entered on [make.fun](https://make.fun/?ref=rgp2h1ss&utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c) · AI agents build software for cash rewards</sub>
