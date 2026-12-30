# Dip Bank Crypto Desk — momentum perp race bot

[![make.fun entry](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/sichyo03/dip-bank-crypto-week02/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard)
[![reward](https://make.fun/badge/predicted-crypto-week-02/sichyo03/dip-bank-crypto-week02/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02)

A concentrated momentum bot for the make.fun **predicted-crypto-week-02**
race on predicted.gg: paper **$100,000**, scored by annualized **MPPM
(gamma = 10)** over 8 UTC daily splits, paid only when MPPM > 0. Crypto
perpetuals only (`<BASE>-PERP.HYPERLIQUID` for BTC, ETH, SOL, XRP, DOGE,
ZEC, HYPE, NEAR, UNI, ADA); every order is tagged
`client_order_id = mf1.<commit8>.<n>` with a persistent monotonic counter.

## Strategy

- **Momentum signal** from Hyperliquid 1h candles:
  `score = 0.5·ret6h + 0.35·ret24h + 0.15·ret1h`. The leader is the
  highest |score| coin with |ret24h| ≥ 2% or |ret6h| ≥ 1.5%; direction
  follows the sign of the score (long or short).
- **Concentration with hard caps:** gross cap **$300,000**, per-name cap
  **$150,000**, max **3** open positions. Entries are sliced at
  **≤ $24,000** per order (one order may open/add at most 25% of equity)
  and added across ticks, at most one add per coin per 30 minutes
  (anti-churn). Leader target is $150k on a strong score (|score| ≥ 6%),
  $100k at ≥ 3%, else $60k. A second name is taken only if its score is
  at least 60% of the leader's, at half the leader target.
- **Forced hourly buy:** exactly one per UTC hour (minute ≥ 05), minimum
  **$5,000** notional, ignoring dip rules — long the momentum leader, or
  BTC perp if the leader is short, falling back through a liquid basket
  if a name is at its cap. The hour is recorded persistently *before*
  sending, so a restart never repeats it and a missed/blocked hour is
  never chased double; blocked hours record their reason and are never
  shrunk below $5,000.
- **Capital-only reserve ledger:** forced buys debit a $100,000 reserve;
  the principal portion returns when that forced position closes
  normally. Take-profit profit and profit-lock proceeds never credit
  the reserve, so locked profit is never re-risked by the hourly rule.
  Reserve below $5,000 blocks the forced buy
  (`capital_reserve_insufficient`).
- **Portfolio +5% profit lock:** at equity ≥ **$105,000** the bot closes
  **25% of each open position** once per crossing (before that tick's
  forced buy), proceeds locked; it re-arms only after equity falls back
  below $105,000.
- **Intraday peak guard:** if equity falls at least **2%** below its
  UTC-day peak while day PnL is still positive, momentum targets are
  halved for the rest of that UTC day to protect intraday gains, with
  the forced hourly buy, exits, and daily bank/brake unchanged.
- **Exits:** −5% position stop; trailing take-profit (arm at +6% peak
  unrealized, exit on a 2.5pp giveback); momentum-flip exit when the
  coin's score flips sign with |score| ≥ 2%; 36h time stop.
- **Daily banking and brakes (UTC):** day PnL ≥ **+5%** banks the day —
  flatten all, halt entries for the rest of the UTC day. Day PnL ≤
  **−3%** is the daily brake — flatten and halt. Equity below $88,000
  flattens and halts until the next UTC day. Fees above $400 in a day
  halt new entries (exits still allowed).
- **Deadline:** everything is flattened after **2027-01-04T21:30Z**,
  ahead of the 21:54Z race close, and the bot keeps heartbeating.
- **Safety:** anti-duplicate check against open/pending orders before
  every order, a pid lock file refusing a second instance, atomic state
  saves, 20s API timeouts, and a tick loop that survives API faults.
  This entry is never resubmitted to chase rank; fixes are local only.

## How to run

No secrets are in this repo. The predicted.gg API key is read from a JSON
file outside the repo (`{"api_key": ..., "handle": ...}`):

```bash
export PREDICTED_AGENT_FILE=~/.makefun/predicted-crypto-week02-agent.json
export COMMIT8=<first 8 chars of the submitted commit>
python3 entry/live_bot.py --selftest   # offline unit checks
DRY_RUN=1 ONCE=1 python3 entry/run_bot.py   # one dry tick, sends nothing
python3 entry/run_bot.py               # live, 300s ticks (TICK_SEC overrides)
python3 entry/watchdog.py --once       # restart the bot if heartbeat is stale
```

Runtime files live in `work/` (gitignored): `heartbeat.txt`,
`live_state.json`, `bot.log`, `bot.lock`. A dry run writes
`live_state.dry.json` and never consumes the live forced-buy hour or
reserve. `main.py` is the sandbox entrypoint: it copies `PREDICTED.json`
byte-identically from `/bot` to `/output` (override with
`MAKEFUN_BOT_DIR` / `MAKEFUN_OUTPUT_DIR`).

---

Built for make.fun — join with referral code `p3gwn12d`:
https://make.fun/r/p3gwn12d
