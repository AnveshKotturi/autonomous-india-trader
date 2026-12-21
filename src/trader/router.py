"""OrderRouter: the only path from a strategy signal to the broker.

Pre-send checks, in this order (any failure returns ``sent=False`` and the client is never
called): kill switch -> equity freshness -> ``evaluate()`` -> ``check()`` -> request
validation (product, price type, limit prices, whole-number quantities). Then each leg,
BUY legs first so a hedge exists before the short leg, goes through the one shared
``Throttle`` and then the client.

Failure handling once anything may have been sent. The router NEVER sends a closing or
opposite order, and never retries or re-places a leg: the broker accepting an order does
not mean it filled, so an automatic close could open a new naked position, and selling a
hedge while a short leg's state is unknown could leave a naked short. On the first problem
it stops sending at once, engages the kill switch and returns ``sent=False``:
- ``ValueError``, ``PaperModeError``, ``LiveModeError`` or a plain ``BrokerError`` (exact
  types only: no order exists): reason ``leg_failure``.
- ``OrderStateUnknown``, or ANY other exception type (subclasses of the types above
  included): an order may exist. Reason ``order_state_unknown``; the leg goes in
  ``unknown`` (its orderid, or the symbol when there is none). A client reply with no
  usable order id is handled the same way.
- The throttle raised: reasons ``leg_failure`` and ``throttle_failure``.
- The kill switch found engaged between legs (someone else pulled it): reason
  ``kill_switch``.
Every order id the broker confirmed in this group goes in ``needs_reconcile`` and is
logged at CRITICAL, so Plan 04 alerting and its reconciler (read the order book, cancel
unfilled orders, close only filled quantity) can act on it.

If ``KillSwitch.engage()`` itself raises, the router adds the reason
``kill_switch_engage_failed`` and latches itself shut in memory. Every later submit is
refused and retries ``engage()`` (logged); the latch holds until process restart, even if
the flag is later written or cleared.

``sent=True`` means the broker ACCEPTED every leg, not that they filled.
"""

import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from trader.broker.errors import (
    BrokerError,
    LiveModeError,
    OrderStateUnknown,
    PaperModeError,
)
from trader.broker.openalgo import PRODUCTS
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
# Exceptions that mean NO order exists (exact types only; a subclass may be anything).
_NO_ORDER_ERRORS = frozenset({ValueError, PaperModeError, LiveModeError, BrokerError})
# A future equity timestamp within this slack (seconds) is tolerated as clock jitter.
_FUTURE_SLACK_S = 1.0


@dataclass
class RouteResult:
    sent: bool
    order_ids: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    needs_reconcile: list[str] = field(default_factory=list)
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
        if self._latched:
            result = RouteResult(False, reasons=["kill_switch"])
            log.critical("router latched shut (kill switch could not be written); "
                         "retrying engage, refusing %s", _describe(group))
            self._engage("router_latched", group, result)
            return result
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
        try:
            for leg, kw in orders:
                if result.order_ids and self._killed():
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
                    self._unknown(exc.orderid or leg.symbol, leg, group, result)
                    break
                except Exception as exc:  # noqa: BLE001  (unknown type => order may exist)
                    if type(exc) in _NO_ORDER_ERRORS:
                        log.error("leg refused (no order): %s %s: %s",
                                  leg.side, leg.symbol, type(exc).__name__)
                        result.reasons.append("leg_failure")
                        self._engage("leg_failure", group, result)
                    else:
                        log.critical("leg failed with %s: an order may exist for %s %s",
                                     type(exc).__name__, leg.side, leg.symbol)
                        self._unknown(leg.symbol, leg, group, result)
                    break
                if not isinstance(oid, str) or not oid:
                    # The client returned, so an order may exist, but there is no id to
                    # track it by: same handling as OrderStateUnknown.
                    log.critical("no usable order id for %s %s: %r", leg.side, leg.symbol, oid)
                    self._unknown(leg.symbol, leg, group, result)
                    break
                result.order_ids.append(oid)
            else:
                result.sent = True
                return result
        except BaseException:
            # KeyboardInterrupt/SystemExit mid-group: stop all further trading and say
            # what is open.
            log.critical("interrupted mid-group %s; confirmed order ids %s",
                         _describe(group), result.order_ids)
            self._engage("interrupted", group, result)
            raise
        result.needs_reconcile = list(result.order_ids)
        if result.needs_reconcile or result.unknown:
            log.critical("group stopped %s: needs_reconcile=%s unknown=%s",
                         _describe(group), result.needs_reconcile, result.unknown)
        result.reasons = list(dict.fromkeys(result.reasons))
        return result

    def _unknown(self, ref: str, leg: Leg, group: OrderGroup, result: RouteResult) -> None:
        log.critical("order state unknown for %s %s (ref=%s)", leg.side, leg.symbol, ref)
        result.unknown.append(ref)
        result.reasons.append("order_state_unknown")
        self._engage("order_state_unknown", group, result)

    def _engage(self, reason: str, group: OrderGroup, result: RouteResult) -> None:
        log.critical("kill switch engage: reason=%r %s", reason, _describe(group))
        try:
            self.killswitch.engage(reason)
        except Exception:
            log.exception("kill switch engage FAILED (reason=%r); router latched shut", reason)
            self._latched = True
            result.reasons.append("kill_switch_engage_failed")
