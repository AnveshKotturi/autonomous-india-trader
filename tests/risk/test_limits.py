import json

import pytest

from trader.config import RiskConfig
from trader.risk.limits import (
    RiskState,
    evaluate,
    load_state,
    new_day,
    owner_reset_halt,
    save_state,
)

CFG = RiskConfig(capital_inr=100000, max_daily_loss_pct=2, max_drawdown_pct=10,
                 max_trade_risk_pct=1, gap_atr_multiple=3, max_margin_pct=60,
                 orders_per_second=2)


def s(equity, peak=100000, day_start=100000):
    return RiskState(equity_peak=peak, day_start_equity=day_start, equity=equity)


def test_ok_within_limits():
    assert evaluate(s(99000), CFG) == "OK"


def test_day_stop_at_two_percent():
    st = s(98000)
    assert evaluate(st, CFG) == "DAY_STOP" and st.day_stopped


def test_just_inside_day_limit_is_ok():
    assert evaluate(s(98000.01), CFG) == "OK"


def test_day_stop_scales_with_day_start_equity():
    # 2% of 50k day-start is 1k, even though peak is far higher (no drawdown halt: 9%).
    st = s(49000, peak=53000, day_start=50000)
    assert evaluate(st, CFG) == "DAY_STOP"


def test_day_stop_is_sticky_until_new_day():
    st = s(98000)
    evaluate(st, CFG)
    st.equity = 100000
    assert evaluate(st, CFG) == "DAY_STOP"
    new_day(st)
    assert st.day_stopped is False and st.day_start_equity == 100000
    assert evaluate(st, CFG) == "OK"


def test_halt_at_ten_percent_drawdown_survives_new_day():
    st = s(90000, peak=100000, day_start=91000)
    assert evaluate(st, CFG) == "HALT" and st.halted
    new_day(st)
    assert evaluate(st, CFG) == "HALT"
    owner_reset_halt(st)
    assert st.halted is False


def test_halt_takes_priority_over_day_stop():
    assert evaluate(s(90000, day_start=100000), CFG) == "HALT"


def test_halt_sticky_even_after_equity_recovers():
    st = s(90000)
    evaluate(st, CFG)
    st.equity = 100000
    assert evaluate(st, CFG) == "HALT"


def test_new_high_raises_peak():
    st = s(105000)
    evaluate(st, CFG)
    assert st.equity_peak == 105000


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), 0, -5])
def test_garbage_equity_fails_closed(bad):
    st = s(bad)
    assert evaluate(st, CFG) == "HALT" and st.halted


@pytest.mark.parametrize("field", ["equity_peak", "day_start_equity"])
@pytest.mark.parametrize("bad", [float("nan"), 0, -1])
def test_garbage_baselines_fail_closed(field, bad):
    st = s(99000)
    setattr(st, field, bad)
    assert evaluate(st, CFG) == "HALT"


def test_state_round_trips(tmp_path):
    st = s(95000)
    st.day_stopped = True
    st.halted = True
    st.equity_ts = 1_700_000_000.5
    save_state(st, tmp_path / "risk_state.json")
    assert load_state(tmp_path / "risk_state.json", 100000) == st
    assert not list(tmp_path.glob("*.tmp"))


def test_save_creates_parent_and_overwrites(tmp_path):
    p = tmp_path / "sub" / "risk_state.json"
    save_state(s(95000), p)
    save_state(s(96000), p)
    assert load_state(p, 100000).equity == 96000


def test_missing_or_corrupt_state_fails_closed(tmp_path):
    assert load_state(tmp_path / "nope.json", 100000).halted is True
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert load_state(bad, 100000).halted is True


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        "null",
        '{"equity_peak": 1}',
        '{"equity_peak": "x", "day_start_equity": 1, "equity": 1}',
        '{"equity_peak": NaN, "day_start_equity": 1, "equity": 1}',
        '{"equity_peak": 1, "day_start_equity": 1, "equity": 1, "halted": "false"}',
        '{"equity_peak": 1, "day_start_equity": 1, "equity": 1, "extra": 1}',
        '{"equity_peak": 0, "day_start_equity": 1, "equity": 1}',
        '{"equity_peak": true, "day_start_equity": 1, "equity": 1}',
    ],
)
def test_unvalidated_state_fails_closed(tmp_path, payload):
    p = tmp_path / "s.json"
    p.write_text(payload, encoding="utf-8")
    st = load_state(p, 100000)
    assert st.halted is True and st.equity == 100000


def test_valid_unhalted_state_loads_unhalted(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"equity_peak": 2, "day_start_equity": 1, "equity": 1}), encoding="utf-8")
    assert load_state(p, 100000).halted is False


def test_deeply_nested_json_fails_closed(tmp_path):
    # json.loads raises RecursionError here, which is not a ValueError.
    p = tmp_path / "s.json"
    p.write_text("[" * 100000, encoding="utf-8")
    st = load_state(p, 100000)
    assert st.halted is True and st.equity == 100000


def test_any_parse_error_fails_closed(tmp_path, monkeypatch):
    p = tmp_path / "s.json"
    p.write_text("{}", encoding="utf-8")

    def boom(*_a, **_k):
        raise MemoryError

    monkeypatch.setattr("trader.risk.limits.json.loads", boom)
    assert load_state(p, 100000).halted is True


def test_failed_replace_removes_temp_file_and_reraises(tmp_path, monkeypatch):
    p = tmp_path / "risk_state.json"
    save_state(s(95000), p)

    def fail_replace(*_a, **_k):
        raise OSError("disk gone")

    monkeypatch.setattr("trader.risk.limits.os.replace", fail_replace)
    with pytest.raises(OSError, match="disk gone"):
        save_state(s(90000), p)
    assert not list(tmp_path.glob("*.tmp"))
    assert load_state(p, 100000).equity == 95000  # old state untouched
