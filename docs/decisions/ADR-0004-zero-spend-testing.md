# ADR-0004: Zero money spent on testing

- **Status:** Accepted, 2026-12-20

## Context
The owner requires that everything before live trading costs nothing.

## Decision
| Item | Free source |
|---|---|
| Backtests, CI | GitHub free |
| Paper trading | OpenAlgo Analyzer plus Upstox free data |
| Crypto | Exchange testnet |
| Dashboard and heartbeat | Cloudflare free tier |
| Hosting | Oracle Always Free, or the owner's laptop if Oracle capacity is unavailable |

A static IP is needed only for live orders. Kite Connect (₹500/month) is paid only at go-live.

## Rationale
The owner's explicit instruction. Paper trading needs no static IP, so a paid VPS is never required for testing.

## Consequences
Paper trading on a laptop runs only while the laptop is on. Paid historical F&O data is out until the owner changes this ADR.
