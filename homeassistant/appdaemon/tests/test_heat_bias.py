"""Offline unit tests for the heating bias (coldest-room airflow concentration).

Stubs appdaemon.plugins.hass.hassapi so smart_vent_controller imports without
AppDaemon installed, then subclasses the controller with a fake HA state map.

The bias spends EXTRA damper closure on an armed heat call so the coldest room
gets a bigger share of the supply air. These tests pin the three things that
matter: it stays inert unless armed and guarded, it names the right room, and
the extra closure shows up in BOTH the cycle budget and the heating
backpressure clamp (a budget the passes spend but the safety net does not know
about would be the whole bug).

Note on sequencing: arming is counted at CALL ENDS (heating -> fan), so a test
that wants the in-call allowance must arm first and then evaluate a "heating"
cycle, which is also the order the controller sees them in production.
"""
import os
import sys
import types
from datetime import datetime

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

NOW = datetime(2026, 12, 15, 20, 0, 0)

# Main Bedroom is the room that is behind (2.1F under a 66F heat setpoint);
# Main Bathroom is colder still but its vent is hard-capped at 0%, and Cat Room
# is donor_only but warm.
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
    """Controller with a frozen clock, a scriptable rise, and no HA."""

    def __init__(self, state="gas_low", rise=40.0, supply=104.0):
        self._state = state
        self._rise = rise
        self._supply = supply
        self._t60_buf = {}
        self._heat_bias_bad_calls = 0
        self._heat_bias_armed = False
        self._heat_bias_prev_action = None
        self._heat_bias = {}
        self._room_need = {}
        self._heat_guard_level = None
        self._bp_clamped = False
        self._manual_holds = {}
        self.published = {}
        self.logs = []

    # --- HA shims -------------------------------------------------------------
    def log(self, msg, *a, **k):
        self.logs.append(msg)

    def datetime(self, aware=False):
        return NOW

    def get_state(self, entity, attribute=None):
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
    def seed_window(self):
        """One sample per room, so T60 has something to average."""
        self._update_room_t60()

    def finish_call(self, heat=66.0):
        """Drive one completed heat call, evaluated at its end (heating->fan)."""
        self._evaluate_heat_bias("heating", heat)
        return self._evaluate_heat_bias("fan", heat)

    def arm(self):
        """Two completed calls behind -> armed."""
        self.seed_window()
        self.finish_call()
        self.finish_call()
        assert self._heat_bias_armed is True


def test_shadow_is_inert_but_reports_would_allow(monkeypatch):
    """Flag off: no closure is spent, but the decision is visible."""
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", False)
    c = FakeController()
    c.seed_window()
    first = c.finish_call()
    assert first["armed"] is False, "one call must not arm it"
    c.finish_call()
    assert c._heat_bias_armed is True, "two calls behind must arm it"
    info = c._evaluate_heat_bias("heating", 66.0)
    assert info["would_allow"] == 1
    assert info["allow"] == 0, "shadow mode must not spend closure"
    c._publish_heat_bias()
    # The published STATE is what the bias would spend (so the recorder keeps
    # a shadow history); the amount actually spent is the allow_spent attr.
    assert c.published[svc.HEAT_BIAS_ENTITY]["state"] == "1"
    attrs = c.published[svc.HEAT_BIAS_ENTITY]["attributes"]
    assert attrs["would_allow"] == 1
    assert attrs["allow_spent"] == 0, "shadow mode must not spend closure"


def test_enabled_spends_one_closure(monkeypatch):
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController()
    c.arm()
    info = c._evaluate_heat_bias("heating", 66.0)
    assert info["allow"] == 1
    assert info["recipient"] == "downstairs/Main Bedroom"
    assert info["rise"] == 40.0


def test_invalid_rise_blocks_closure(monkeypatch):
    """No live rise sample = no permission, and NOT 'assume it is fine'."""
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController(rise=None)
    c.arm()
    info = c._evaluate_heat_bias("heating", 66.0)
    assert info["would_allow"] == 0
    assert "guard invalid" in info["reason"]


def test_rise_headroom_is_respected(monkeypatch):
    """Within 3F of the 45F warn band the bias stops adding closure."""
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    for rise, expected in ((39.5, 1), (42.0, 0), (43.0, 0), (45.0, 0)):
        c = FakeController(rise=rise)
        c.arm()
        info = c._evaluate_heat_bias("heating", 66.0)
        assert info["would_allow"] == expected, f"rise {rise}: {info['reason']}"


def test_heat_pump_and_high_fire_get_nothing(monkeypatch):
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    for state in ("hp_heat_low", "hp_heat_high", "gas_high", "heat_unknown"):
        c = FakeController(state=state)
        c.arm()
        info = c._evaluate_heat_bias("heating", 66.0)
        assert info["would_allow"] == 0, state


def test_recipient_skips_capped_and_donor_only_rooms(monkeypatch):
    """Main Bathroom (max_vent_pct 0) and Cat Room (donor_only) never win."""
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController()
    c.seed_window()
    info = c._evaluate_heat_bias("heating", 66.0)
    assert info["recipient"] == "downstairs/Main Bedroom"
    assert info["gap"] == 2.1


def test_recovery_disarms(monkeypatch):
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController()
    c.arm()
    # The whole house recovers to within 1.0F of target (if only the bedroom
    # moved, the bias would simply name the next-coldest room instead).
    c._t60_buf = {key: [(NOW, 65.5)] for key in c._t60_buf}
    info = c.finish_call()
    assert info["armed"] is False
    assert c._evaluate_heat_bias("heating", 66.0)["would_allow"] == 0


def test_budget_and_backpressure_agree(monkeypatch):
    """The extra closure must show up in the pass budget AND the safety net."""
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController()
    c.arm()
    c._evaluate_heat_bias("heating", 66.0)
    assert c._heat_bias["allow"] == 1

    with_bias = c._cycle_budget("heating")["max_closed_cmd"]
    c._heat_bias = dict(c._heat_bias, allow=0)
    without_bias = c._cycle_budget("heating")["max_closed_cmd"]
    assert with_bias == without_bias + 1

    # Backpressure: a vector that closes 9+ vents is over the cap, so rooms are
    # reopened until the count fits. The bias buys one more vent of closure.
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


def test_warn_guard_drops_the_allowance(monkeypatch):
    """A latched warn-level rise cancels the extra closure for the call."""
    monkeypatch.setattr(svc, "HEAT_BIAS_ENABLED", True)
    c = FakeController(rise=46.0)
    c.arm()
    c._evaluate_heat_bias("heating", 66.0)
    c._apply_backpressure_rooms({("downstairs", "Main Bedroom"): 100,
                                 ("upstairs", "Game Room"): 0}, "heating")
    assert c._heat_guard_level == "warn"
    # ...and the warn path ignores the allowance even if one was granted.
    c._heat_bias = dict(c._heat_bias, allow=1)
    c._apply_backpressure_rooms({("downstairs", "Main Bedroom"): 100}, "heating")
    assert c._heat_guard_level == "warn"
