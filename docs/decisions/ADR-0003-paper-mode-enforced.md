# ADR-0003: Paper mode is enforced, fail-closed

- **Status:** Accepted, 2026-12-20

## Context
The owner's rule is that no money is spent on testing. A `live: false` flag does not help if the broker gateway is logged into a real account.

## Decision
- **OpenAlgo:** with `live=False`, every order first confirms that OpenAlgo's Analyzer (paper) mode is on. An "off", an error or a missing field means the order is refused (`PaperModeError`).
- **Crypto:** `live=False` forces exchange sandbox (testnet) mode.
- **Going live:** requires `live: true` and `TRADER_LIVE_CONFIRM=I_ACCEPT_LIVE_RISK`, both set by the owner.

## Rationale
A wrong setting should block trading, not trade with real money.

## Consequences
Paper trading needs Analyzer mode switched on in OpenAlgo. One extra API call per order, which is negligible at 2 orders per second or fewer.
