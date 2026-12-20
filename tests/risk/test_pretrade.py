import pytest

from trader.config import Instrument, RiskConfig
from trader.models import Leg, OrderGroup
from trader.risk.limits import RiskState
from trader.risk.pretrade import check, structural_max_loss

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


def opt(side, ot, strike, lots=1, **kw):
    return Leg(symbol="NIFTY", exchange="NFO", side=side, lots=lots,
               option_type=ot, strike=strike, expiry="2027-01-05", **kw)


def condor(max_loss=800.0, wing=10):
    # 10-point wings x lot 75 = 750 structural max loss (fits 1% of 1 lakh)
    return OrderGroup(strategy="ic", defined_max_loss_inr=max_loss, legs=[
        opt("SELL", "CE", 24500), opt("BUY", "CE", 24500 + wing),
        opt("SELL", "PE", 23500), opt("BUY", "PE", 23500 - wing)])


def fut(symbol, lots, stop, atr, **kw):
    return OrderGroup(strategy="gold", stop_distance=stop, atr=atr, legs=[
        Leg(symbol=symbol, exchange="MCX", side="BUY", lots=lots)], **kw)


def test_hedged_condor_allowed():
    assert check(condor(), CFG, INST, st(), 0).allowed


def test_condor_structural_loss_is_wing_times_lot():
    assert structural_max_loss(condor().legs, INST) == 10 * 75


def test_naked_short_rejected():
    g = OrderGroup(strategy="x", defined_max_loss_inr=1, legs=[opt("SELL", "CE", 24500)])
    d = check(g, CFG, INST, st(), 0)
    assert not d.allowed and "naked_short_option" in d.reasons


def test_short_with_fewer_hedge_lots_is_naked():
    g = OrderGroup(strategy="x", defined_max_loss_inr=1, legs=[
        opt("SELL", "PE", 23500, lots=2), opt("BUY", "PE", 23490, lots=1)])
    assert "naked_short_option" in check(g, CFG, INST, st(), 0).reasons


def test_option_without_defined_risk_rejected():
    assert "undefined_option_risk" in check(condor(None), CFG, INST, st(), 0).reasons


def test_condor_risk_over_one_percent_rejected():
    assert "trade_risk_exceeds_limit" in check(condor(2500.0), CFG, INST, st(), 0).reasons


def test_engine_overrides_understated_strategy_risk():
    # 200-point wings: real max loss 200 * 75 = 15000, strategy claims 100
    d = check(condor(100.0, wing=200), CFG, INST, st(), 0)
    assert "trade_risk_exceeds_limit" in d.reasons


def test_structural_max_loss_credits_known_premium():
    legs = [opt("SELL", "CE", 24500, price=12.0), opt("BUY", "CE", 24520, price=4.0)]
    # 20-point spread minus 8 points net credit
    assert structural_max_loss(legs, INST) == (20 - 8) * 75


def test_structural_max_loss_no_credit_when_a_price_is_missing():
    legs = [opt("SELL", "CE", 24500, price=12.0), opt("BUY", "CE", 24520)]
    assert structural_max_loss(legs, INST) == 20 * 75


def test_unverifiable_option_risk_rejected():
    g = OrderGroup(strategy="x", defined_max_loss_inr=100, legs=[
        Leg(symbol="NIFTY", exchange="NFO", side="BUY", lots=1, option_type="CE")])
    assert "unverifiable_option_risk" in check(g, CFG, INST, st(), 0).reasons


def test_mixed_expiries_unverifiable():
    legs = [opt("SELL", "CE", 24500),
            Leg(symbol="NIFTY", exchange="NFO", side="BUY", lots=1, option_type="CE",
                strike=24510, expiry="2027-01-12")]
    assert structural_max_loss(legs, INST) is None


def test_unknown_option_symbol_unverifiable():
    legs = [Leg(symbol="XYZ", exchange="NFO", side="BUY", lots=1, option_type="CE",
                strike=100, expiry="2027-01-05")]
    assert structural_max_loss(legs, INST) is None


def test_option_instrument_leg_without_option_type_rejected():
    # NIFTY is an OPT instrument; a leg without option_type must not slip through with zero risk.
    g = OrderGroup(strategy="x", defined_max_loss_inr=100, legs=[
        Leg(symbol="NIFTY", exchange="NFO", side="SELL", lots=1)])
    d = check(g, CFG, INST, st(), 0)
    assert not d.allowed and "unverifiable_option_risk" in d.reasons


@pytest.mark.parametrize("kw", [{"strike": -5.0}, {"price": -100.0}])
def test_nonsense_strike_or_price_unverifiable(kw):
    base = {"strike": 23490.0, "price": 1.0}
    legs = [opt("SELL", "PE", 23500, price=1.0), opt("BUY", "PE", **{**base, **kw})]
    assert structural_max_loss(legs, INST) is None


def test_mini_gold_within_gap_stress_allowed():
    # (stop 100 + 3*ATR 50) * lot 1 * 2 lots = 500 <= 1000
    assert check(fut("GOLDPETAL", 2, 100, 50), CFG, INST, st(), 0).allowed


def test_big_contract_blocked_by_capital_even_one_lot():
    # (300 + 3*200) * 10 = 9000 > 1000 -> capital gating
    d = check(fut("GOLDM", 1, 300, 200), CFG, INST, st(), 0)
    assert "trade_risk_exceeds_limit" in d.reasons


def test_gap_stress_just_over_limit_rejected():
    # (400 + 3*101) * 1 = 703 per lot; 2 lots = 1406 > 1000. Without gap stress it would be 800.
    assert "trade_risk_exceeds_limit" in check(fut("GOLDPETAL", 2, 400, 101), CFG, INST, st(), 0).reasons


def test_missing_stop_rejected():
    assert "missing_stop_or_atr" in check(fut("GOLDPETAL", 1, None, None), CFG, INST, st(), 0).reasons


@pytest.mark.parametrize(("stop", "atr"), [(-5000, 50), (100, -50), (0, 50), (100, 0)])
def test_non_positive_stop_or_atr_rejected(stop, atr):
    # A negative stop or ATR would make worst-case risk negative and offset other risk.
    d = check(fut("GOLDPETAL", 1, stop, atr), CFG, INST, st(), 0)
    assert not d.allowed and "missing_stop_or_atr" in d.reasons


def test_averaging_down_banned():
    g = fut("GOLDPETAL", 1, 100, 50).model_copy(update={"is_add_to_loser": True})
    assert "averaging_down_banned" in check(g, CFG, INST, st(), 0).reasons


def test_margin_cap_and_max_lots_and_unknown():
    g = fut("GOLDPETAL", 6, 10, 5, margin_required_inr=50000)
    d = check(g, CFG, INST, st(), margin_used_inr=20000)
    assert {"margin_cap", "max_lots"} <= set(d.reasons)
    u = OrderGroup(strategy="x", legs=[Leg(symbol="XYZ", exchange="NSE", side="BUY", lots=1)])
    assert "unknown_instrument" in check(u, CFG, INST, st(), 0).reasons


def test_symbol_missing_from_max_lots_capped_at_one():
    assert "max_lots" in check(fut("GOLDM", 2, 1, 1), CFG, INST, st(), 0).reasons
    assert "max_lots" not in check(fut("GOLDM", 1, 1, 1), CFG, INST, st(), 0).reasons


def test_stopped_state_blocks_everything():
    assert "trading_stopped" in check(condor(), CFG, INST, st(day_stopped=True), 0).reasons
    assert "trading_stopped" in check(condor(), CFG, INST, st(halted=True), 0).reasons


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 0, -1])
def test_garbage_equity_fails_closed(bad):
    s = st()
    s.equity = bad
    d = check(fut("GOLDPETAL", 1, 1, 1), CFG, INST, s, 0)
    assert not d.allowed and "invalid_equity" in d.reasons


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1])
def test_garbage_margin_used_fails_closed(bad):
    d = check(fut("GOLDPETAL", 1, 1, 1), CFG, INST, st(), bad)
    assert not d.allowed and "margin_cap" in d.reasons


def test_all_reasons_reported_together():
    g = fut("GOLDM", 3, None, None, margin_required_inr=90000).model_copy(
        update={"is_add_to_loser": True})
    d = check(g, CFG, INST, st(halted=True), 0)
    assert {"trading_stopped", "averaging_down_banned", "max_lots",
            "missing_stop_or_atr", "margin_cap"} <= set(d.reasons)
    assert len(d.reasons) == len(set(d.reasons))
