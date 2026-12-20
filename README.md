# autonomous-india-trader

Self-hosted, autonomous trading system for **MCX gold futures** and **NSE index F&O** (NIFTY / BANKNIFTY) via **Zerodha**, built on [OpenAlgo](https://github.com/marketcalls/openalgo).

> **Status: design stage.** No trading code yet. Live trading is **off by default** and only the owner can enable it.

> **Risk warning.** Trading futures and options can lose more than you expect. Nothing here is financial advice and no strategy is presented as profitable. Every strategy must pass backtest → paper → small-live gates first.

## How it works (planned)

- Rule-based strategies generate signals.
- A hard-coded **risk engine** (2%/day loss stop, 10% drawdown halt, no naked option selling) approves or blocks every order.
- An AI **supervisor** (Claude) picks the active strategy and can pause/stop — it **cannot place orders**.
- Strategies are found by a **discovery engine** that ranks by risk-adjusted return; nothing goes live without backtest → 4-week paper → 1-lot gates.
- Installable **mobile dashboard** (PWA): live P&L, positions, risk gauges, push alerts, Pause/Kill only.
- Runs on a Mumbai VPS with a static IP (SEBI requirement). **Free for testing** (Oracle Always Free, Upstox data, Cloudflare); Zerodha live data costs ₹500/month only when going live.

## Read first

- Design spec: [`docs/specs/2026-12-20-autonomous-india-trader-design.md`](docs/specs/2026-12-20-autonomous-india-trader-design.md)
- Research (repo comparison + SEBI rules): [`docs/research/2026-12-20-repo-and-sebi-research.md`](docs/research/2026-12-20-repo-and-sebi-research.md)

## Planned layout

```
docs/       specs, research, decisions (ADRs), runbooks
config/     risk.yaml, instruments.yaml, .env.example (never real secrets)
src/trader/ broker, strategies, risk, scheduler, supervisor, alerts
backtests/  vectorbt research + committed results
tests/      unit, risk-engine, paper smoke tests
deploy/     docker-compose, VPS bootstrap, systemd
```

## License

MIT — see [LICENSE](LICENSE). OpenAlgo (AGPL-3.0) is used as a separate service, not vendored.
