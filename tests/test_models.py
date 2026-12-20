import pytest
from pydantic import ValidationError

from trader.models import Leg, OrderGroup, RiskDecision


def leg(**kw):
    return Leg(**{"symbol": "NIFTY", "exchange": "NFO", "side": "BUY", "lots": 1, **kw})


def test_models_build_with_defaults():
    g = OrderGroup(strategy="trend", legs=[leg()])
    assert g.margin_required_inr == 0 and g.is_add_to_loser is False
    assert RiskDecision(allowed=True).reasons == []


@pytest.mark.parametrize("kw", [{"lots": 0}, {"lots": -1}, {"side": "HOLD"}, {"option_type": "XX"},
                                {"price": float("nan")}, {"bogus": 1}])
def test_leg_rejects_bad_input(kw):
    with pytest.raises(ValidationError):
        leg(**kw)


def test_order_group_rejects_bad_input():
    with pytest.raises(ValidationError):
        OrderGroup(strategy="x", legs=[leg()], atr=float("inf"))
    with pytest.raises(ValidationError):
        OrderGroup(strategy="x", legs=[leg()], is_add_to_loser="no")
    with pytest.raises(ValidationError):
        OrderGroup(strategy="x", legs=[leg()], margin_required_inr=-1)
