import os

import pytest

from trader.risk import killswitch as ks_mod
from trader.risk.killswitch import KillSwitch


def test_engage_persists_and_only_owner_clears(tmp_path):
    f = tmp_path / "KILL"
    KillSwitch(f).engage("manual")
    ks = KillSwitch(f)
    assert ks.is_engaged() and ks.reason() == "manual"
    ks.owner_clear()
    assert not KillSwitch(f).is_engaged()


def test_hand_touched_file_counts(tmp_path):
    f = tmp_path / "KILL"
    f.touch()
    ks = KillSwitch(f)
    assert ks.is_engaged()
    assert ks.reason() == "engaged"  # empty file: engaged, no reason text


def test_not_engaged_when_missing(tmp_path):
    ks = KillSwitch(tmp_path / "KILL")
    assert not ks.is_engaged()
    assert ks.reason() is None


def test_engage_creates_parent_dir(tmp_path):
    f = tmp_path / "a" / "b" / "KILL"
    KillSwitch(f).engage("x")
    assert KillSwitch(f).is_engaged()


def test_directory_at_path_counts_as_engaged(tmp_path):
    f = tmp_path / "KILL"
    f.mkdir()
    ks = KillSwitch(f)
    assert ks.is_engaged()
    assert ks.reason() == "engaged"
    ks.engage("later")  # must not raise or replace it
    assert f.is_dir()
    assert ks.is_engaged()


def test_broken_symlink_counts_as_engaged(tmp_path):
    f = tmp_path / "KILL"
    try:
        f.symlink_to(tmp_path / "does-not-exist")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted here")
    ks = KillSwitch(f)
    assert ks.is_engaged()
    assert ks.reason() == "engaged"


def test_oserror_while_checking_is_engaged(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise PermissionError("denied")

    monkeypatch.setattr(ks_mod.os, "lstat", boom)
    assert KillSwitch(tmp_path / "KILL").is_engaged()


def test_parent_is_a_file_fails_closed(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x")
    assert KillSwitch(blocker / "KILL").is_engaged()


def test_reason_undecodable_returns_engaged(tmp_path):
    f = tmp_path / "KILL"
    f.write_bytes(b"\xff\xfe\x00bad\x80")
    assert KillSwitch(f).reason() == "engaged"


def test_reason_strips_whitespace(tmp_path):
    f = tmp_path / "KILL"
    f.write_text("  \n leg_failure \n\n", encoding="utf-8")
    assert KillSwitch(f).reason() == "leg_failure"


def test_reason_whitespace_only_is_engaged(tmp_path):
    f = tmp_path / "KILL"
    f.write_text("  \n\t ", encoding="utf-8")
    assert KillSwitch(f).reason() == "engaged"


def test_reason_capped(tmp_path):
    f = tmp_path / "KILL"
    f.write_text("a" * 100_000, encoding="utf-8")
    r = KillSwitch(f).reason()
    assert r == "a" * 500


def test_reason_never_raises_on_read_error(tmp_path, monkeypatch):
    f = tmp_path / "KILL"
    f.write_text("x")

    def boom(*_a, **_k):
        raise OSError("io")

    monkeypatch.setattr(ks_mod, "_read_bytes", boom)
    assert KillSwitch(f).reason() == "engaged"


def test_engage_twice_keeps_first_reason_and_does_not_raise(tmp_path):
    f = tmp_path / "KILL"
    ks = KillSwitch(f)
    ks.engage("leg_failure")
    ks.engage("manual")
    assert ks.reason() == "leg_failure"


def test_engage_does_not_overwrite_hand_touched_flag(tmp_path):
    f = tmp_path / "KILL"
    f.write_text("owner says stop")
    KillSwitch(f).engage("leg_failure")
    assert KillSwitch(f).reason() == "owner says stop"


def test_engage_caps_stored_reason(tmp_path):
    f = tmp_path / "KILL"
    KillSwitch(f).engage("b" * 10_000)
    assert len(f.read_text(encoding="utf-8")) <= 500


def test_engage_is_atomic_and_cleans_temp_on_failure(tmp_path, monkeypatch):
    f = tmp_path / "KILL"

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(ks_mod.os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        KillSwitch(f).engage("x")
    assert list(tmp_path.iterdir()) == []  # no flag, no stray temp file


def test_engage_failure_on_fsync_cleans_temp(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("fsync")

    monkeypatch.setattr(ks_mod.os, "fsync", boom)
    with pytest.raises(OSError, match="fsync"):
        KillSwitch(tmp_path / "KILL").engage("x")
    assert list(tmp_path.iterdir()) == []


def test_engage_leaves_only_the_flag_file(tmp_path):
    KillSwitch(tmp_path / "KILL").engage("x")
    assert [p.name for p in tmp_path.iterdir()] == ["KILL"]


def test_owner_clear_missing_is_noop(tmp_path):
    ks = KillSwitch(tmp_path / "KILL")
    ks.owner_clear()
    assert not ks.is_engaged()


def test_owner_clear_removes_hand_touched(tmp_path):
    f = tmp_path / "KILL"
    f.touch()
    KillSwitch(f).owner_clear()
    assert not os.path.lexists(f)


# ---- fix round 1 ----


def test_engage_writes_flag_when_first_lstat_is_flaky(tmp_path, monkeypatch):
    """A transient lstat error must never turn engage() into a silent no-op."""
    f = tmp_path / "KILL"
    real = os.lstat
    calls = {"n": 0}

    def flaky(p, *a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError("transient")
        return real(p, *a, **k)

    monkeypatch.setattr(ks_mod.os, "lstat", flaky)
    KillSwitch(f).engage("leg_failure")
    monkeypatch.setattr(ks_mod.os, "lstat", real)
    assert os.path.lexists(f)
    assert KillSwitch(f).reason() == "leg_failure"


def test_engage_never_silent_noop_when_lstat_always_fails(tmp_path, monkeypatch):
    f = tmp_path / "KILL"
    real = os.lstat

    def boom(*_a, **_k):
        raise PermissionError("denied")

    monkeypatch.setattr(ks_mod.os, "lstat", boom)
    KillSwitch(f).engage("x")  # may write or raise, but must not silently skip
    monkeypatch.setattr(ks_mod.os, "lstat", real)
    assert os.path.lexists(f)


def test_is_engaged_fails_closed_when_ancestor_scan_raises(tmp_path, monkeypatch):
    def boom(self, *_a, **_k):
        raise PermissionError("denied")

    monkeypatch.setattr(ks_mod.Path, "exists", boom)
    assert KillSwitch(tmp_path / "nope" / "KILL").is_engaged()


def test_fsync_dir_called_after_replace_on_posix(tmp_path, monkeypatch):
    order = []
    real_replace = os.replace

    def rep(a, b):
        order.append("replace")
        real_replace(a, b)

    monkeypatch.setattr(ks_mod.os, "replace", rep)
    monkeypatch.setattr(ks_mod, "_fsync_dir", lambda p: order.append(("fsync_dir", p)))
    KillSwitch(tmp_path / "KILL").engage("x")
    assert order == ["replace", ("fsync_dir", tmp_path)]


def test_fsync_dir_helper_fsyncs_parent_on_posix(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(ks_mod.os, "name", "posix")
    monkeypatch.setattr(ks_mod.os, "open", lambda p, flags: seen.append(("open", p)) or 99)
    monkeypatch.setattr(ks_mod.os, "fsync", lambda fd: seen.append(("fsync", fd)))
    monkeypatch.setattr(ks_mod.os, "close", lambda fd: seen.append(("close", fd)))
    ks_mod._fsync_dir(tmp_path)
    assert seen == [("open", tmp_path), ("fsync", 99), ("close", 99)]


def test_fsync_dir_helper_skipped_on_nt(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(ks_mod.os, "name", "nt")
    monkeypatch.setattr(ks_mod.os, "open", lambda *a, **k: seen.append("open") or 99)
    ks_mod._fsync_dir(tmp_path)
    assert seen == []


def test_fsync_dir_helper_swallows_oserror(tmp_path, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("nope")

    monkeypatch.setattr(ks_mod.os, "name", "posix")
    monkeypatch.setattr(ks_mod.os, "open", boom)
    ks_mod._fsync_dir(tmp_path)  # must not raise


def test_engage_logs_each_attempt_at_warning(tmp_path, caplog):
    f = tmp_path / "KILL"
    ks = KillSwitch(f)
    with caplog.at_level("WARNING", logger="trader.risk.killswitch"):
        ks.engage("leg_failure")
        ks.engage("manual")
    recs = [r for r in caplog.records if r.name == "trader.risk.killswitch"]
    assert len(recs) == 2
    assert all(r.levelname == "WARNING" for r in recs)
    assert "leg_failure" in recs[0].getMessage() and "already_engaged=False" in recs[0].getMessage()
    assert "manual" in recs[1].getMessage() and "already_engaged=True" in recs[1].getMessage()
    assert ks.reason() == "leg_failure"  # first reason still wins


def test_reason_long_multibyte_file_not_reduced_to_engaged(tmp_path):
    f = tmp_path / "KILL"
    f.write_text("é" * 100_000, encoding="utf-8")  # read cut lands mid-character
    assert KillSwitch(f).reason() == "é" * 500


def test_owner_clear_documents_directory_flag():
    assert "directory" in (KillSwitch.owner_clear.__doc__ or "").lower()
