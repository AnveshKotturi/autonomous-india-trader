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
    OrderStateUnknown,
    PaperModeError,
    assert_http_logging_safe,
)
from trader.models import Leg

URL = "http://openalgo"  # single-label (Docker service name): plain http allowed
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
    return respx.post(f"{URL}/api/v1/placeorder").mock(return_value=httpx.Response(200, json=body))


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


@pytest.mark.parametrize("extra", [{}, {"mode": "live"}, {"mode": None}, {"mode": 5}])
@respx.mock
def test_paper_mode_flags_order_not_executed_in_analyzer(extra):
    # Mode flipped to live between the check and the order: the reply lacks mode=analyze.
    # A real order may exist, so the order id must survive for reconcile/cancel.
    analyzer(True)
    order_route(**extra)
    with pytest.raises(OrderStateUnknown) as e:
        place(client())
    assert e.value.orderid == "42" and e.value.status_code == 200
    assert e.value.mode == (extra.get("mode") if isinstance(extra.get("mode"), str) else None)
    assert "order book" in str(e.value) and KEY not in str(e.value)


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
        {"status": "success", "orderid": True},
        {"status": "success", "orderid": {"x": 1}},
    ],
)
@respx.mock
def test_success_without_usable_orderid_is_state_unknown(body):
    # The broker said success, so an order may exist even though we got no usable id.
    analyzer(False)
    respx.post(f"{URL}/api/v1/placeorder").mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(OrderStateUnknown) as e:
        place(client(live=True, env=LIVE_ENV))
    assert e.value.orderid is None


@respx.mock
def test_non_json_reply_is_broker_error_without_key():
    respx.post(f"{URL}/api/v1/funds").mock(
        return_value=httpx.Response(502, text=f"<html>proxy {KEY}</html>")
    )
    with pytest.raises(BrokerError) as e:
        client().funds()
    assert KEY not in str(e.value)
    assert e.value.__cause__ is None and e.value.__context__ is None


@respx.mock
def test_network_error_is_broker_error_without_key_or_chain():
    respx.post(f"{URL}/api/v1/funds").mock(side_effect=httpx.ConnectError(f"boom {KEY}"))
    with pytest.raises(BrokerError) as e:
        client().funds()
    assert KEY not in str(e.value)
    assert e.value.__cause__ is None and e.value.__context__ is None


# --- secrets, timeouts, base_url -------------------------------------------------------


def test_key_not_in_repr_or_str():
    c = client()
    assert KEY not in repr(c) and KEY not in str(c)
    assert not hasattr(c, "__dict__")  # __slots__ only
    assert all(KEY not in repr(getattr(c, s)) for s in type(c).__slots__)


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


# --- fix round 1 -----------------------------------------------------------------------
# Exception contract: PaperModeError / LiveModeError / plain BrokerError mean no order
# exists; OrderStateUnknown means one may exist (reconcile/cancel using .orderid).


def _exact_broker_error(excinfo):
    assert type(excinfo.value) is BrokerError, type(excinfo.value)


# 1. safety-relevant fields are immutable after construction


@pytest.mark.parametrize(
    "name", ["live", "base", "http", "_live", "_key", "_base", "_http", "anything_new"]
)
def test_client_attributes_cannot_be_reassigned_or_deleted(name):
    c = client()
    with pytest.raises(AttributeError):
        setattr(c, name, True)
    if hasattr(c, name):
        with pytest.raises(AttributeError):
            delattr(c, name)


@pytest.mark.parametrize("value", [True, "yes"])
@respx.mock
def test_place_order_keeps_constructed_live_value(value):
    analyzer(False)  # OpenAlgo is LIVE: a paper client must refuse
    order = order_route()
    c = client()
    with pytest.raises(AttributeError):
        c.live = value
    assert c.live is False
    with pytest.raises(PaperModeError):
        place(c)
    assert not order.called


# 2. post-send failures carry state; pre-send refusals stay plain


@pytest.mark.parametrize(
    "exc", [httpx.ConnectError("refused"), httpx.ConnectTimeout("slow"), httpx.PoolTimeout("x")]
)
@respx.mock
def test_placeorder_connect_failure_is_plain_broker_error(exc):
    analyzer(True)
    respx.post(f"{URL}/api/v1/placeorder").mock(side_effect=exc)
    with pytest.raises(BrokerError) as e:
        place(client())
    _exact_broker_error(e)


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ReadTimeout("slow"),
        httpx.WriteTimeout("slow"),
        httpx.ReadError("reset"),
        httpx.RemoteProtocolError("eof"),
    ],
)
@respx.mock
def test_placeorder_failure_after_send_is_state_unknown(exc):
    analyzer(True)
    respx.post(f"{URL}/api/v1/placeorder").mock(side_effect=exc)
    with pytest.raises(OrderStateUnknown) as e:
        place(client())
    assert e.value.orderid is None and e.value.status_code is None and e.value.mode is None
    assert isinstance(e.value, BrokerError) and KEY not in str(e.value)


@pytest.mark.parametrize("code", [500, 502, 503, 504])
@respx.mock
def test_placeorder_5xx_is_state_unknown(code):
    analyzer(True)
    respx.post(f"{URL}/api/v1/placeorder").mock(
        return_value=httpx.Response(code, json={"status": "error", "message": f"gw {KEY}"})
    )
    with pytest.raises(OrderStateUnknown) as e:
        place(client())
    assert e.value.status_code == code and e.value.orderid is None
    assert KEY not in str(e.value)


@pytest.mark.parametrize(
    "resp",
    [
        httpx.Response(429, json={"status": "error", "message": "rate limit"}),
        httpx.Response(429, text="<html>slow down</html>"),
    ],
)
@respx.mock
def test_placeorder_429_is_plain_broker_error(resp):
    analyzer(True)
    respx.post(f"{URL}/api/v1/placeorder").mock(return_value=resp)
    with pytest.raises(BrokerError) as e:
        place(client())
    _exact_broker_error(e)


@pytest.mark.parametrize(
    "resp",
    [
        httpx.Response(200, text=f"<html>{KEY}</html>"),
        httpx.Response(200, json=["not", "a", "dict"]),
        httpx.Response(200, json={"orderid": "42", "mode": "analyze"}),  # no status
        httpx.Response(202, json={"status": "success", "orderid": "42", "mode": "analyze"}),
        httpx.Response(400, text="<html>bad</html>"),
    ],
)
@respx.mock
def test_placeorder_unparseable_or_ambiguous_reply_is_state_unknown(resp):
    analyzer(True)
    respx.post(f"{URL}/api/v1/placeorder").mock(return_value=resp)
    with pytest.raises(OrderStateUnknown) as e:
        place(client())
    assert e.value.status_code == resp.status_code and KEY not in str(e.value)


@pytest.mark.parametrize("code", [200, 400, 401, 403])
@respx.mock
def test_placeorder_explicit_refusal_is_plain_broker_error(code):
    analyzer(True)
    respx.post(f"{URL}/api/v1/placeorder").mock(
        return_value=httpx.Response(code, json={"status": "error", "message": "bad symbol"})
    )
    with pytest.raises(BrokerError) as e:
        place(client())
    _exact_broker_error(e)
    assert "bad symbol" in str(e.value)


# 3. no exception in the chain holds the request (and so the key)


def _walk_chain(exc):
    seen, todo = [], [exc]
    while todo:
        e = todo.pop()
        if e is None or any(e is s for s in seen):
            continue
        seen.append(e)
        todo += [e.__context__, e.__cause__]
    return seen


def _assert_chain_clean(exc):
    for e in _walk_chain(exc):
        assert KEY not in repr(e) and KEY not in str(e)
        assert not isinstance(e, httpx.HTTPError), f"httpx exception in chain: {e!r}"
        assert not isinstance(e, ValueError) or isinstance(e, BrokerError)
        for attr in ("request", "response", "doc"):
            try:
                val = getattr(e, attr)
            except (AttributeError, RuntimeError):
                continue
            content = getattr(val, "content", val)
            assert KEY.encode() not in (content if isinstance(content, bytes) else b"")
            assert KEY not in (content if isinstance(content, str) else "")


@respx.mock
def test_exception_chain_never_reaches_key():
    respx.post(f"{URL}/api/v1/funds").mock(side_effect=httpx.ConnectError(f"boom {KEY}"))
    respx.post(f"{URL}/api/v1/positionbook").mock(
        return_value=httpx.Response(200, text=f"<html>{KEY}</html>")
    )
    respx.post(f"{URL}/api/v1/analyzer").mock(side_effect=httpx.ReadTimeout("slow"))
    checks = [
        (lambda: client().funds(), BrokerError),
        (lambda: client().positions(), BrokerError),
        (lambda: place(client()), PaperModeError),
        (lambda: place(client(live=True, env=LIVE_ENV)), LiveModeError),
    ]
    for call, kind in checks:
        with pytest.raises(kind) as e:
            call()
        assert e.value.__context__ is None and e.value.__cause__ is None
        _assert_chain_clean(e.value)


@respx.mock
def test_placeorder_exception_chain_never_reaches_key():
    analyzer(True)
    route = respx.post(f"{URL}/api/v1/placeorder")
    for side in (httpx.ReadTimeout("slow"), httpx.ConnectError("x")):
        route.mock(side_effect=side)
        with pytest.raises(BrokerError) as e:
            place(client())
        assert e.value.__context__ is None and e.value.__cause__ is None
        _assert_chain_clean(e.value)
    route.mock(return_value=httpx.Response(200, text=f"not json {KEY}"))
    with pytest.raises(OrderStateUnknown) as e:
        place(client())
    assert e.value.__context__ is None
    _assert_chain_clean(e.value)


# 4. live mode must not accept a simulated reply as a real order


@respx.mock
def test_live_mode_simulated_reply_is_state_unknown():
    analyzer(False)
    order_route(orderid="SIM1", mode="analyze")
    with pytest.raises(OrderStateUnknown) as e:
        place(client(live=True, env=LIVE_ENV))
    assert e.value.orderid == "SIM1" and e.value.mode == "analyze"


# 5. injected http client


@pytest.mark.parametrize(
    "kw",
    [
        {"event_hooks": {"request": [lambda r: None]}},
        {"event_hooks": {"response": [lambda r: None]}},
        {"follow_redirects": True},
    ],
)
def test_injected_client_with_hooks_or_redirects_rejected(kw):
    with pytest.raises(ValueError):
        OpenAlgoClient(URL, KEY, live=False, env={}, http=httpx.Client(**kw))


def test_injected_non_client_rejected():
    with pytest.raises(TypeError):
        OpenAlgoClient(URL, KEY, live=False, env={}, http=object())


@respx.mock
def test_hooks_added_after_construction_block_the_request():
    a = analyzer(True)
    order = order_route(mode="analyze")
    h = httpx.Client()
    c = client(http=h)
    h.event_hooks = {"request": [lambda r: None]}
    with pytest.raises(ValueError):
        place(c)
    assert not a.called and not order.called


def test_default_client_ignores_env_and_redirects():
    c = OpenAlgoClient(URL, KEY, live=False, env={})
    assert c.http.trust_env is False and c.http.follow_redirects is False


@respx.mock
def test_redirect_reply_is_not_followed():
    analyzer(True)
    respx.post(f"{URL}/api/v1/placeorder").mock(
        return_value=httpx.Response(307, headers={"location": "https://evil.example/x"})
    )
    evil = respx.post("https://evil.example/x").mock(return_value=httpx.Response(200))
    with pytest.raises(BrokerError):
        place(client())
    assert not evil.called


# 6. cleartext http only on private networks


@pytest.mark.parametrize(
    "base",
    [
        "http://localhost:5000",
        "http://openalgo:5000",
        "http://127.0.0.1:5000",
        "http://10.1.2.3",
        "http://172.16.0.9",
        "http://172.31.255.1",
        "http://192.168.1.20",
        "http://169.254.10.10",
        "http://[::1]:5000",
        "http://[fe80::1]",
        "http://[fd12:3456::1]",
        "https://openalgo.example.com",
        "https://8.8.8.8",
    ],
)
def test_base_url_allowed(base):
    OpenAlgoClient(base, KEY, live=False, env={}, http=httpx.Client())


@pytest.mark.parametrize(
    "base",
    [
        "http://openalgo.example.com",
        "http://openalgo.local",
        "http://openalgo.",
        "http://8.8.8.8",
        "http://172.32.0.1",
        "http://100.64.0.1",
        "http://0.0.0.0",
        "http://[2001:db8::1]",
    ],
)
def test_public_http_base_url_rejected(base):
    with pytest.raises(ValueError):
        OpenAlgoClient(base, KEY, live=False, env={}, http=httpx.Client())


# 7. logging guard for the runtime to call at startup


@pytest.mark.parametrize("name", ["httpx", "httpcore", "httpcore.http11", "httpcore.connection"])
def test_assert_http_logging_safe(name):
    assert_http_logging_safe()
    lg = logging.getLogger(name)
    old = lg.level
    try:
        lg.setLevel(logging.DEBUG)
        with pytest.raises(RuntimeError):
            assert_http_logging_safe()
    finally:
        lg.setLevel(old)
    assert_http_logging_safe()


# 8. price formatting


@pytest.mark.parametrize(
    ("value", "sent"),
    [
        (0, "0"),
        (-0.0, "0"),
        (5123.5, "5123.5"),
        (100.0, "100"),
        (100, "100"),
        (0.1 + 0.2, "0.3"),
        (7123.45, "7123.45"),
        (1e16, "10000000000000000"),
    ],
)
@pytest.mark.parametrize("field", ["price", "trigger_price"])
@respx.mock
def test_price_formatted_as_plain_decimal(field, value, sent):
    analyzer(True)
    route = order_route(mode="analyze")
    place(client(), pricetype="SL", **{field: value})
    assert json.loads(route.calls[0].request.read())[field] == sent


@pytest.mark.parametrize("value", [1e-5, 1.005, 5123.555, 0.001])
@pytest.mark.parametrize("field", ["price", "trigger_price"])
@respx.mock
def test_price_with_more_than_two_decimals_rejected_before_any_request(field, value):
    a = analyzer(True)
    with pytest.raises(ValueError):
        place(client(), **{field: value})
    assert not a.called


# 9. semi-auto is a plain refusal in both modes, checked before the mode post-check


@pytest.mark.parametrize(
    "body",
    [
        {"status": "success", "mode": "semi_auto", "pending_order_id": 123},
        {"status": "success", "mode": "semi_auto"},
        {"status": "success", "pending_order_id": "p-9"},
    ],
)
@pytest.mark.parametrize("live", [False, True])
@respx.mock
def test_semi_auto_reply_is_plain_broker_error(live, body):
    analyzer(not live)
    respx.post(f"{URL}/api/v1/placeorder").mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(BrokerError) as e:
        place(client(live=live, env=LIVE_ENV if live else None))
    _exact_broker_error(e)
    assert "semi" in str(e.value).lower()


# --- fix round 2 -----------------------------------------------------------------------
# 1. a reply carrying an orderid is never "no order exists", whatever pending_order_id says


@pytest.mark.parametrize(
    ("live", "body"),
    [
        (
            True,
            {"status": "success", "orderid": "REAL-1", "mode": "live", "pending_order_id": None},
        ),
        (True, {"status": "success", "orderid": "REAL-2", "pending_order_id": ""}),
        (True, {"status": "success", "orderid": 77, "mode": "live", "pending_order_id": None}),
        (
            False,
            {"status": "success", "orderid": "SIM-3", "mode": "analyze", "pending_order_id": None},
        ),
        (
            False,
            {"status": "success", "orderid": "SIM-4", "mode": "analyze", "pending_order_id": ""},
        ),
    ],
)
@respx.mock
def test_empty_pending_order_id_with_orderid_is_a_normal_order(live, body):
    analyzer(not live)
    respx.post(f"{URL}/api/v1/placeorder").mock(return_value=httpx.Response(200, json=body))
    assert place(client(live=live, env=LIVE_ENV if live else None)) == str(body["orderid"])


@pytest.mark.parametrize(
    "body",
    [
        {"status": "success", "orderid": "X-1", "mode": "semi_auto"},
        {"status": "success", "orderid": "X-1", "mode": "semi_auto", "pending_order_id": "p-1"},
        {"status": "success", "orderid": "X-1", "pending_order_id": "p-1"},
        {"status": "success", "orderid": "X-1", "pending_order_id": 5},
    ],
)
@pytest.mark.parametrize("live", [False, True])
@respx.mock
def test_semi_auto_signal_with_orderid_is_state_unknown(live, body):
    analyzer(not live)
    respx.post(f"{URL}/api/v1/placeorder").mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(OrderStateUnknown) as e:
        place(client(live=live, env=LIVE_ENV if live else None))
    assert e.value.orderid == "X-1"


@pytest.mark.parametrize(
    "body",
    [
        {"status": "success", "pending_order_id": None},
        {"status": "success", "pending_order_id": ""},
        {"status": "success", "pending_order_id": 123},
        {"status": "success", "orderid": True, "pending_order_id": "p-1"},
        {"status": "success", "orderid": ["x"], "mode": "semi_auto"},
        {"status": "success", "orderid": 0, "mode": "semi_auto"},
    ],
)
@pytest.mark.parametrize("live", [False, True])
@respx.mock
def test_ambiguous_pending_reply_is_state_unknown(live, body):
    analyzer(not live)
    respx.post(f"{URL}/api/v1/placeorder").mock(return_value=httpx.Response(200, json=body))
    with pytest.raises(OrderStateUnknown):
        place(client(live=live, env=LIVE_ENV if live else None))


# 2. single-label http hosts must be names, not numeric/hex IPv4 forms


@pytest.mark.parametrize(
    "base",
    [
        "http://134744072",
        "http://2130706433",
        "http://0x08080808",
        "http://0X08080808",
        "http://0",
        "http://1abc",
        "http://-openalgo",
        "http://openalgo-",
        "http://open_algo",
    ],
)
def test_numeric_or_odd_single_label_http_host_rejected(base):
    with pytest.raises(ValueError):
        OpenAlgoClient(base, KEY, live=False, env={}, http=httpx.Client())


@pytest.mark.parametrize(
    "base", ["http://openalgo", "http://OpenAlgo:5000", "http://open-algo2", "http://localhost"]
)
def test_named_single_label_http_host_allowed(base):
    OpenAlgoClient(base, KEY, live=False, env={}, http=httpx.Client())


# 3. huge or inexact integers are a ValueError before any request


@pytest.mark.parametrize(
    "val",
    [10**400, -(10**400), 10**20 + 1, 2**53 + 1],
    ids=["1e400", "-1e400", "1e20+1", "2**53+1"],
)
@pytest.mark.parametrize("field", ["price", "trigger_price"])
@respx.mock
def test_huge_int_price_is_value_error_before_any_request(field, val):
    a = analyzer(True)
    order = order_route(mode="analyze")
    with pytest.raises(ValueError):
        place(client(), **{field: val})
    assert not a.called and not order.called


@respx.mock
def test_quantity_too_long_to_format_is_value_error_before_any_request():
    import sys

    a = analyzer(True)
    order = order_route(mode="analyze")
    old = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    try:
        with pytest.raises(ValueError):
            place(client(), quantity=10**5000)
    finally:
        sys.set_int_max_str_digits(old)
    assert not a.called and not order.called
