# Autonomous India Trader: Design Spec

- **Date:** 2026-12-20 (revised the same day after the stress test)
- **Status:** Approved by the owner. The stress test is complete (results in §15). The implementation plan comes next.
- **Owner:** AnveshKotturi

## 1. Goal

This is a self-hosted trading system for Indian markets that runs on its own during market hours:

- **Markets:** crypto futures and options (via a ccxt adapter; Delta Exchange India, or a testnet for paper trading), MCX gold, through **mini futures** (GOLDPETAL and GOLDGUINEA) and option spreads, plus NSE index options (NIFTY and BANKNIFTY).
- **Starting capital:** ₹1 lakh. Size grows automatically as capital compounds.
- **Broker:** Zerodha (Kite Connect) for live trading. Paper trading and data use **Upstox**, whose API is free and includes data. Both connect through [OpenAlgo](https://github.com/marketcalls/openalgo), so the broker can be swapped without rewriting strategies.
- **Objective:** grow capital aggressively but **only at low to moderate risk**. High-risk strategies are excluded by rule (§6).
- **Autonomy:** the system searches for strategies, backtests them, paper trades them, executes them, enforces risk limits, squares off positions and reports. The owner does only four things:
  - a one-tap login each morning
  - switching live trading on
  - raising position size
  - resetting after a drawdown halt
- **Visibility:**
  - an installable **mobile dashboard** (a PWA, a web app you add to your home screen) shows everything live
  - everything except secrets and personal trade data sits in this **public** repository
- **Cost:** **free for testing** (§12). The only cost is Kite Connect at ₹500/month, and only once live trading on Zerodha is switched on.

### Not goals
- No promise of profit. No strategy is presented as proven. Every strategy has to pass the promotion gates in §5.
- The AI never places orders.
- No high-frequency trading. The system stays far below SEBI's limit of 10 orders per second.
- One owner only. No managing other people's accounts.

## 2. Constraints

| Constraint | Source | Effect on the design |
|---|---|---|
| Orders sent through the API must come from a whitelisted static IP | SEBI retail algo framework (from 1 Apr 2026) and Zerodha | Mumbai-region VPS with a fixed IPv4 address. IPv6 is disabled for broker traffic. |
| No exchange algo registration needed at or below 10 orders/second | NSE | The order throttle is capped at 2 per second |
| Login must be OAuth with TOTP two-factor | SEBI and Zerodha | One-tap login in the morning (§9). No stored password or TOTP secret. |
| Kite market data costs ₹500/month | Zerodha | Paper trading and data run on Upstox (free). Zerodha is paid for only when going live. |
| No historical data for expired option contracts from Kite or Upstox | Broker APIs | Simulated option backtests plus real option chains recorded from day one (§5) |
| Starting live capital is ₹1 lakh | Owner | Defined-risk option spreads and mini gold futures. Larger futures (GOLDM, index futures) stay blocked until capital passes their gap test (§6). |
| OpenAlgo is licensed AGPL-3.0 | Upstream | Runs as a separate service reached over REST and MCP. It is not copied into this repo. |

Sources are in [`docs/research/2026-12-20-repo-and-sebi-research.md`](../research/2026-12-20-repo-and-sebi-research.md).

## 3. Architecture

```
Zerodha (live) / Upstox (paper+data) ⇄ OpenAlgo (Docker, VPS) ⇄ trader
                                                      │
 discovery engine ─promotes─► strategies ─signals─► risk engine ─orders─► broker client ─► OpenAlgo
                                   ▲                    ▲ rejects any order that breaks a limit
 supervisor (Claude): structured inputs only; may PAUSE / STOP / DE-RISK / switch strategy when flat
                                   │
 dashboard API ─► Cloudflare Tunnel + Access ─► PWA on phone (view + Pause/Kill + push alerts)
 Cloudflare Worker heartbeat monitor ─► push alert if the bot is silent for 3 minutes
```

How the parts connect:
- Only `broker/` talks to OpenAlgo.
- Every order goes through `risk/`. There is no way around it.
- Strategies emit signals and know nothing about the broker.
- The supervisor and the dashboard have **no order tool**. Their only power is to make the system safer.

## 4. Repository layout

```
├── README.md
├── docs/            specs, research, decisions (ADRs), runbooks
├── config/          risk.yaml, instruments.yaml, strategies.yaml, .env.example
├── src/trader/
│   ├── broker/      OpenAlgo client, order throttle, position reconciliation
│   ├── data/        market data, option-chain recorder, VIX, history store
│   ├── strategies/  one file per strategy, common interface
│   ├── discovery/   strategy-family library, parameter search, ranking, promotion
│   ├── risk/        pre-trade checks, gap-stress sizing, kill switch, square-off, watchdog
│   ├── scheduler/   market calendar, login prompt, job timing
│   ├── supervisor/  Claude agent (de-risk-only actions)
│   ├── dashboard/   read-only API + Pause/Kill endpoints
│   └── alerts/      web push
├── dashboard-app/   PWA (installable mobile app)
├── backtests/       research notebooks + committed results (approximate vs real labelled)
├── monitor/         Cloudflare Worker heartbeat / dead-man switch
├── tests/           unit, risk engine, failure cases, paper smoke tests
├── deploy/          docker-compose, Oracle VPS bootstrap, systemd, cloudflared
└── .github/         CI: lint, tests, gitleaks; Dependabot
```

## 5. Strategies, discovery and promotion gates

**Starter strategies.** These are sized for capital under ₹5 lakh and are listed in build order:
1. **Mini gold futures trend (build first).** GOLDPETAL and GOLDGUINEA futures, using an ATR breakout with an ATR trailing stop. The number of lots grows with equity, within the 1% gap-stress rule per trade. Liquidity has to be checked before this goes live. This is the owner's chosen aggressive-but-capped growth engine.
2. **NIFTY weekly iron condor.** A four-leg option position with a known, capped maximum loss. At ₹1 lakh most condors fail the 1% check, so it trades only once capital allows.
3. **Index breakout via debit spreads** on NIFTY or BANKNIFTY. The most you can lose is the premium paid.

**Discovery engine.** It keeps a library of strategy families:
- trend
- breakout
- mean reversion
- credit and debit spreads
- iron condors
- calendars
- gold and index rotation

It backtests variants automatically and ranks them by **risk-adjusted return** (Sortino and Calmar ratios), not by raw return. It tests a limited number of parameters per family. Overfitting is controlled with walk-forward testing (each period is tested on data the strategy was not tuned on) and a **deflated Sharpe ratio**, which corrects for how many variants were tried. A candidate is promoted only if all of these hold:
- maximum drawdown of 10% or less
- worst day inside 2%
- profitable after all charges
- holds up on out-of-sample data

**Data**
- **Futures and index history:** from the broker history API.
- **Options:** two sources, each labelled with its quality.
  - **Simulated:** Black-Scholes pricing on the underlying index with India VIX. Labelled `approximate`. Counts only as a **screen**.
  - **Real:** the option-chain recorder saves Upstox chains every minute from day one. As this history grows, backtests on real chains replace the simulated ones.

**Gates, in order**
1. **Backtest.** The discovery criteria above, including all charges and slippage. Results are committed to `backtests/results/`.
2. **Paper trading.** At least 4 weeks on OpenAlgo with real live prices. Paper metrics must fall within tolerance of the backtest. This is the **real gate**.
3. **Live.** 1 lot. The owner sets `live: true` and supplies Zerodha keys. Every size increase is a manual config change committed to the repo.

## 6. Risk engine (hard limits in code, in `config/risk.yaml`)

- **Daily loss:** at 2% of the day's starting equity, close everything and stop for the day. The limit grows and shrinks with the account.
- **Drawdown:** at 10% from peak, halt until the owner resets it manually.
- **Banned outright:** naked option selling, martingale, averaging down, and anything outside the allow-list.
- **Per-trade worst case of 1% or less, including a gap stress.** A gap stress assumes price jumps 3× ATR (average true range, a measure of typical price movement) straight past the stop. Any trade that fails this check is rejected, even at 1 lot.
- **Capital gating:** the engine computes the minimum capital each strategy needs. If capital is below it, that strategy is refused. With capital under ₹5 lakh, full-size futures are blocked.
- **Overnight positions:** only gold-trend positions may be held overnight, at reduced size. Index positions are intraday only.
- **Margin:** checked before every order. A cap applies to total margin in use.
- **Stops:**
  - Every entry places a **broker-side stop-limit with a wide buffer** in the same step. Zerodha blocks SL-M (stop-loss market orders) for F&O, so a stop-limit is used instead.
  - A **watchdog** sends an aggressive exit if price crosses the stop and the stop order has not filled.
- **Position sizing:** sizes compound with equity, so they grow as capital grows, but always within the limits above.
- **Kill switch:** available from the dashboard, a command line, or a file flag. It closes all positions and stops trading.
- **Contract unlock:** a larger contract, such as GOLDM or index futures, is unlocked automatically only once equity passes that contract's gap-stress check at 1 lot. The owner gets a push alert when this happens.

## 7. Failure handling

| Event | What the system does |
|---|---|
| Market data stale for more than N seconds, or broker disconnected | No new orders. Push an alert. Broker-side stops stay in place. |
| Daily loss limit hit | Close all positions. Stop for the day. |
| Drawdown limit hit | Halt until the owner resets it. |
| Process crash or reboot | systemd restarts it. It reconciles positions with the broker before acting. |
| VPS dead | Broker-side stops protect open positions. The Cloudflare Worker sends a push alert after 3 minutes of silence. The runbook covers closing positions manually from the Kite app. |
| Market close | NSE positions squared off at 15:15. MCX intraday positions squared off before their session ends. |
| Order rejected | Bounded retries, then alert. |
| Order rate | Throttled to 2 per second or less. |
| No login by the cutoff | No trading that day. Alert. |
| Supervisor fails | Keep the last valid state. The risk engine stays in control. Alert. |

## 8. Supervisor (Claude)

- **Schedule:** runs before market open and every 30 minutes during the session.
- **Inputs:** **structured numbers only**: P&L, positions, VIX, ATR, trend and regime features, and health flags. No raw web text, which removes the prompt-injection risk.
- **Actions it can take:**
  - pause
  - stop
  - reduce size
  - switch to another strategy from the allow-list, **only once the current one has no open positions**
- **Never riskier:** it cannot raise limits, raise size or change the allow-list.
- **Logging:** every decision is logged with its reason and shown on the dashboard. A daily report is written to `reports/`, kept private and not committed.
- **Optional by design:** the system runs safely without the supervisor.

## 9. Daily login (one tap)

At 08:45 IST the bot sends a push notification with the broker's official login link. The owner logs in through the broker's own page, and the token is stored on the VPS. If there is no login by 09:10, there is no trading that day. No password or TOTP secret is stored anywhere.

## 10. Mobile dashboard (PWA)

- **Install:** open the URL on the phone and choose "Add to Home screen". Free, no app store involved. On iOS, push notifications work only once the app has been added to the home screen.
- **Shows:** live positions and P&L, today's trades, the active strategy, risk-limit gauges, health, the supervisor log, the discovery leaderboard and backtest results.
- **Live stream:** every order event (placed, filled, rejected, cancelled, stop modified) and the live P&L are pushed over WebSocket or SSE. They should reach the phone in under 1 second, though the network may add delay. Nanosecond reporting isn't possible: broker ticks arrive a few times a second, and the delay over the network to the phone is 50–300 ms.
- **Controls:** **Pause** and **Kill switch**, on every screen. There are no buy or sell buttons.
- **Alerts:** web push for the login link, risk events, the dead-man alarm and the daily summary. **No Telegram.**
- **Access:** through a Cloudflare Tunnel, gated by Cloudflare Access to the owner's email only. No inbound ports are open on the VPS.

## 11. Security baseline (non-negotiable)

- **Secrets:**
  - never committed; `.env` is gitignored and only `.env.example` is tracked
  - **gitleaks** scans in CI and in a pre-commit hook, and GitHub push protection is on
- **Public vs private:**
  - **public:** code, config without secrets, backtest results, decisions
  - **private:** keys, tokens, account IDs, live positions and P&L, trade logs, reports; private data is backed up nightly to a private location
- **VPS:**
  - SSH keys only, with password login disabled
  - firewall allows outbound traffic only; no inbound ports, because the tunnel connects outward
  - `.env` readable only by root
  - only the short-lived daily broker token is stored
- **Supply chain:** dependencies pinned with hashes, Dependabot on, OpenAlgo pinned to a reviewed release tag.
- **Broker:** app permissions kept to the minimum. Withdrawals go only to the registered bank account.

## 12. Cost: free for testing

**Rule (owner): zero rupees are spent on testing.** Backtests, paper trading, crypto testnet, dashboard and CI are all free. Real money is used only for live trading, and only after the owner turns it on.

| Item | Free choice | Paid only when |
|---|---|---|
| VPS + static IP | Oracle Cloud Always Free, Mumbai (card asked at signup for identity; nothing charged on Always Free). If Oracle capacity is unavailable, **paper testing runs on the owner's laptop**: no static IP is needed until live orders | Only at go-live, and only if Oracle Free still cannot be obtained |
| Data + paper trading | Upstox API + OpenAlgo | — |
| Dashboard, tunnel, login gate, heartbeat | Cloudflare free tier | — |
| CI, repo, Dependabot | GitHub free | — |
| AI supervisor | The owner's existing Claude plan | — |
| Live on Zerodha | — | Kite Connect ₹500/month |

## 13. Testing

- Unit tests for every strategy.
- Risk engine tests for every limit and every row in §7, including gap stress, capital gating and de-risk-only supervisor actions.
- A paper smoke test against OpenAlgo.
- A PWA test: it installs and push notifications arrive.
- CI must pass before any merge.

## 14. Delivery order (high level)

1. Repo skeleton, CI (lint, tests, gitleaks), docs.
2. Broker client, risk engine, tests.
3. Data layer: history, option-chain recorder (start recording early), simulated option pricer.
4. Strategy 1 (mini gold futures trend) and its backtest.
5. Scheduler, one-tap login, alerts, Oracle VPS + Cloudflare deployment, paper trading starts.
6. Dashboard PWA and heartbeat Worker.
7. Supervisor.
8. Discovery engine. Strategies 2 and 3.
9. Go-live checklist runbook.
10. **Crypto (phase one, built alongside India):** Add a ccxt broker adapter (Delta Exchange India, an FIU-registered exchange with INR-settled futures and options, or a testnet for paper trading). It feeds the same risk engine and discovery engine.
    - Daily limits use a rolling 24-hour day, because crypto trades 24/7.
    - Perpetual futures fall under the same gap-stress rule.
    - Tax notes (30% flat on gains, 1% TDS, no loss set-off) are documented. Check them with a CA.

## 15. Stress Test Results

### Resolved decisions
- **Login:** one tap each morning, with no stored password or TOTP secret. *Fully automatic login was rejected for security and compliance reasons.*
- **Stops:** broker-side stop-limit plus a watchdog, gap-stress sizing at 3× ATR, and only gold may be held overnight.
- **Mobile and cost:** the PWA dashboard (view, Pause and Kill only), Cloudflare Tunnel and Access, Oracle Always Free VPS, Upstox for free paper trading and data.
- **Capital:** under ₹5 lakh, so strategies were re-planned around defined-risk spreads and small gold contracts, with capital gating in the risk engine.
- **Data and objective:** a discovery engine that ranks strategies by risk-adjusted return, fed by simulated plus recorded option data, with paper trading as the real gate.
- **Supervisor:** structured inputs only, switches only when flat, may only reduce risk, optional by design.
- **VPS failure:** broker-side stop on every entry, a Cloudflare Worker dead-man switch, a manual runbook, private backups.
- **Alerts:** app push only, no Telegram. *The owner's Telegram account is on a non-Indian number, which is irrelevant now that Telegram is not used.*
- **Security baseline:** kept in full (§11). The owner raised no objection.

### Changes from the first draft
The strategies changed from futures-first to options-spread-first. Added: the discovery engine, the data layer, the PWA dashboard, the heartbeat monitor, the free-cost stack, the Upstox paper broker, gap stress, capital gating and the de-risk-only supervisor.

- **Futures at ₹1 lakh:** mini gold futures, within the existing limits. The owner declined to raise the limits. See [`docs/research/capital-growth-math.md`](../research/capital-growth-math.md) for the doubling-time math.
- **Live view:** streamed to the phone in under 1 second, with Kill and Pause on every screen. The nanosecond request was explained as infeasible.

- **Market scope:** unrestricted by design (any market, via adapters). Crypto is part of **phase one** (owner's choice), built alongside the India core.

### Deferred
- Paid historical F&O data, if real chains are needed sooner.
- Fully automatic login, only as a separate explicit decision.
- News inputs for the supervisor, which could only ever raise caution.

### Confidence
- **Overall:** Medium-High for safety and autonomy. **Low that any strategy will reach "high return, low risk"**. That outcome is discovered, not promised.
- **Areas of concern:**
  - Oracle free-tier capacity
  - how liquid the small gold contracts are
  - how far simulated option prices are from real ones
  - whether NSE's November 2026 circular on static IPs for "tech-savvy" clients is real (*unverified*)
