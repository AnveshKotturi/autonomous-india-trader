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


def test_risk_config_is_immutable():
    cfg = RiskConfig(**BASE)
    with pytest.raises(ValidationError):
        cfg.max_daily_loss_pct = 50


def test_instrument_is_immutable():
    inst = load_instruments(ROOT / "config/instruments.yaml")["NIFTY"]
    with pytest.raises(ValidationError):
        inst.lot_size = 1e9


def test_unknown_risk_key_rejected():
    with pytest.raises(ValidationError):
        RiskConfig(**BASE, max_lot={"NIFTY": 1})


def test_unknown_instrument_key_rejected(tmp_path):
    p = tmp_path / "i.yaml"
    p.write_text("NIFTY: { exchange: NFO, kind: OPT, lot_size: 75, lotsize: 1 }\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_instruments(p)


@pytest.mark.parametrize("bad", [float("inf"), float("nan")])
@pytest.mark.parametrize(
    "field", ["capital_inr", "gap_atr_multiple", "max_daily_loss_pct", "orders_per_second"]
)
def test_inf_nan_rejected_in_risk_config(field, bad):
    with pytest.raises(ValidationError):
        RiskConfig(**{**BASE, field: bad})


@pytest.mark.parametrize("literal", [".inf", ".nan"])
def test_inf_nan_rejected_in_yaml(tmp_path, literal):
    p = tmp_path / "r.yaml"
    p.write_text(f"capital_inr: {literal}\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_risk_config(p)


@pytest.mark.parametrize("bad", [".inf", ".nan", 0, -1])
def test_bad_lot_size_rejected(tmp_path, bad):
    p = tmp_path / "i.yaml"
    p.write_text(f"NIFTY: {{ exchange: NFO, kind: OPT, lot_size: {bad} }}\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_instruments(p)


@pytest.mark.parametrize("bad", [0, -1, 2.5])
def test_bad_max_lots_rejected(bad):
    with pytest.raises(ValidationError):
        RiskConfig(**{**BASE, "max_lots": {"NIFTY": bad}})


@pytest.mark.parametrize("text", ["", "[1, 2]\n", "just a string\n"])
def test_risk_yaml_not_a_mapping(tmp_path, text):
    p = tmp_path / "risk.yaml"
    p.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="risk.yaml"):
        load_risk_config(p)


@pytest.mark.parametrize("text", ["", "[1, 2]\n", "NIFTY: 75\n", "NIFTY:\n"])
def test_instruments_yaml_not_a_mapping(tmp_path, text):
    p = tmp_path / "instruments.yaml"
    p.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="instruments.yaml"):
        load_instruments(p)


@pytest.mark.parametrize("bad", ["yes", "1", '"yes"', '"1"', "on", "On", "y"])
def test_live_must_be_strict_true(tmp_path, bad):
    p = tmp_path / "r.yaml"
    base = "\n".join(f"{k}: {v}" for k, v in BASE.items() if k not in ("live", "max_lots"))
    p.write_text(f"{base}\nlive: {bad}\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_risk_config(p)


def test_live_true_in_yaml_accepted(tmp_path):
    p = tmp_path / "r.yaml"
    base = "\n".join(f"{k}: {v}" for k, v in BASE.items() if k not in ("live", "max_lots"))
    p.write_text(f"{base}\nlive: true\n", encoding="utf-8")
    assert load_risk_config(p).live is True


def test_live_true_accepted():
    assert RiskConfig(**{**BASE, "live": True}).live is True


def test_max_lots_is_immutable():
    cfg = RiskConfig(**{**BASE, "max_lots": {"NIFTY": 1}})
    with pytest.raises(TypeError):
        cfg.max_lots["NIFTY"] = 999
    with pytest.raises(TypeError):
        cfg.max_lots["BANKNIFTY"] = 5
    assert cfg.max_lots.get("NIFTY") == 1 and cfg.max_lots.get("X", 1) == 1
