from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, StrictBool

# Same fail-closed posture as config: typo'd keys fail loudly, .inf/.nan are rejected,
# and a built order cannot be mutated between risk check and routing.
_STRICT = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class Leg(BaseModel):
    model_config = _STRICT

    symbol: str
    exchange: str
    side: Literal["BUY", "SELL"]
    lots: PositiveInt
    option_type: Literal["CE", "PE"] | None = None
    strike: float | None = None
    expiry: str | None = None
    price: float | None = None  # limit price per unit; lets risk credit known premium


class OrderGroup(BaseModel):
    model_config = _STRICT

    strategy: str
    legs: tuple[Leg, ...]  # tuple so frozen is deep: legs cannot be appended after the check
    stop_distance: float | None = None  # price units, futures only
    atr: float | None = None  # price units, futures only
    defined_max_loss_inr: float | None = None  # option structures
    margin_required_inr: float = Field(default=0, ge=0)
    is_add_to_loser: StrictBool = False


class RiskDecision(BaseModel):
    model_config = _STRICT

    allowed: bool
    reasons: tuple[str, ...] = ()
