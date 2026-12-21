import logging

import pytest

import trader.broker.errors as errors_mod
import trader.broker.openalgo as openalgo_mod
import trader.router as router_mod
from trader.broker.errors import (
    BrokerError,
    LiveModeError,
    OrderStateUnknown,
    PaperModeError,
)
from trader.broker.throttle import Throttle
from trader.config import Instrument, RiskConfig
from trader.models import Leg, OrderGroup
from trader.risk.killswitch import KillSwitch
from trader.risk.limits import RiskState
from trader.router import OrderRouter, RouteResult

CFG = RiskConfig(capital_inr=100000, max_daily_loss_pct=2, max_drawdown_pct=10,
                 max_trade_risk_pct=1, gap_atr_multiple=3, max_margin_pct=60,
                 orders_per_second=2)
INST = {"NIFTY": Instrument(symbol="NIFTY", exchange="NFO", kind="OPT", lot_size=75)}


class FakeClient:
    def __init__(self, fail_on=None):
        self.calls, self.fail_on, self.attempts = [], fail_on, 0

    def place_order(self, leg, **kw):
        n, self.attempts = self.attempts, self.attempts + 1
        if n == self.fail_on:
            raise RuntimeError("boom")
        self.calls.append(leg.side)
        return str(len(self.calls))


class NoThrottle:
    def acquire(self):
        pass


def leg(side, ot, k):
    return Leg(symbol="NIFTY", exchange="NFO", side=side, lots=1, option_type=ot,
               strike=k, expiry="2027-01-05")


GROUP = OrderGroup(strategy="ic", defined_max_loss_inr=800, legs=[
    leg("SELL", "CE", 24500), leg("BUY", "CE", 24510)])  # 10 x 75 = 750 max loss


NOW = 1_000_000.0


def router(tmp_path, client, equity=100000, equity_ts=NOW):
    st = RiskState(equity_peak=100000, day_start_equity=100000, equity=equity,
                   equity_ts=equity_ts)
    return OrderRouter(CFG, INST, st, KillSwitch(tmp_path / "KILL"), NoThrottle(), client,
                       clock=lambda: NOW)


def test_buys_before_sells(tmp_path):
    c = FakeClient()
    r = router(tmp_path, c).submit(GROUP, product="NRML", pricetype="MARKET")
    assert r.sent and c.calls == ["BUY", "SELL"]


def test_kill_switch_blocks(tmp_path):
    c = FakeClient()
    rt = router(tmp_path, c)
    rt.killswitch.engage("test")
    assert not rt.submit(GROUP, product="NRML", pricetype="MARKET").sent and c.calls == []


def test_day_stop_blocks(tmp_path):
    c = FakeClient()
    r = router(tmp_path, c, equity=97000).submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and c.calls == []


def test_stale_or_missing_equity_blocks(tmp_path):
    for ts in (None, NOW - 11):
        c = FakeClient()
        r = router(tmp_path, c, equity_ts=ts).submit(GROUP, product="NRML", pricetype="MARKET")
        assert not r.sent and r.reasons == ["stale_equity"] and c.calls == []


def test_leg_failure_engages_kill(tmp_path):
    c = FakeClient(fail_on=1)
    rt = router(tmp_path, c)
    r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and r.order_ids == ["1"] and rt.killswitch.is_engaged()
    # BUY went out, SELL raised: nothing more is sent (no automatic closing order); the
    # confirmed BUY is handed to reconciliation instead
    assert c.calls == ["BUY"] and c.attempts == 2 and r.needs_reconcile == ["1"]


# ---------------------------------------------------------------- helpers for the contract


class RecClient:
    """Records every call with its kwargs. `script` maps attempt index -> exception
    instance to raise, or a callable(leg, kw) returning the id to give back."""

    def __init__(self, script=None):
        self.script = dict(script or {})
        self.calls = []  # (leg, kwargs) of every attempt, failed ones included

    def place_order(self, leg, **kw):
        n = len(self.calls)
        self.calls.append((leg, kw))
        action = self.script.get(n)
        if isinstance(action, BaseException):
            raise action
        if callable(action):
            return action(leg, kw)
        return f"OID{n}"


class CountingThrottle:
    def __init__(self, fail_on=()):
        self.n, self.fail_on = 0, set(fail_on)

    def acquire(self):
        n, self.n = self.n, self.n + 1
        if n in self.fail_on:
            raise RuntimeError("throttle broke")


def opt(side, ot, k, price=None):
    return Leg(symbol="NIFTY", exchange="NFO", side=side, lots=1, option_type=ot,
               strike=k, expiry="2027-01-05", price=price)


CONDOR = OrderGroup(strategy="ic", defined_max_loss_inr=800, legs=[
    opt("SELL", "CE", 24500), opt("BUY", "CE", 24510),
    opt("SELL", "PE", 23500), opt("BUY", "PE", 23490)])


def make(tmp_path, client, *, throttle=None, state=None, ks=None, clock=lambda: NOW,
         **kw):
    st = state or RiskState(equity_peak=100000, day_start_equity=100000, equity=100000,
                            equity_ts=NOW)
    return OrderRouter(CFG, INST, st, ks or KillSwitch(tmp_path / "KILL"),
                       throttle if throttle is not None else NoThrottle(), client,
                       clock=clock, **kw)


def sides(client):
    return [(lg.side, lg.option_type) for lg, _ in client.calls]


# ---------------------------------------------------------------- check order


def test_result_has_unknown_list_and_success_shape(tmp_path):
    c = RecClient()
    r = make(tmp_path, c).submit(GROUP, product="NRML", pricetype="MARKET")
    assert r == RouteResult(sent=True, order_ids=["OID0", "OID1"], reasons=[],
                            needs_reconcile=[], unknown=[])


def test_result_has_no_unwind_fields():
    names = set(RouteResult.__dataclass_fields__)
    assert names == {"sent", "order_ids", "reasons", "needs_reconcile", "unknown"}


def test_kill_switch_checked_before_everything(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(router_mod, "evaluate", lambda *a: seen.append("evaluate") or "OK")
    monkeypatch.setattr(router_mod, "check", lambda *a: seen.append("check"))
    c, th = RecClient(), CountingThrottle()
    rt = make(tmp_path, c, throttle=th,
              state=RiskState(equity_peak=1, day_start_equity=1, equity=1, equity_ts=None))
    rt.killswitch.engage("manual")
    r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert r.reasons == ["kill_switch"] and not r.sent
    assert seen == [] and th.n == 0 and c.calls == []


def test_stale_equity_checked_before_evaluate(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(router_mod, "evaluate", lambda *a: seen.append("evaluate") or "OK")
    c = RecClient()
    st = RiskState(equity_peak=100000, day_start_equity=100000, equity=97000,
                   equity_ts=NOW - 10.001)
    r = make(tmp_path, c, state=st).submit(GROUP, product="NRML", pricetype="MARKET")
    assert r.reasons == ["stale_equity"] and seen == [] and c.calls == []
    assert st.day_stopped is False  # evaluate never ran


@pytest.mark.parametrize("ts", [NOW - 10.0, NOW])
def test_equity_exactly_at_age_limit_is_fresh(tmp_path, ts):
    st = RiskState(equity_peak=100000, day_start_equity=100000, equity=100000, equity_ts=ts)
    assert make(tmp_path, RecClient(), state=st).submit(
        GROUP, product="NRML", pricetype="MARKET").sent


@pytest.mark.parametrize("ts", [float("nan"), float("inf"), NOW + 60, True])
def test_nonsense_or_future_equity_ts_is_stale(tmp_path, ts):
    c = RecClient()
    st = RiskState(equity_peak=100000, day_start_equity=100000, equity=100000, equity_ts=ts)
    r = make(tmp_path, c, state=st).submit(GROUP, product="NRML", pricetype="MARKET")
    assert r.reasons == ["stale_equity"] and c.calls == []


def test_nonfinite_clock_is_stale(tmp_path):
    c = RecClient()
    r = make(tmp_path, c, clock=lambda: float("nan")).submit(
        GROUP, product="NRML", pricetype="MARKET")
    assert r.reasons == ["stale_equity"] and c.calls == []


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), True, "10"])
def test_bad_max_equity_age_rejected_at_construction(tmp_path, bad):
    with pytest.raises(ValueError):
        make(tmp_path, RecClient(), max_equity_age_s=bad)


def test_halt_blocks_before_check(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(router_mod, "check", lambda *a: seen.append("check"))
    c, th = RecClient(), CountingThrottle()
    st = RiskState(equity_peak=100000, day_start_equity=100000, equity=89000, equity_ts=NOW)
    r = make(tmp_path, c, throttle=th, state=st).submit(GROUP, product="NRML",
                                                        pricetype="MARKET")
    assert r.reasons == ["halt"] and seen == [] and th.n == 0 and c.calls == []


def test_day_stop_reason(tmp_path):
    st = RiskState(equity_peak=100000, day_start_equity=100000, equity=97000, equity_ts=NOW)
    r = make(tmp_path, RecClient(), state=st).submit(GROUP, product="NRML", pricetype="MARKET")
    assert r.reasons == ["day_stop"]


def test_pretrade_rejection_never_reaches_throttle_or_client(tmp_path):
    naked = OrderGroup(strategy="x", defined_max_loss_inr=500, legs=[opt("SELL", "CE", 24500)])
    c, th = RecClient(), CountingThrottle()
    r = make(tmp_path, c, throttle=th).submit(naked, product="NRML", pricetype="MARKET")
    assert not r.sent and "naked_short_option" in r.reasons
    assert th.n == 0 and c.calls == []


def test_margin_used_is_passed_to_check(tmp_path):
    c = RecClient()
    g = GROUP.model_copy(update={"margin_required_inr": 10000})
    r = make(tmp_path, c, margin_used=lambda: 55000.0).submit(g, product="NRML",
                                                             pricetype="MARKET")
    assert r.reasons == ["margin_cap"] and c.calls == []


# ---------------------------------------------------------------- request validation


@pytest.mark.parametrize("product", ["XYZ", "", None])
def test_invalid_product_rejected_pre_send(tmp_path, product):
    c = RecClient()
    r = make(tmp_path, c).submit(GROUP, product=product, pricetype="MARKET")
    assert r.reasons == ["invalid_product"] and c.calls == []


@pytest.mark.parametrize("pt", ["SL", "SL-M", "market", None])
def test_unsupported_pricetype_rejected_pre_send(tmp_path, pt):
    c = RecClient()
    r = make(tmp_path, c).submit(GROUP, product="NRML", pricetype=pt)
    assert r.reasons == ["unsupported_pricetype"] and c.calls == []


def test_limit_without_price_rejected_pre_send(tmp_path):
    c = RecClient()
    r = make(tmp_path, c).submit(GROUP, product="NRML", pricetype="LIMIT")
    assert r.reasons == ["missing_limit_price"] and c.calls == []


def test_non_integer_quantity_rejected_pre_send(tmp_path):
    c = RecClient()
    inst = {"NIFTY": Instrument(symbol="NIFTY", exchange="NFO", kind="OPT", lot_size=0.5)}
    st = RiskState(equity_peak=100000, day_start_equity=100000, equity=100000, equity_ts=NOW)
    rt = OrderRouter(CFG, inst, st, KillSwitch(tmp_path / "KILL"), NoThrottle(), c,
                     clock=lambda: NOW)
    r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert r.reasons == ["non_integer_quantity"] and c.calls == []


def test_quantity_is_lots_times_lot_size_as_int(tmp_path):
    c = RecClient()
    make(tmp_path, c).submit(GROUP, product="NRML", pricetype="MARKET")
    assert [kw["quantity"] for _, kw in c.calls] == [75, 75]
    assert all(type(kw["quantity"]) is int for _, kw in c.calls)
    assert all(kw["strategy"] == "ic" and kw["product"] == "NRML" for _, kw in c.calls)


# ---------------------------------------------------------------- price contract


def priced_condor(**prices):
    p = {"sce": 100.0, "bce": 95.5, "spe": 80.0, "bpe": 75.25, **prices}
    return OrderGroup(strategy="ic", defined_max_loss_inr=800, legs=[
        opt("SELL", "CE", 24500, p["sce"]), opt("BUY", "CE", 24510, p["bce"]),
        opt("SELL", "PE", 23500, p["spe"]), opt("BUY", "PE", 23490, p["bpe"])])


@pytest.mark.parametrize("pt", ["MARKET", "LIMIT"])
def test_priced_legs_go_as_limit_at_exact_price(tmp_path, pt):
    c = RecClient()
    g = priced_condor()
    r = make(tmp_path, c).submit(g, product="NRML", pricetype=pt)
    assert r.sent
    by_strike = {lg.strike: kw for lg, kw in c.calls}
    for lg in g.legs:
        kw = by_strike[lg.strike]
        assert kw["pricetype"] == "LIMIT" and kw["price"] == lg.price
    assert all(kw["pricetype"] != "MARKET" for _, kw in c.calls)


def test_unpriced_legs_go_as_market_without_price(tmp_path):
    c = RecClient()
    make(tmp_path, c).submit(GROUP, product="NRML", pricetype="MARKET")
    assert all(kw["pricetype"] == "MARKET" and kw.get("price", 0) == 0 for _, kw in c.calls)


@pytest.mark.parametrize("bad", [0.0, 100.005])
def test_unsendable_limit_price_rejected_pre_send(tmp_path, bad):
    c = RecClient()
    g = priced_condor(bce=bad)
    r = make(tmp_path, c).submit(g, product="NRML", pricetype="LIMIT")
    assert not r.sent and "invalid_price" in r.reasons and c.calls == []


def test_unpriced_leg_gets_no_premium_credit(tmp_path):
    # 20-point wing x 75 = 1500 structural loss (over the 1000 limit); the 20-point net
    # credit brings it to 0, but with one leg unpriced check() gives no credit and rejects.
    def g(bce):
        return OrderGroup(strategy="ic", defined_max_loss_inr=500, legs=[
            opt("SELL", "CE", 24500, 1020.0), opt("BUY", "CE", 24520, bce)])

    c = RecClient()
    assert make(tmp_path, c).submit(g(1000.0), product="NRML", pricetype="LIMIT").sent
    c2 = RecClient()
    r = make(tmp_path / "b", c2).submit(g(None), product="NRML", pricetype="LIMIT")
    assert not r.sent and "trade_risk_exceeds_limit" in r.reasons and c2.calls == []


# ---------------------------------------------------------------- throttle contract


def test_router_builds_one_throttle_from_config_when_none_given(tmp_path, monkeypatch):
    built = []
    real = router_mod.Throttle

    def spy(rate, *a, **k):
        built.append(rate)
        return real(rate, *a, sleep=lambda s: None, **k)  # no real waiting in tests

    monkeypatch.setattr(router_mod, "Throttle", spy)
    st = RiskState(equity_peak=100000, day_start_equity=100000, equity=100000, equity_ts=NOW)
    rt = OrderRouter(CFG, INST, st, KillSwitch(tmp_path / "KILL"), None, RecClient(),
                     clock=lambda: NOW)
    assert built == [CFG.orders_per_second] and isinstance(rt.throttle, real)
    assert rt.throttle.interval == pytest.approx(0.5)
    assert rt.submit(CONDOR, product="NRML", pricetype="MARKET").sent
    assert built == [CFG.orders_per_second]  # never a second one


def test_one_shared_throttle_one_acquire_per_attempt(tmp_path):
    th = CountingThrottle()
    c = RecClient({2: BrokerError("leg 3 refused")})  # BUY, BUY ok, first SELL refused
    r = make(tmp_path, c, throttle=th).submit(CONDOR, product="NRML", pricetype="MARKET")
    # 3 attempts, each preceded by one acquire on the same throttle; nothing after that
    assert len(c.calls) == 3 and th.n == 3 and r.needs_reconcile == ["OID0", "OID1"]


def test_injected_throttle_faster_than_config_rejected(tmp_path):
    with pytest.raises(ValueError):
        make(tmp_path, RecClient(), throttle=Throttle(5))


def test_injected_throttle_at_or_below_config_rate_accepted(tmp_path):
    for rate in (2, 1):
        th = Throttle(rate)
        assert make(tmp_path, RecClient(), throttle=th).throttle is th


def test_throttle_error_before_first_leg_sends_nothing(tmp_path):
    c, th = RecClient(), CountingThrottle(fail_on={0})
    rt = make(tmp_path, c, throttle=th)
    r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and c.calls == [] and r.order_ids == [] and r.needs_reconcile == []
    assert "throttle_failure" in r.reasons and rt.killswitch.is_engaged()


def test_throttle_error_mid_group_stops_and_hands_confirmed_to_reconcile(tmp_path):
    # acquire #0 ok (BUY sent), #1 raises: no further client call of any kind
    c, th = RecClient(), CountingThrottle(fail_on={1})
    rt = make(tmp_path, c, throttle=th)
    r = rt.submit(CONDOR, product="NRML", pricetype="MARKET")
    assert not r.sent and len(c.calls) == 1 and th.n == 2
    assert r.order_ids == ["OID0"] and r.needs_reconcile == ["OID0"] and r.unknown == []
    assert "throttle_failure" in r.reasons and rt.killswitch.reason() == "leg_failure"


# ---------------------------------------------------------------- leg failures (no unwind)


@pytest.mark.parametrize("exc", [ValueError("bad"), PaperModeError("mode"),
                                 LiveModeError("mode"), BrokerError("refused"),
                                 BrokerError("semi-auto queued")])
def test_no_order_errors_are_leg_failures(tmp_path, exc):
    c = RecClient({1: exc})
    rt = make(tmp_path, c)
    r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and r.reasons == ["leg_failure"] and r.unknown == []
    assert rt.killswitch.reason() == "leg_failure"
    assert sides(c) == [("BUY", "CE"), ("SELL", "CE")]  # nothing after the failure
    assert r.order_ids == ["OID0"] and r.needs_reconcile == ["OID0"]


class _SubBroker(BrokerError):
    pass


class _SubValue(ValueError):
    pass


@pytest.mark.parametrize("exc", [TimeoutError("read timeout"), RuntimeError("boom"),
                                 OSError("reset"), KeyError("orderid"),
                                 ConnectionResetError("reset"), _SubBroker("subclass"),
                                 _SubValue("subclass"),
                                 __import__("json").JSONDecodeError("x", "", 0)])
def test_unrecognised_errors_mean_order_may_exist(tmp_path, exc):
    c = RecClient({1: exc})
    rt = make(tmp_path, c)
    r = rt.submit(CONDOR, product="NRML", pricetype="MARKET")
    assert not r.sent and r.reasons == ["order_state_unknown"]
    assert r.unknown == ["NIFTY"] and rt.killswitch.reason() == "order_state_unknown"
    assert len(c.calls) == 2 and r.needs_reconcile == ["OID0"]


def test_priced_buy_accepted_then_sell_fails_sends_nothing_more(tmp_path):
    # the reviewer's scenario: an accepted (maybe unfilled) BUY LIMIT hedge must never be
    # followed by a closing SELL MARKET
    g = OrderGroup(strategy="ic", defined_max_loss_inr=800, legs=[
        opt("SELL", "CE", 24500, 20.0), opt("BUY", "CE", 24510, 15.0)])
    for exc in (BrokerError("refused"), TimeoutError("lost")):
        c = RecClient({1: exc})
        rt = make(tmp_path / type(exc).__name__, c)
        r = rt.submit(g, product="NRML", pricetype="LIMIT")
        assert [(lg.side, kw["pricetype"], kw["price"]) for lg, kw in c.calls] == [
            ("BUY", "LIMIT", 15.0), ("SELL", "LIMIT", 20.0)]
        assert all(kw["strategy"] == "ic" for _, kw in c.calls)
        assert r.needs_reconcile == ["OID0"] and rt.killswitch.is_engaged()
        n = len(c.calls)
        rt.submit(g, product="NRML", pricetype="LIMIT")  # engaged: refused, still no call
        assert len(c.calls) == n


def test_order_state_unknown_on_leg(tmp_path):
    exc = OrderStateUnknown("lost reply", orderid="X123", mode="analyze", status_code=502)
    c = RecClient({2: exc})  # BUY CE, BUY PE ok, then SELL ... unknown
    rt = make(tmp_path, c)
    r = rt.submit(CONDOR, product="NRML", pricetype="MARKET")
    assert not r.sent and r.reasons == ["order_state_unknown"]
    assert rt.killswitch.reason() == "order_state_unknown"
    assert r.unknown == ["X123"] and r.order_ids == ["OID0", "OID1"]
    # no retry, no opposite order for anything, no further leg: the hedges are not sold
    assert len(c.calls) == 3 and r.needs_reconcile == ["OID0", "OID1"]


def test_order_state_unknown_without_orderid_records_symbol(tmp_path):
    exc = OrderStateUnknown("lost", orderid=None, mode=None, status_code=None)
    c = RecClient({0: exc})
    r = make(tmp_path, c).submit(GROUP, product="NRML", pricetype="MARKET")
    assert r.unknown == ["NIFTY"] and r.needs_reconcile == [] and len(c.calls) == 1


def test_unusable_order_id_is_treated_as_unknown(tmp_path):
    for bad in (None, "", 123):
        c = RecClient({0: lambda leg, kw, bad=bad: bad})
        rt = make(tmp_path / str(bad), c)
        r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
        assert not r.sent and r.reasons == ["order_state_unknown"]
        assert r.unknown == ["NIFTY"] and len(c.calls) == 1 and r.order_ids == []


class CountingBrokenKill(KillSwitch):
    def __init__(self, path):
        super().__init__(path)
        self.engage_calls = []

    def engage(self, reason):
        self.engage_calls.append(reason)
        raise OSError("disk full")


def test_engage_failure_latches_and_later_submits_retry_engage(tmp_path, caplog):
    ks = CountingBrokenKill(tmp_path / "KILL")
    c = RecClient({1: BrokerError("leg")})
    rt = make(tmp_path, c, ks=ks)
    r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and "kill_switch_engage_failed" in r.reasons
    assert r.needs_reconcile == ["OID0"] and len(c.calls) == 2  # nothing more sent
    assert ks.engage_calls == ["leg_failure"]
    for i in range(2):
        with caplog.at_level(logging.WARNING, logger="trader.router"):
            r2 = rt.submit(GROUP, product="NRML", pricetype="MARKET")
        assert not r2.sent and "kill_switch" in r2.reasons and len(c.calls) == 2
        assert len(ks.engage_calls) == 2 + i  # engage retried on every refused submit
        assert any("latched" in m.getMessage() for m in caplog.records)


def test_latch_holds_even_after_engage_starts_working(tmp_path):
    ks = CountingBrokenKill(tmp_path / "KILL")
    c = RecClient({1: BrokerError("leg")})
    rt = make(tmp_path, c, ks=ks)
    rt.submit(GROUP, product="NRML", pricetype="MARKET")
    ks.engage = KillSwitch.engage.__get__(ks)  # disk recovers
    r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and ks.is_engaged() and len(c.calls) == 2
    ks.owner_clear()  # even a cleared flag does not reopen a latched router
    r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and r.reasons[0] == "kill_switch" and len(c.calls) == 2


def test_kill_switch_engaged_mid_group_stops(tmp_path):
    ks = KillSwitch(tmp_path / "KILL")

    def first(leg, kw):
        ks.engage("owner")  # someone else pulls the switch while we route
        return "OID0"

    c = RecClient({0: first})
    r = make(tmp_path, c, ks=ks).submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and r.reasons == ["kill_switch"]
    assert len(c.calls) == 1 and r.needs_reconcile == ["OID0"]
    assert ks.reason() == "owner"


def test_interrupt_mid_group_engages_kill_and_reraises(tmp_path):
    c = RecClient({1: KeyboardInterrupt()})
    rt = make(tmp_path, c)
    with pytest.raises(KeyboardInterrupt):
        rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert rt.killswitch.reason() == "interrupted" and len(c.calls) == 2


def test_kill_engage_is_logged_with_group_context(tmp_path, caplog):
    c = RecClient({1: BrokerError("boom")})
    with caplog.at_level(logging.WARNING, logger="trader.router"):
        make(tmp_path, c).submit(GROUP, product="NRML", pricetype="MARKET")
    msgs = [r.getMessage() for r in caplog.records if r.name == "trader.router"]
    hit = [m for m in msgs if "leg_failure" in m and "kill" in m]
    assert hit, msgs
    assert "strategy='ic'" in hit[0] and "NIFTY" in hit[0] and "24510" in hit[0]
    assert "apikey" not in " ".join(msgs).lower()


def test_needs_reconcile_is_logged(tmp_path, caplog):
    c = RecClient({1: BrokerError("boom")})
    with caplog.at_level(logging.WARNING, logger="trader.router"):
        make(tmp_path, c).submit(GROUP, product="NRML", pricetype="MARKET")
    assert any("OID0" in r.getMessage() and r.levelno == logging.CRITICAL
               for r in caplog.records if r.name == "trader.router")


# ---------------------------------------------------------------- shared error types


def test_error_types_live_in_broker_errors_and_are_shared():
    for name in ("BrokerError", "OrderStateUnknown", "PaperModeError", "LiveModeError"):
        assert getattr(openalgo_mod, name) is getattr(errors_mod, name)
        assert getattr(errors_mod, name).__module__ == "trader.broker.errors"
    assert issubclass(OrderStateUnknown, BrokerError)
    e = OrderStateUnknown("m", orderid="1", mode="live", status_code=502)
    assert (e.orderid, e.mode, e.status_code, str(e)) == ("1", "live", 502, "m")


def test_router_uses_shared_error_types():
    assert router_mod.OrderStateUnknown is errors_mod.OrderStateUnknown
