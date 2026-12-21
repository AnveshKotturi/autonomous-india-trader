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


# --- Fix round 1 -------------------------------------------------------------------------

INST_R1 = {
    **INST,
    "BANKNIFTY": Instrument(symbol="BANKNIFTY", exchange="NFO", kind="OPT", lot_size=35),
    "GOLDGUINEA": Instrument(symbol="GOLDGUINEA", exchange="MCX", kind="FUT", lot_size=1),
    "BTCUSD": Instrument(symbol="BTCUSD", exchange="CRYPTO", kind="FUT", lot_size=0.001),
}
CFG_R1 = CFG.model_copy(update={"max_lots": {"GOLDPETAL": 5, "GOLDGUINEA": 5, "NIFTY": 2,
                                             "BANKNIFTY": 1, "BTCUSD": 5}})


def test_float_overflow_in_premium_fails_closed():
    # Reviewer's probe: 1e308 premiums overflow to inf - inf = nan; nan used to compare False
    # against the limit and the group was allowed.
    e = "2027-01-05"
    legs = [
        Leg(symbol="NIFTY", exchange="NFO", side="SELL", lots=2, option_type="CE",
            strike=24500, expiry=e, price=1e308),
        Leg(symbol="NIFTY", exchange="NFO", side="BUY", lots=2, option_type="CE",
            strike=24500, expiry=e, price=1e308),
        Leg(symbol="BANKNIFTY", exchange="NFO", side="SELL", lots=1, option_type="PE",
            strike=50000, expiry=e),
        Leg(symbol="BANKNIFTY", exchange="NFO", side="BUY", lots=1, option_type="PE",
            strike=100, expiry=e),
    ]
    assert structural_max_loss(legs, INST_R1) is None
    d = check(OrderGroup(strategy="x", defined_max_loss_inr=500, legs=legs), CFG_R1, INST_R1, st(), 0)
    assert not d.allowed and "unverifiable_option_risk" in d.reasons


def test_overflowing_futures_risk_fails_closed():
    # stop + 3*atr overflows to inf; must reject, never compare its way to "allowed".
    d = check(fut("GOLDPETAL", 1, 1e308, 1e308), CFG_R1, INST_R1, st(), 0)
    assert not d.allowed and "trade_risk_exceeds_limit" in d.reasons


def test_multi_symbol_futures_group_rejected():
    g = OrderGroup(strategy="x", stop_distance=1, atr=1, legs=[
        Leg(symbol="GOLDPETAL", exchange="MCX", side="BUY", lots=1),
        Leg(symbol="GOLDGUINEA", exchange="MCX", side="BUY", lots=1)])
    d = check(g, CFG_R1, INST_R1, st(), 0)
    assert not d.allowed and "multi_symbol_futures_group" in d.reasons


def test_non_inr_instrument_rejected():
    g = OrderGroup(strategy="x", stop_distance=1, atr=1, legs=[
        Leg(symbol="BTCUSD", exchange="CRYPTO", side="BUY", lots=1)])
    d = check(g, CFG_R1, INST_R1, st(), 0)
    assert not d.allowed and "non_inr_instrument" in d.reasons


def test_max_lots_summed_per_symbol_and_side():
    g = OrderGroup(strategy="x", stop_distance=1, atr=1, legs=[
        Leg(symbol="GOLDPETAL", exchange="MCX", side="BUY", lots=5),
        Leg(symbol="GOLDPETAL", exchange="MCX", side="BUY", lots=5)])
    assert "max_lots" in check(g, CFG_R1, INST_R1, st(), 0).reasons


def test_condor_with_one_lot_per_leg_within_max_lots():
    # NIFTY is missing from CFG.max_lots, so its cap is 1. A 1-lot condor has one lot per
    # (side, option type), so it fits; calls and puts are counted apart.
    d = check(condor(), CFG, INST, st(), 0)
    assert d.allowed, d.reasons


def test_option_lots_summed_across_strikes():
    # Every leg is 1 lot, but there are 2 short call lots and 2 long call lots > cap 1.
    g = OrderGroup(strategy="x", defined_max_loss_inr=100, legs=[
        opt("SELL", "CE", 24500), opt("SELL", "CE", 24510),
        opt("BUY", "CE", 24520), opt("BUY", "CE", 24530)])
    assert "max_lots" in check(g, CFG, INST, st(), 0).reasons


def test_empty_group_rejected():
    d = check(OrderGroup(strategy="x", legs=[]), CFG, INST, st(), 0)
    assert not d.allowed and "empty_group" in d.reasons


def test_exchange_mismatch_rejected():
    g = OrderGroup(strategy="x", stop_distance=1, atr=1, legs=[
        Leg(symbol="GOLDPETAL", exchange="NSE", side="BUY", lots=1)])
    d = check(g, CFG, INST, st(), 0)
    assert not d.allowed and "exchange_mismatch" in d.reasons


def test_check_fails_closed_if_computed_option_risk_is_nan(monkeypatch):
    # Defence in depth: even if structural_max_loss ever returns a non-finite number,
    # check() must reject rather than let a False comparison allow the trade.
    from trader.risk import pretrade
    monkeypatch.setattr(pretrade, "structural_max_loss", lambda legs, inst: float("nan"))
    d = check(condor(), CFG, INST, st(), 0)
    assert not d.allowed and "trade_risk_exceeds_limit" in d.reasons


def test_invalid_equity_alone_does_not_add_margin_cap():
    s = st()
    s.equity = float("nan")
    d = check(fut("GOLDPETAL", 1, 1, 1), CFG, INST, s, 0)
    assert d.reasons == ("invalid_equity",)


def test_invalid_equity_with_invalid_margin_reports_both():
    s = st()
    s.equity = float("nan")
    d = check(fut("GOLDPETAL", 1, 1, 1), CFG, INST, s, float("nan"))
    assert set(d.reasons) == {"invalid_equity", "margin_cap"}


def test_every_reason_code_in_check_source_is_registered():
    import ast
    import inspect

    from trader.risk import pretrade
    tree = ast.parse(inspect.getsource(pretrade))
    emitted = {
        node.args[0].value for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "append" and node.args
        and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
    }
    assert emitted == set(pretrade.REASONS)


def test_reasons_emitted_across_suite_are_registered():
    # Every decision the suite produces, through the real check(), uses only registered codes.
    from trader.risk import pretrade
    groups = [condor(), condor(None), condor(2500.0), fut("GOLDPETAL", 6, None, None),
              OrderGroup(strategy="x", legs=[]),
              OrderGroup(strategy="x", legs=[Leg(symbol="XYZ", exchange="NSE", side="BUY", lots=1)])]
    for g in groups:
        for s in (st(), st(halted=True)):
            assert set(check(g, CFG, INST, s, float("nan")).reasons) <= pretrade.REASONS
