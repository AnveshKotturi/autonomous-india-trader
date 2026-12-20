import re
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, StrictBool, field_validator

# Hard ceilings from the spec. Config may be stricter, never looser.
CEIL_DAILY, CEIL_DD, CEIL_TRADE, MIN_GAP, CEIL_OPS = 2.0, 10.0, 1.0, 3.0, 2.0

# Frozen: ceilings cannot be bypassed by assignment at runtime. extra=forbid: a typo'd
# key fails loudly instead of silently dropping a limit. allow_inf_nan=False: .inf/.nan
# can never satisfy a limit.
_STRICT = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class RiskConfig(BaseModel):
    model_config = _STRICT

    capital_inr: float = Field(gt=0)
    max_daily_loss_pct: float = Field(gt=0, le=CEIL_DAILY)
    max_drawdown_pct: float = Field(gt=0, le=CEIL_DD)
    max_trade_risk_pct: float = Field(gt=0, le=CEIL_TRADE)
    gap_atr_multiple: float = Field(ge=MIN_GAP)
    max_margin_pct: float = Field(gt=0, le=100)
    max_lots: Mapping[str, PositiveInt] = Field(default_factory=lambda: MappingProxyType({}))
    allow_naked_short_options: Literal[False] = False
    orders_per_second: float = Field(gt=0, le=CEIL_OPS)
    live: StrictBool = False

    @field_validator("max_lots", mode="after")
    @classmethod
    def _freeze_max_lots(cls, v: Mapping[str, int]) -> Mapping[str, int]:
        # frozen=True only blocks attribute assignment; make the mapping itself read-only too.
        return MappingProxyType(dict(v))


class Instrument(BaseModel):
    model_config = _STRICT

    symbol: str
    exchange: Literal["NSE", "NFO", "MCX", "CRYPTO"]
    kind: Literal["FUT", "OPT"]
    lot_size: float = Field(gt=0)  # crypto contracts can be fractional (e.g. 0.001 BTC)
    allow_overnight: StrictBool = False


class _Loader(yaml.SafeLoader):
    """SafeLoader where only true/false are booleans.

    YAML 1.1 reads yes/no/on/off (and y/n) as booleans, so `live: on` would silently
    enable live trading. Here those load as plain strings and StrictBool rejects them.
    """


_Loader.yaml_implicit_resolvers = {
    ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:bool"]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF")
)


def _load_mapping(path: Path) -> dict[str, Any]:
    path = Path(path)
    raw = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)  # safe subclass
    if not isinstance(raw, dict):
        msg = f"{path.name}: expected a YAML mapping at the top level, got {type(raw).__name__}"
        raise ValueError(msg)  # noqa: TRY004  (callers catch ValueError, as pydantic's does)
    return raw


def load_risk_config(path: Path) -> RiskConfig:
    return RiskConfig(**_load_mapping(path))


def load_instruments(path: Path) -> dict[str, Instrument]:
    raw = _load_mapping(path)
    for key, value in raw.items():
        if not isinstance(value, dict):
            msg = f"{Path(path).name}: instrument {key!r} must be a mapping, got {type(value).__name__}"
            raise ValueError(msg)  # noqa: TRY004
    return {k: Instrument(symbol=k, **v) for k, v in raw.items()}
