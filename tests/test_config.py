from pathlib import Path

import pytest
from pydantic import ValidationError

from trader.config import RiskConfig, load_instruments, load_risk_config

ROOT = Path(__file__).resolve().parents[1]

BASE = {
    "capital_inr": 100000, "max_daily_loss_pct": 2, "max_drawdown_pct": 10,
    "max_trade_risk_pct": 1, "gap_atr_multiple": 3, "max_margin_pct": 60, "max_lots": {},
    "allow_naked_short_options": False, "orders_per_second": 2, "live": False,
}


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
