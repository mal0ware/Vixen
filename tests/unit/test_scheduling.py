from datetime import UTC, datetime, timedelta

import pytest

from vixen.services.scheduling import decide, parse_every

T0 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
H = timedelta(hours=1)
M = timedelta(minutes=1)


def test_not_due_yet():
    d = decide(T0, T0 - M)
    assert not d.run_now and d.next_due == T0


def test_one_off_on_time_and_late_within_grace():
    assert decide(T0, T0).run_now and not decide(T0, T0).late
    d = decide(T0, T0 + 10 * M)
    assert d.run_now and d.late and d.next_due is None


def test_one_off_too_late_is_skipped():
    d = decide(T0, T0 + 3 * H)
    assert not d.run_now and d.skipped_runs == 1 and d.next_due is None


def test_repeat_never_floods():
    # Offline for 10 hours with an hourly post: run once now (latest slot was 5 min ago).
    d = decide(T0, T0 + 10 * H + 5 * M, repeat=H)
    assert d.run_now and d.skipped_runs == 10
    assert d.next_due == T0 + 11 * H


def test_repeat_latest_slot_too_old():
    d = decide(T0, T0 + 2 * H + 45 * M, repeat=H)
    assert not d.run_now and d.next_due == T0 + 3 * H and d.skipped_runs == 3


def test_repeat_exactly_on_time():
    d = decide(T0, T0, repeat=H)
    assert d.run_now and not d.late and d.next_due == T0 + H and d.skipped_runs == 0


def test_parse_every():
    assert parse_every("") is None and parse_every("never") is None
    assert parse_every("2h") == 2 * H and parse_every("1w") == timedelta(weeks=1)
    for bad in ("5m", "x", "0h", "h", "3y"):
        with pytest.raises(ValueError):
            parse_every(bad)
