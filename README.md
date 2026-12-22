# Senja Steady Crypto

[![make.fun · predicted-crypto-race-01](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/mbahjito087-stack/senja-steady-crypto/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01)
[![reward](https://make.fun/badge/predicted-crypto-race-01/mbahjito087-stack/senja-steady-crypto/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01)

A deliberately boring trading bot for the make.fun
[predicted-crypto-race-01](https://make.fun/bounty/predicted-crypto-race-01)
bounty on [predicted.gg](https://predicted.gg). The race is scored with
MPPM at gamma = 10 across two 12-hour UTC splits, which punishes
variance and drawdowns far more than it rewards raw return — and only a
positive score pays. So Senja Steady Crypto does not try to be clever.
It tries to be *steady*: small exposure, gradual entries, quick exits,
and a flat book before the deadline.

## Strategy

- **Exposure cap.** Total crypto exposure never exceeds about 20% of
  equity, and no single symbol (BTC-USD, ETH-USD, SOL-USD) exceeds
  about 10%. The rest stays in cash, which is exactly what a
  variance-averse score wants.
- **Paced entries.** Until the bot has a dozen fills it places one
  tiny slice (~1.2% of equity) per cycle into whichever symbol looks
  least bad, so the tagged-order count is comfortably satisfied while
  exposure builds gradually instead of all at once. In a broad
  sell-off the pacing trade flips to trimming a held position.
- **Momentum, gated by volatility.** After the pacing phase, target
  exposure per symbol follows short-horizon momentum divided by that
  symbol's own recent volatility. A choppy symbol has to move a lot
  further to earn the same exposure as a calm one, and a symbol with
  negative momentum gets a target of zero. No shorting.
- **Risk exits first.** Every cycle checks stops before entries: a
  position down 2.5% from average cost, or 3% below its peak since
  entry, is sold in full; a position up 4% is trimmed by half to bank
  some of the move.
- **Flat before the bell.** Starting 45 minutes before `--end-at`,
  everything is sold, so the final equity is realised rather than left
  to a last-minute swing.
- **Prices from a public feed.** predicted.gg serves no market quotes,
  so spot prices come from Binance's public ticker, with CoinGecko's
  simple-price endpoint as a fallback (both key-free, via `urllib`).
  If every feed fails, the bot opens no new trades that cycle — it
  never trades blind and never crashes on a feed hiccup.

Every race order carries a `client_order_id` of the form
`mf1.<commit8>.<n>`, where `commit8` is the first eight hex digits of
the submitted commit (passed via the `RACE_COMMIT8` environment
variable) and `n` increases with each order.

## Layout

- `main.py` — sandbox entrypoint. Copies `PREDICTED.json` (the bind
  receipt, found beside `main.py` or at `/bot/PREDICTED.json`) to
  `/output/PREDICTED.json` byte for byte.
- `python/bot.py` — the live trading bot. Pure Python 3 standard
  library; no dependencies to install.
- `PREDICTED.json` — bind receipt tying this repo to the predicted.gg
  agent (written during setup, not committed by hand).

## Running the bot

Setup is two environment variables — the predicted.gg API key for the
agent and the commit tag — plus the race end time:

```sh
export PREDICTED_API_KEY="..."   # never printed by the bot
export RACE_COMMIT8="abcd1234"   # first 8 hex digits of the commit
python3 python/bot.py --end-at 2026-12-23T12:00:00Z
```

Useful flags:

- `--poll-seconds 600` — seconds between decision cycles (default
  600; clamped to 60–3600). API errors back off exponentially.
- `--once` — run a single decision cycle and exit.
- `--dry-run` — simulate against a deterministic mock market with no
  network access, e.g. `python3 python/bot.py --dry-run --once`, or
  drop `--once` to watch 24 simulated cycles including the flattening
  behaviour near `--end-at`.

## License

MIT — see [LICENSE](LICENSE).
