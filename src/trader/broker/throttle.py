"""Order-rate throttle. Fails closed: it may be slower than the rate, never faster.

SEBI allows up to 10 orders/sec without an algo ID. The project cap is 2/sec, enforced
upstream because ``RiskConfig.orders_per_second`` is bounded to ``le=2`` (CEIL_OPS).
``Throttle`` itself only enforces the regulatory ceiling (10/sec) as a last-resort guard
and trusts the caller (OrderRouter) to pass the configured rate.
"""

import math
import threading
import time
from collections.abc import Callable

SEBI_MAX_ORDERS_PER_SEC = 10


class Throttle:
    def __init__(
        self,
        rate_per_sec: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if (
            isinstance(rate_per_sec, bool)
            or not isinstance(rate_per_sec, int | float)
            or not math.isfinite(rate_per_sec)
            or rate_per_sec <= 0
            or rate_per_sec > SEBI_MAX_ORDERS_PER_SEC
        ):
            raise ValueError(
                f"rate_per_sec must be finite, > 0 and <= {SEBI_MAX_ORDERS_PER_SEC}, "
                f"got {rate_per_sec!r}"
            )
        self.interval = 1.0 / rate_per_sec
        self.clock, self.sleep = clock, sleep
        self._last_grant: float | None = None
        self._lock = threading.Lock()

    def acquire(self) -> None:
        """Block until a slot is free. Safe to call from multiple threads.

        Spacing is measured from the time the previous slot was granted, and the lock is
        held across the wait so concurrent callers queue up. After every sleep the clock
        is re-read, so an early wakeup or a backwards-jumping clock can never grant early.
        """
        with self._lock:
            while True:
                now = self.clock()
                if not math.isfinite(now):
                    raise RuntimeError("throttle clock returned a non-finite value")
                if self._last_grant is None:
                    break
                target = self._last_grant + self.interval
                if now >= target:
                    break
                self.sleep(target - now)
            self._last_grant = now
