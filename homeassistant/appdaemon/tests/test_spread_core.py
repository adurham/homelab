"""The owner's balance yardstick (2026-12-18): warmest-minus-coldest across the
rooms a damper can actually move (no basement) should sit at 2.5-3.0F. A room
clamped at 0% (dead Main Bathroom damper) counts at HALF weight: its temp is
blended halfway to the working-room mean before the range is taken. The
scorecard publishes the pure core, the half-weight yardstick, and the full
range, and counts the minutes the yardstick exceeds SPREAD_TARGET_F.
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
    # Main Bathroom at 62.0 blended halfway to the 66.05 core mean = 64.03,
    # which is still inside the core range [63.9, 67.6], so the half-weight
    # yardstick equals the core here.
    assert a["spread_half_f"] == 3.7


def test_half_weight_bath_can_drag_the_yardstick_but_only_half():
    c = H.FakeController()
    saved = dict(H.TEMPS)
    try:
        H.TEMPS["sensor.main_bathroom_temperature"] = 60.0
        a = _card(c)
        core_mean = 726.6 / 11.0          # sum of the 11 core temps in H.TEMPS
        blended = core_mean + 0.5 * (60.0 - core_mean)
        assert a["spread_core_f"] == 3.7, "core must not see the dead room"
        assert a["spread_half_f"] == round(67.6 - blended, 1)
        assert a["spread_half_f"] > a["spread_core_f"]
        assert a["spread_half_f"] < a["spread_f"], "full range 69-60 = 9.0"
    finally:
        H.TEMPS.clear()
        H.TEMPS.update(saved)


def test_core_within_target_reports_ok_and_no_minutes():
    c = H.FakeController()
    saved = dict(H.TEMPS)
    try:
        H.TEMPS["sensor.main_bedroom_temperature"] = 65.0
        H.TEMPS["sensor.dining_room_temperature"] = 66.0    # 67.6 - 65.0 = 2.6
        H.TEMPS["sensor.main_bathroom_temperature"] = 64.0  # blended ~65.1, inside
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
