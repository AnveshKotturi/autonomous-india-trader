# Research: open-source trading repositories and SEBI algo rules

**Date:** 2026-12-20. Repository facts come from the GitHub API on that date. Anything marked *(unverified)* could not be confirmed at the source.

## Ranked repositories, for an autonomous system trading MCX gold and NSE F&O through Zerodha

| # | Repo | Stars | Last push | License | Indian brokers | Paper trading | Backtesting | Options | Fit |
|---|---|---|---|---|---|---|---|---|---|
| 1 | [marketcalls/openalgo](https://github.com/marketcalls/openalgo) | 3.2k | 2026-12-20 | AGPL-3.0 | Zerodha, Upstox, Dhan, Angel + 30 more | Yes (Analyzer mode, ₹1 Cr sandbox) | Portfolio level only | Greeks, multi-leg, MCX | **Execution, broker and paper layer (chosen)** |
| 2 | [zerodha/pykiteconnect](https://github.com/zerodha/pykiteconnect) | 1.3k | 2026-09-15 | MIT | Zerodha (official) | No | No | Orders only | Base SDK |
| 3 | [zerodha/kite-mcp-server](https://github.com/zerodha/kite-mcp-server) | 342 | 2026-11-23 | MIT | Zerodha (official) | No | No | n/a | Official AI read access to the account |
| 4 | [QuantConnect/Lean](https://github.com/QuantConnect/Lean) + Zerodha brokerage | 23k | 2026-12-18 | Apache-2.0 | Zerodha | Yes | Strong | Yes | C#, heavy; India data coverage *(unverified)* |
| 5 | [nautechsystems/nautilus_trader](https://github.com/nautechsystems/nautilus_trader) | 32k | 2026-12-20 | LGPL-3.0 | None | Sandbox | Excellent, same engine for backtest and live | Yes | Would need a custom adapter |
| 6 | [polakowo/vectorbt](https://github.com/polakowo/vectorbt) | 10k | 2026-11-28 | Apache with Commons Clause *(unverified)* | None | n/a | Fast, vectorised | Limited | **Research and backtests (chosen)** |
| 7 | [TauricResearch/TradingAgents](https://github.com/TauricResearch/TradingAgents) | 127k | 2026-12-15 | Apache-2.0 | None | n/a | Research only | No | LLM analysis ideas only |
| 8 | [mementum/backtrader](https://github.com/mementum/backtrader) | 24k | 2024-08-19 | GPL-3.0 | Community Kite stores | Yes | Event-driven | Weak | Unmaintained |

### Rejected
- **freqtrade, Jesse, hftbacktest:** built for crypto.
- **Lumibot:** supports no Indian broker.
- **HKUDS/AI-Trader:** a hosted social and paper-trading platform for US stocks, crypto and Polymarket. It supports no Indian broker. Its onboarding asks agents to register with a third-party site.
- **FinRL:** academic reinforcement-learning research.
- **virattt/ai-hedge-fund:** educational, US-only, and places no orders.
- **jugaad-trader and Selenium-based Nifty bots:** they bypass the official OAuth login, which conflicts with SEBI's OAuth-only rule.
- No repository found ships strategies that are proven to make money.

## SEBI retail algo rules, in force for all brokers from 1 Apr 2026

Sources: [SEBI circular, 4 Feb 2025](https://www.sebi.gov.in/sebi_data/attachdocs/feb-2025/1738665456458.pdf) · [SEBI glide-path circular, 30 Sep 2025](https://www.sebi.gov.in/sebi_data/attachdocs/sep-2025/1759232056254.pdf) · [Zerodha: static IP](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/static-ip) · [Kite Connect FAQ](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/kite-connect-api-faqs)

- **Static IP for orders.** Orders placed through the API must come from a static IP that has been whitelisted. Zerodha accepts a primary and a secondary IP, and they can be changed at most once a week. An IP may be shared only within immediate family. Reading data, the order book and positions does not need the whitelisted IP. Outgoing IPv6 traffic that does not match the whitelisted IP is rejected.
- **Order rate.** The NSE threshold is 10 orders per second per client. Below it, no exchange Algo ID is needed, but orders are tagged as generic algo orders. Zerodha returns HTTP 429 above 10 orders per second. Whether MCX applies the same threshold is *(unverified)*.
- **Login.** Only OAuth with TOTP-based two-factor login is allowed; open APIs are not.
- **Exchange kill switch.** Exchanges can shut off orders per Algo ID.
- **Cost.** The Kite Connect Personal plan is free but includes no market data. The ₹500/month plan adds live and historical data.
- A secondary source reports an NSE circular dated 20 Nov 2026 that limits static IPs to "tech-savvy" retail clients *(unverified)*.
