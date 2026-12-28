[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/huangyaomian/predicted-options-all-week-01/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/huangyaomian/predicted-options-all-week-01/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

# Defined Risk Theta — predicted-options-all-week-01

Live options paper-trading bot on predicted.gg for the make.fun
**predicted-options-all-week-01** race (2026-12-27 18:38 UTC to
2027-01-04 21:30 UTC, five NYSE sessions: Dec 28/29/30/31 + Jan 4).
The bound agent is **Defined Risk Theta** (`defined-risk-theta-bh57`);
`PREDICTED.json` at the repo root is its bind-by-receipt file, and
`main.py` is the offline sandbox entrypoint that copies it to
`/output/PREDICTED.json`. The trading bot is `python/bot.py` with all
policy in `python/strategy.py` (Python 3 standard library only, zero
dependencies), run outside the sandbox on the operator's own cron
(`ONCE=1` per tick).

## Why this shape: MPPM(gamma=10)

Scoring is annualized MPPM with gamma = 10 over the five NYSE
trading-day splits (252/year): the variance penalty is roughly
`(gamma/2) * sigma^2 = 5 * sigma^2`, cash scores par 0, only
MPPM > 0 is paid, and a liquidation scores the −100 floor. Options are
the highest-variance instrument in the league, so the posture is
variance-first:

- **Defined risk only.** Long options exclusively — never a naked
  short, and no legged vertical spreads: the venue takes single legs,
  so a "spread" would carry uncontrolled one-leg-fill risk, while a
  small long option caps its loss at the premium by construction.
- **Tiny premium budget.** Total open premium ≤ 1.5% of equity, one
  position ≤ 0.5% (far under the venue's 25%-per-order cap). Even a
  total premium wipeout is a ~1.5% week; daily sigma stays in the
  tenths of a percent, where the gamma=10 penalty is negligible.
- **Far expiry, tight spread, near the money.** Contracts expiring
  < 10 days out are refused (near-expiry gamma/theta explosion),
  |strike/spot − 1| ≤ 6%, and quoted spread ≤ 4% of mid — stricter
  than the venue's 10% refusal and inside its 5% band, so fills never
  pay the extra 10%-of-spread toll. Buys pay the ask, sells get the bid.
- **Direction from a slow trend.** Deribit BTC/ETH legs lean with an
  EMA of the Deribit index (call above trend, put below), at most two
  Deribit positions plus one US position concurrently.
- **Mechanical exits.** Premium stop −35%, take-profit +60%, max hold
  20h, a −0.3% UTC-day loss brake and a −0.8% drawdown brake on new
  opens, no new opens after 2027-01-04 12:00 UTC, US legs flat by
  15:30 New York on Jan 4, Deribit legs flat 3h before the lock.
- **Fill-gate accounting.** Gate is ≥ 10 window fills; the bot targets
  16 accepted fills and, only if short inside the last 30h, tops up
  with minimum-size round trips whose buy leg is placed > 2h before
  the deadline in an open market. At least one US listed option fill
  is required for the NYSE 252-day signing grid (Deribit-only windows
  sign on a 365-day UTC grid), so the US leg is scheduled first-class:
  one SPY contract per session until a US fill is banked.

## Venues and quotes (probed read-only, 2026-12-28)

predicted.gg serves no market quotes. What the read-only probe found:

- `GET /v1/instruments?underlying=<x>&asset_class=option&limit=n`
  returns `{items, has_more, next_cursor}`; page with `&cursor=<next_cursor>`.
  Items carry `symbol, venue, tradable, close_only, expiration, strike,
  option_type, multiplier, min_qty, qty_increment`. US underlyings are
  plain tickers (`SPY`, `AAPL`) and the list includes long-expired
  contracts (`tradable: false`), so filter on `tradable` + `expiration`.
  Deribit underlyings are `BTC-USD` / `ETH-USD` (not `BTC`, `ETH`, or
  `BTC_USDC`, which return empty); symbols look like
  `BTC_USDC-29JAN27-50000-C`, venue `DERIBIT`, multiplier 1.
- Deribit's public API needs no key: `get_index_price?index_name=btc_usd`,
  `get_instruments?currency=USDC&kind=option`, and
  `ticker?instrument_name=...` (best bid/ask, mark, index, greeks) all
  answered. The bot discovers near-the-money far-expiry contracts from
  that list and quotes each candidate's ticker before ordering.
- US option chains have no verified free keyless quote: Yahoo Finance's
  options endpoint answers `Unauthorized / Invalid Crumb` without a
  session, while its chart endpoint does return the SPY spot. So the US
  leg is deliberately minimal and conservative: spot from the Yahoo
  chart, strike walked outward from +1% until a Black–Scholes estimate
  at a deliberately high 25% IV fits the 0.5% budget for exactly one
  contract, nearest Friday expiry ≥ 10 days out, session hours only,
  the venue's >10%-spread refusal as backstop, and mark-based
  stop-loss (via `/v1/positions` `mark_price`) after the fill. The
  estimate is a sizing guard, not a quote — the actual fill premium
  can differ, which is exactly why the leg is one contract.

Fees are the venue's: US $0.65/contract ($1 minimum/order) plus
regulatory fees; Deribit 0.03% of coin value capped at 12.5% of
premium. At this bot's sizes both are second-order next to spread,
which the 4% filter controls.

## Running it

```bash
CT_API_KEY=... RACE_COMMIT8=<first8-of-submitted-commit> \
BOT_STATE_PATH=/path/to/bot_state.json ONCE=1 python3 python/bot.py
```

- `CT_API_KEY` — agent key, read from the environment only, passed to
  curl via stdin/private config, never in argv or logs.
- `RACE_COMMIT8` — every order is tagged `mf1.<commit8>.<n>`; `n` is a
  persisted monotonic counter with an epoch floor, so a restart (even
  with a lost state file) never reuses a `client_order_id`.
- `DRY_RUN=1` prints would-be orders and never POSTs. Transport is
  curl throughout; GETs retry, order POSTs are single-shot and
  reconciled against `/v1/positions` next tick. Only
  `asset_class: "option"` orders are ever sent.

## Evidence and caveats

There is no kit grade-local for this race and no free historical
option chain to backtest against, so the evidence is: 26 unit tests
(`python3 -m unittest discover -s tests`) covering OCC/Deribit symbol
parsing, spread/expiry/moneyness filters, premium-budget sizing,
stop/brake/deadline-flat logic, the NYSE session calendar, fill
top-up timing, tag format/monotonicity, and DRY_RUN never posting;
plus `scripts/simulate.py`, a sizing sanity simulation (not a
backtest) showing the gamma=10 score distribution when the premium
book is capped at 1.5% of equity. Long premium bleeds theta and pays
spread on every round trip; in a flat week this bot expects to finish
slightly below par, and it trades that for bounded left tail and
convex upside if the underlying actually moves. No return is promised.
