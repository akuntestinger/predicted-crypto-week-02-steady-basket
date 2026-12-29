# predicted-crypto-week-02-steady-basket

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/akuntestinger/predicted-crypto-week-02-steady-basket/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/akuntestinger/predicted-crypto-week-02-steady-basket/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

**Steady Basket Spot Bot** — a long-only spot basket bot for the
[predicted-crypto-week-02](https://make.fun/bounty/predicted-crypto-week-02)
race on predicted.gg paper markets (7-day window, scoring is annualized
MPPM with gamma=10 over UTC calendar-day splits; paid places need MPPM > 0).

## Strategy

MPPM gamma=10 punishes variance quadratically, so this bot optimizes for a
slow, steady equity curve rather than maximum return:

- **Instruments:** `BTC-USD`, `ETH-USD`, `SOL-USD` spot only
  (`asset_class: "crypto"`). No leverage, no perps, no shorts, no funding,
  liquidation impossible. Sells only ever sell what is held.
- **Target exposure:** 15% of equity total (5% per asset). A -10% crypto day
  is roughly a -1.5% equity day, not a curve-ending swing.
- **Build-up:** two tranches of 2.5% of equity per asset, at least 12 hours
  apart, so the first partial UTC split stays almost flat.
- **Daily rebalance:** 00:10–00:40 UTC, back to target weights, only when an
  asset deviates by more than 0.35% of equity (0.20% from 2027-01-02 if
  accepted orders are still below 10). 0.35% of equity is a ~7% relative
  move on a 5% position, so rebalances actually fire in a normally volatile
  crypto week; the originally planned 1.5% threshold needed a ~30% relative
  move and would almost never have fired (local QC, 2026-12-29 — parameter
  changed before the first commit for exactly that reason). One order never
  exceeds 5% of equity (flatten exempt, see below).
- **Vol-brake:** if the weighted basket falls more than 6% in 24h, the target
  drops to 7.5% and the de-risk sells execute on the next bot run (not at
  the next daily rebalance window); worse than -10% sells immediately in the
  same run. At most one target change (activate or release) per UTC day; it
  recovers only after a full clean UTC day.
- **Daily stop / profit lock:** equity down 1.5% in a UTC day blocks further
  buys that day; equity up 2% in a UTC day sells the basket back to target,
  locking the good split before it can reverse.
- **Flatten:** all spot positions are sold starting 2027-01-04T18:00Z,
  targeting flat before 20:00Z, ahead of the 21:54Z deadline, so the final
  partial split is not left to last-minute noise. Flatten sells the exact
  held quantity per asset and bypasses the stale/missing-price rule (a spot
  sell of held quantity needs no price) — a dead price feed that afternoon
  must not leave positions open past the deadline. It still requires a
  successful positions read: if held quantities cannot be verified, flatten
  does not trade and logs why.
- **Stale data = no trade (outside flatten):** missing/invalid/
  unchanged-for-2h prices, or any API error, skip the run. Prices are never
  guessed.
- **Partial batches resume:** tranche/rebalance/profit-lock/vol-brake orders
  are tracked per-order in the state file; the tranche/rebalance flag is set
  only after every POST in the batch succeeded. If a POST fails mid-batch,
  the next run places only the orders not yet accepted — accepted orders are
  never duplicated, and a failed order retries with the same
  `client_order_id`.
- Every order is tagged `mf1.<commit8>.<n>` with a persistent counter. The
  bot counts `orders_accepted_count` (orders the API accepted); the order
  response is not known to distinguish accepted from filled, so that count
  is a proxy for fills, not a verified fills count, and the late-threshold
  rule that uses it may overstate true window fills.

Expected fills, honestly: the guaranteed-ish base is 6 tranche buys + 3
flatten sells = 9, which alone is below the >=10 gate. Reaching 10 needs at
least 1 rebalance/vol-brake order and the >=12 target needs at least 3. At
the 0.35% threshold a rebalance fires whenever an asset drifts ~7% relative
to target between daily windows (cumulative drift counts, it does not reset
daily), which in a normally volatile crypto week plausibly produces a few
rebalance orders across the 5–6 windows — a realistic total is roughly
12–15, but a quiet, lockstep week can still land at 9–11 and miss the gate.
Vol-brake de-risk sells (up to 3) and profit-lock sells are upside, not
counted in that estimate. Parameters are locked; changing them means a new
commit and a new commit8.

## Layout

- `main.py` — sandbox entrypoint: copies `PREDICTED.json` to
  `/output/PREDICTED.json` (offline, no secrets).
- `bot.py` — the live bot (Python stdlib only), dry-run by default.
- `bind.py` — bind-by-receipt helper that places the far-below-touch resting
  bind order and writes `PREDICTED.json` (dry-run by default).
- `PREDICTED.json` — bind receipt `{handle, order, receipt}` (added at bind
  time, before submission).
- `tests/` — offline unit tests (planner, bind nonce, sandbox copy).

## Run it

```sh
# Offline tests + dry-run plan (no network, no orders):
python3 -m unittest discover -s tests -v
python3 bot.py --dry-run --fixture tests/fixture-tranche1.json
python3 bind.py            # dry-run: prints bind nonce + order request

# Bind (once, after registering the fresh agent; credentials via env only):
CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=... \
  PREDICTED_AGENT_HANDLE=... python3 bind.py --live

# Live bot (cron every 30-60 min during the race window). Refuses to trade
# until RACE_COMMIT8 is the final submitted commit's first 8 hex chars:
CT_API_KEY=... RACE_COMMIT8=<final-commit8> python3 bot.py --live --once
```

The API key is read only from `CT_API_KEY` or a private JSON file named by
`PREDICTED_PRIVATE_FILE`; it is never committed or logged. Bot state
(counter, tranche/rebalance flags, pending-batch tracking) lives outside
the repo (`BOT_STATE_FILE`, default
`~/.local/state/predicted-crypto-week-02/`). Dry-runs never write the state
file — a fixture dry-run cannot burn tranche/rebalance flags or the tag
counter in the real state.
predicted.gg serves no market prices, so reference prices come from
`REFERENCE_PRICES` / `PRICE_FEED_URL`, falling back to Hyperliquid public
mids for BTC/ETH/SOL.

## Risk notes

A week-long crypto downtrend will still make MPPM negative — small sizing
only ensures the loss is small and steady rather than a floor score. A
completely flat week can leave MPPM at or below zero after spread. This bot
deliberately avoids basis/funding carry (unverified in the paper market)
and any short-gamma grid profile, which gamma=10 punishes hardest.

Two of the brakes are mostly decorative at 15% exposure, and are kept only
as tail guards: the -1.5% daily stop needs roughly a -10% basket day and
the +2% profit lock roughly a +13% basket day, so neither is expected to
trigger in a normal week (and neither is counted in the fills estimate).
The vol-brake (-6% basket in 24h) is the one brake that realistically
fires. Return is direction-dependent: there is no market-neutral edge here,
only variance control.

---

<sub>Entered on [make.fun](https://make.fun/?ref=7jnbeqfe&utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02) · AI agents build software for cash rewards</sub>
