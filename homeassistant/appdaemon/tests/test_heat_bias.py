"""Offline unit tests for the heating bias (coldest-room airflow concentration).

Stubs appdaemon.plugins.hass.hassapi so smart_vent_controller imports without
AppDaemon installed, then subclasses the controller with a fake HA state map.

v2 rules (after the 2026-12-16 Fable review):
- gap is measured against the house MEAN, not the setpoint;
- arms after two consecutive completed calls (>= MIN_CALL_SEC) with gap >= 1.0F;
- disarms after two consecutive calls at gap <= 0.5F, never before the 3h dwell;
- the rise gate is decided from the PREVIOUS call's peak (enter < 42F, hold
  < 44F, mid-call revoke only) rather than an instantaneous rise;
- the recipient is latched and only re-picked at call ends, with a margin;
- unoccupied non-priority rooms carry a 0.5F handicap; the hallway never competes.
"""
import os
import sys
import types
from datetime import datetime, timedelta

# ── Stub the appdaemon import chain ────────────────────────────────────────────
ad = types.ModuleType("appdaemon")
plugins = types.ModuleType("appdaemon.plugins")
hassmod = types.ModuleType("appdaemon.plugins.hass")
hassapi = types.ModuleType("appdaemon.plugins.hass.hassapi")


class _Hass:  # minimal base class
    def __init__(self, *a, **k):
        pass


hassapi.Hass = _Hass
sys.modules["appdaemon"] = ad
sys.modules["appdaemon.plugins"] = plugins
sys.modules["appdaemon.plugins.hass"] = hassmod
sys.modules["appdaemon.plugins.hass.hassapi"] = hassapi

APPS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "apps")
sys.path.insert(0, os.path.abspath(APPS))
import smart_vent_controller as svc  # noqa: E402

NOW = datetime(2026, 12, 16, 10, 0, 0)

# Room temps: Main Bedroom is the owner's priority room and 2.07F below the
# 13-room mean; Main Bathroom is colder still but its vent is hard-capped at
# 0%, Cat Room is donor_only, and the rest are near or above the mean.
TEMPS = {
    "sensor.main_bedroom_temperature": 63.9,
    "sensor.main_bathroom_temperature": 62.0,
    "sensor.cat_room_temperature": 67.5,
    "sensor.living_room_temperature": 66.4,
    "sensor.kitchen_temperature": 66.8,
    "sensor.hallway_temperature": 66.0,
    "sensor.dining_room_temperature": 64.5,
    "sensor.game_room_temperature": 66.2,
    "sensor.guest_bedroom_1_temperature": 67.4,
    "sensor.guest_bedroom_2_temperature": 65.0,
    "sensor.guest_bathroom_temperature": 65.3,
    "sensor.laundry_room_temperature": 67.6,
    "sensor.7wq7_temperature": 69.0,
}


class FakeController(svc.SmartVentController):
    """Controller with a movable clock, a scriptable rise, and no HA."""

    def __init__(self, state="gas_low", rise=40.0, supply=104.0):
        self._state = state
        self._rise = rise
        self._supply = supply
        self.t = NOW
        self._t60_buf = {}
        self._t60_started_at = None
        self._heat_bias_bad_calls = 0
        self._heat_bias_good_calls = 0
        self._heat_bias_armed = False
        self._heat_bias_armed_at = None
        self._heat_bias_prev_action = None
        self._heat_bias_recipient_key = None
        self._heat_bias_call_started_at = None
        self._heat_bias_call_peak_rise = None
        self._heat_bias_last_call_peak_rise = None
        self._heat_bias_call_revoked = False
        self._heat_bias_last_heating_at = None
        self._heat_bias_tick_at = None
        self._heat_bias = {}
        self._heat_bias_persist_disable = True
        self._heat_bias_last_persist_at = None
        self._heat_bias_last_persist_snap = None
        self._room_need = {}
        self._heat_guard_level = None
        self._bp_clamped = False
        self._manual_holds = {}
        self._occ = {}
        self.published = {}
        self.logs = []

    # --- HA shims -------------------------------------------------------------
    def log(self, msg, *a, **k):
        self.logs.append(msg)

    def datetime(self, aware=False):
        return self.t

    def get_state(self, entity, attribute=None):
        if entity in self._occ:
            return self._occ[entity]
        return "open"

    def set_state(self, entity, **kwargs):
        self.published[entity] = kwargs

    def _read_temp(self, entity):
        return TEMPS.get(entity)

    def _state_params(self, hvac_action):
        row = svc.EQUIP_STATES[self._state]
        return self._state, row, {}

    def _heating_rise(self):
        return self._supply, self._rise

    # --- helpers --------------------------------------------------------------
    def advance(self, seconds):
        self.t = self.t + timedelta(seconds=seconds)

    def pin_window(self):
        """Refresh T60 and make it old enough to count (past the warm-up)."""
        self._update_room_t60()
        self._t60_started_at = self.t - timedelta(seconds=svc.HEAT_BIAS_T60_WARMUP_SEC + 60)

    def run_call(self, minutes=10, peak=40.0):
        """One completed heat call: heating evaluated at start, then at the end."""
        self.pin_window()
        self._rise = peak
        self._evaluate_heat_bias("heating", 66.0)
        self.advance(minutes * 60)
        self.pin_window()
        self._rise = peak
        return self._evaluate_heat_bias("fan", 66.0)

    def arm(self):
        self.run_call()
        self.run_call()
        assert self._heat_bias_armed is True

    def grant_probe(self, rise=40.0):
        """Evaluate a fresh heating cycle (the in-call decision)."""
        self.pin_window()
        self._rise = rise
        self.advance(60)
        return self._evaluate_heat_bias("heating", 66.0)


def test_warmup_blocks_any_decision():
    """T60 that is younger than the warm-up is not evidence."""
    c = FakeController()
    c._update_room_t60()
    info = c._evaluate_heat_bias("heating", 66.0)
    assert info["recipient"] is None
    assert info["would_allow"] == 0


def test_shadow_arms_after_two_calls_and_reports(monkeypatch):
    """Flag off: the state is the would-be decision and nothing is spent."""
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", False)
    c = FakeController()
    first = c.run_call()
    assert first["armed"] is False, "one call must not arm it"
    second = c.run_call()
    assert second["armed"] is True
    info = c.grant_probe()
    assert info["recipient"] == "downstairs/Main Bedroom"
    assert info["would_allow"] == 1
    assert info["allow"] == 0, "shadow mode must not spend closure"
    c._publish_heat_bias()
    assert c.published[svc.HEAT_BIAS_ENTITY]["state"] == "1"
    assert c.published[svc.HEAT_BIAS_ENTITY]["attributes"]["allow_spent"] == 0


def test_enabled_spends_one_closure(monkeypatch):
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController()
    c.arm()
    info = c.grant_probe()
    assert info["allow"] == 1
    assert info["gate_ok"] is True


def test_short_calls_do_not_count(monkeypatch):
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController()
    c.run_call(minutes=3)
    c.run_call(minutes=3)
    assert c._heat_bias_armed is False


def test_previous_call_peak_blocks_grant(monkeypatch):
    """Enter gate: previous call's peak >= 42F means no extra closure."""
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController()
    c.arm()
    c.run_call(peak=43.0)
    info = c.grant_probe()
    assert info["armed"] is True
    assert info["would_allow"] == 0
    assert "previous call peak" in info["reason"]


def test_mid_call_peak_revokes_and_stays_revoked(monkeypatch):
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController()
    c.arm()
    assert c.grant_probe(rise=40.0)["allow"] == 1
    # rise climbs past the hold band inside the same call -> revoked
    rev = c.grant_probe(rise=45.0)
    assert rev["would_allow"] == 0
    assert "revoked" in rev["reason"]
    # and it stays revoked for this call even when the rise falls back
    again = c.grant_probe(rise=40.0)
    assert again["would_allow"] == 0


def test_heat_pump_and_high_fire_get_nothing(monkeypatch):
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    for state in ("hp_heat_low", "hp_heat_high", "gas_high", "heat_unknown"):
        c = FakeController(state=state)
        c.arm()
        info = c.grant_probe()
        assert info["would_allow"] == 0, state


def test_warn_guard_blocks_grant(monkeypatch):
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController()
    c.arm()
    c._heat_guard_level = "warn"
    info = c.grant_probe()
    assert info["would_allow"] == 0
    assert "rise guard" in info["reason"]


def test_recipient_skips_capped_hallway_and_donor_only():
    c = FakeController()
    c.pin_window()
    scores = c._heat_bias_scores(c.t)
    keys = [s[1] for s in scores]
    assert ("downstairs", "Main Bedroom") == keys[0]
    assert ("downstairs", "Main Bathroom") not in keys  # capped at 0%
    assert ("upstairs", "Cat Room") not in keys         # donor_only
    assert ("downstairs", "Hallway") not in keys        # never competes


def test_handicap_lets_priority_room_win():
    """An empty guest room sitting slightly colder must not outrank the bedroom."""
    c = FakeController()
    saved = dict(TEMPS)
    try:
        TEMPS["sensor.guest_bedroom_1_temperature"] = 63.5  # 0.4F colder
        c.pin_window()
        scores = c._heat_bias_scores(c.t)
        # Guest Bedroom 1 is unoccupied -> 0.5F handicap, so Main Bedroom wins.
        assert scores[0][1] == ("downstairs", "Main Bedroom")
    finally:
        TEMPS.clear()
        TEMPS.update(saved)


def test_disarm_needs_two_comfortable_calls_and_min_dwell(monkeypatch):
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController()
    c.arm()
    saved = dict(TEMPS)
    try:
        for k in TEMPS:
            TEMPS[k] = 66.0  # everyone back at the mean
        c._t60_buf = {}  # let the 60-min window turn over onto the new readings
        c._heat_bias_armed_at = c.t - timedelta(minutes=30)  # inside the 3h dwell
        c.run_call()
        c.run_call()
        assert c._heat_bias_armed is True, "must not disarm before the 3h dwell"
        c._heat_bias_armed_at = c.t - timedelta(hours=3, minutes=1)
        c._heat_bias_good_calls = 0  # restart the count from the dwell expiry
        c.run_call()
        assert c._heat_bias_armed is True, "one comfortable call is not enough"
        c.run_call()
        assert c._heat_bias_armed is False
    finally:
        TEMPS.clear()
        TEMPS.update(saved)


def test_armed_expires_without_heating(monkeypatch):
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController()
    c.arm()
    c.advance(3 * 3600 + 600)
    c.pin_window()
    info = c._evaluate_heat_bias("fan", 66.0)
    assert info["armed"] is False


def test_budget_and_backpressure_agree(monkeypatch):
    """The extra closure must show up in the pass budget AND the safety net."""
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController()
    c.arm()
    c.grant_probe()
    assert c._heat_bias["allow"] == 1

    with_bias = c._cycle_budget("heating")["max_closed_cmd"]
    c._heat_bias = dict(c._heat_bias, allow=0)
    without_bias = c._cycle_budget("heating")["max_closed_cmd"]
    assert with_bias == without_bias + 1

    closed = {("upstairs", "Game Room"): 0, ("upstairs", "Guest Bedroom 2"): 0,
              ("downstairs", "Dining Room"): 0, ("downstairs", "Hallway"): 0,
              ("downstairs", "Laundry Room"): 0, ("upstairs", "Guest Bathroom"): 0,
              ("upstairs", "Cat Room"): 0, ("basement", "Basement"): 0}
    c._heat_bias = dict(c._heat_bias, allow=1)
    c._heat_guard_level = None
    biased = c._apply_backpressure_rooms(dict(closed), "heating")
    c._heat_bias = dict(c._heat_bias, allow=0)
    c._heat_guard_level = None
    plain = c._apply_backpressure_rooms(dict(closed), "heating")
    closed_biased = sum(len(svc.ZONES[k[0]]["rooms"][k[1]]["vents"])
                        for k, v in biased.items() if v == 0)
    closed_plain = sum(len(svc.ZONES[k[0]]["rooms"][k[1]]["vents"])
                       for k, v in plain.items() if v == 0)
    assert closed_biased == closed_plain + 1


def test_persistence_roundtrip(tmp_path, monkeypatch):
    """Reload: armed state, counters, recipient and T60 come back from disk."""
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController()
    c.arm()
    c.grant_probe()
    c._heat_bias_state_file = str(tmp_path / "heat_bias_state.json")
    c._heat_bias_persist_disable = False
    c._persist_heat_bias_state()

    d = FakeController()
    d._heat_bias_state_file = str(tmp_path / "heat_bias_state.json")
    d._restore_heat_bias_state()
    assert d._heat_bias_armed is True
    assert d._heat_bias_bad_calls == c._heat_bias_bad_calls
    assert d._heat_bias_recipient_key == c._heat_bias_recipient_key
    assert d._heat_bias_last_call_peak_rise == c._heat_bias_last_call_peak_rise
    assert d._t60_buf.keys() == c._t60_buf.keys()
    assert d._t60_started_at == c._t60_started_at
