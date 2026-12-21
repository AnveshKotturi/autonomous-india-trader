import itertools
import math
import threading
import time

import pytest

from trader.broker.throttle import SEBI_MAX_ORDERS_PER_SEC, Throttle


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, d):
        self.sleeps.append(round(d, 3))
        self.t += d


def test_two_per_second_spacing():
    c = FakeClock()
    th = Throttle(2, clock=c.now, sleep=c.sleep)
    for _ in range(3):
        th.acquire()
    assert c.sleeps == [0.5, 0.5]


def test_first_acquire_is_immediate():
    c = FakeClock()
    Throttle(2, clock=c.now, sleep=c.sleep).acquire()
    assert c.sleeps == []


def test_no_wait_when_already_spaced():
    c = FakeClock()
    th = Throttle(2, clock=c.now, sleep=c.sleep)
    th.acquire()
    c.t += 0.5
    th.acquire()
    assert c.sleeps == []


def test_partial_elapsed_waits_only_remainder():
    c = FakeClock()
    th = Throttle(2, clock=c.now, sleep=c.sleep)
    th.acquire()
    c.t += 0.2
    th.acquire()
    assert c.sleeps == [0.3]


@pytest.mark.parametrize(
    "rate", [0, 0.0, -1, -0.5, math.nan, math.inf, -math.inf, 10.0001, 11, 1000, True, None, "2"]
)
def test_constructor_rejects_bad_rate(rate):
    with pytest.raises(ValueError):
        Throttle(rate)


@pytest.mark.parametrize("rate", [0.1, 1, 2, SEBI_MAX_ORDERS_PER_SEC])
def test_constructor_accepts_valid_rate(rate):
    Throttle(rate)


def test_ceiling_is_sebi_ten_per_sec():
    assert SEBI_MAX_ORDERS_PER_SEC == 10


def test_backwards_clock_never_bursts():
    # Clock jumps backwards after a grant: must still wait the full interval from the
    # previous grant, never grant early.
    c = FakeClock()
    th = Throttle(2, clock=c.now, sleep=c.sleep)
    c.t = 100.0
    th.acquire()  # granted at 100.0
    c.t = 50.0  # clock jumps back
    th.acquire()
    assert c.t >= 100.5  # only granted once time is at least last + interval
    assert sum(c.sleeps) >= 50.5


def test_backwards_clock_does_not_lower_last_grant():
    c = FakeClock()
    th = Throttle(2, clock=c.now, sleep=c.sleep)
    c.t = 10.0
    th.acquire()
    c.t = 9.0
    th.acquire()  # granted at >= 10.5
    granted = c.t
    c.t = granted - 0.4  # jump back again, within interval of the second grant
    th.acquire()
    assert c.t >= granted + 0.5


def test_early_sleep_return_keeps_waiting():
    # Spurious wakeup: sleep returns after only half of the requested time.
    state = {"t": 0.0, "calls": 0}

    def clock():
        return state["t"]

    def flaky_sleep(d):
        state["calls"] += 1
        state["t"] += d / 2

    th = Throttle(2, clock=clock, sleep=flaky_sleep)
    th.acquire()
    th.acquire()
    assert state["t"] >= 0.5
    assert state["calls"] > 1


def test_sleep_that_returns_immediately_still_never_grants_early():
    state = {"t": 0.0, "n": 0}

    def clock():
        return state["t"]

    def lazy_sleep(_d):
        state["n"] += 1
        if state["n"] == 5:  # time only finally passes on the 5th wakeup
            state["t"] += 0.5

    th = Throttle(2, clock=clock, sleep=lazy_sleep)
    th.acquire()
    th.acquire()
    assert state["t"] >= 0.5
    assert state["n"] == 5


def test_non_finite_clock_fails_closed():
    th = Throttle(2, clock=lambda: math.nan, sleep=lambda d: None)
    with pytest.raises(RuntimeError):
        th.acquire()


def test_failed_sleep_does_not_consume_slot_or_deadlock():
    c = FakeClock()
    th = Throttle(2, clock=c.now, sleep=c.sleep)
    th.acquire()

    def boom(_d):
        raise KeyboardInterrupt

    th.sleep = boom
    with pytest.raises(KeyboardInterrupt):
        th.acquire()
    th.sleep = c.sleep
    th.acquire()  # lock was released; still spaced from the first grant
    assert c.t >= 0.5


def test_threads_are_spaced_with_real_clock():
    rate = 10.0
    interval = 1.0 / rate
    # Record what the throttle itself sees. Every clock read and sleep happens while the
    # throttle holds its lock, so the event log is serialized: a clock read that is not
    # followed by a sleep is the read the throttle granted on.
    events: list[tuple[str, float]] = []

    def clock():
        t = time.monotonic()
        events.append(("clock", t))
        return t

    def sleep(d):
        events.append(("sleep", d))
        time.sleep(d)

    th = Throttle(rate, clock=clock, sleep=sleep)
    barrier = threading.Barrier(5)

    def worker():
        barrier.wait()
        for _ in range(3):
            th.acquire()

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(5)]
    started = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    elapsed = time.monotonic() - started
    for t in threads:
        assert not t.is_alive(), "worker still blocked: throttle deadlocked"

    grants = [
        t
        for i, (kind, t) in enumerate(events)
        if kind == "clock" and (i + 1 == len(events) or events[i + 1][0] != "sleep")
    ]
    assert len(grants) == 15
    for a, b in itertools.pairwise(grants):
        assert b >= a + interval, (a, b)  # same comparison the throttle makes, no tolerance
    assert elapsed < 2.5
