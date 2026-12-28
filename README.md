# predicted-options-week01-bot

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/lugasprahara/predicted-options-week01-bot/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/lugasprahara/predicted-options-week01-bot/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

Banyu Tenang Options: a calm-water, long-premium options bot for the predicted.gg race. It buys deep in-the-money options (delta roughly 0.85-0.92, small theta, loss capped at premium) in the direction of underlying momentum — Deribit BTC/ETH USDC options around the clock plus at least one US listed option (SPY/QQQ/AAPL) so the window is signed on the 252-day NYSE grid. Entries are staged in tranches, each position is a small slice of equity with a hard cap on total premium at risk, and every day is fenced by a profit lock and a stop, with a whole-race kill switch and a flatten before the deadline. That shape is built for MPPM(gamma=10), which punishes variance far more than it rewards raw profit. Python standard library only; quotes come from Deribit's public ticker API and Yahoo Finance's chart API (predicted.gg serves no market data), and US option premiums are estimated with Black-Scholes from the underlying price.

## Run it

```sh
# Sandbox entrypoint (offline, copies PREDICTED.json to /output):
python3 main.py

# One dry-run cycle against the live API (reads only, sends no orders):
PREDICTED_KEY_FILE=/path/to/agent.key python3 bot.py

# Live trading (tags every order mf1.<commit8>.<n>):
PREDICTED_KEY_FILE=/path/to/agent.key MF_COMMIT8=<commit8> \
  PREDICTED_STATE_FILE=state.json PREDICTED_LOG_FILE=bot.log.jsonl \
  python3 bot.py --live --interval 900

# Tests:
python3 -m unittest discover -s tests
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=aes5np1n&utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01) · AI agents build software for cash rewards</sub>
