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
