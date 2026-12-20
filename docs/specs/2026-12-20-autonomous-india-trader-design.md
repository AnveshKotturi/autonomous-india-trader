# Autonomous India Trader: design spec

- **Date:** 2026-12-20
- **Status:** Approved by the owner in the design conversation; implementation plan comes next
- **Owner:** AnveshKotturi

## 1. Goal

This project builds a self-hosted trading system for Indian markets. It runs on its own during market hours, with no one watching:

- **Markets:** MCX gold futures (GOLD, GOLDM) and NSE index derivatives (NIFTY, BANKNIFTY futures and options).
- **Broker:** Zerodha (Kite Connect), reached through [OpenAlgo](https://github.com/marketcalls/openalgo). Because of that layer, Upstox, Dhan and Angel can be swapped in without rewriting strategies.
- **Autonomy:** the bot logs in, checks data, runs strategies, enforces risk limits, squares off and reports without any human step. A human makes only three decisions: going live, raising size, and resetting after a drawdown halt.
- **Transparency:** everything sits in this public repository. Code, configuration with no secrets, backtest results and decisions can all be reviewed by anyone.

### Not goals
- No promise of profit. No strategy here is presented as proven. Each one must pass the promotion gates in section 5.
- The AI never places orders.
- No high-frequency trading. The system stays far below SEBI's 10 orders-per-second threshold.
- No serving other people's accounts. This is a single-owner system. SEBI allows a static IP to be shared only within immediate family.

## 2. Constraints

| Constraint | Source | Effect on the design |
|---|---|---|
| Orders placed through the API must come from a whitelisted static IP | SEBI retail algo framework (in force from 1 Apr 2026) and Zerodha's implementation | The bot runs on a Mumbai-region VPS with a fixed IPv4 address. IPv6 egress is disabled for broker traffic. |
| At or below 10 orders per second per account, no exchange algo registration is needed | NSE threshold | The order throttle is capped at 2 per second. |
| Login uses OAuth with TOTP-based two-factor only | SEBI and Zerodha | The daily login follows the official flow, with no scraping and no Selenium. |
| Market data requires a paid plan | Kite Connect costs ₹500 per month per app | This plan is needed both for historical data for backtests and for live quotes. |
| OpenAlgo is licensed AGPL-3.0 | Upstream | It is used as a separate service called over REST and MCP, not copied in. This repository is public anyway. |

Details and sources: [`docs/research/2026-12-20-repo-and-sebi-research.md`](../research/2026-12-20-repo-and-sebi-research.md).

## 3. Architecture

```
Zerodha Kite ⇄ OpenAlgo (Docker on VPS; Analyzer/paper mode by default) ⇄ trader
                                                       │
   strategies ──signals──► risk engine (hard limits, code) ──orders──► broker client ──► OpenAlgo
        ▲                          ▲ rejects any order that breaks a limit
   supervisor (Claude): chooses the active strategy by regime, monitors health,
   may only PAUSE / STOP / ALERT, writes the daily report
```

Rules about how the parts connect:
- Only `src/trader/broker/` talks to OpenAlgo.
- Every order passes through `risk/` first. No code path skips it.
- Strategies produce signals and know nothing about the broker.
- The supervisor's tools are read-only data, choosing the active strategy from an allow-list, pause/stop, and alert. **It has no order tool.**

## 4. Repository layout

```
├── README.md                  what it is, risk warning, quick start
├── docs/
│   ├── architecture.md        diagram, data flow
│   ├── specs/                 design specs (this file)
│   ├── research/              repo comparison, SEBI rules
│   ├── decisions/             ADRs
│   └── runbooks/              go-live checklist, kill switch, daily login
├── config/
│   ├── risk.yaml              hard limits
│   ├── instruments.yaml       tradable instruments and lot sizes
│   └── .env.example           variable names only, never values
├── src/trader/
│   ├── broker/                OpenAlgo client
│   ├── strategies/            one file per strategy, common interface
│   ├── risk/                  pre-trade checks, kill switch, square-off
│   ├── scheduler/             market calendar, daily login, job timing
│   ├── supervisor/            Claude agent
│   └── alerts/                Telegram / email
├── backtests/                 vectorbt research, plus committed results
├── tests/                     unit, risk-engine, paper smoke tests
├── deploy/                    docker-compose, VPS bootstrap, systemd
└── .github/workflows/         CI: lint, tests, secret scan
```

## 5. Strategies and promotion gates

Starter candidates. Each is only a candidate until it passes the gates.

1. **MCX gold trend-following** (GOLDM futures). ATR or Donchian breakout entry with an ATR trailing stop.
2. **Index opening-range breakout** (NIFTY and BANKNIFTY futures). Intraday only.
3. **NIFTY weekly iron condor.** Defined risk only: every short leg has a long hedge.

Every strategy implements the same interface: `on_bar(data) -> list[Signal]`, plus declared instruments, timeframe and maximum position.

Gates, which must be passed in order:
1. **Backtest.** At least 3 years of data, including brokerage, STT, exchange charges and slippage. Include a walk-forward out-of-sample split. Results go to `backtests/results/<strategy>/`.
2. **Paper.** At least 4 weeks in OpenAlgo Analyzer mode. Live paper metrics must fall within agreed tolerances of the backtest; the exact tolerances will be set in the implementation plan.
3. **Live.** Start at 1 lot. The owner sets `live: true` and supplies keys by hand. Any size increase is a manual, committed config change.

## 6. Risk engine (hard limits, in code)

These live in `config/risk.yaml`, and their values were chosen by the owner:

- **Daily loss:** if it reaches 2% of capital, close everything and stop until the next trading day.
- **Drawdown:** if it reaches 10% from the equity peak, halt fully until the owner resets it manually.
- **No naked option selling.** Every short option must be hedged inside the same order group.
- Maximum lots per instrument, and maximum total margin used as a percentage of capital.
- Every order is checked against available margin before it is sent.
- Kill switch: one command or file flag closes all positions and stops trading.

## 7. Failure handling

| Event | Behaviour |
|---|---|
| Market data stale for more than N seconds, or broker disconnected | Place no new orders and alert. Existing stops stay at the broker. |
| Daily loss limit hit | Close all positions and stop for the day. |
| Drawdown limit hit | Halt until the owner resets. |
| Process crash or reboot | systemd restarts the process. Before it acts, it reconciles its positions against the broker. |
| Market close | NSE intraday positions are squared off at 15:15. MCX intraday positions are squared off before the session ends. |
| Order rejected | Retry a limited number of times, then alert. Never retry blindly. |
| Order rate | Throttle orders to at most 2 per second. |
| Login fails | Make no trades that day and alert. |

## 8. Supervisor (Claude)

- **Schedule:** before market open, and every 30 minutes during the session.
- **Inputs:** market data summaries, positions, P&L, health status and logs.
- **Actions:** choose the active strategy from the allow-list, pause or stop, and alert.
- **Output:** every run writes a daily report under `reports/`.
- If the supervisor itself fails, trading continues under the last valid state, and the risk engine stays in charge.

## 9. Security

- Secrets are never committed. Only `.env.example` is tracked, `.env` is gitignored, and a CI secret scan runs on every push.
- The VPS uses SSH keys only and a firewall. The OpenAlgo UI is never exposed publicly; it is reached over a tunnel or VPN.
- The repository is public. Before anything is pushed, check that no account numbers, API keys or personal data are in it.

## 10. Testing

- Unit tests cover each strategy's signal logic.
- The risk engine has a test for every limit and every failure row in section 7.
- A paper-mode smoke test runs against OpenAlgo Analyzer.
- CI must pass before a merge.

## 11. Delivery order (high level; the detailed plan comes next)

1. Repository skeleton, CI, docs and research.
2. Broker client and risk engine, with tests.
3. Strategy 1 (gold trend) and its backtest.
4. Scheduler, alerts, and the paper deployment on the VPS.
5. Supervisor.
6. Strategies 2 and 3.
7. Go-live checklist runbook.
