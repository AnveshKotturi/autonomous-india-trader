import math
from collections import Counter
from collections.abc import Sequence

from trader.config import Instrument, RiskConfig
from trader.models import Leg, OrderGroup, RiskDecision
from trader.risk.limits import RiskState

_SIGN = {"BUY": 1, "SELL": -1}

# Exchanges whose contracts are quoted and settled in INR. Risk is computed as
# price units x lot_size, which is INR only on these; anything else (e.g. CRYPTO,
# priced in USD) is rejected until an FX multiplier exists.
INR_EXCHANGES = frozenset({"NSE", "NFO", "MCX"})

# Every reason code check() can emit. Downstream code may rely on this being exhaustive.
REASONS = frozenset({
    "trading_stopped",
    "invalid_equity",
    "averaging_down_banned",
    "empty_group",
    "unknown_instrument",
    "exchange_mismatch",
    "non_inr_instrument",
    "max_lots",
    "unverifiable_option_risk",
    "missing_stop_or_atr",
    "multi_symbol_futures_group",
    "naked_short_option",
    "undefined_option_risk",
    "trade_risk_exceeds_limit",
    "margin_cap",
})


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
    """Worst expiry loss in INR from the legs themselves; None if it cannot be bounded.

    Also None if any intermediate result is not finite (float overflow), so a NaN can
    never reach a limit comparison.
    """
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
        payoffs = [payoff(p) for p in [0.0, *sorted({g.strike for g in group})]]
        if not all(math.isfinite(v) for v in payoffs):
            return None
        worst_points = -min(payoffs)
        if all(g.price is not None for g in group):
            credit = sum(-_SIGN[g.side] * g.lots * g.price for g in group)
            if not math.isfinite(credit):
                return None
            worst_points -= credit
        if not math.isfinite(worst_points):
            return None
        total += max(worst_points, 0.0) * inst.lot_size
        if not math.isfinite(total):
            return None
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
    if not group.legs:
        reasons.append("empty_group")

    # Caps apply to the total per symbol, side and option type (None for futures), summed
    # across strikes, so splitting an order across legs cannot get round them. Calls and
    # puts are counted apart so a 1-lot iron condor (1 short call + 1 short put, which
    # cannot both finish in the money) stays a 1-lot position. A symbol missing from
    # max_lots is capped at 1, never unlimited.
    lots_by_side: Counter[tuple[str, str, str | None]] = Counter()
    for leg in group.legs:
        lots_by_side[(leg.symbol, leg.side, leg.option_type)] += leg.lots
    if any(lots > cfg.max_lots.get(key[0], 1) for key, lots in lots_by_side.items()):
        reasons.append("max_lots")

    option_legs = [leg for leg in group.legs if leg.option_type]
    fut_symbols: set[str] = set()
    fut_risk = 0.0
    for leg in group.legs:
        inst = instruments.get(leg.symbol)
        if inst is None:
            reasons.append("unknown_instrument")
            continue
        if leg.exchange != inst.exchange:
            reasons.append("exchange_mismatch")
        if inst.exchange not in INR_EXCHANGES:
            reasons.append("non_inr_instrument")
        if (inst.kind == "OPT") != (leg.option_type is not None):
            reasons.append("unverifiable_option_risk")  # leg does not match its instrument
        if inst.kind == "FUT":
            fut_symbols.add(leg.symbol)
            stop, atr = group.stop_distance, group.atr
            if not (_finite(stop) and _finite(atr) and stop > 0 and atr > 0):
                reasons.append("missing_stop_or_atr")
            else:
                per_unit = stop + cfg.gap_atr_multiple * atr
                fut_risk += per_unit * inst.lot_size * leg.lots
        if leg.option_type and leg.side == "SELL" and not _is_hedged(leg, group.legs):
            reasons.append("naked_short_option")
    if len(fut_symbols) > 1:
        # One stop_distance/atr per group only makes sense for a single underlying.
        reasons.append("multi_symbol_futures_group")

    opt_risk = 0.0
    if option_legs:
        computed = structural_max_loss(group.legs, instruments)
        if computed is None:
            reasons.append("unverifiable_option_risk")
        if group.defined_max_loss_inr is None:
            reasons.append("undefined_option_risk")
        opt_risk = max(0.0 if computed is None else computed,
                       group.defined_max_loss_inr or 0.0)

    margin_ok = _finite(margin_used_inr) and margin_used_inr >= 0
    if equity_ok:
        # Written as "not (within limit)" so a NaN anywhere rejects instead of comparing False.
        # Amounts (not derived percentages) are compared, so "exactly at the limit" has no slack.
        risk = fut_risk + opt_risk
        if not (math.isfinite(risk) and risk * 100 <= cfg.max_trade_risk_pct * state.equity):
            reasons.append("trade_risk_exceeds_limit")
        margin = margin_used_inr + group.margin_required_inr
        if not (margin_ok and math.isfinite(margin)
                and margin * 100 <= cfg.max_margin_pct * state.equity):
            reasons.append("margin_cap")
    elif not margin_ok:
        reasons.append("margin_cap")

    reasons = list(dict.fromkeys(reasons))
    return RiskDecision(allowed=not reasons, reasons=reasons)
