"""Broker error types shared by every broker client and the OrderRouter.

Contract (the router relies on it):
- ``ValueError``, ``PaperModeError``, ``LiveModeError`` and a plain ``BrokerError`` mean NO
  order exists: nothing was sent, or the broker explicitly refused it.
- ``OrderStateUnknown`` (a ``BrokerError`` subclass) means an order MAY exist. Reconcile
  against the order book by ``orderid``; never retry.
The router treats only those exact "no order" types as "no order"; any other exception
type, subclasses included, is handled as ``OrderStateUnknown``.
"""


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
