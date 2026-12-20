import math
from collections.abc import Sequence

from trader.config import Instrument, RiskConfig
from trader.models import Leg, OrderGroup, RiskDecision
from trader.risk.limits import RiskState

_SIGN = {"BUY": 1, "SELL": -1}


def _finite(x: float | None) -> bool:
    return x is not None and math.isfinite(x)


def _is_hedged(short: Leg, legs: Sequence[Leg]) -> bool:
    def same(leg: Leg) -> bool:
        return (leg.symbol == short.symbol and leg.option_type == short.option_type
                and leg.expiry == short.expiry)

    hedge_lots = sum(leg.lots for leg in legs if leg.side == "BUY" and same(leg))
    short_lots = sum(leg.lots for leg in legs if leg.side == "SELL" and same(leg))
    return hedge_lots >= short_lots


def structural_max_loss(legs: Sequence[Leg], instruments: dict[str, Instrument]) -> float | None:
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
        if any(g.strike <= 0 or (g.price is not None and g.price < 0) for g in group):
            return None  # nonsense inputs could understate risk
        if len({g.expiry for g in group}) > 1:
            return None  # calendars come later
        net_calls = sum(_SIGN[g.side] * g.lots for g in group if g.option_type == "CE")
        if net_calls < 0:
            return None  # unbounded upside

        def payoff(price: float, group: list[Leg] = group) -> float:
            value = 0.0
            for g in group:
                intrinsic = (max(price - g.strike, 0.0) if g.option_type == "CE"
                             else max(g.strike - price, 0.0))
                value += _SIGN[g.side] * g.lots * intrinsic
            return value

        # Payoff is piecewise linear with kinks at strikes, and non-decreasing above the top
        # strike (net calls >= 0), so zero plus every strike covers the minimum.
        worst_points = -min(payoff(p) for p in [0.0, *sorted({g.strike for g in group})])
        if all(g.price is not None for g in group):
            worst_points -= sum(-_SIGN[g.side] * g.lots * g.price for g in group)
        total += max(worst_points, 0.0) * inst.lot_size
    return total


def check(group: OrderGroup, cfg: RiskConfig, instruments: dict[str, Instrument],
          state: RiskState, margin_used_inr: float) -> RiskDecision:
    reasons: list[str] = []
    if state.halted or state.day_stopped:
        reasons.append("trading_stopped")
    equity_ok = _finite(state.equity) and state.equity > 0
    if not equity_ok:
        reasons.append("invalid_equity")
    if group.is_add_to_loser:
        reasons.append("averaging_down_banned")

    option_legs = [leg for leg in group.legs if leg.option_type]
    fut_risk = 0.0
    for leg in group.legs:
        inst = instruments.get(leg.symbol)
        if inst is None:
            reasons.append("unknown_instrument")
            continue
        if leg.lots > cfg.max_lots.get(leg.symbol, 1):  # missing entry: 1 lot, never unlimited
            reasons.append("max_lots")
        if (inst.kind == "OPT") != (leg.option_type is not None):
            reasons.append("unverifiable_option_risk")  # leg does not match its instrument
        if inst.kind == "FUT":
            stop, atr = group.stop_distance, group.atr
            if not (_finite(stop) and _finite(atr) and stop > 0 and atr > 0):
                reasons.append("missing_stop_or_atr")
            else:
                per_unit = stop + cfg.gap_atr_multiple * atr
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

    if equity_ok:
        # Compare amounts (not derived percentages) so "exactly at the limit" has no rounding slack.
        if (fut_risk + opt_risk) * 100 > cfg.max_trade_risk_pct * state.equity:
            reasons.append("trade_risk_exceeds_limit")
        margin_ok = _finite(margin_used_inr) and margin_used_inr >= 0
        if not margin_ok or (
            (margin_used_inr + group.margin_required_inr) * 100 > cfg.max_margin_pct * state.equity
        ):
            reasons.append("margin_cap")
    else:
        reasons.append("margin_cap")

    reasons = list(dict.fromkeys(reasons))
    return RiskDecision(allowed=not reasons, reasons=reasons)
