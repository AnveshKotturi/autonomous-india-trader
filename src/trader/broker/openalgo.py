"""OpenAlgo REST client (API v1). Fails closed on every ambiguity.

Verified against docs.openalgo.in (see the Task 7 report for URLs):
- every endpoint is ``POST /api/v1/<name>`` with a JSON body carrying ``apikey``;
- ``/api/v1/analyzer`` takes only ``apikey`` and returns
  ``{"status": "success", "data": {"analyze_mode": <bool>, "mode": "analyze"|"live"}}``;
- ``/api/v1/placeorder`` returns ``orderid`` on success, and ``mode: "analyze"`` when the
  order was simulated. In semi-auto mode it returns ``mode: "semi_auto"`` with a
  ``pending_order_id`` and no broker order, which this client treats as a refusal.
  HTTP 429 means the order was refused before it was sent; HTTP 502 means it may have been.

Analyzer mode is OpenAlgo-wide, so it is our paper switch:
- ``live=False``: every order is preceded by an analyzer check, and is refused unless
  ``analyze_mode`` is exactly ``True``. The reply must also say ``mode == "analyze"``.
- ``live=True``: refused unless ``analyze_mode`` is exactly ``False``, and a reply that says
  ``mode == "analyze"`` is not accepted as a real order.

The check and the order are two requests, so a mode flip in between cannot be prevented
here; the post-order ``mode`` check detects it and raises instead of reporting success.

Exception contract for ``place_order`` (the OrderRouter relies on it):
- ``ValueError``, ``PaperModeError``, ``LiveModeError`` and a plain ``BrokerError`` mean NO
  order exists: either nothing was sent, or OpenAlgo explicitly refused it (a JSON
  ``status: "error"`` reply with HTTP 200 or 4xx, HTTP 429, or a semi-auto queue reply).
  A semi-auto queue reply is one with no ``orderid`` at all and either
  ``mode == "semi_auto"`` or a non-empty string ``pending_order_id``. A reply carrying any
  ``orderid`` is never classed as "no order": next to a semi-auto signal it is
  ``OrderStateUnknown``, and an empty/null ``pending_order_id`` is ignored.
- ``OrderStateUnknown`` (a ``BrokerError`` subclass, so catch it first) means an order MAY
  exist: the request may have reached the broker and the reply was lost, failed or did not
  match the mode. It carries ``orderid`` (``None`` if the reply had none), the reply
  ``mode`` and the HTTP ``status_code``. Reconcile against the order book, and cancel by
  ``orderid`` if needed. Never blind-retry.

No exception message, and no exception in the ``__context__``/``__cause__`` chain, carries
the API key or an httpx object holding the request: errors are raised outside ``except``
blocks, with only the type name of the underlying failure.

The ``http=`` client is trusted by the caller (transport, auth, proxies, headers), except
that one with event hooks or ``follow_redirects=True`` is rejected, as either could leak
the request body. The client and its safety fields cannot be reassigned after construction.
"""

import ipaddress
import logging
import math
import os
import re
import socket
from collections.abc import Mapping

import httpx

from trader.models import Leg

# httpx/httpcore DEBUG logs can include request details, and request bodies carry the API
# key. Pinning these loggers at import only holds while nothing lowers them later (a
# library or a logging config such as dictConfig can), so the runtime must also call
# assert_http_logging_safe() at startup, after logging is configured.
_HTTP_LOGGERS = ("httpx", "httpcore")
for _name in _HTTP_LOGGERS:
    logging.getLogger(_name).setLevel(logging.WARNING)

LIVE_TOKEN = "I_ACCEPT_LIVE_RISK"
DEFAULT_TIMEOUT = httpx.Timeout(10.0)
PRICETYPES = frozenset({"MARKET", "LIMIT", "SL", "SL-M"})
PRODUCTS = frozenset({"MIS", "CNC", "NRML"})

# Plain http is allowed only to these (loopback, RFC 1918, link-local, IPv6 ULA), or to a
# single-label hostname such as a Docker service name. Anything else must use https.
_PRIVATE_NETS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "::1/128",
        "fe80::/10",
        "fc00::/7",
    )
)

# Transport failures where the request never left this host. Every other failure after
# the send started (read/write timeout, reset, protocol error, unknown) may have reached
# the broker.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)


class LiveModeError(RuntimeError):
    pass


class BrokerError(RuntimeError):
    pass


class PaperModeError(RuntimeError):
    pass


class OrderStateUnknown(BrokerError):
    """An order may exist at the broker. Reconcile/cancel using ``orderid``; never retry."""

    def __init__(
        self, message: str, *, orderid: str | None, mode: str | None, status_code: int | None
    ):
        super().__init__(message)
        self.orderid = orderid
        self.mode = mode
        self.status_code = status_code


def assert_http_logging_safe() -> None:
    """Raise RuntimeError if any httpx/httpcore logger would emit below WARNING."""
    names = [
        n
        for n in list(logging.Logger.manager.loggerDict)
        if any(n == p or n.startswith(p + ".") for p in _HTTP_LOGGERS)
    ]
    for n in {*names, *_HTTP_LOGGERS}:
        level = logging.getLogger(n).getEffectiveLevel()
        if level < logging.WARNING:
            raise RuntimeError(
                f"logger {n!r} is at {logging.getLevelName(level)}; httpx/httpcore must be at"
                " WARNING or above because their debug output can include the API key"
            )


class _Secret:
    """Holds the API key so no repr/str of the client can print it."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def get(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "<redacted>"

    __str__ = __repr__


def _price_str(name: str, value: object) -> str:
    """Validate a price and format it as a plain decimal with at most 2 places."""
    bad = ValueError(f"{name} must be a finite number >= 0, got {value!r}")
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise bad
    if isinstance(value, int):
        # A huge int overflows float(); a large one may round. Both are refused.
        try:
            as_float = float(value)
        except OverflowError:
            raise bad from None
        if int(as_float) != value:
            raise bad
    if not math.isfinite(value) or value < 0:
        raise bad
    rounded = round(float(value), 2) + 0.0  # + 0.0 turns -0.0 into 0.0
    if abs(value - rounded) > 1e-9:
        raise ValueError(f"{name} must have at most 2 decimal places, got {value!r}")
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


_LABEL = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", re.IGNORECASE)


def _is_name_label(host: str) -> bool:
    """A single DNS label that starts with a letter and no resolver reads as an IPv4.

    glibc's inet_aton accepts forms such as ``134744072`` or ``0x08080808`` (8.8.8.8), so
    a dot-free host is only trusted as a private service name when it is plainly a name.
    """
    if not _LABEL.fullmatch(host):
        return False
    try:
        socket.inet_aton(host)
    except OSError:
        return True
    return False


def _check_base_url(base_url: object) -> str:
    try:
        url = httpx.URL(base_url) if isinstance(base_url, str) else None
    except httpx.InvalidURL:
        url = None
    if url is None or url.scheme not in ("http", "https") or not url.host:
        raise ValueError("base_url must be an http(s) URL with a host")
    if url.scheme == "http":
        try:
            ip = ipaddress.ip_address(url.host)
        except ValueError:
            ip = None
        private = ip is not None and any(ip in net for net in _PRIVATE_NETS)
        single_label = ip is None and _is_name_label(url.host)
        if not (private or single_label):
            raise ValueError(
                "plain http sends the API key in cleartext: use https, or http only to"
                " loopback, a private/link-local IP, or a single-label host"
            )
    return str(url).rstrip("/")


def _check_http(http: object) -> None:
    if not isinstance(http, httpx.Client):
        raise TypeError("http must be an httpx.Client")
    if any(http.event_hooks.get(k) for k in ("request", "response")):
        raise ValueError("http client must not have event hooks (they can see the API key)")
    if http.follow_redirects:
        raise ValueError("http client must not follow redirects (the body would follow)")


class OpenAlgoClient:
    __slots__ = ("_base", "_http", "_key", "_live")

    def __init__(
        self,
        base_url: str,
        api_key: str,
        live: bool,
        env: Mapping[str, str] = os.environ,
        http: httpx.Client | None = None,
    ):
        if not isinstance(live, bool):
            raise LiveModeError(f"live must be a bool, got {type(live).__name__}")
        if live and env.get("TRADER_LIVE_CONFIRM") != LIVE_TOKEN:
            raise LiveModeError("live=true requires TRADER_LIVE_CONFIRM set by the owner")
        if not isinstance(api_key, str) or not api_key:
            raise ValueError("api_key must be a non-empty string")
        base = _check_base_url(base_url)
        if http is None:
            http = httpx.Client(timeout=DEFAULT_TIMEOUT, trust_env=False, follow_redirects=False)
        _check_http(http)
        object.__setattr__(self, "_base", base)
        object.__setattr__(self, "_key", _Secret(api_key))
        object.__setattr__(self, "_live", live)
        object.__setattr__(self, "_http", http)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"OpenAlgoClient is immutable: cannot set {name!r}")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"OpenAlgoClient is immutable: cannot delete {name!r}")

    @property
    def live(self) -> bool:
        return self._live

    @property
    def base(self) -> str:
        return self._base

    @property
    def http(self) -> httpx.Client:
        return self._http

    def __repr__(self) -> str:
        return f"OpenAlgoClient(base={self._base!r}, live={self._live})"

    __str__ = __repr__

    def _redact(self, text: object) -> str:
        return str(text).replace(self._key.get(), "<redacted>")

    def _send(self, path: str, payload: dict) -> tuple[httpx.Response | None, str, bool]:
        """POST and return ``(response, failure, sent)``.

        On a transport failure the response is ``None``, ``failure`` is the exception type
        name and ``sent`` says whether the request may have reached the server. The
        exception itself is dropped inside the ``except`` block, so callers raise with an
        empty ``__context__`` (the httpx exception holds the request, and so the key).
        """
        _check_http(self._http)  # the caller holds the client and could have changed it
        failure, sent = "", True
        try:
            r = self._http.post(
                f"{self._base}{path}",
                json={"apikey": self._key.get(), **payload},
                timeout=DEFAULT_TIMEOUT,  # per request, so an injected client can't hang
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            r, failure, sent = None, type(exc).__name__, not isinstance(exc, _NOT_SENT)
        return r, failure, sent

    @staticmethod
    def _json(r: httpx.Response) -> dict | None:
        try:
            data = r.json()
        except ValueError:
            data = None  # the decode error holds the reply text: never chain it
        return data if isinstance(data, dict) else None

    def _post(self, path: str, payload: dict) -> dict:
        r, failure, _ = self._send(path, payload)
        if r is None:
            raise BrokerError(f"{path}: request failed ({failure})")
        data = self._json(r)
        if data is None:
            raise BrokerError(f"{path}: non-JSON or non-object reply (HTTP {r.status_code})")
        if r.status_code != 200 or data.get("status") != "success":
            msg = data.get("message", f"HTTP {r.status_code}")
            raise BrokerError(self._redact(f"{path}: {msg}"))
        return data

    def _analyze_mode(self, error: type[RuntimeError]) -> bool:
        """Return ``data.analyze_mode`` only if it is a real bool; otherwise raise ``error``."""
        reason = ""
        try:
            data = self._post("/api/v1/analyzer", {})
        except BrokerError as exc:
            data, reason = None, str(exc)
        if data is None:
            raise error(f"cannot confirm OpenAlgo analyzer mode: {reason}")
        inner = data.get("data")
        mode = inner.get("analyze_mode") if isinstance(inner, dict) else None
        if not isinstance(mode, bool):
            raise error("cannot confirm OpenAlgo analyzer mode: analyze_mode missing or not bool")
        return mode

    def _assert_mode(self) -> None:
        if self._live is True:
            if self._analyze_mode(LiveModeError) is not False:
                raise LiveModeError("live=true but OpenAlgo analyzer mode is ON")
        elif self._analyze_mode(PaperModeError) is not True:
            raise PaperModeError("live=false but OpenAlgo analyzer mode is OFF")

    def _unknown(
        self,
        why: str,
        *,
        orderid: str | None = None,
        mode: str | None = None,
        status_code: int | None = None,
    ) -> OrderStateUnknown:
        msg = (
            f"/api/v1/placeorder: {why}; an order MAY exist (orderid={orderid!r},"
            f" mode={mode!r}, HTTP {status_code}): check the broker order book NOW"
        )
        return OrderStateUnknown(
            self._redact(msg), orderid=orderid, mode=mode, status_code=status_code
        )

    def place_order(
        self,
        leg: Leg,
        *,
        strategy: str,
        product: str,
        pricetype: str,
        quantity: int,
        price: float = 0,
        trigger_price: float = 0,
    ) -> str:
        # Validate everything before any request is sent.
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise ValueError(f"quantity must be a positive int, got {quantity!r}")
        quantity_s = str(quantity)  # raises ValueError past the int-to-str digit limit
        price_s = _price_str("price", price)
        trigger_s = _price_str("trigger_price", trigger_price)
        if not isinstance(strategy, str) or not strategy:
            raise ValueError("strategy must be a non-empty string")
        if product not in PRODUCTS:
            raise ValueError(f"product must be one of {sorted(PRODUCTS)}, got {product!r}")
        if pricetype not in PRICETYPES:
            raise ValueError(f"pricetype must be one of {sorted(PRICETYPES)}, got {pricetype!r}")

        self._assert_mode()
        path = "/api/v1/placeorder"
        r, failure, sent = self._send(
            path,
            {
                "strategy": strategy,
                "symbol": leg.symbol,
                "action": leg.side,
                "exchange": leg.exchange,
                "pricetype": pricetype,
                "product": product,
                "quantity": quantity_s,
                "price": price_s,
                "trigger_price": trigger_s,
            },
        )
        if r is None:
            if not sent:
                raise BrokerError(f"{path}: not sent ({failure})")
            raise self._unknown(f"request failed after sending ({failure})")
        code = r.status_code
        if code == 429:
            raise BrokerError(f"{path}: rate limited, not sent (HTTP 429)")
        data = self._json(r)
        if data is None:
            raise self._unknown("non-JSON or non-object reply", status_code=code)
        status = data.get("status")
        if status != "success":
            if status == "error" and (code == 200 or 400 <= code < 500):
                msg = data.get("message", f"HTTP {code}")
                raise BrokerError(self._redact(f"{path}: refused: {msg}"))
            raise self._unknown(f"unexpected reply status={status!r}", status_code=code)

        raw_mode = data.get("mode")
        mode = self._redact(raw_mode) if isinstance(raw_mode, str) else None
        raw_oid = data.get("orderid")
        oid = (
            str(raw_oid)
            if isinstance(raw_oid, str | int) and not isinstance(raw_oid, bool)
            else None
        )
        oid = oid or None
        has_oid = raw_oid is not None and raw_oid != ""  # any orderid at all, even unusable
        pending = data.get("pending_order_id")
        has_pending = pending is not None and pending != ""
        if mode == "semi_auto" or has_pending:
            if has_oid:
                # A semi-auto signal next to an orderid is contradictory: an order may exist.
                raise self._unknown(
                    "reply has both an orderid and a semi-auto/pending_order_id signal",
                    orderid=oid,
                    mode=mode,
                    status_code=code,
                )
            if mode == "semi_auto" or (isinstance(pending, str) and pending.strip()):
                shown = pending if isinstance(pending, str | int) else None
                raise BrokerError(
                    self._redact(
                        f"{path}: semi-auto mode queued the order for approval"
                        f" (pending_order_id={shown!r}); no broker order was placed."
                        " Reject it in OpenAlgo."
                    )
                )
            # Any other pending_order_id value without an orderid falls through to the
            # checks below, which end in OrderStateUnknown.
        if code != 200:
            raise self._unknown(
                "success reply with unexpected HTTP status",
                orderid=oid,
                mode=mode,
                status_code=code,
            )
        if not self._live and mode != "analyze":
            raise self._unknown(
                "live=false but OpenAlgo did not report the order as simulated"
                " (mode changed after the check?)",
                orderid=oid,
                mode=mode,
                status_code=code,
            )
        if self._live and mode == "analyze":
            raise self._unknown(
                "live=true but OpenAlgo simulated the order (analyzer mode"
                " turned on after the check?)",
                orderid=oid,
                mode=mode,
                status_code=code,
            )
        if oid is None:
            raise self._unknown(
                "success reply without a usable orderid", mode=mode, status_code=code
            )
        return oid

    def positions(self) -> list[dict]:
        rows = self._post("/api/v1/positionbook", {}).get("data", [])
        if not isinstance(rows, list):
            raise BrokerError("/api/v1/positionbook: data is not a list")
        return rows

    def funds(self) -> dict:
        data = self._post("/api/v1/funds", {}).get("data", {})
        if not isinstance(data, dict):
            raise BrokerError("/api/v1/funds: data is not an object")
        return data
