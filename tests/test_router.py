import logging

import pytest

import trader.router as router_mod
from trader.broker.openalgo import BrokerError, OrderStateUnknown, PaperModeError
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
    # BUY went out, SELL failed, then the BUY was closed with an opposite SELL
    assert c.calls == ["BUY", "SELL"] and r.unwound == ["2"] and r.unwind_failed == []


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
    assert r == RouteResult(sent=True, order_ids=["OID0", "OID1"], reasons=[], unwound=[],
                            unwind_failed=[], unknown=[])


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
    c = RecClient({1: RuntimeError("x")})
    rt = OrderRouter(CFG, INST, st, KillSwitch(tmp_path / "KILL"), None, c, clock=lambda: NOW)
    assert built == [CFG.orders_per_second] and isinstance(rt.throttle, real)
    assert rt.throttle.interval == pytest.approx(0.5)
    rt.submit(CONDOR, product="NRML", pricetype="MARKET")  # legs + unwinds
    assert built == [CFG.orders_per_second]  # never a second one


def test_one_shared_throttle_for_every_leg_and_unwind(tmp_path):
    th = CountingThrottle()
    c = RecClient({2: RuntimeError("leg 3 fails")})  # BUY, BUY ok, first SELL fails
    r = make(tmp_path, c, throttle=th).submit(CONDOR, product="NRML", pricetype="MARKET")
    # 3 entry attempts + 2 unwinds, each preceded by one acquire on the same throttle
    assert len(c.calls) == 5 and th.n == 5 and len(r.unwound) == 2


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
    assert not r.sent and c.calls == [] and r.order_ids == []
    assert "throttle_failure" in r.reasons and rt.killswitch.is_engaged()


def test_throttle_error_mid_group_stops_and_reports_unclosed_leg(tmp_path):
    # acquire #0 ok (BUY sent), #1 fails (SELL not sent), #2 fails (unwind not sent)
    c, th = RecClient(), CountingThrottle(fail_on={1, 2})
    rt = make(tmp_path, c, throttle=th)
    r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and len(c.calls) == 1 and r.order_ids == ["OID0"]
    assert r.unwound == [] and r.unwind_failed == ["NIFTY"]
    assert "throttle_failure" in r.reasons and rt.killswitch.is_engaged()


def test_throttle_error_mid_group_then_unwind_succeeds(tmp_path):
    c, th = RecClient(), CountingThrottle(fail_on={1})
    r = make(tmp_path, c, throttle=th).submit(GROUP, product="NRML", pricetype="MARKET")
    assert sides(c) == [("BUY", "CE"), ("SELL", "CE")] and r.unwound == ["OID1"]


# ---------------------------------------------------------------- leg failures and unwind


@pytest.mark.parametrize("exc", [RuntimeError("boom"), ValueError("bad"),
                                 PaperModeError("mode"), BrokerError("refused"),
                                 BrokerError("semi-auto queued")])
def test_no_order_errors_are_leg_failures(tmp_path, exc):
    c = RecClient({1: exc})
    rt = make(tmp_path, c)
    r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and r.reasons == ["leg_failure"] and r.unknown == []
    assert rt.killswitch.reason() == "leg_failure"
    assert sides(c) == [("BUY", "CE"), ("SELL", "CE"), ("SELL", "CE")]
    assert r.order_ids == ["OID0"] and r.unwound == ["OID2"]


def test_unwind_reverse_order_opposite_side_market_same_qty(tmp_path):
    c = RecClient({2: RuntimeError("first SELL fails")})
    g = priced_condor()
    r = make(tmp_path, c).submit(g, product="MIS", pricetype="LIMIT")
    assert r.order_ids == ["OID0", "OID1"]  # BUY CE, BUY PE
    unwinds = c.calls[3:]
    assert [(lg.side, lg.option_type, lg.strike) for lg, _ in unwinds] == [
        ("SELL", "PE", 23490), ("SELL", "CE", 24510)]
    for lg, kw in unwinds:
        assert lg.price is None and kw["pricetype"] == "MARKET" and kw.get("price", 0) == 0
        assert kw["quantity"] == 75 and kw["product"] == "MIS"
        assert kw["strategy"] == "ic:unwind"
    assert r.unwound == ["OID3", "OID4"] and len(c.calls) == 5


def test_unwind_failure_recorded_and_others_still_tried(tmp_path):
    c = RecClient({2: RuntimeError("leg"), 3: BrokerError("unwind refused")})
    r = make(tmp_path, c).submit(CONDOR, product="NRML", pricetype="MARKET")
    assert r.unwind_failed == ["NIFTY"] and r.unwound == ["OID4"] and r.unknown == []


def test_order_state_unknown_on_leg(tmp_path):
    exc = OrderStateUnknown("lost reply", orderid="X123", mode="analyze", status_code=502)
    c = RecClient({2: exc})  # BUY CE, BUY PE ok, then SELL ... unknown
    rt = make(tmp_path, c)
    r = rt.submit(CONDOR, product="NRML", pricetype="MARKET")
    assert not r.sent and r.reasons == ["order_state_unknown"]
    assert rt.killswitch.reason() == "order_state_unknown"
    assert r.unknown == ["X123"] and r.order_ids == ["OID0", "OID1"]
    # only the two confirmed BUYs are closed; the unknown SELL is never retried and gets
    # no blind opposite BUY; nothing after it is sent
    unknown_leg = c.calls[2][0]
    later = c.calls[3:]
    assert [(lg.side, lg.option_type) for lg, _ in later] == [("SELL", "PE"), ("SELL", "CE")]
    assert all(lg.strike != unknown_leg.strike for lg, _ in later)
    assert r.unwound == ["OID3", "OID4"] and len(c.calls) == 5


def test_order_state_unknown_without_orderid_records_symbol(tmp_path):
    exc = OrderStateUnknown("lost", orderid=None, mode=None, status_code=None)
    c = RecClient({0: exc})
    r = make(tmp_path, c).submit(GROUP, product="NRML", pricetype="MARKET")
    assert r.unknown == ["NIFTY"] and r.unwound == [] and len(c.calls) == 1


def test_unusable_order_id_is_treated_as_unknown(tmp_path):
    for bad in (None, "", 123):
        c = RecClient({0: lambda leg, kw, bad=bad: bad})
        rt = make(tmp_path / str(bad), c)
        r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
        assert not r.sent and r.reasons == ["order_state_unknown"]
        assert r.unknown == ["NIFTY"] and len(c.calls) == 1 and r.order_ids == []


def test_unwind_order_state_unknown_goes_to_unknown_and_unwind_failed(tmp_path):
    exc = OrderStateUnknown("lost", orderid="U9", mode="analyze", status_code=502)
    c = RecClient({1: RuntimeError("leg"), 2: exc})
    r = make(tmp_path, c).submit(GROUP, product="NRML", pricetype="MARKET")
    assert r.unknown == ["U9"] and r.unwind_failed == ["NIFTY"] and r.unwound == []
    assert len(c.calls) == 3  # the unwind is not retried either


def test_engage_failure_still_unwinds_and_latches_router(tmp_path):
    class BrokenKill(KillSwitch):
        def engage(self, reason):
            raise OSError("disk full")

    c = RecClient({1: RuntimeError("leg")})
    rt = make(tmp_path, c, ks=BrokenKill(tmp_path / "KILL"))
    r = rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and "kill_switch_engage_failed" in r.reasons
    assert r.unwound == ["OID2"]
    n = len(c.calls)
    r2 = rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r2.sent and r2.reasons == ["kill_switch"] and len(c.calls) == n


def test_kill_switch_engaged_mid_group_stops_and_unwinds(tmp_path):
    ks = KillSwitch(tmp_path / "KILL")

    def first(leg, kw):
        ks.engage("owner")  # someone else pulls the switch while we route
        return "OID0"

    c = RecClient({0: first})
    r = make(tmp_path, c, ks=ks).submit(GROUP, product="NRML", pricetype="MARKET")
    assert not r.sent and r.reasons == ["kill_switch"]
    assert sides(c) == [("BUY", "CE"), ("SELL", "CE")] and r.unwound == ["OID1"]
    assert ks.reason() == "owner"


def test_interrupt_mid_group_engages_kill_and_reraises(tmp_path):
    c = RecClient({1: KeyboardInterrupt()})
    rt = make(tmp_path, c)
    with pytest.raises(KeyboardInterrupt):
        rt.submit(GROUP, product="NRML", pricetype="MARKET")
    assert rt.killswitch.reason() == "interrupted"


def test_kill_engage_is_logged_with_group_context(tmp_path, caplog):
    c = RecClient({1: RuntimeError("boom")})
    with caplog.at_level(logging.WARNING, logger="trader.router"):
        make(tmp_path, c).submit(GROUP, product="NRML", pricetype="MARKET")
    msgs = [r.getMessage() for r in caplog.records if r.name == "trader.router"]
    hit = [m for m in msgs if "leg_failure" in m and "kill" in m]
    assert hit, msgs
    assert "strategy='ic'" in hit[0] and "NIFTY" in hit[0] and "24510" in hit[0]
    assert "apikey" not in " ".join(msgs).lower()
