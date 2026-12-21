"""OrderRouter: the only path from a strategy signal to the broker.

Pre-send checks, in this order (any failure returns ``sent=False`` and the client is never
called): kill switch -> equity freshness -> ``evaluate()`` -> ``check()`` -> request
validation (product, price type, limit prices, whole-number quantities). Then each leg,
BUY legs first so a hedge exists before the short leg, goes through the one shared
``Throttle`` and then the client.

Failure handling once anything may have been sent:
- ``OrderStateUnknown`` (an order MAY exist): kill switch ``order_state_unknown``, no retry,
  no blind opposite order for that leg; it goes in ``RouteResult.unknown`` (orderid, or the
  symbol when there is none) for order-book reconciliation.
- Any other exception from the client or the throttle: kill switch ``leg_failure`` (plus the
  reason ``throttle_failure`` when the throttle raised).
- The kill switch found engaged between legs (someone else pulled it): stop.
In every case sending stops and the legs the broker confirmed are closed at once, newest
first, with opposite MARKET orders through the same throttle and without pre-trade checks
(closing only reduces risk). Closing ids go in ``unwound``. A close that fails goes in
``unwind_failed`` (symbol); a close that itself ends in ``OrderStateUnknown`` goes in BOTH
``unknown`` (an order of unknown state exists) and ``unwind_failed`` (the original leg may
still be open). Nothing that was sent is ever left unreported.

If ``KillSwitch.engage()`` itself raises, the router still unwinds, adds the reason
``kill_switch_engage_failed`` and latches itself shut in memory, so later submits are
refused even though the flag file could not be written.

``sent=True`` means the broker ACCEPTED every leg, not that they filled.
"""

import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from trader.broker.openalgo import PRODUCTS, OrderStateUnknown
from trader.broker.throttle import Throttle
from trader.config import Instrument, RiskConfig
from trader.models import Leg, OrderGroup
from trader.risk.killswitch import KillSwitch
from trader.risk.limits import RiskState, evaluate
from trader.risk.pretrade import check

log = logging.getLogger(__name__)

# Price types the router can send correctly. SL/SL-M need a trigger price the model does
# not carry yet, so they are refused rather than sent with trigger_price=0.
ROUTER_PRICETYPES = frozenset({"MARKET", "LIMIT"})
# A future equity timestamp within this slack (seconds) is tolerated as clock jitter.
_FUTURE_SLACK_S = 1.0


@dataclass
class RouteResult:
    sent: bool
    order_ids: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    unwound: list[str] = field(default_factory=list)
    unwind_failed: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)


def _valid_limit_price(p: float) -> bool:
    """Finite, > 0 and on a 2-decimal tick, so the client can send it exactly."""
    return math.isfinite(p) and p > 0 and abs(p - round(p, 2)) <= 1e-9


def _describe(group: OrderGroup) -> str:
    legs = ", ".join(
        f"{lg.side} {lg.lots}x {lg.symbol}/{lg.exchange} {lg.option_type or 'FUT'}"
        f" {lg.strike} {lg.expiry} @{lg.price}"
        for lg in group.legs
    )
    return f"strategy={group.strategy!r} legs=[{legs}]"


class OrderRouter:
    """The only path from a strategy signal to the broker. One router (and so one
    throttle) per broker account: the composition root must not build two."""

    def __init__(
        self,
        cfg: RiskConfig,
        instruments: dict[str, Instrument],
        state: RiskState,
        killswitch: KillSwitch,
        throttle,
        client,
        margin_used: Callable[[], float] = lambda: 0.0,
        clock: Callable[[], float] = time.time,
        max_equity_age_s: float = 10.0,
    ):
        if (
            isinstance(max_equity_age_s, bool)
            or not isinstance(max_equity_age_s, int | float)
            or not math.isfinite(max_equity_age_s)
            or max_equity_age_s <= 0
        ):
            raise ValueError(f"max_equity_age_s must be finite and > 0, got {max_equity_age_s!r}")
        if throttle is None:
            # The single throttle for this account, at the configured (<= 2/s) rate.
            throttle = Throttle(cfg.orders_per_second)
        elif isinstance(throttle, Throttle) and throttle.interval < 1.0 / cfg.orders_per_second:
            raise ValueError("injected throttle is faster than RiskConfig.orders_per_second")
        self.cfg, self.instruments, self.state = cfg, instruments, state
        self.killswitch, self.throttle, self.client = killswitch, throttle, client
        self.margin_used = margin_used
        self.clock, self.max_equity_age_s = clock, max_equity_age_s
        self._latched = False  # set when engage() failed: refuse everything from then on
        self._lock = threading.Lock()  # one group at a time; legs never interleave

    # ------------------------------------------------------------------ pre-send checks

    def _equity_fresh(self) -> bool:
        ts = self.state.equity_ts
        if ts is None or isinstance(ts, bool) or not isinstance(ts, int | float):
            return False
        age = self.clock() - ts
        return math.isfinite(age) and -_FUTURE_SLACK_S <= age <= self.max_equity_age_s

    def _killed(self) -> bool:
        try:
            return self._latched or self.killswitch.is_engaged()
        except Exception:  # cannot tell: fail closed
            log.exception("kill switch check failed; treating as engaged")
            return True

    def _plan(self, group: OrderGroup, product: str, pricetype: str):
        """Return ``(reasons, orders)`` where orders are ``(leg, kwargs)`` in send order."""
        reasons: list[str] = []
        if not isinstance(product, str) or product not in PRODUCTS:
            reasons.append("invalid_product")
        if not isinstance(pricetype, str) or pricetype not in ROUTER_PRICETYPES:
            reasons.append("unsupported_pricetype")
        orders = []
        for leg in sorted(group.legs, key=lambda x: x.side != "BUY"):  # stable: BUYs first
            qty = leg.lots * self.instruments[leg.symbol].lot_size
            if not (math.isfinite(qty) and qty == int(qty) and qty > 0):
                reasons.append("non_integer_quantity")
                continue
            kw = {"strategy": group.strategy, "product": product, "quantity": int(qty)}
            if leg.price is not None:
                # check() may have credited this premium: send it as LIMIT at exactly it.
                if not _valid_limit_price(leg.price):
                    reasons.append("invalid_price")
                kw.update(pricetype="LIMIT", price=leg.price)
            elif pricetype == "LIMIT":
                reasons.append("missing_limit_price")
            else:
                kw.update(pricetype=pricetype)
            orders.append((leg, kw))
        return list(dict.fromkeys(reasons)), orders

    # ------------------------------------------------------------------ submit

    def submit(self, group: OrderGroup, *, product: str, pricetype: str) -> RouteResult:
        with self._lock:
            return self._submit(group, product, pricetype)

    def _submit(self, group: OrderGroup, product: str, pricetype: str) -> RouteResult:
        if self._killed():
            return RouteResult(False, reasons=["kill_switch"])
        if not self._equity_fresh():
            return RouteResult(False, reasons=["stale_equity"])
        status = evaluate(self.state, self.cfg)
        if status != "OK":
            return RouteResult(False, reasons=[status.lower()])
        decision = check(group, self.cfg, self.instruments, self.state, self.margin_used())
        if not decision.allowed:
            return RouteResult(False, reasons=list(decision.reasons))
        reasons, orders = self._plan(group, product, pricetype)
        if reasons:
            return RouteResult(False, reasons=reasons)

        result = RouteResult(False)
        sent: list[tuple[Leg, dict]] = []  # legs the broker confirmed, in send order
        try:
            for leg, kw in orders:
                if sent and self._killed():
                    result.reasons.append("kill_switch")
                    break
                try:
                    self.throttle.acquire()
                except Exception:
                    log.exception("throttle failed before %s %s", leg.side, leg.symbol)
                    result.reasons += ["leg_failure", "throttle_failure"]
                    self._engage("leg_failure", group, result)
                    break
                try:
                    oid = self.client.place_order(leg, **kw)
                except OrderStateUnknown as exc:
                    result.unknown.append(exc.orderid or leg.symbol)
                    result.reasons.append("order_state_unknown")
                    self._engage("order_state_unknown", group, result)
                    break
                except Exception:
                    log.exception("leg failed: %s %s", leg.side, leg.symbol)
                    result.reasons.append("leg_failure")
                    self._engage("leg_failure", group, result)
                    break
                if not isinstance(oid, str) or not oid:
                    # The client returned, so an order may exist, but there is no id to
                    # track or close it by: same handling as OrderStateUnknown.
                    log.critical("no usable order id for %s %s: %r", leg.side, leg.symbol, oid)
                    result.unknown.append(leg.symbol)
                    result.reasons.append("order_state_unknown")
                    self._engage("order_state_unknown", group, result)
                    break
                result.order_ids.append(oid)
                sent.append((leg, kw))
            else:
                result.sent = True
                return result
        except BaseException:
            # KeyboardInterrupt/SystemExit mid-group: no unwind during shutdown, but stop
            # all further trading and say what is open.
            log.critical("interrupted mid-group %s; confirmed order ids %s",
                         _describe(group), result.order_ids)
            self._engage("interrupted", group, result)
            raise
        self._unwind(sent, group, result)
        result.reasons = list(dict.fromkeys(result.reasons))
        return result

    def _engage(self, reason: str, group: OrderGroup, result: RouteResult) -> None:
        log.critical("kill switch engage: reason=%r %s", reason, _describe(group))
        try:
            self.killswitch.engage(reason)
        except Exception:
            log.exception("kill switch engage FAILED (reason=%r); router latched shut", reason)
            self._latched = True
            result.reasons.append("kill_switch_engage_failed")

    def _unwind(self, sent: list[tuple[Leg, dict]], group: OrderGroup,
                result: RouteResult) -> None:
        """Close confirmed legs, newest first. Risk-reducing, so no pre-trade check."""
        for leg, kw in reversed(sent):
            opposite = leg.model_copy(
                update={"side": "SELL" if leg.side == "BUY" else "BUY", "price": None})
            try:
                self.throttle.acquire()
                oid = self.client.place_order(
                    opposite, strategy=f"{group.strategy}:unwind", product=kw["product"],
                    pricetype="MARKET", quantity=kw["quantity"])
            except OrderStateUnknown as exc:
                log.critical("unwind of %s %s: order state unknown", leg.side, leg.symbol)
                result.unknown.append(exc.orderid or leg.symbol)
                result.unwind_failed.append(leg.symbol)
                self._engage("order_state_unknown", group, result)
                continue
            except Exception:
                log.exception("unwind of %s %s failed", leg.side, leg.symbol)
                result.unwind_failed.append(leg.symbol)
                continue
            if not isinstance(oid, str) or not oid:
                log.critical("unwind of %s %s: no usable order id %r", leg.side, leg.symbol, oid)
                result.unknown.append(leg.symbol)
                result.unwind_failed.append(leg.symbol)
                continue
            result.unwound.append(oid)
