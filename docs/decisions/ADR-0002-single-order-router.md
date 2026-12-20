# ADR-0002: OrderRouter is the only path to a broker

- **Status:** Accepted, 2026-12-20

## Context
Risk limits are useless if any module can call the broker directly.

## Decision
`trader/router.py` is the only module that calls `place_order`. Before anything is sent, it checks the kill switch, that equity data is fresh, the loss limits, the pre-trade checks and the throttle. An AST test in CI fails if any other module references `place_order` or imports the broker clients. `broker/__init__.py` exports nothing.

## Rationale
One choke point is easy to audit and test, and mechanical enforcement catches accidental bypasses.

## Consequences
Every new venue (for example crypto) plugs in as a client behind the router. The AST check cannot stop deliberate obfuscation, so code review and the owner-only live switch remain the backstop.
