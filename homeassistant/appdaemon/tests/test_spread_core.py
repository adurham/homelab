"""The owner's balance yardstick (2026-12-18): warmest-minus-coldest across the
rooms a damper can actually move (no basement, nothing clamped at 0%) should
sit at 2.5-3.0F. The scorecard publishes that core spread next to the full
range and counts the minutes it exceeds SPREAD_TARGET_F.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_heat_bias as H  # noqa: E402

svc = H.svc


def _card(c, action="fan"):
    if not hasattr(c, "_room_occupied"):
        c._room_occupied = {}
    if not hasattr(c, "_scorecard"):
        c._scorecard = None
    c._bp_clamped = False
    c._publish_scorecard(action, 72.0, 66.0)
    return c.published[svc.SCORECARD_ENTITY]["attributes"]


def test_target_is_three_degrees():
    assert svc.SPREAD_TARGET_F == 3.0


def test_core_spread_excludes_basement_and_dead_damper():
    c = H.FakeController()
    a = _card(c)
    # TEMPS: full range 69.0 (basement) - 62.0 (main bathroom) = 7.0.
    assert a["spread_f"] == 7.0
    # Core: everything else -> 67.6 (laundry) - 63.9 (main bedroom) = 3.7.
    assert a["spread_core_f"] == 3.7
    assert a["spread_target_f"] == 3.0
    assert a["spread_ok"] == "false"
    assert a["spread_over_min_today"] == f"{svc.CYCLE_INTERVAL / 60.0:.1f}"


def test_core_within_target_reports_ok_and_no_minutes():
    c = H.FakeController()
    saved = dict(H.TEMPS)
    try:
        H.TEMPS["sensor.main_bedroom_temperature"] = 65.0
        H.TEMPS["sensor.dining_room_temperature"] = 66.0    # 67.6 - 65.0 = 2.6
        a = _card(c)
        assert a["spread_core_f"] == 2.6
        assert a["spread_ok"] == "true"
        assert a["spread_over_min_today"] == "0.0"
    finally:
        H.TEMPS.clear()
        H.TEMPS.update(saved)


def test_over_minutes_accumulate_and_reset_next_day():
    c = H.FakeController()
    _card(c)
    a = _card(c)
    assert a["spread_over_min_today"] == f"{2 * svc.CYCLE_INTERVAL / 60.0:.1f}"
    c.advance(24 * 3600)
    a = _card(c)
    assert a["spread_over_min_today"] == f"{svc.CYCLE_INTERVAL / 60.0:.1f}"
