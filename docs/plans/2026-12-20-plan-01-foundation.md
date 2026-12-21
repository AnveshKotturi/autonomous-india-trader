# Plan 01 — Foundation: skeleton, CI, config, risk engine, broker client

> **For agentic workers:** REQUIRED SUB-SKILL: Use beads-superpowers:subagent-driven-development (recommended) or beads-superpowers:executing-plans to implement this plan task-by-task. Each Task becomes a bead (`bd create -t task --parent <epic-id>`). Steps within tasks use checkbox (`- [ ]`) syntax for human readability.

**Goal:** Build a tested Python core that turns a strategy's order request into broker orders. Every request must pass a hard risk engine and an order throttle on the way. The core runs in paper mode unless the owner deliberately enables live trading.

**Architecture:** `config/*.yaml` is loaded into validated pydantic models. Every `OrderGroup` passes through `risk.pretrade.check()` (worst case under a gap shock, capital gating, the naked-short ban, margin and lot caps) and through `risk.limits.evaluate()` (the daily-loss and drawdown halts). It then goes through `broker.throttle` (≤ 2 orders/second) and finally to `broker.openalgo.OpenAlgoClient`. `router.OrderRouter` is the **only** public way to send an order.

**Tech Stack:** Python 3.12, uv, pydantic 2, PyYAML, httpx, ccxt, pytest, respx (HTTP mocking), ruff, gitleaks, GitHub Actions, Dependabot.

Spec: [`docs/specs/2026-12-20-autonomous-india-trader-design.md`](../specs/2026-12-20-autonomous-india-trader-design.md)

## Global Constraints

These come from the spec and apply to every task:
- Daily loss ≥ **2%** of the day's starting equity: close everything and stop for the day.
- Drawdown ≥ **10%** from peak: halt until the owner resets it manually.
- Worst-case loss per trade ≤ **1%** of capital. Worst case assumes price jumps **3× ATR** past the stop. A trade that fails this check is rejected, even at 1 lot.
- **No naked option selling. No martingale or averaging down.**
- Order rate ≤ **2/second**.
- `live: false` by default. Live mode needs `live: true` in config **and** the env var `TRADER_LIVE_CONFIRM=I_ACCEPT_LIVE_RISK`. Only the owner sets either one.
- Starting capital is **₹1,00,000**.
- No secrets in git. gitleaks runs in CI and in pre-commit, and `.env` is gitignored.
- The supervisor and dashboard get no order-placing code path. That is enforced in later plans. This plan makes `OrderRouter` the single entry point.

## Later plans (outline only, each gets its own plan file)

| Plan | Contents (spec §14 step) |
|---|---|
| 02 Data | broker history, Upstox option-chain recorder, India VIX, Black-Scholes simulated option pricer (step 3) |
| 03 Strategy 1 | Mini gold futures trend (GOLDPETAL/GOLDGUINEA), vectorbt backtest, results committed (step 4) |
| 04 Runtime + deploy | scheduler/market calendar, one-tap login, push alerts, Oracle VPS, cloudflared, systemd, paper trading starts (step 5) |
| 05 Dashboard | PWA, live order stream over SSE, Pause/Kill buttons, Cloudflare Worker heartbeat (step 6) |
| 06 Supervisor | Claude, de-risk-only tool set (step 7) |
| 07 Discovery + strategies 2–3 | strategy-family library, ranking, deflated Sharpe, iron condor, debit spreads (step 8) |
| 08 Go-live runbook | checklist and manual-exit runbook (step 9) |
| 09 Crypto runtime | 24/7 scheduling, rolling 24h risk day, crypto strategies in discovery. The adapter itself is in this plan (Task 9). |

## File map (this plan)

```
pyproject.toml                       package + tool config
.pre-commit-config.yaml              gitleaks + ruff
.github/workflows/ci.yml             lint, tests, gitleaks
.github/dependabot.yml
config/risk.yaml                     owner limits
config/instruments.yaml              tradable instruments
config/.env.example                  variable names only
src/trader/__init__.py
src/trader/config.py                 RiskConfig, Instrument, loaders
src/trader/models.py                 Leg, OrderGroup, RiskDecision
src/trader/risk/__init__.py
src/trader/risk/limits.py            RiskState, evaluate()
src/trader/risk/pretrade.py          check()
src/trader/risk/killswitch.py        KillSwitch (file flag)
src/trader/broker/__init__.py
src/trader/broker/throttle.py        Throttle (token bucket)
src/trader/broker/openalgo.py        OpenAlgoClient, mode guard
src/trader/router.py                 OrderRouter (single entry point)
tests/...                            one test file per module
```

Each of the folders `docs/decisions/`, `docs/runbooks/`, `backtests/`, `deploy/`, `dashboard-app/` and `monitor/` gets a one-paragraph README, so the layout makes sense before it is filled in.

---

### Task 1: Skeleton, tooling, CI, secret scanning

**Files:**
- Create: `pyproject.toml`, `.pre-commit-config.yaml`, `.github/workflows/ci.yml`, `.github/dependabot.yml`, `config/.env.example`, `src/trader/__init__.py`, `tests/test_smoke.py`, one `README.md` per placeholder folder listed in the file map.

**Interfaces:**
- Consumes: nothing.
- Produces: the importable package `trader`, plus the commands `uv run pytest` and `uv run ruff check .`.

**Acceptance Criteria:**
- `uv run pytest` passes (one smoke test).
- `uv run ruff check .` reports no errors.
- CI runs on push and PR with ruff, pytest and gitleaks, and fails if a secret is committed.
- `config/.env.example` lists variable names only, with empty values.

- [ ] **Step 1: Write `pyproject.toml`**

```toml
[project]
name = "trader"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = [
  "pydantic>=2.9,<3",
  "pyyaml>=6,<7",
  "httpx>=0.27,<1",
  "ccxt>=4.4,<5",
]

[dependency-groups]
dev = ["pytest>=8,<9", "respx>=0.21,<1", "ruff>=0.7,<1"]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/trader"]

[tool.pytest.ini_options]
testpaths = ["tests"]
pythonpath = ["src"]

[tool.ruff]
line-length = 100
target-version = "py312"
```

- [ ] **Step 2: Write the smoke test `tests/test_smoke.py`**

```python
import trader


def test_package_imports():
    assert trader.__version__ == "0.1.0"
```

`src/trader/__init__.py`:

```python
__version__ = "0.1.0"
```

- [ ] **Step 3: Run it.** `uv sync && uv run pytest -q` should report `1 passed`. Commit `uv.lock`: exact pins with hashes keep the dependency supply chain locked.

- [ ] **Step 4: Write `.github/workflows/ci.yml`**

```yaml
name: ci
on: [push, pull_request]
permissions:
  contents: read
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: astral-sh/setup-uv@v3
      - run: uv sync --frozen
      - run: uv run ruff check .
      - run: uv run pytest -q
  secrets:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: gitleaks/gitleaks-action@v2
        env:
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
```

- [ ] **Step 5: Write `.pre-commit-config.yaml` and `.github/dependabot.yml`**

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/gitleaks/gitleaks
    rev: v8.21.2
    hooks: [{ id: gitleaks }]
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.7.4
    hooks: [{ id: ruff }]
```

```yaml
# .github/dependabot.yml
version: 2
updates:
  - package-ecosystem: pip
    directory: /
    schedule: { interval: weekly }
  - package-ecosystem: github-actions
    directory: /
    schedule: { interval: weekly }
```

- [ ] **Step 6: Write `config/.env.example`** (names only)

```
OPENALGO_BASE_URL=
OPENALGO_API_KEY=
TRADER_LIVE_CONFIRM=
```

- [ ] **Step 7: Folder READMEs**, one paragraph each, covering `docs/decisions`, `docs/runbooks`, `backtests`, `deploy`, `dashboard-app` and `monitor`. Each says what will live there and which plan fills it in.

- [ ] **Step 8: Turn on GitHub push protection**

```bash
gh api -X PATCH repos/AnveshKotturi/autonomous-india-trader \
  -f 'security_and_analysis[secret_scanning][status]=enabled' \
  -f 'security_and_analysis[secret_scanning_push_protection][status]=enabled'
```

- [ ] **Step 9: Commit and push.** `git commit -m "chore: skeleton, CI, gitleaks, dependabot"`. Confirm the CI run shows green with `gh run list -L 1`.

---

### Task 2: Config models and loaders

**Files:**
- Create: `src/trader/config.py`, `config/risk.yaml`, `config/instruments.yaml`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces:
  - `RiskConfig` with these fields:
    - `capital_inr: float`
    - `max_daily_loss_pct: float`
    - `max_drawdown_pct: float`
    - `max_trade_risk_pct: float`
    - `gap_atr_multiple: float`
    - `max_margin_pct: float`
    - `max_lots: dict[str, int]`
    - `allow_naked_short_options: Literal[False]`
    - `orders_per_second: float`
    - `live: bool`
  - `Instrument` with these fields:
    - `symbol: str`
    - `exchange: Literal["NSE","NFO","MCX","CRYPTO"]`
    - `kind: Literal["FUT","OPT"]`
    - `lot_size: float` (> 0)
    - `allow_overnight: bool`
  - `load_risk_config(path: Path) -> RiskConfig`
  - `load_instruments(path: Path) -> dict[str, Instrument]`

**Acceptance Criteria:**
- The shipped `config/risk.yaml` loads with the owner's values: capital 100000, daily 2, drawdown 10, trade 1, gap 3, ops 2, live false.
- `allow_naked_short_options: true` is rejected with a validation error.
- `orders_per_second` > 2 is rejected. So is daily loss > 2, drawdown > 10, or trade risk > 1. The limits can only be made stricter by editing config, never looser.
- Lot sizes must be positive (`float > 0`: crypto lots are fractional). Lot counts (`max_lots`, `Leg.lots`) are positive integers.

- [ ] **Step 1: Failing tests `tests/test_config.py`**

```python
from pathlib import Path

import pytest
from pydantic import ValidationError

from trader.config import RiskConfig, load_instruments, load_risk_config

ROOT = Path(__file__).resolve().parents[1]

BASE = dict(
    capital_inr=100000, max_daily_loss_pct=2, max_drawdown_pct=10, max_trade_risk_pct=1,
    gap_atr_multiple=3, max_margin_pct=60, max_lots={}, allow_naked_short_options=False,
    orders_per_second=2, live=False,
)


def test_shipped_risk_config_has_owner_values():
    cfg = load_risk_config(ROOT / "config/risk.yaml")
    assert (cfg.capital_inr, cfg.max_daily_loss_pct, cfg.max_drawdown_pct) == (100000, 2, 10)
    assert cfg.max_trade_risk_pct == 1 and cfg.gap_atr_multiple == 3
    assert cfg.orders_per_second == 2 and cfg.live is False


@pytest.mark.parametrize(
    "field,value",
    [
        ("allow_naked_short_options", True),
        ("orders_per_second", 3),
        ("max_daily_loss_pct", 2.5),
        ("max_drawdown_pct", 11),
        ("max_trade_risk_pct", 1.5),
        ("gap_atr_multiple", 2),
    ],
)
def test_limits_cannot_be_loosened(field, value):
    with pytest.raises(ValidationError):
        RiskConfig(**{**BASE, field: value})


def test_instruments_load_with_positive_lots():
    inst = load_instruments(ROOT / "config/instruments.yaml")
    assert "NIFTY" in inst and inst["NIFTY"].exchange == "NFO"
    assert all(i.lot_size > 0 for i in inst.values())
```

- [ ] **Step 2: Run it.** `uv run pytest tests/test_config.py -q` should fail with `ModuleNotFoundError: trader.config`.

- [ ] **Step 3: Implement `src/trader/config.py`**

```python
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, PositiveInt

# Hard ceilings from the spec. Config may be stricter, never looser.
CEIL_DAILY, CEIL_DD, CEIL_TRADE, MIN_GAP, CEIL_OPS = 2.0, 10.0, 1.0, 3.0, 2.0


class RiskConfig(BaseModel):
    capital_inr: float = Field(gt=0)
    max_daily_loss_pct: float = Field(gt=0, le=CEIL_DAILY)
    max_drawdown_pct: float = Field(gt=0, le=CEIL_DD)
    max_trade_risk_pct: float = Field(gt=0, le=CEIL_TRADE)
    gap_atr_multiple: float = Field(ge=MIN_GAP)
    max_margin_pct: float = Field(gt=0, le=100)
    max_lots: dict[str, PositiveInt] = {}
    allow_naked_short_options: Literal[False] = False
    orders_per_second: float = Field(gt=0, le=CEIL_OPS)
    live: bool = False


class Instrument(BaseModel):
    symbol: str
    exchange: Literal["NSE", "NFO", "MCX", "CRYPTO"]
    kind: Literal["FUT", "OPT"]
    lot_size: float = Field(gt=0)  # crypto contracts can be fractional (e.g. 0.001 BTC)
    allow_overnight: bool = False


def load_risk_config(path: Path) -> RiskConfig:
    return RiskConfig(**yaml.safe_load(Path(path).read_text(encoding="utf-8")))


def load_instruments(path: Path) -> dict[str, Instrument]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return {k: Instrument(symbol=k, **v) for k, v in raw.items()}
```

- [ ] **Step 4: Write the config files**

```yaml
# config/risk.yaml: owner's limits (spec §6). Edits may only tighten these.
capital_inr: 100000
max_daily_loss_pct: 2
max_drawdown_pct: 10
max_trade_risk_pct: 1
gap_atr_multiple: 3
max_margin_pct: 60
max_lots: {}
allow_naked_short_options: false
orders_per_second: 2
live: false
```

```yaml
# config/instruments.yaml: lot sizes MUST be re-verified against the exchange
# before paper trading (they change). Values below are placeholders flagged in Plan 02.
NIFTY:      { exchange: NFO, kind: OPT, lot_size: 75 }
BANKNIFTY:  { exchange: NFO, kind: OPT, lot_size: 35 }
GOLDPETAL:  { exchange: MCX, kind: FUT, lot_size: 1, allow_overnight: true }
GOLDGUINEA: { exchange: MCX, kind: FUT, lot_size: 1, allow_overnight: true }
BTCUSD:     { exchange: CRYPTO, kind: FUT, lot_size: 0.001, allow_overnight: true }
ETHUSD:     { exchange: CRYPTO, kind: FUT, lot_size: 0.01, allow_overnight: true }
```

Plan 02 has a task that fetches the current lot sizes from the broker instrument master and fails CI if this file disagrees.

- [ ] **Step 5: Run it.** `uv run pytest tests/test_config.py -q` should pass all tests.
- [ ] **Step 6: Commit.** `git commit -m "feat(config): validated risk + instrument config, limits only tighten"`

---

### Task 3: Order models and the daily-loss / drawdown limits

**Files:**
- Create: `src/trader/models.py`, `src/trader/risk/__init__.py`, `src/trader/risk/limits.py`
- Test: `tests/risk/test_limits.py`

**Interfaces:**
- Produces from `models.py`:
  - `Leg(symbol: str, exchange: str, side: Literal["BUY","SELL"], lots: int, option_type: Literal["CE","PE"] | None = None, strike: float | None = None, expiry: str | None = None, price: float | None = None)`
  - `OrderGroup(strategy: str, legs: list[Leg], stop_distance: float | None = None, atr: float | None = None, defined_max_loss_inr: float | None = None, margin_required_inr: float = 0, is_add_to_loser: bool = False)`
  - `RiskDecision(allowed: bool, reasons: list[str])`
- Produces from `limits.py`:
  - `RiskState(equity_peak: float, day_start_equity: float, equity: float, halted: bool = False, day_stopped: bool = False, equity_ts: float | None = None)`. `equity_ts` is the epoch-seconds time of the last equity reading.
  - `LimitStatus = Literal["OK","DAY_STOP","HALT"]`
  - `evaluate(state: RiskState, cfg: RiskConfig) -> LimitStatus`, which also updates `state.equity_peak`, `state.day_stopped` and `state.halted`
  - `new_day(state) -> None`, which resets `day_stopped` and `day_start_equity` but **never** `halted`
  - `owner_reset_halt(state) -> None`
  - `save_state(state: RiskState, path: Path) -> None`: atomic write (temp file, then `os.replace`)
  - `load_state(path: Path, capital_inr: float) -> RiskState`: **fail-closed**. A missing or corrupt file returns a state with `halted=True`, so trading cannot resume until the owner resets it.

**Acceptance Criteria:**
- A daily loss at exactly 2% of **day-start equity** returns `DAY_STOP`, so the limit scales with the account.
- A drawdown at exactly 10% from peak returns `HALT`, and `halted` stays true across `new_day()`.
- Only `owner_reset_halt` clears `halted`.
- A new equity high raises `equity_peak`.
- State survives a restart: `save_state` then `load_state` round-trips every field.
- A missing or corrupt state file loads as `halted=True` (fail-closed).

- [ ] **Step 1: Failing tests `tests/risk/test_limits.py`** (also create an empty `tests/risk/__init__.py`)

```python
from trader.config import RiskConfig
from trader.risk.limits import RiskState, evaluate, new_day, owner_reset_halt

CFG = RiskConfig(capital_inr=100000, max_daily_loss_pct=2, max_drawdown_pct=10,
                 max_trade_risk_pct=1, gap_atr_multiple=3, max_margin_pct=60,
                 orders_per_second=2)


def s(equity, peak=100000, day_start=100000):
    return RiskState(equity_peak=peak, day_start_equity=day_start, equity=equity)


def test_ok_within_limits():
    assert evaluate(s(99000), CFG) == "OK"


def test_day_stop_at_two_percent():
    st = s(98000)
    assert evaluate(st, CFG) == "DAY_STOP" and st.day_stopped


def test_halt_at_ten_percent_drawdown_survives_new_day():
    st = s(90000, peak=100000, day_start=91000)
    assert evaluate(st, CFG) == "HALT" and st.halted
    new_day(st)
    assert evaluate(st, CFG) == "HALT"
    owner_reset_halt(st)
    assert st.halted is False


def test_new_high_raises_peak():
    st = s(105000)
    evaluate(st, CFG)
    assert st.equity_peak == 105000


def test_state_round_trips(tmp_path):
    from trader.risk.limits import load_state, save_state
    st = s(95000)
    st.day_stopped = True
    save_state(st, tmp_path / "risk_state.json")
    assert load_state(tmp_path / "risk_state.json", 100000) == st


def test_missing_or_corrupt_state_fails_closed(tmp_path):
    from trader.risk.limits import load_state
    assert load_state(tmp_path / "nope.json", 100000).halted is True
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert load_state(bad, 100000).halted is True
```

- [ ] **Step 2: Run it.** The test should fail with an import error.
- [ ] **Step 3: Implement**

```python
# src/trader/models.py
from typing import Literal

from pydantic import BaseModel, PositiveInt


class Leg(BaseModel):
    symbol: str
    exchange: str
    side: Literal["BUY", "SELL"]
    lots: PositiveInt
    option_type: Literal["CE", "PE"] | None = None
    strike: float | None = None
    expiry: str | None = None
    price: float | None = None  # limit price per unit; lets risk credit known premium


class OrderGroup(BaseModel):
    strategy: str
    legs: list[Leg]
    stop_distance: float | None = None      # price units, futures only
    atr: float | None = None                # price units, futures only
    defined_max_loss_inr: float | None = None  # option structures
    margin_required_inr: float = 0
    is_add_to_loser: bool = False


class RiskDecision(BaseModel):
    allowed: bool
    reasons: list[str] = []
```

```python
# src/trader/risk/limits.py
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from trader.config import RiskConfig

LimitStatus = Literal["OK", "DAY_STOP", "HALT"]


@dataclass
class RiskState:
    equity_peak: float
    day_start_equity: float
    equity: float
    halted: bool = False
    day_stopped: bool = False
    equity_ts: float | None = None  # epoch seconds of last equity reading


def evaluate(state: RiskState, cfg: RiskConfig) -> LimitStatus:
    state.equity_peak = max(state.equity_peak, state.equity)
    drawdown_pct = (state.equity_peak - state.equity) / state.equity_peak * 100
    if state.halted or drawdown_pct >= cfg.max_drawdown_pct:
        state.halted = True
        return "HALT"
    day_loss_pct = (state.day_start_equity - state.equity) / state.day_start_equity * 100
    if state.day_stopped or day_loss_pct >= cfg.max_daily_loss_pct:
        state.day_stopped = True
        return "DAY_STOP"
    return "OK"


def new_day(state: RiskState) -> None:
    state.day_stopped = False
    state.day_start_equity = state.equity


def owner_reset_halt(state: RiskState) -> None:
    state.halted = False
    state.equity_peak = state.equity


def save_state(state: RiskState, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(state)), encoding="utf-8")
    os.replace(tmp, path)  # atomic on the same filesystem


def load_state(path: Path, capital_inr: float) -> RiskState:
    """Fail closed: anything unreadable starts halted until the owner resets."""
    try:
        return RiskState(**json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return RiskState(equity_peak=capital_inr, day_start_equity=capital_inr,
                         equity=capital_inr, halted=True)
```

- [ ] **Step 4: Run it.** `uv run pytest tests/risk -q` should pass.
- [ ] **Step 5: Commit.** `git commit -m "feat(risk): daily-loss stop and drawdown halt"`

---

### Task 4: Pre-trade checks

**Files:**
- Create: `src/trader/risk/pretrade.py`
- Test: `tests/risk/test_pretrade.py`

**Interfaces:**
- Consumes: `RiskConfig`, `Instrument`, `OrderGroup`, `Leg`, `RiskDecision`, `RiskState`.
- Produces: `check(group: OrderGroup, cfg: RiskConfig, instruments: dict[str, Instrument], state: RiskState, margin_used_inr: float) -> RiskDecision` and `structural_max_loss(legs: list[Leg], instruments: dict[str, Instrument]) -> float | None`.

**Acceptance Criteria:**
- Any unhedged short option leg is rejected with `naked_short_option`. A short leg counts as hedged only if a BUY leg exists with the same symbol, option_type and expiry and at least as many lots.
- If a futures leg is missing `stop_distance` or `atr`, the group is rejected with `missing_stop_or_atr`.
- Worst-case loss on futures = (stop_distance + gap_atr_multiple × atr) × lot_size × lots. If it exceeds max_trade_risk_pct of `state.equity`, the group is rejected with `trade_risk_exceeds_limit`. This applies even at 1 lot, and it is what makes capital gating work.
- An option group with no `defined_max_loss_inr` is rejected with `undefined_option_risk`.
- **The engine does not trust the strategy's number.** `structural_max_loss` computes the worst expiry payoff from strikes, sides and lots for each symbol. It checks every strike and zero, and subtracts the net premium only when every leg has a `price`. Option risk = max(computed, `defined_max_loss_inr`).
- Legs it cannot compute are rejected with `unverifiable_option_risk`: a missing strike or expiry, mixed expiries (calendars come later), net short calls (unbounded) or an unknown symbol.
- `is_add_to_loser=True` is rejected with `averaging_down_banned`.
- margin_used + margin_required > max_margin_pct of equity is rejected with `margin_cap`.
- Lots above `max_lots[symbol]` are rejected with `max_lots`. A symbol missing from `max_lots` is capped at 1 lot (fail-closed, never unlimited). Lots are summed per (symbol, side, option type) across the group, so a 1-lot condor passes a cap of 1 but splitting lots across strikes does not. A cap on total exposure per symbol, if wanted, is a separate later check.
- An unknown symbol is rejected with `unknown_instrument`.
- If `state.halted` or `state.day_stopped`, the group is rejected with `trading_stopped`.
- All failing reasons are reported together, not just the first one.

- [ ] **Step 1: Failing tests `tests/risk/test_pretrade.py`**

```python
from trader.config import Instrument, RiskConfig
from trader.models import Leg, OrderGroup
from trader.risk.limits import RiskState
from trader.risk.pretrade import check

CFG = RiskConfig(capital_inr=100000, max_daily_loss_pct=2, max_drawdown_pct=10,
                 max_trade_risk_pct=1, gap_atr_multiple=3, max_margin_pct=60,
                 max_lots={"GOLDPETAL": 5}, orders_per_second=2)
INST = {
    "NIFTY": Instrument(symbol="NIFTY", exchange="NFO", kind="OPT", lot_size=75),
    "GOLDPETAL": Instrument(symbol="GOLDPETAL", exchange="MCX", kind="FUT", lot_size=1),
    "GOLDM": Instrument(symbol="GOLDM", exchange="MCX", kind="FUT", lot_size=10),
}


def st(**kw):
    return RiskState(equity_peak=100000, day_start_equity=100000, equity=100000, **kw)


def opt(side, ot, strike, lots=1):
    return Leg(symbol="NIFTY", exchange="NFO", side=side, lots=lots,
               option_type=ot, strike=strike, expiry="2027-01-05")


def condor(max_loss=800.0, wing=10):
    # 10-point wings x lot 75 = 750 structural max loss (fits 1% of 1 lakh)
    return OrderGroup(strategy="ic", defined_max_loss_inr=max_loss, legs=[
        opt("SELL", "CE", 24500), opt("BUY", "CE", 24500 + wing),
        opt("SELL", "PE", 23500), opt("BUY", "PE", 23500 - wing)])


def fut(symbol, lots, stop, atr):
    return OrderGroup(strategy="gold", stop_distance=stop, atr=atr, legs=[
        Leg(symbol=symbol, exchange="MCX", side="BUY", lots=lots)])


def test_hedged_condor_allowed():
    assert check(condor(), CFG, INST, st(), 0).allowed


def test_naked_short_rejected():
    g = OrderGroup(strategy="x", defined_max_loss_inr=1, legs=[opt("SELL", "CE", 24500)])
    d = check(g, CFG, INST, st(), 0)
    assert not d.allowed and "naked_short_option" in d.reasons


def test_option_without_defined_risk_rejected():
    assert "undefined_option_risk" in check(condor(None), CFG, INST, st(), 0).reasons


def test_condor_risk_over_one_percent_rejected():
    assert "trade_risk_exceeds_limit" in check(condor(2500.0), CFG, INST, st(), 0).reasons


def test_engine_overrides_understated_strategy_risk():
    # 200-point wings: real max loss 200 * 75 = 15000, strategy claims 100
    d = check(condor(100.0, wing=200), CFG, INST, st(), 0)
    assert "trade_risk_exceeds_limit" in d.reasons


def test_structural_max_loss_credits_known_premium():
    from trader.risk.pretrade import structural_max_loss
    legs = [opt("SELL", "CE", 24500), opt("BUY", "CE", 24520)]
    legs[0].price, legs[1].price = 12.0, 4.0  # net credit 8 points
    assert structural_max_loss(legs, INST) == (20 - 8) * 75


def test_unverifiable_option_risk_rejected():
    g = OrderGroup(strategy="x", defined_max_loss_inr=100, legs=[
        Leg(symbol="NIFTY", exchange="NFO", side="BUY", lots=1, option_type="CE")])
    assert "unverifiable_option_risk" in check(g, CFG, INST, st(), 0).reasons


def test_mini_gold_within_gap_stress_allowed():
    # (stop 100 + 3*ATR 50) * lot 1 * 2 lots = 500 <= 1000
    assert check(fut("GOLDPETAL", 2, 100, 50), CFG, INST, st(), 0).allowed


def test_big_contract_blocked_by_capital_even_one_lot():
    # (300 + 3*200) * 10 = 9000 > 1000 -> capital gating
    d = check(fut("GOLDM", 1, 300, 200), CFG, INST, st(), 0)
    assert "trade_risk_exceeds_limit" in d.reasons


def test_missing_stop_rejected():
    assert "missing_stop_or_atr" in check(fut("GOLDPETAL", 1, None, None), CFG, INST, st(), 0).reasons


def test_averaging_down_banned():
    g = fut("GOLDPETAL", 1, 100, 50)
    g.is_add_to_loser = True
    assert "averaging_down_banned" in check(g, CFG, INST, st(), 0).reasons


def test_margin_cap_and_max_lots_and_unknown():
    g = fut("GOLDPETAL", 6, 10, 5)
    g.margin_required_inr = 50000
    d = check(g, CFG, INST, st(), margin_used_inr=20000)
    assert {"margin_cap", "max_lots"} <= set(d.reasons)
    u = OrderGroup(strategy="x", legs=[Leg(symbol="XYZ", exchange="NSE", side="BUY", lots=1)])
    assert "unknown_instrument" in check(u, CFG, INST, st(), 0).reasons


def test_stopped_state_blocks_everything():
    assert "trading_stopped" in check(condor(), CFG, INST, st(day_stopped=True), 0).reasons
```

- [ ] **Step 2: Run it.** It should fail with an import error.
- [ ] **Step 3: Implement `src/trader/risk/pretrade.py`**

```python
from trader.config import Instrument, RiskConfig
from trader.models import Leg, OrderGroup, RiskDecision
from trader.risk.limits import RiskState


def _is_hedged(short: Leg, legs: list[Leg]) -> bool:
    hedge_lots = sum(
        leg.lots for leg in legs
        if leg.side == "BUY" and leg.symbol == short.symbol
        and leg.option_type == short.option_type and leg.expiry == short.expiry
    )
    short_lots = sum(
        leg.lots for leg in legs
        if leg.side == "SELL" and leg.symbol == short.symbol
        and leg.option_type == short.option_type and leg.expiry == short.expiry
    )
    return hedge_lots >= short_lots


def structural_max_loss(legs: list[Leg], instruments: dict[str, Instrument]) -> float | None:
    """Worst expiry loss in INR from the legs themselves; None if it cannot be bounded."""
    by_symbol: dict[str, list[Leg]] = {}
    for leg in legs:
        if leg.option_type:
            by_symbol.setdefault(leg.symbol, []).append(leg)
    total = 0.0
    for symbol, group in by_symbol.items():
        inst = instruments.get(symbol)
        if inst is None or any(g.strike is None or g.expiry is None for g in group):
            return None
        if len({g.expiry for g in group}) > 1:
            return None
        sign = {"BUY": 1, "SELL": -1}
        net_calls = sum(sign[g.side] * g.lots for g in group if g.option_type == "CE")
        if net_calls < 0:
            return None  # unbounded upside

        def payoff(price: float) -> float:
            value = 0.0
            for g in group:
                intrinsic = (max(price - g.strike, 0.0) if g.option_type == "CE"
                             else max(g.strike - price, 0.0))
                value += sign[g.side] * g.lots * intrinsic
            return value

        worst_points = -min(payoff(p) for p in [0.0, *sorted({g.strike for g in group})])
        if all(g.price is not None for g in group):
            worst_points -= sum(-sign[g.side] * g.lots * g.price for g in group)
        total += max(worst_points, 0.0) * inst.lot_size
    return total


def check(group: OrderGroup, cfg: RiskConfig, instruments: dict[str, Instrument],
          state: RiskState, margin_used_inr: float) -> RiskDecision:
    reasons: list[str] = []
    if state.halted or state.day_stopped:
        reasons.append("trading_stopped")
    if group.is_add_to_loser:
        reasons.append("averaging_down_banned")

    limit_inr = cfg.max_trade_risk_pct / 100 * state.equity
    option_legs = [leg for leg in group.legs if leg.option_type]
    fut_risk = 0.0
    for leg in group.legs:
        inst = instruments.get(leg.symbol)
        if inst is None:
            reasons.append("unknown_instrument")
            continue
        if leg.lots > cfg.max_lots.get(leg.symbol, 1):
            reasons.append("max_lots")
        if inst.kind == "FUT":
            if group.stop_distance is None or group.atr is None:
                reasons.append("missing_stop_or_atr")
            else:
                per_unit = group.stop_distance + cfg.gap_atr_multiple * group.atr
                fut_risk += per_unit * inst.lot_size * leg.lots
        if leg.option_type and leg.side == "SELL" and not _is_hedged(leg, group.legs):
            reasons.append("naked_short_option")

    opt_risk = 0.0
    if option_legs:
        computed = structural_max_loss(group.legs, instruments)
        if computed is None:
            reasons.append("unverifiable_option_risk")
        if group.defined_max_loss_inr is None:
            reasons.append("undefined_option_risk")
        opt_risk = max(computed or 0.0, group.defined_max_loss_inr or 0.0)
    if fut_risk + opt_risk > limit_inr:
        reasons.append("trade_risk_exceeds_limit")

    if margin_used_inr + group.margin_required_inr > cfg.max_margin_pct / 100 * state.equity:
        reasons.append("margin_cap")

    reasons = list(dict.fromkeys(reasons))
    return RiskDecision(allowed=not reasons, reasons=reasons)
```

- [ ] **Step 4: Run it.** `uv run pytest tests/risk -q` should pass.
- [ ] **Step 5: Commit.** `git commit -m "feat(risk): pre-trade checks with gap stress, naked-short ban, capital gating"`

---

### Task 5: Kill switch

**Files:**
- Create: `src/trader/risk/killswitch.py`
- Test: `tests/risk/test_killswitch.py`

**Interfaces:**
- Produces: `KillSwitch(flag_path: Path)` with the methods `.engage(reason: str) -> None`, `.is_engaged() -> bool`, `.reason() -> str | None` and `.owner_clear() -> None`.

**Acceptance Criteria:**
- Calling `engage` writes the flag file, and it persists across new `KillSwitch` instances (this simulates a process restart).
- Only `owner_clear` removes it.
- A flag file someone writes by hand (an emergency `touch`) also counts as engaged.

- [ ] **Step 1: Failing test**

```python
from trader.risk.killswitch import KillSwitch


def test_engage_persists_and_only_owner_clears(tmp_path):
    f = tmp_path / "KILL"
    KillSwitch(f).engage("manual")
    ks = KillSwitch(f)
    assert ks.is_engaged() and ks.reason() == "manual"
    ks.owner_clear()
    assert not KillSwitch(f).is_engaged()


def test_hand_touched_file_counts(tmp_path):
    f = tmp_path / "KILL"
    f.touch()
    assert KillSwitch(f).is_engaged()
```

- [ ] **Step 2: Run it.** It should fail.
- [ ] **Step 3: Implement**

```python
from pathlib import Path


class KillSwitch:
    def __init__(self, flag_path: Path):
        self.flag = Path(flag_path)

    def engage(self, reason: str) -> None:
        self.flag.parent.mkdir(parents=True, exist_ok=True)
        self.flag.write_text(reason, encoding="utf-8")

    def is_engaged(self) -> bool:
        return self.flag.exists()

    def reason(self) -> str | None:
        if not self.flag.exists():
            return None
        return self.flag.read_text(encoding="utf-8") or "engaged"

    def owner_clear(self) -> None:
        self.flag.unlink(missing_ok=True)
```

- [ ] **Step 4: Run it.** It should pass.
- [ ] **Step 5: Commit.** `git commit -m "feat(risk): persistent file-flag kill switch"`

---

### Task 6: Order throttle

**Files:**
- Create: `src/trader/broker/__init__.py`, `src/trader/broker/throttle.py`
- Test: `tests/broker/test_throttle.py` (plus `tests/broker/__init__.py`)

**Interfaces:**
- Produces: `Throttle(rate_per_sec: float, clock=time.monotonic, sleep=time.sleep)` with the method `.acquire() -> None`, which blocks until a slot is free.

**Acceptance Criteria:**
- At a rate of 2/s, the first order goes immediately and each later order waits 0.5 s after the previous one (using a fake clock).
- The rate comes from `RiskConfig.orders_per_second`, so it can never exceed 2.

- [ ] **Step 1: Failing test**

```python
from trader.broker.throttle import Throttle


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, d):
        self.sleeps.append(round(d, 3))
        self.t += d


def test_two_per_second_spacing():
    c = FakeClock()
    th = Throttle(2, clock=c.now, sleep=c.sleep)
    for _ in range(3):
        th.acquire()
    assert c.sleeps == [0.5, 0.5]
```

- [ ] **Step 2: Run it.** It should fail.
- [ ] **Step 3: Implement**

```python
import time


class Throttle:
    def __init__(self, rate_per_sec: float, clock=time.monotonic, sleep=time.sleep):
        self.interval = 1.0 / rate_per_sec
        self.clock, self.sleep = clock, sleep
        self.next_at: float | None = None

    def acquire(self) -> None:
        now = self.clock()
        if self.next_at is not None and now < self.next_at:
            self.sleep(self.next_at - now)
            now = self.next_at
        self.next_at = now + self.interval
```

- [ ] **Step 4: Run it.** It should pass.
- [ ] **Step 5: Commit.** `git commit -m "feat(broker): order throttle"`

---

### Task 7: OpenAlgo client with a live-mode guard

**Files:**
- Create: `src/trader/broker/openalgo.py`
- Test: `tests/broker/test_openalgo.py`

**Interfaces:**
- Consumes: `RiskConfig.live`.
- Produces:
  - `OpenAlgoClient(base_url: str, api_key: str, live: bool, env: Mapping[str,str] = os.environ, http: httpx.Client | None = None)`
  - `.place_order(leg: Leg, *, strategy: str, product: str, pricetype: str, price: float = 0, trigger_price: float = 0, quantity: int) -> str`, which returns an order id
  - `.positions() -> list[dict]`
  - `.funds() -> dict`
  - `LiveModeError`
  - `BrokerError`
  - `PaperModeError`: raised when `live=False` but OpenAlgo is not confirmed to be in Analyzer (paper) mode

**Acceptance Criteria:**
- With `live=True`, the constructor raises `LiveModeError` unless `env["TRADER_LIVE_CONFIRM"] == "I_ACCEPT_LIVE_RISK"`.
- Requests are sent as POST JSON to `/api/v1/placeorder`, `/api/v1/positionbook` and `/api/v1/funds`, with `apikey` in the body.
- If the response JSON has `status != "success"`, the client raises `BrokerError` carrying the message.
- **Paper mode is enforced, fail-closed.** With `live=False`, every `place_order` first calls OpenAlgo's analyzer-status endpoint. It raises `PaperModeError` without sending the order unless the response says Analyzer mode is on. An error or a missing field counts as off. Testing can never place a real order.
- The API key never appears in an exception message or a log line. httpx and httpcore loggers are pinned at WARNING or above, because their DEBUG output includes request bodies.

> **Verify before implementing:** check the analyzer-status path and response field (assumed below as `/api/v1/analyzer` returning `data.analyze_mode`), as well as the endpoint paths and field names against the OpenAlgo docs for the release tag pinned in Plan 04. The names below (`apikey, strategy, symbol, action, exchange, pricetype, product, quantity, price, trigger_price`) follow OpenAlgo's documented v1 REST API. If a pinned release differs, change only this file and its tests.

- [ ] **Step 1: Failing tests**

```python
import httpx
import pytest
import respx

from trader.broker.openalgo import BrokerError, LiveModeError, OpenAlgoClient, PaperModeError
from trader.models import Leg

URL = "http://openalgo.local"
LEG = Leg(symbol="GOLDPETAL", exchange="MCX", side="BUY", lots=1)


def client(live=False, env=None):
    return OpenAlgoClient(URL, "SECRET-KEY", live=live, env=env or {}, http=httpx.Client())


def analyzer(on=True):
    return respx.post(f"{URL}/api/v1/analyzer").mock(
        return_value=httpx.Response(200, json={"status": "success",
                                               "data": {"analyze_mode": on}}))


def test_live_requires_confirm_env():
    with pytest.raises(LiveModeError):
        client(live=True)
    client(live=True, env={"TRADER_LIVE_CONFIRM": "I_ACCEPT_LIVE_RISK"})


@respx.mock
def test_place_order_posts_and_returns_id():
    analyzer(True)
    route = respx.post(f"{URL}/api/v1/placeorder").mock(
        return_value=httpx.Response(200, json={"status": "success", "orderid": "42"}))
    oid = client().place_order(LEG, strategy="gold", product="NRML",
                               pricetype="MARKET", quantity=1)
    assert oid == "42"
    body = route.calls[0].request.read()
    assert b'"action":"BUY"' in body.replace(b" ", b"")


def test_httpx_body_logging_suppressed():
    import logging
    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING


@respx.mock
def test_paper_mode_refuses_when_analyzer_off_or_unknown():
    order = respx.post(f"{URL}/api/v1/placeorder").mock(
        return_value=httpx.Response(200, json={"status": "success", "orderid": "1"}))
    analyzer(False)
    with pytest.raises(PaperModeError):
        client().place_order(LEG, strategy="g", product="NRML", pricetype="MARKET", quantity=1)
    respx.post(f"{URL}/api/v1/analyzer").mock(
        return_value=httpx.Response(500, json={"status": "error", "message": "down"}))
    with pytest.raises(PaperModeError):
        client().place_order(LEG, strategy="g", product="NRML", pricetype="MARKET", quantity=1)
    assert not order.called


@respx.mock
def test_broker_error_hides_key():
    analyzer(True)
    respx.post(f"{URL}/api/v1/placeorder").mock(
        return_value=httpx.Response(200, json={"status": "error", "message": "bad symbol"}))
    with pytest.raises(BrokerError) as e:
        client().place_order(LEG, strategy="g", product="NRML", pricetype="MARKET", quantity=1)
    assert "bad symbol" in str(e.value) and "SECRET-KEY" not in str(e.value)
```

- [ ] **Step 2: Run it.** It should fail.
- [ ] **Step 3: Implement**

```python
import logging
import os
from collections.abc import Mapping

import httpx

from trader.models import Leg

# httpx/httpcore DEBUG logs include request bodies, which carry the API key.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

LIVE_TOKEN = "I_ACCEPT_LIVE_RISK"


class LiveModeError(RuntimeError):
    pass


class BrokerError(RuntimeError):
    pass


class PaperModeError(RuntimeError):
    pass


class OpenAlgoClient:
    def __init__(self, base_url: str, api_key: str, live: bool,
                 env: Mapping[str, str] = os.environ, http: httpx.Client | None = None):
        if live and env.get("TRADER_LIVE_CONFIRM") != LIVE_TOKEN:
            raise LiveModeError("live=true requires TRADER_LIVE_CONFIRM set by the owner")
        self.base = base_url.rstrip("/")
        self._key = api_key
        self.live = live
        self.http = http or httpx.Client(timeout=10)

    def _post(self, path: str, payload: dict) -> dict:
        r = self.http.post(f"{self.base}{path}", json={"apikey": self._key, **payload})
        data = r.json()
        if r.status_code != 200 or data.get("status") != "success":
            raise BrokerError(f"{path}: {data.get('message', r.status_code)}")
        return data

    def _assert_paper(self) -> None:
        """Fail closed: in paper mode, refuse unless OpenAlgo confirms Analyzer mode."""
        try:
            data = self._post("/api/v1/analyzer", {})
        except (BrokerError, httpx.HTTPError, ValueError):
            raise PaperModeError("cannot confirm OpenAlgo analyzer mode") from None
        if (data.get("data") or {}).get("analyze_mode") is not True:
            raise PaperModeError("live=false but OpenAlgo analyzer mode is OFF")

    def place_order(self, leg: Leg, *, strategy: str, product: str, pricetype: str,
                    quantity: int, price: float = 0, trigger_price: float = 0) -> str:
        if not self.live:
            self._assert_paper()
        data = self._post("/api/v1/placeorder", {
            "strategy": strategy, "symbol": leg.symbol, "action": leg.side,
            "exchange": leg.exchange, "pricetype": pricetype, "product": product,
            "quantity": str(quantity), "price": str(price), "trigger_price": str(trigger_price),
        })
        return str(data["orderid"])

    def positions(self) -> list[dict]:
        return self._post("/api/v1/positionbook", {}).get("data", [])

    def funds(self) -> dict:
        return self._post("/api/v1/funds", {}).get("data", {})
```

- [ ] **Step 4: Run it.** It should pass.
- [ ] **Step 5: Commit.** `git commit -m "feat(broker): OpenAlgo REST client with live-mode guard"`

---

### Task 8: OrderRouter, the single entry point

**Files:**
- Create: `src/trader/router.py`
- Test: `tests/test_router.py`, `tests/test_no_bypass.py`

**Interfaces:**
- Consumes: `check`, `evaluate`, `RiskState`, `KillSwitch`, `Throttle`, `OpenAlgoClient`, `Instrument`, `RiskConfig`.
- Produces:
  - `OrderRouter(cfg, instruments, state, killswitch, throttle, client, margin_used=lambda: 0.0, clock=time.time, max_equity_age_s=10.0)`
  - `.submit(group: OrderGroup, *, product: str, pricetype: str) -> RouteResult`
  - `RouteResult(sent: bool, order_ids: list[str], reasons: list[str], unwound: list[str], unwind_failed: list[str], unknown: list[str])`

**Acceptance Criteria:**
- Checks run in this order: kill switch → equity freshness (if `state.equity_ts` is None or older than `max_equity_age_s`, reject with `stale_equity`) → `evaluate()` (state must be OK) → `check()` → throttle per leg → client.
- Any failure returns `sent=False` with reasons, and the client is **never called**.
- BUY legs are sent before SELL legs, so a hedge exists before the short leg. If any leg errors, the router stops sending and engages the kill switch with `leg_failure`. It then **immediately unwinds**: for each leg already sent, in reverse order, it sends the opposite side, throttled but without pre-trade checks, since closing only reduces risk. The ids of the closing orders go in `unwound`, and the symbols of any that fail go in `unwind_failed`, which drives an alert.
- `sent=True` means the broker **accepted** the orders, not that they **filled**. Plan 04 tracks fills against the broker order book.
- Throttle and kill-switch contract (from Task 5 and 6 reviews): the router builds exactly one `Throttle` per broker account from `RiskConfig.orders_per_second` and shares it across every leg, unwind legs included. It never builds a second one. Every kill-switch engage call is logged with the order group's context, and an exception from `engage()` or `acquire()` stops sending (it is never swallowed as success).
- Broker error contract (from Task 7 review): `ValueError`, `PaperModeError`, `LiveModeError` and a plain `BrokerError` from `OpenAlgoClient.place_order` mean no order exists. `OrderStateUnknown(BrokerError)` means an order may exist; it carries `orderid` (may be None), `mode` and `status_code`. The router catches `OrderStateUnknown` before `BrokerError`, never retries or re-places any leg, and engages the kill switch (`order_state_unknown`). It unwinds only legs the broker confirmed. It never sends a blind opposite order for an unknown leg, because if that leg never existed the "close" would open a new naked position. The unknown leg goes in a new `RouteResult.unknown` list (orderid, or the symbol when there is none) for alerting and order-book reconciliation in Plan 04. A semi-auto reply is a plain `BrokerError` (a pending approval waits in OpenAlgo); the router treats it as a failed leg, and Plan 04 alerting must surface it. OpenAlgo's analyzer mode must not be switched while the bot runs.
- Price contract (from Task 4 review): `check()` credits option premium from `Leg.price`, so every leg that has a `price` is sent as a LIMIT order at exactly that price, never MARKET. A leg without a price is sent only if `check()` passed without premium credit. `margin_required_inr` is declared by the strategy; Plan 04 must reconcile it against the broker's margin API before live trading.
- `test_no_bypass.py` parses every module's AST. It fails if any module outside `router.py` and `broker/` references `place_order` (as an attribute or as a string), or if any module other than `router.py`, `app.py` or `broker/` imports the broker clients. `broker/__init__.py` must be empty.

- [ ] **Step 1: Failing tests `tests/test_router.py`**

```python
from trader.config import Instrument, RiskConfig
from trader.models import Leg, OrderGroup
from trader.risk.killswitch import KillSwitch
from trader.risk.limits import RiskState
from trader.router import OrderRouter

CFG = RiskConfig(capital_inr=100000, max_daily_loss_pct=2, max_drawdown_pct=10,
                 max_trade_risk_pct=1, gap_atr_multiple=3, max_margin_pct=60,
                 orders_per_second=2)
INST = {"NIFTY": Instrument(symbol="NIFTY", exchange="NFO", kind="OPT", lot_size=75)}


class FakeClient:
    def __init__(self, fail_on=None):
        self.calls, self.fail_on, self.attempts = [], fail_on, 0

    def place_order(self, leg, **kw):
        n, self.attempts = self.attempts, self.attempts + 1
        if n == self.fail_on:
            raise RuntimeError("boom")
        self.calls.append(leg.side)
        return str(len(self.calls))


class NoThrottle:
    def acquire(self):
        pass


def leg(side, ot, k):
    return Leg(symbol="NIFTY", exchange="NFO", side=side, lots=1, option_type=ot,
               strike=k, expiry="2027-01-05")


GROUP = OrderGroup(strategy="ic", defined_max_loss_inr=800, legs=[
    leg("SELL", "CE", 24500), leg("BUY", "CE", 24510)])  # 10 x 75 = 750 max loss


NOW = 1_000_000.0


def router(tmp_path, client, equity=100000, equity_ts=NOW):
    st = RiskState(equity_peak=100000, day_start_equity=100000, equity=equity,
                   equity_ts=equity_ts)
    return OrderRouter(CFG, INST, st, KillSwitch(tmp_path / "KILL"), NoThrottle(), client,
                       clock=lambda: NOW)


def test_buys_before_sells(tmp_path):
    c = FakeClient()
    r = router(tmp_path, c).submit(GROUP, product="NRML", pricetype="MARKET")
    assert r.sent and c.calls == ["BUY", "SELL"]


def test_kill_switch_blocks(tmp_path):
    c = FakeClient()
    rt = router(tmp_path, c)
    rt.killswitch.engage("test")
    assert not rt.submit(GROUP, product="NRML", pricetype="MARKET").sent and c.calls == []


def test_day_stop_blocks(tmp_path):
    c = FakeClient()
    r = router(tmp_path, c, equity=97000).submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and c.calls == []


def test_stale_or_missing_equity_blocks(tmp_path):
    for ts in (None, NOW - 11):
        c = FakeClient()
        r = router(tmp_path, c, equity_ts=ts).submit(GROUP, product="NRML", pricetype="MARKET")
        assert not r.sent and r.reasons == ["stale_equity"] and c.calls == []


def test_leg_failure_engages_kill(tmp_path):
    c = FakeClient(fail_on=1)
    rt = router(tmp_path, c)
    r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and r.order_ids == ["1"] and rt.killswitch.is_engaged()
    # BUY went out, SELL failed, then the BUY was closed with an opposite SELL
    assert c.calls == ["BUY", "SELL"] and r.unwound == ["2"] and r.unwind_failed == []
```

`tests/test_no_bypass.py` (AST, not text search):

```python
import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "trader"
BROKER = SRC / "broker"
MAY_CALL = {SRC / "router.py"}                # only file that calls place_order
MAY_IMPORT = {SRC / "router.py", SRC / "app.py"}  # app.py = composition root (Plan 04)
GUARDED = {"trader.broker.openalgo", "trader.broker.crypto"}


def _offences(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        where = f"{path.relative_to(SRC)}:{getattr(node, 'lineno', '?')}"
        if path not in MAY_CALL:
            if isinstance(node, ast.Attribute) and node.attr == "place_order":
                yield f"{where} references .place_order"
            if isinstance(node, ast.Constant) and node.value == "place_order":
                yield f"{where} 'place_order' string (getattr bypass)"
        if path not in MAY_IMPORT:
            if isinstance(node, ast.Import) and any(a.name in GUARDED for a in node.names):
                yield f"{where} imports broker client"
            if isinstance(node, ast.ImportFrom):
                if node.module in GUARDED or (
                    node.module == "trader.broker"
                    and any(a.name in {"openalgo", "crypto"} for a in node.names)
                ):
                    yield f"{where} imports broker client"


def test_only_router_reaches_order_api():
    offenders = [o for p in SRC.rglob("*.py")
                 if BROKER not in p.parents for o in _offences(p)]
    assert offenders == [], f"order bypass: {offenders}"


def test_broker_package_exports_nothing():
    assert (BROKER / "__init__.py").read_text(encoding="utf-8").strip() == ""
```

This catches aliasing, `getattr` string tricks and stray imports. It cannot stop deliberate obfuscation; CI code review and the owner-only live switch remain the backstop.

- [ ] **Step 2: Run it.** It should fail.
- [ ] **Step 3: Implement `src/trader/router.py`**

```python
import time
from dataclasses import dataclass, field

from trader.models import OrderGroup
from trader.risk.limits import evaluate
from trader.risk.pretrade import check


@dataclass
class RouteResult:
    sent: bool
    order_ids: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    unwound: list[str] = field(default_factory=list)
    unwind_failed: list[str] = field(default_factory=list)


class OrderRouter:
    """The only path from a strategy signal to the broker."""

    def __init__(self, cfg, instruments, state, killswitch, throttle, client,
                 margin_used=lambda: 0.0, clock=time.time, max_equity_age_s=10.0):
        self.cfg, self.instruments, self.state = cfg, instruments, state
        self.killswitch, self.throttle, self.client = killswitch, throttle, client
        self.margin_used = margin_used
        self.clock, self.max_equity_age_s = clock, max_equity_age_s

    def submit(self, group: OrderGroup, *, product: str, pricetype: str) -> RouteResult:
        if self.killswitch.is_engaged():
            return RouteResult(False, reasons=["kill_switch"])
        ts = self.state.equity_ts
        if ts is None or self.clock() - ts > self.max_equity_age_s:
            return RouteResult(False, reasons=["stale_equity"])
        status = evaluate(self.state, self.cfg)
        if status != "OK":
            return RouteResult(False, reasons=[status.lower()])
        decision = check(group, self.cfg, self.instruments, self.state, self.margin_used())
        if not decision.allowed:
            return RouteResult(False, reasons=decision.reasons)

        ids: list[str] = []
        sent_legs = []
        for leg in sorted(group.legs, key=lambda x: x.side != "BUY"):
            qty = leg.lots * self.instruments[leg.symbol].lot_size
            qty = int(qty) if float(qty).is_integer() else qty  # whole lots for NSE/MCX
            self.throttle.acquire()
            try:
                ids.append(self.client.place_order(
                    leg, strategy=group.strategy, product=product,
                    pricetype=pricetype, quantity=qty))
                sent_legs.append((leg, qty))
            except Exception:
                self.killswitch.engage("leg_failure")
                unwound, failed = self._unwind(sent_legs, group.strategy, product)
                return RouteResult(False, order_ids=ids, reasons=["leg_failure"],
                                   unwound=unwound, unwind_failed=failed)
        return RouteResult(True, order_ids=ids)

    def _unwind(self, sent_legs, strategy, product):
        """Close legs already sent, newest first. Risk-reducing, so no pre-trade check."""
        unwound, failed = [], []
        for leg, qty in reversed(sent_legs):
            opposite = leg.model_copy(update={"side": "SELL" if leg.side == "BUY" else "BUY",
                                              "price": None})
            self.throttle.acquire()
            try:
                unwound.append(self.client.place_order(
                    opposite, strategy=f"{strategy}:unwind", product=product,
                    pricetype="MARKET", quantity=qty))
            except Exception:
                failed.append(leg.symbol)
        return unwound, failed
```

- [ ] **Step 4: Run everything.** `uv run pytest -q && uv run ruff check .` should all pass.
- [ ] **Step 5: Commit and push.** `git commit -m "feat: OrderRouter single entry point with no-bypass test" && git push`. Check the CI run is green.

---

### Task 9: Crypto broker adapter (ccxt, testnet by default)

**Files:**
- Create: `src/trader/broker/crypto.py`
- Modify: `config/.env.example` (add `CRYPTO_EXCHANGE_ID=`, `CRYPTO_API_KEY=`, `CRYPTO_API_SECRET=`, `CRYPTO_TESTNET=true`)
- Test: `tests/broker/test_crypto.py`

**Interfaces:**
- Consumes: `Leg`, the same live-mode guard (`LIVE_TOKEN`, `LiveModeError`, `BrokerError` from `broker/openalgo.py`).
- Produces: `CryptoClient(exchange, live: bool, env: Mapping[str,str] = os.environ)`. Here `exchange` is a ccxt exchange object; tests inject a fake one. The class has the same methods as `OpenAlgoClient`: `.place_order(leg, *, strategy, product, pricetype, quantity, price=0, trigger_price=0) -> str`, `.positions() -> list[dict]` and `.funds() -> dict`. The `OrderRouter` from Task 8 can therefore use it with no changes. Crypto runs through its **own** router, `RiskState` and capital, separate from the Zerodha account.
- Produces: `make_crypto_client(env) -> CryptoClient`, which builds the ccxt exchange from env. Sandbox mode is on unless `live`.

**Acceptance Criteria:**
- With `live=False`, `make_crypto_client` calls `exchange.set_sandbox_mode(True)`, so the client uses the testnet.
- With `live=True`, the client needs `TRADER_LIVE_CONFIRM` exactly like Task 7.
- `pricetype` MARKET maps to ccxt `type="market"`. LIMIT maps to `"limit"` with a price. SL maps to a limit order with `params={"stopPrice": trigger_price}`. Side maps to `"buy"`/`"sell"`.
- Any ccxt exception is re-raised as `BrokerError`, and the message never contains the API key or secret.
- The `test_no_bypass.py` rule still holds, since `crypto.py` lives under `broker/`.

> **Verify before implementing:** check whether ccxt's `delta` exchange id covers **Delta Exchange India** (`api.india.delta.exchange`) or needs URL overrides, and whether its testnet is reachable through `set_sandbox_mode`. If India isn't supported directly, set the URLs in `make_crypto_client`. Only this file changes.

- [ ] **Step 1: Failing tests**

```python
import pytest

from trader.broker.crypto import CryptoClient, make_crypto_client
from trader.broker.openalgo import BrokerError, LiveModeError
from trader.models import Leg

LEG = Leg(symbol="BTCUSD", exchange="CRYPTO", side="BUY", lots=2)


class FakeEx:
    def __init__(self, fail=False):
        self.orders, self.sandbox, self.fail = [], None, fail

    def set_sandbox_mode(self, on):
        self.sandbox = on

    def create_order(self, symbol, type, side, amount, price=None, params=None):
        if self.fail:
            raise Exception("insufficient margin key=SECRET")
        self.orders.append((symbol, type, side, amount, price, params or {}))
        return {"id": "c1"}

    def fetch_positions(self):
        return []

    def fetch_balance(self):
        return {"total": {}}


def test_live_needs_confirm():
    with pytest.raises(LiveModeError):
        CryptoClient(FakeEx(), live=True, env={})


def test_market_and_stop_mapping():
    ex = FakeEx()
    c = CryptoClient(ex, live=False, env={})
    assert c.place_order(LEG, strategy="s", product="NRML", pricetype="MARKET", quantity=0.002) == "c1"
    c.place_order(LEG, strategy="s", product="NRML", pricetype="SL", quantity=0.002,
                  price=60000, trigger_price=60100)
    assert ex.orders[0][1:4] == ("market", "buy", 0.002)
    assert ex.orders[1][1] == "limit" and ex.orders[1][5]["stopPrice"] == 60100


def test_errors_wrapped_without_secret():
    c = CryptoClient(FakeEx(fail=True), live=False, env={})
    with pytest.raises(BrokerError) as e:
        c.place_order(LEG, strategy="s", product="NRML", pricetype="MARKET", quantity=0.002)
    assert "SECRET" not in str(e.value)


def test_factory_uses_sandbox_when_paper(monkeypatch):
    ex = FakeEx()
    monkeypatch.setattr("trader.broker.crypto._build_exchange", lambda env: ex)
    make_crypto_client({"CRYPTO_EXCHANGE_ID": "delta"})
    assert ex.sandbox is True
```

- [ ] **Step 2: Run it.** It should fail with an import error.
- [ ] **Step 3: Implement `src/trader/broker/crypto.py`**

```python
import os
from collections.abc import Mapping

from trader.broker.openalgo import LIVE_TOKEN, BrokerError, LiveModeError
from trader.models import Leg

_TYPES = {"MARKET": "market", "LIMIT": "limit", "SL": "limit"}


class CryptoClient:
    def __init__(self, exchange, live: bool, env: Mapping[str, str] = os.environ):
        if live and env.get("TRADER_LIVE_CONFIRM") != LIVE_TOKEN:
            raise LiveModeError("live=true requires TRADER_LIVE_CONFIRM set by the owner")
        self.ex, self.live = exchange, live

    def place_order(self, leg: Leg, *, strategy: str, product: str, pricetype: str,
                    quantity: float, price: float = 0, trigger_price: float = 0) -> str:
        params = {"stopPrice": trigger_price} if pricetype == "SL" else {}
        try:
            order = self.ex.create_order(
                leg.symbol, _TYPES[pricetype], leg.side.lower(), quantity,
                price or None, params)
        except Exception as exc:  # ccxt raises many types
            raise BrokerError(f"crypto order failed: {type(exc).__name__}") from None
        return str(order["id"])

    def positions(self) -> list[dict]:
        return self.ex.fetch_positions()

    def funds(self) -> dict:
        return self.ex.fetch_balance()


def _build_exchange(env: Mapping[str, str]):
    import ccxt

    cls = getattr(ccxt, env["CRYPTO_EXCHANGE_ID"])
    return cls({"apiKey": env.get("CRYPTO_API_KEY", ""),
                "secret": env.get("CRYPTO_API_SECRET", ""), "enableRateLimit": True})


def make_crypto_client(env: Mapping[str, str] = os.environ, live: bool = False) -> CryptoClient:
    ex = _build_exchange(env)
    if not live:
        ex.set_sandbox_mode(True)
    return CryptoClient(ex, live=live, env=env)
```

- [ ] **Step 4: Run it.** `uv run pytest -q` should pass everything.
- [ ] **Step 5: Commit.** `git commit -m "feat(broker): ccxt crypto adapter, testnet by default"`

---

## Spec coverage for this plan

| Spec item | Task |
|---|---|
| §11 secrets, gitleaks, push protection, Dependabot, pinned deps | 1 |
| §6 limits that may only tighten; live off by default | 2, 7 |
| §6 daily 2% stop (of day-start equity) and 10% drawdown halt with owner reset; fail-closed state persistence | 3 |
| §6 1% per-trade worst case (engine-computed option max loss), 3× ATR gap, capital gating, naked-short ban, no averaging down, margin cap, max lots | 4 |
| §6 kill switch | 5 |
| §2/§7 ≤ 2 orders/sec | 6 |
| §3 only `broker/` talks to OpenAlgo; live-mode double lock; paper mode enforced via Analyzer check (zero-spend testing) | 7 |
| §3 every order passes `risk/`, AST-enforced no bypass, API key kept out of logs; §7 leg-failure immediate unwind and stale-data block | 8 |
| §14.10 crypto in phase one: adapter, testnet, live guard | 9 (24/7 runtime in Plan 09) |

Everything else in the spec is assigned to Plans 02–09 in the table at the top. Nothing is dropped.

## Stress Test Results: Plan 01

### Resolved decisions
1. Risk state is persisted atomically and fails closed: a missing or corrupt file starts halted (Task 3).
2. Orders are blocked when the equity reading is missing or more than 10 seconds old (Task 8).
3. The daily 2% loss is measured on the day's starting equity, so it scales with the account (Task 3, spec §6).
4. The engine computes option max loss itself, takes the larger of its figure and the strategy's, and rejects legs it cannot bound (Task 4).
5. Strategy 1 is now mini gold futures. The NIFTY condor fails the 1% (₹1,000) check at ₹1 lakh, so the owner chose gold first (spec §5).
6. On a leg failure, the router immediately sends opposite-side orders to unwind; `sent` means accepted, not filled (Task 8).
7. The no-bypass test is AST-based, broker exports are empty, and httpx body logging is suppressed (Tasks 7–8).
8. *(Found in the self-check.)* Paper mode is enforced: every paper order requires OpenAlgo Analyzer mode to be confirmed ON, otherwise it is refused (Task 7). Owner rule: zero money spent on testing.

### Changes made
- Test fixtures had passed a ₹3,000 condor loss against a ₹1,000 limit. Fixed.
- `Leg.price` was added so known premium can be credited.

### Deferred
- Fill tracking and order-book reconciliation go to Plan 04.
- Calendar spreads (mixed expiries) are currently rejected as unverifiable. Support goes to Plan 07.
- Real lot sizes and margins are checked against the broker in Plan 02.

### Confidence
- **Overall:** High for the safety core. Medium for the OpenAlgo field names, which must be verified against the pinned release.
