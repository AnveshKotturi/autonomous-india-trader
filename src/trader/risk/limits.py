import json
import math
import os
from dataclasses import asdict, dataclass, fields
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


def _positive_finite(x: object) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0


def evaluate(state: RiskState, cfg: RiskConfig) -> LimitStatus:
    """Update peak and flags from current equity. Unusable numbers fail closed (HALT)."""
    if not all(_positive_finite(v) for v in (state.equity, state.equity_peak, state.day_start_equity)):
        state.halted = True
        return "HALT"
    state.equity_peak = max(state.equity_peak, state.equity)
    # Compare amounts (not derived percentages) so "exactly at the limit" has no rounding slack.
    drawdown = state.equity_peak - state.equity
    if state.halted or drawdown * 100 >= cfg.max_drawdown_pct * state.equity_peak:
        state.halted = True
        return "HALT"
    day_loss = state.day_start_equity - state.equity
    if state.day_stopped or day_loss * 100 >= cfg.max_daily_loss_pct * state.day_start_equity:
        state.day_stopped = True
        return "DAY_STOP"
    return "OK"


def new_day(state: RiskState) -> None:
    """Reset the daily stop. Never touches `halted`: only the owner clears that."""
    state.day_stopped = False
    state.day_start_equity = state.equity


def owner_reset_halt(state: RiskState) -> None:
    state.halted = False
    state.equity_peak = state.equity


def save_state(state: RiskState, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.write(json.dumps(asdict(state)))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)  # atomic on the same filesystem
    except BaseException:
        tmp.unlink(missing_ok=True)  # never leave a half-written temp file behind
        raise
    if os.name != "nt":  # make the rename itself durable; Windows cannot fsync a directory
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def _parse_state(raw: object) -> RiskState:
    if not isinstance(raw, dict) or set(raw) - {f.name for f in fields(RiskState)}:
        msg = "state must be an object with RiskState fields only"
        raise ValueError(msg)
    state = RiskState(**raw)
    if not all(_positive_finite(v) for v in (state.equity, state.equity_peak, state.day_start_equity)):
        msg = "equity fields must be positive finite numbers"
        raise ValueError(msg)
    if not (isinstance(state.halted, bool) and isinstance(state.day_stopped, bool)):
        msg = "halted and day_stopped must be booleans"
        raise ValueError(msg)  # noqa: TRY004
    ts = state.equity_ts
    if ts is not None and not _positive_finite(ts):
        msg = "equity_ts must be null or a positive finite number"
        raise ValueError(msg)
    return state


def load_state(path: Path, capital_inr: float) -> RiskState:
    """Fail closed: anything missing, unreadable or invalid starts halted until the owner resets."""
    try:
        return _parse_state(json.loads(Path(path).read_text(encoding="utf-8")))
    except Exception:  # noqa: BLE001  (e.g. RecursionError, MemoryError: any failure halts)
        return RiskState(equity_peak=capital_inr, day_start_equity=capital_inr,
                         equity=capital_inr, halted=True)
