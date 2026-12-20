# ADR-0001: The AI supervisor never places orders

- **Status:** Accepted, 2026-12-20

## Context
The owner wants a fully autonomous trader. Language models can be wrong, can be manipulated through their inputs, and are not deterministic. Real money is at stake.

## Decision
Trading decisions come from code-defined strategies that pass a hard-coded risk engine. The Claude supervisor gets structured numbers only and has no tool that places orders. It may pause, stop, reduce size, or switch to an allow-listed strategy when no positions are open.

## Rationale
Every order then has a deterministic, testable path and a fixed worst case. The AI can only make the system safer, never riskier. The system stays safe if the AI fails or is down.

## Consequences
Less "intelligence" in entries and exits. New strategies have to be written as code and pass backtest, then 4 weeks of paper trading, then live trading at 1 lot. Giving the AI order powers would need a new ADR.
