"""OpenAlgo REST client (API v1). Fails closed on every ambiguity.

Verified against docs.openalgo.in (see the Task 7 report for URLs):
- every endpoint is ``POST /api/v1/<name>`` with a JSON body carrying ``apikey``;
- ``/api/v1/analyzer`` takes only ``apikey`` and returns
  ``{"status": "success", "data": {"analyze_mode": <bool>, "mode": "analyze"|"live"}}``;
- ``/api/v1/placeorder`` returns ``orderid`` on success, and ``mode: "analyze"`` when the
  order was simulated. In semi-auto mode it returns ``mode: "semi_auto"`` with a
  ``pending_order_id`` and no broker order, which this client treats as a failure.

Analyzer mode is OpenAlgo-wide, so it is our paper switch:
- ``live=False``: every order is preceded by an analyzer check, and is refused unless
  ``analyze_mode`` is exactly ``True``. The reply must also say ``mode == "analyze"``.
- ``live=True``: refused unless ``analyze_mode`` is exactly ``False``, so a live run never
  silently trades in the simulator.

The check and the order are two requests, so a mode flip in between cannot be prevented
here; the post-order ``mode`` check detects it and raises instead of reporting success.
"""

import logging
import math
import os
from collections.abc import Mapping

import httpx

from trader.models import Leg

# httpx/httpcore DEBUG logs include request bodies, which carry the API key.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

LIVE_TOKEN = "I_ACCEPT_LIVE_RISK"
DEFAULT_TIMEOUT = httpx.Timeout(10.0)
PRICETYPES = frozenset({"MARKET", "LIMIT", "SL", "SL-M"})
PRODUCTS = frozenset({"MIS", "CNC", "NRML"})


class LiveModeError(RuntimeError):
    pass


class BrokerError(RuntimeError):
    pass


class PaperModeError(RuntimeError):
    pass


class _Secret:
    """Holds the API key so no repr/str/vars() of the client can print it."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def get(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "<redacted>"

    __str__ = __repr__


def _check_price(name: str, value: object) -> None:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(f"{name} must be a finite number >= 0, got {value!r}")


class OpenAlgoClient:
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
        try:
            url = httpx.URL(base_url) if isinstance(base_url, str) else None
        except httpx.InvalidURL:
            url = None
        if url is None or url.scheme not in ("http", "https") or not url.host:
            raise ValueError("base_url must be an http(s) URL with a host")
        self.base = str(url).rstrip("/")
        self._key = _Secret(api_key)
        self.live = live
        self.http = http or httpx.Client(timeout=DEFAULT_TIMEOUT)

    def __repr__(self) -> str:
        return f"OpenAlgoClient(base={self.base!r}, live={self.live})"

    __str__ = __repr__

    def _redact(self, text: object) -> str:
        return str(text).replace(self._key.get(), "<redacted>")

    def _post(self, path: str, payload: dict) -> dict:
        # Exceptions are raised `from None`: the httpx/JSON cause can carry the request or
        # response body, and with it the key.
        try:
            r = self.http.post(
                f"{self.base}{path}",
                json={"apikey": self._key.get(), **payload},
                timeout=DEFAULT_TIMEOUT,  # per request, so an injected client can't hang
            )
        except httpx.HTTPError as exc:
            raise BrokerError(f"{path}: request failed ({type(exc).__name__})") from None
        try:
            data = r.json()
        except ValueError:
            raise BrokerError(f"{path}: non-JSON reply (HTTP {r.status_code})") from None
        if not isinstance(data, dict):
            raise BrokerError(f"{path}: unexpected reply shape (HTTP {r.status_code})")
        if r.status_code != 200 or data.get("status") != "success":
            msg = data.get("message", f"HTTP {r.status_code}")
            raise BrokerError(self._redact(f"{path}: {msg}"))
        return data

    def _analyze_mode(self, error: type[RuntimeError]) -> bool:
        """Return ``data.analyze_mode`` only if it is a real bool; otherwise raise ``error``."""
        try:
            data = self._post("/api/v1/analyzer", {})
        except BrokerError as exc:
            raise error(f"cannot confirm OpenAlgo analyzer mode: {exc}") from None
        inner = data.get("data")
        mode = inner.get("analyze_mode") if isinstance(inner, dict) else None
        if not isinstance(mode, bool):
            raise error("cannot confirm OpenAlgo analyzer mode: analyze_mode missing or not bool")
        return mode

    def _assert_mode(self) -> None:
        if self.live:
            if self._analyze_mode(LiveModeError) is not False:
                raise LiveModeError("live=true but OpenAlgo analyzer mode is ON")
        elif self._analyze_mode(PaperModeError) is not True:
            raise PaperModeError("live=false but OpenAlgo analyzer mode is OFF")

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
        _check_price("price", price)
        _check_price("trigger_price", trigger_price)
        if not isinstance(strategy, str) or not strategy:
            raise ValueError("strategy must be a non-empty string")
        if product not in PRODUCTS:
            raise ValueError(f"product must be one of {sorted(PRODUCTS)}, got {product!r}")
        if pricetype not in PRICETYPES:
            raise ValueError(f"pricetype must be one of {sorted(PRICETYPES)}, got {pricetype!r}")

        self._assert_mode()
        data = self._post("/api/v1/placeorder", {
            "strategy": strategy, "symbol": leg.symbol, "action": leg.side,
            "exchange": leg.exchange, "pricetype": pricetype, "product": product,
            "quantity": str(quantity), "price": str(price), "trigger_price": str(trigger_price),
        })
        if not self.live and data.get("mode") != "analyze":
            raise PaperModeError(
                "live=false but OpenAlgo did not report the order as simulated "
                "(mode changed after the check?): check the broker order book NOW"
            )
        oid = data.get("orderid")
        if isinstance(oid, bool) or not isinstance(oid, str | int) or str(oid) == "":
            raise BrokerError(
                self._redact(f"/api/v1/placeorder: no broker order id (mode={data.get('mode')!r})")
            )
        return str(oid)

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
