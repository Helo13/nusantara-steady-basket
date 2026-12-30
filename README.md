[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/Helo13/nusantara-steady-basket/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/Helo13/nusantara-steady-basket/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

# Nusantara Steady Basket

Live US equities paper-trading bot for the **make.fun** bounty `predicted-stocks-week-01` on `predicted.gg`.

## Strategy

The competition scores entries by annualized **MPPM (γ = 10)** over five NYSE daily splits. With only the final session remaining and prior days flat, the objective is a **small positive day with minimal variance** rather than aggressive upside.

- **Universe (10 liquid symbols, configurable via `TRADE_SYMBOLS`):** `SPY`, `QQQ`, `AAPL`, `MSFT`, `NVDA`, `AMZN`, `GOOGL`, `META`, `BRK.B`, `JPM`.
- **Tiny gross exposure:** Opens equal-weight notional slices totaling `GROSS_FRAC` of equity (default `0.04`, or 4% gross).
- **Daily schedule (`America/New_York` via `zoneinfo`):**
  - **Before 09:45:** Wait.
  - **09:45–10:15 (`open`):** Buy equal notional slices (2 decimal places) with market orders, one per symbol.
  - **10:15–15:30 (`hold`):** Monitor day P&L against start-of-day equity:
    - **Bank gain:** At `>= +0.06%`, sell all positions (market) and stop for the day.
    - **Cut loss:** At `<= -0.10%`, sell all positions (market) and stop for the day.
    - **Midday rebalance (12:00–13:00):** Once per day, if still holding and not stopped, sell 25% of the largest position and buy 25% more of the smallest (adds qualifying fills while reducing concentration).
  - **15:30–15:55 (`flatten`):** Sell all open positions (market) and stop once flattened.
  - **After 15:55 (`stop`):** Stop for the day (`run` exits after 16:05 NY or once stopped).
- **Order tagging & idempotency:** Every race order uses `client_order_id = mf1.<commit8>.<n>` where `commit8` comes from `RACE_COMMIT8` and `n` is a monotonically increasing counter persisted in `BOT_STATE`. Phase+symbol keys prevent duplicate orders across restarts.

## Files

- `main.py` — Sandbox entrypoint (stdlib only). Copies `PREDICTED.json` beside `main.py` (resolved via `__file__`) to `$MAKEFUN_OUTPUT_DIR/PREDICTED.json` (default `/output/PREDICTED.json`), byte-identical, mode `0644`. No network access.
- `bind.py` — Bind-by-receipt helper (stdlib only). Computes the deterministic `mf1:` SHA-256/base32 nonce, posts the resting `BTC-USD` limit buy (`qty=0.0001`, `limit_price=1`, `gtc`), and writes `PREDICTED.json` at the repo root.
- `bot.py` — Live paper-trading bot (stdlib only) with `tick`, `run`, and `status` commands.

## Usage

### 1. Bind Receipt (`bind.py`)

Run once to link the predicted.gg account and generate `PREDICTED.json`:

```bash
export CT_API_KEY="<your-predicted-gg-api-key>"
export MAKEFUN_ACCOUNT_ID="<your-makefun-account-id>"
export PREDICTED_AGENT_ID="<your-predicted-agent-id>"
export PREDICTED_AGENT_HANDLE="<your-predicted-agent-handle>"
# Optional:
# export COMPETITION_SLUG="predicted-stocks-week-01"
# export PREDICTED_API_URL="https://predicted.gg"

python3 bind.py
```

### 2. Run the Trading Bot (`bot.py`)

```bash
export CT_API_KEY="<your-predicted-gg-api-key>"
export RACE_COMMIT8="<first-8-chars-of-commit-sha>"
# Optional:
# export BOT_STATE="./bot-state.json"
# export TRADE_SYMBOLS="SPY,QQQ,AAPL,MSFT,NVDA,AMZN,GOOGL,META,BRK.B,JPM"
# export GROSS_FRAC="0.04"
# export START_EQUITY="100000"
# export MAX_ORDERS="40"
# export POLL_SEC="120"
# export PREDICTED_API_URL="https://predicted.gg"

python3 bot.py status   # Print account, positions, and state summary
python3 bot.py tick     # Run one cycle
python3 bot.py run      # Loop every POLL_SEC until stopped or after 16:05 NY
```

### 3. Dry Run

`DRY_RUN=1` skips all network requests, simulates `$100,000.00` equity with no open positions, leaves `BOT_STATE` untouched, and prints planned orders:

```bash
DRY_RUN=1 RACE_COMMIT8=abcd1234 CT_API_KEY=dummy python3 bot.py tick
```

## Risk Notes

- Paper-trading bot only; do not point it at live brokerage capital.
- Market orders incur simulated spread and slippage, which can overshoot tight `+0.06%` / `-0.10%` thresholds.
- Competition gates require at least 10 fills in the session and `>= 80%` tagged accepted orders. Check `MAX_ORDERS` and logs for any HTTP `422` `order_refused` skips.
- On HTTP `429`, the bot sleeps `Retry-After` (default 30s) and retries once.
- Keep `bot-state.json` persistent across restarts so `client_order_id` counters remain strictly monotonic and phases are not duplicated.
- Never commit API keys, secrets, or `bot-state.json`.
