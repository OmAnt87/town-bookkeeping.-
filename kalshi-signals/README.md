# kalshi-signals

A real-time signal scanner for Kalshi's **15-minute BTC and ETH "price up?" markets**
(`KXBTC15M`, `KXETH15M`).

**Signal-only:** it never places orders. It shows alerts and keeps a paper-trade
scoreboard so you can test whether the signals are any good before you risk money.

## How it works

```
Coinbase WS ─┐                                   ┌─► console alert + bell
Kraken WS  ──┼─► spot proxy ─► fair value ─► edge ┼─► Telegram (optional)
Kalshi quotes┘   (+BRTI basis)  (model.py)  vs ask └─► CSV logs + paper P&L
```

1. **Settlement rule.** Pulled from the live market rules: YES wins if the simple
   average of CF Benchmarks' BRTI over the final 60 seconds is **≥** the previous
   window's 60-second average (`floor_strike`).
2. **Spot proxy.** BRTI isn't freely streamed, so the tool averages the Coinbase and
   Kraken mid-prices. It then learns the **basis** (BRTI − proxy) by comparing its
   own 60-second averages with the strike and settlement values Kalshi publishes.
   Signals are held until the basis has been measured once, which takes up to about
   16 minutes after startup.
3. **Fair value.** It models the probability that the 60-second average ends above
   the strike, using driftless log-Brownian motion with EWMA realized volatility.
   Inside the final minute, the part of the average already locked in is included.
   See `kalshi_signals/model.py`.
4. **Edge.** `fair − ask − taker fee`, checked for both YES and NO (the NO ask is
   `1 − yes_bid`). It signals when the edge is ≥ `--min-edge`. Filters: price
   bounds, time left, quote freshness, a per-side cooldown, and a maximum number of
   entries.

Latency: decisions take milliseconds after a data update. With an API key, Kalshi
quotes arrive via WebSocket in real time. Without one, the tool polls REST about
once a second; unauthenticated polling is rate-limited and slower.

## Setup

```bash
cd kalshi-signals
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

**Recommended:** use a Kalshi API key for real-time WebSocket quotes. Create one at
kalshi.com → Account → API Keys, save the private key file, then:

```bash
export KALSHI_API_KEY_ID="your-key-id"
export KALSHI_PRIVATE_KEY_PATH="$HOME/.kalshi/private_key.pem"
```

**Optional:** phone alerts via Telegram. Create a bot with @BotFather and get your
chat id, then:

```bash
export TELEGRAM_BOT_TOKEN="..."
export TELEGRAM_CHAT_ID="..."
```

## Run

```bash
python -m kalshi_signals.main                      # BTC + ETH, default thresholds
python -m kalshi_signals.main --assets BTC --min-edge 0.06
python -m kalshi_signals.main --help               # all knobs
```

Status lines print every 10 seconds; signals print in color with a bell:

```
BTC 11:24 | spot 60,489.26 vs 60,462.45 | vol 34% basis +1.20 | fair 0.615 bid 0.530 ask 0.540 | edge Y +5.5c N -10.5c
>>> SIGNAL  BTC BUY YES @ $0.540 | fair 0.601 | edge +4.1c after 2c fee | spot 60,486.06 vs strike 60,462.45 | 11:26 left | KXBTC15M-...
```

## Check whether it works before trading

Everything is logged to `data/`:

| File | Contents |
|---|---|
| `ticks.csv` | Every second: spot, strike, vol, basis, model fair, bid/ask, edges |
| `signals.csv` | Every alert |
| `results.csv` | Settlement of every tracked market |
| `paper_trades.csv` | Each signal scored at settlement (1 contract at the ask, fees included) |

```bash
python analyze.py data
```

This compares the model's Brier score with the market mid-price's, by time remaining.
**If the market mid is more accurate than the model, the signals are noise.** Collect
a few hundred paper trades and check that realized P&L tracks the predicted edge
before risking real money.

## Tuning knobs

| Flag | Default | Meaning |
|---|---|---|
| `--min-edge` | 0.04 | Required $/contract edge after fees |
| `--min-price` / `--max-price` | 0.05 / 0.95 | Skip extreme prices, where the model is least reliable |
| `--min-secs-left` | 15 | No signals in the final N seconds |
| `--vol-halflife` | 600 | EWMA volatility half-life (seconds) |
| `--vol-floor` | 0.15 | Annualized volatility floor |
| `--prob-clamp` | 0.97 | Cap model confidence |
| `--cooldown`, `--max-entries` | 60, 2 | Alert throttling per market and side |
| `--fee-rate` | 0.07 | Kalshi taker fee coefficient; check the current schedule |

## Caveats

- The proxy isn't BRTI. The learned basis helps, but in the final seconds a few
  dollars of error can flip the outcome.
- Fast automated market makers trade these markets. A simple volatility model may
  have no durable edge; the paper scoreboard will tell you.
- Fees are estimated from the standard taker formula. Resting (maker) orders cost
  less, but this tool assumes you take the ask.
- Check that your use complies with Kalshi's terms for API and automated use.

## Tests

```bash
python -m pytest -q
```
