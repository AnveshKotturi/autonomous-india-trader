import json
import logging
import math

import httpx
import pytest
import respx

from trader.broker.openalgo import (
    LIVE_TOKEN,
    BrokerError,
    LiveModeError,
    OpenAlgoClient,
    PaperModeError,
)
from trader.models import Leg

URL = "http://openalgo.local"
KEY = "SECRET-KEY"
LEG = Leg(symbol="GOLDPETAL", exchange="MCX", side="BUY", lots=1)
LIVE_ENV = {"TRADER_LIVE_CONFIRM": LIVE_TOKEN}


def client(live=False, env=None, http=None):
    return OpenAlgoClient(URL, KEY, live=live, env=env or {}, http=http or httpx.Client())


def analyzer(on=True):
    return respx.post(f"{URL}/api/v1/analyzer").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "success",
                "data": {"analyze_mode": on, "mode": "analyze" if on is True else "live"},
            },
        )
    )


def order_route(**extra):
    body = {"status": "success", "orderid": "42", **extra}
    return respx.post(f"{URL}/api/v1/placeorder").mock(
        return_value=httpx.Response(200, json=body)
    )


def place(c, **kw):
    args = {"strategy": "gold", "product": "NRML", "pricetype": "MARKET", "quantity": 1}
    args.update(kw)
    return c.place_order(LEG, **args)


# --- live-mode guard -------------------------------------------------------------------


def test_live_requires_confirm_env():
    with pytest.raises(LiveModeError):
        client(live=True)
    with pytest.raises(LiveModeError):
        client(live=True, env={"TRADER_LIVE_CONFIRM": "yes"})
    client(live=True, env=LIVE_ENV)


@pytest.mark.parametrize("live", ["true", "false", 1, 0, None])
def test_live_must_be_a_real_bool(live):
    with pytest.raises(LiveModeError):
        OpenAlgoClient(URL, KEY, live=live, env=LIVE_ENV, http=httpx.Client())


# --- request shape ---------------------------------------------------------------------


@respx.mock
def test_place_order_posts_and_returns_id():
    a = analyzer(True)
    route = order_route(mode="analyze")
    oid = place(client())
    assert oid == "42"
    sent = json.loads(route.calls[0].request.read())
    assert sent == {
        "apikey": KEY,
        "strategy": "gold",
        "symbol": "GOLDPETAL",
        "action": "BUY",
        "exchange": "MCX",
        "pricetype": "MARKET",
        "product": "NRML",
        "quantity": "1",
        "price": "0",
        "trigger_price": "0",
    }
    assert json.loads(a.calls[0].request.read()) == {"apikey": KEY}  # schema: apikey only


@respx.mock
def test_positions_and_funds():
    pos = respx.post(f"{URL}/api/v1/positionbook").mock(
        return_value=httpx.Response(200, json={"status": "success", "data": [{"symbol": "X"}]})
    )
    fund = respx.post(f"{URL}/api/v1/funds").mock(
        return_value=httpx.Response(
            200, json={"status": "success", "data": {"availablecash": "100.00"}}
        )
    )
    c = client()
    assert c.positions() == [{"symbol": "X"}]
    assert c.funds() == {"availablecash": "100.00"}
    assert json.loads(pos.calls[0].request.read()) == {"apikey": KEY}
    assert json.loads(fund.calls[0].request.read()) == {"apikey": KEY}


@respx.mock
def test_positions_and_funds_reject_wrong_data_shape():
    respx.post(f"{URL}/api/v1/positionbook").mock(
        return_value=httpx.Response(200, json={"status": "success", "data": {"a": 1}})
    )
    respx.post(f"{URL}/api/v1/funds").mock(
        return_value=httpx.Response(200, json={"status": "success", "data": []})
    )
    with pytest.raises(BrokerError):
        client().positions()
    with pytest.raises(BrokerError):
        client().funds()


def test_httpx_body_logging_suppressed():
    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING


# --- paper mode: fail closed -----------------------------------------------------------


ANALYZER_BAD = [
    httpx.Response(500, json={"status": "error", "message": "down"}),
    httpx.Response(403, json={"status": "success", "data": {"analyze_mode": True}}),
    httpx.Response(200, text="<html>not json</html>"),
    httpx.Response(200, json=["not", "a", "dict"]),
    httpx.Response(200, json={"status": "error", "data": {"analyze_mode": True}}),
    httpx.Response(200, json={"data": {"analyze_mode": True}}),
    httpx.Response(200, json={"status": "success"}),
    httpx.Response(200, json={"status": "success", "data": None}),
    httpx.Response(200, json={"status": "success", "data": "analyze"}),
    httpx.Response(200, json={"status": "success", "data": {}}),
    httpx.Response(200, json={"status": "success", "data": {"analyze_mode": False}}),
    httpx.Response(200, json={"status": "success", "data": {"analyze_mode": "true"}}),
    httpx.Response(200, json={"status": "success", "data": {"analyze_mode": "false"}}),
    httpx.Response(200, json={"status": "success", "data": {"analyze_mode": 1}}),
    httpx.Response(200, json={"status": "success", "data": {"analyze_mode": None}}),
    httpx.Response(200, json={"status": "success", "data": {"mode": "analyze"}}),
]


@pytest.mark.parametrize("resp", ANALYZER_BAD)
@respx.mock
def test_paper_mode_refuses_unless_analyzer_positively_on(resp):
    order = order_route(mode="analyze")
    respx.post(f"{URL}/api/v1/analyzer").mock(return_value=resp)
    with pytest.raises(PaperModeError):
        place(client())
    assert not order.called


@respx.mock
def test_paper_mode_refuses_on_network_error_and_timeout():
    order = order_route(mode="analyze")
    route = respx.post(f"{URL}/api/v1/analyzer")
    for exc in (httpx.ConnectError("refused"), httpx.ReadTimeout("slow")):
        route.mock(side_effect=exc)
        with pytest.raises(PaperModeError):
            place(client())
    assert not order.called


@respx.mock
def test_paper_mode_checks_analyzer_before_every_order():
    a = analyzer(True)
    order_route(mode="analyze")
    c = client()
    place(c)
    place(c)
    assert a.call_count == 2


@respx.mock
def test_paper_mode_flags_order_not_executed_in_analyzer():
    # Mode flipped to live between the check and the order: the reply lacks mode=analyze.
    analyzer(True)
    order_route()
    with pytest.raises(PaperModeError):
        place(client())


# --- live mode: analyzer must be OFF ---------------------------------------------------


@respx.mock
def test_live_mode_places_when_analyzer_off():
    analyzer(False)
    route = order_route()
    assert place(client(live=True, env=LIVE_ENV)) == "42"
    assert route.called


@pytest.mark.parametrize(
    "resp",
    [
        httpx.Response(200, json={"status": "success", "data": {"analyze_mode": True}}),
        httpx.Response(200, json={"status": "success", "data": {"analyze_mode": "false"}}),
        httpx.Response(200, json={"status": "success", "data": {}}),
        httpx.Response(500, json={"status": "error"}),
    ],
)
@respx.mock
def test_live_mode_refuses_unless_analyzer_positively_off(resp):
    order = order_route()
    respx.post(f"{URL}/api/v1/analyzer").mock(return_value=resp)
    with pytest.raises(LiveModeError):
        place(client(live=True, env=LIVE_ENV))
    assert not order.called


# --- input validation, before any request ----------------------------------------------


@pytest.mark.parametrize("qty", [0, -1, 1.0, 1.5, True, False, "1", None, math.nan])
@respx.mock
def test_bad_quantity_rejected_before_any_request(qty):
    a = analyzer(True)
    order = order_route(mode="analyze")
    with pytest.raises(ValueError):
        place(client(), quantity=qty)
    assert not a.called and not order.called


@pytest.mark.parametrize("field", ["price", "trigger_price"])
@pytest.mark.parametrize("val", [-1, -0.01, math.nan, math.inf, -math.inf, True, "5", None])
@respx.mock
def test_bad_price_rejected_before_any_request(field, val):
    a = analyzer(True)
    order = order_route(mode="analyze")
    with pytest.raises(ValueError):
        place(client(), **{field: val})
    assert not a.called and not order.called


@respx.mock
def test_limit_price_sent_as_string():
    analyzer(True)
    route = order_route(mode="analyze")
    place(client(), pricetype="LIMIT", price=5123.5, trigger_price=0)
    sent = json.loads(route.calls[0].request.read())
    assert sent["price"] == "5123.5" and sent["trigger_price"] == "0"


@pytest.mark.parametrize("field", ["strategy", "product", "pricetype"])
@pytest.mark.parametrize("val", ["", None, 5])
@respx.mock
def test_bad_text_fields_rejected_before_any_request(field, val):
    a = analyzer(True)
    with pytest.raises(ValueError):
        place(client(), **{field: val})
    assert not a.called


# --- broker errors and reply shape -----------------------------------------------------


@respx.mock
def test_broker_error_hides_key():
    analyzer(True)
    respx.post(f"{URL}/api/v1/placeorder").mock(
        return_value=httpx.Response(200, json={"status": "error", "message": "bad symbol"})
    )
    with pytest.raises(BrokerError) as e:
        place(client())
    assert "bad symbol" in str(e.value) and KEY not in str(e.value)


@respx.mock
def test_broker_error_message_echoing_key_is_redacted():
    analyzer(True)
    respx.post(f"{URL}/api/v1/placeorder").mock(
        return_value=httpx.Response(
            400, json={"status": "error", "message": f"invalid apikey {KEY}"}
        )
    )
    with pytest.raises(BrokerError) as e:
        place(client())
    assert KEY not in str(e.value) and "invalid apikey" in str(e.value)


@pytest.mark.parametrize(
    "body",
    [
        {"status": "success"},
        {"status": "success", "orderid": ""},
        {"status": "success", "orderid": None},
        {"status": "success", "orderid": {"x": 1}},
        # Semi-auto: queued for approval, no broker order placed.
        {"status": "success", "mode": "semi_auto", "pending_order_id": 123},
    ],
)
@respx.mock
def test_missing_or_bad_orderid_is_broker_error(body):
    analyzer(False)
    respx.post(f"{URL}/api/v1/placeorder").mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(BrokerError):
        place(client(live=True, env=LIVE_ENV))


@respx.mock
def test_non_json_reply_is_broker_error_without_key():
    respx.post(f"{URL}/api/v1/funds").mock(
        return_value=httpx.Response(502, text=f"<html>proxy {KEY}</html>")
    )
    with pytest.raises(BrokerError) as e:
        client().funds()
    assert KEY not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


@respx.mock
def test_network_error_is_broker_error_without_key_or_chain():
    respx.post(f"{URL}/api/v1/funds").mock(side_effect=httpx.ConnectError(f"boom {KEY}"))
    with pytest.raises(BrokerError) as e:
        client().funds()
    assert KEY not in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


# --- secrets, timeouts, base_url -------------------------------------------------------


def test_key_not_in_repr_or_str():
    c = client()
    assert KEY not in repr(c) and KEY not in str(c) and KEY not in repr(vars(c))


def test_default_http_client_has_finite_timeouts():
    c = OpenAlgoClient(URL, KEY, live=False, env={})
    t = c.http.timeout
    for v in (t.connect, t.read, t.write, t.pool):
        assert v is not None and 0 < v <= 30


@respx.mock
def test_injected_client_without_timeout_still_times_out():
    route = respx.post(f"{URL}/api/v1/funds").mock(
        return_value=httpx.Response(200, json={"status": "success", "data": {}})
    )
    client(http=httpx.Client(timeout=None)).funds()
    sent = route.calls[0].request.extensions["timeout"]
    assert all(v is not None and 0 < v <= 30 for v in sent.values()), sent


@pytest.mark.parametrize(
    "base", ["ftp://openalgo.local", "file:///etc/passwd", "openalgo.local", "", "http://"]
)
def test_base_url_must_be_http_or_https(base):
    with pytest.raises(ValueError):
        OpenAlgoClient(base, KEY, live=False, env={}, http=httpx.Client())


@pytest.mark.parametrize("key", ["", None, 123])
def test_api_key_required(key):
    with pytest.raises(ValueError):
        OpenAlgoClient(URL, key, live=False, env={}, http=httpx.Client())


def test_https_base_url_accepted():
    OpenAlgoClient("https://openalgo.local/", KEY, live=False, env={}, http=httpx.Client())
