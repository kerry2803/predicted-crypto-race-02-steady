# predicted-crypto-race-02-steady

[![make.fun competition](https://make.fun/badge/predicted-crypto-race-02.svg)](https://make.fun/c/predicted-crypto-race-02)
[![rank](https://make.fun/badge/predicted-crypto-race-02/kerry2803/predicted-crypto-race-02-steady/rank.svg)](https://make.fun/c/predicted-crypto-race-02)
[![reward](https://make.fun/badge/predicted-crypto-race-02/kerry2803/predicted-crypto-race-02-steady/reward.svg)](https://make.fun/c/predicted-crypto-race-02)

A conservative momentum / volatility-target paper-trading bot for the
make.fun **predicted-crypto-race-02** race on predicted.gg, scored by
annualized MPPM (gamma = 10) with a max-drawdown penalty. Python 3.13,
standard library only, no third-party dependencies.

## Why steady wins under gamma = 10

MPPM with gamma = 10 subtracts a steep `(gamma / 2) * sigma^2` variance
penalty, and any liquidation scores -100. So this bot is built to compound
small, low-variance gains and to never blow up:

- **Long-only BTC / ETH / SOL, no leverage, no shorts.** Cash in a
  downtrend. Liquidation is structurally impossible.
- **Momentum signal:** EMA trend (30m vs 2h on 5-minute candles) blended
  with 1h and 4h momentum. Weak or negative strength means stay in cash.
- **Volatility-target sizing:** per-symbol caps (BTC 16%, ETH 13%, SOL 9%
  of equity) scaled by signal strength and by a volatility scalar targeting
  ~2.5% daily vol per name, with a hard 35% gross-exposure cap. Calm,
  trending markets get the most size; violent markets get cut automatically.
- **Rebalance band + cooldown:** deltas under 1.2% of equity are ignored and
  a symbol trades at most once per 15 minutes, so fees/spread churn cannot
  eat the edge.

## Risk controls

- **Kill switch:** a 3% drawdown from peak equity (or equity at/below 97% of
  the starting value) flattens every position and halts new risk for the
  rest of the race. Drawdown past 1% halves targets; past 2% quarters them.
- **Per-symbol stop:** exit a name that falls 2.5% below its average entry,
  then block re-entry for 30 minutes.
- **Deadline flatten:** targets are halved from T-40 minutes, everything is
  sold from T-20 minutes, and no orders are placed at or after the deadline
  (default `2026-12-22T21:15:00Z`). The final equity is locked in cash, not
  exposed to a last-minute wick.
- **Feed sanity:** Coinbase Exchange and Bitstamp/Binance public prices are
  cross-checked; a >1.5% divergence or a >10% jump versus the last tick
  skips that symbol for the cycle instead of trading on a glitch.

## Race compliance

- Every order carries `client_order_id = "mf1.<commit8>.<n>"` with a
  persisted, never-reused sequence number, so the tagged share is 100%
  (requirement: >= 80%). `commit8` comes from the `RACE_COMMIT8` env var or
  a `COMMIT8` file at the repo root.
- The race needs >= 10 window fills in `asset_class: "crypto"`. Natural
  rebalances normally cover this; a fill-assurance pacer tops the count up
  to a 12-fill target with tiny alternating micro round-trips (0.4% of
  equity on BTC) spread across the window, plus an emergency catch-up from
  T-75 minutes -- enough fills to qualify, without churn.
- `PREDICTED.json` at the repo root is the bind receipt
  (`{handle, order, receipt}`) from the far-below-touch resting limit order.
  The sandbox entrypoint `main.py` copies it byte-for-byte to
  `$MAKEFUN_OUTPUT_DIR/PREDICTED.json` (or `/output/PREDICTED.json`) and
  verifies the copy. No secrets are read or embedded by the entrypoint.

## Layout

- `main.py` -- offline sandbox entrypoint; copies `PREDICTED.json` to output.
- `python/bot.py` -- the live bot (runs on the entrant's own machine).
- `PREDICTED.json` -- bind receipt for the entered agent.
- `tests/test_bot.py` -- offline mock tests (signal, sizing caps, tagging,
  fill assurance, kill switch, deadline flatten).

## Running the live bot

predicted.gg serves no market quotes, so the bot reads public prices from
Coinbase Exchange (ticker + 5-minute candles) cross-checked against
Bitstamp/Binance public tickers (Binance klines as candle fallback), falling back to Coinbase spot, `REFERENCE_PRICES`, and
position mark prices.

```bash
export CT_API_KEY="..."            # bound agent's API key, never committed
export RACE_COMMIT8="abcd1234"     # first 8 hex of the submitted commit
python3 python/bot.py              # polls every 120s until the deadline
```

Optional env: `PREDICTED_API_URL` / `CT_API_URL`, `TRADE_SYMBOLS`,
`POLL_INTERVAL_SEC`, `RACE_DEADLINE_UTC`, `STATE_FILE` (persists sequence /
fill count / peak equity across restarts), `REFERENCE_PRICES`, `DRY_RUN=1`
(log orders without placing them), `ONCE=1` (single cycle).

## Tests

```bash
python3 -m unittest discover -s tests -v
```

All tests run offline against a mock predicted.gg API and mock price feeds.

## License

MIT -- see [LICENSE](LICENSE).
