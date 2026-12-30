"""Offline regressions: fake transport and minimal HA interface stubs.

No sockets, thermostat credentials, cloud calls, or Home Assistant install.
Run from outside the integration directory to avoid shadowing stdlib select.
"""
import asyncio
import importlib
import pathlib
import socket
import sys
import types
from enum import IntFlag, StrEnum
from unittest.mock import AsyncMock, MagicMock

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PACKAGE = "x8000_offline_test"


@pytest.fixture
def modules(monkeypatch):
    # Windows creates a loopback socketpair when constructing its event loop.
    # Construct it before blocking connections; commands still use only mocks.
    runner = asyncio.Runner()
    runner.__enter__()
    monkeypatch.setattr(asyncio, "run", runner.run)
    def no_network(*args, **kwargs):
        raise AssertionError("Network access is forbidden in offline tests")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(asyncio, "open_connection", no_network)
    pkg = types.ModuleType(PACKAGE)
    pkg.__path__ = [str(ROOT)]
    monkeypatch.setitem(sys.modules, PACKAGE, pkg)

    class Modes(StrEnum):
        OFF = "off"
        AUTO = "auto"
        HEAT = "heat"
        COOL = "cool"

    class Features(IntFlag):
        TARGET_TEMPERATURE = 1
        PRESET_MODE = 2

    class HAError(Exception):
        pass

    class ConfigEntryNotReady(HAError):
        pass

    platform = types.SimpleNamespace(async_register_entity_service=MagicMock())

    interfaces = {
        "homeassistant": {}, "homeassistant.components": {},
        "homeassistant.components.climate": {
            "ClimateEntity": type("ClimateEntity", (), {}),
            "ClimateEntityFeature": Features, "HVACMode": Modes,
            "HVACAction": types.SimpleNamespace(OFF="off", HEATING="heating",
                                                COOLING="cooling", IDLE="idle")},
        "homeassistant.components.climate.const": {"PRESET_NONE": "none"},
        "homeassistant.components.select": {"SelectEntity": type("SelectEntity", (), {})},
        "homeassistant.config_entries": {"ConfigEntry": object},
        "homeassistant.const": {"ATTR_TEMPERATURE": "temperature", "CONF_HOST": "host",
                                "UnitOfTemperature": types.SimpleNamespace(CELSIUS="C")},
        "homeassistant.core": {"HomeAssistant": object, "callback": lambda fn: fn,
                               "SupportsResponse": types.SimpleNamespace(ONLY="only")},
        "homeassistant.exceptions": {"HomeAssistantError": HAError,
                                     "ConfigEntryNotReady": ConfigEntryNotReady},
        "homeassistant.helpers": {},
        "homeassistant.helpers.entity_platform": {"AddEntitiesCallback": object,
                                                  "async_get_current_platform": lambda: platform},
    }
    for name, attrs in interfaces.items():
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, mod)
    result = types.SimpleNamespace(
        thermostat=importlib.import_module(PACKAGE + ".bticino.thermostat"),
        protocol=importlib.import_module(PACKAGE + ".bticino.protocol"),
        models=importlib.import_module(PACKAGE + ".bticino.models"),
        climate=importlib.import_module(PACKAGE + ".climate"),
        select=importlib.import_module(PACKAGE + ".select"),
        connection=importlib.import_module(PACKAGE + ".bticino.connection"),
        programs=importlib.import_module(PACKAGE + ".bticino.programs"),
        platform=platform,
        HAError=HAError, Modes=Modes)
    yield result
    runner.close()
    for name in list(sys.modules):
        if name.startswith(PACKAGE + "."):
            del sys.modules[name]


def setup_thermostat(m, state, replies=()):
    t = m.thermostat.Thermostat("offline.invalid")
    t._conn = types.SimpleNamespace(authenticated=True,
                                    send_command=AsyncMock(side_effect=list(replies)))
    t._update_status(state)
    return t


def response(m, action="AckMsg", **params):
    return m.models.ParsedMessage(service_type="RSP", action_id=action, params=params)


@pytest.mark.parametrize("override", ["MANUAL", "OFF", "PROTECTION", "BOOST"])
@pytest.mark.parametrize("function", ["HEATING", "COOLING"])
def test_resume_confirmed_schedule_after_override(modules, override, function):
    m = modules
    t = setup_thermostat(m, dict(mode="AUTOMATIC", function=function, program_number="3"))
    # A push update with a placeholder must not replace the automatic schedule.
    t._handle_event(m.models.ParsedMessage(
        service_type="EVT", action_id="device_state",
        params=dict(mode=override, function=function, program_number="0")))
    t._conn.send_command.side_effect = [
        response(m, "device_state", mode=override, function=function, program_number="0"),
        response(m)]
    assert asyncio.run(t.set_mode("AUTOMATIC", function=function)) is True
    messages = [m.protocol.parse_message(c.args[0]) for c in t._conn.send_command.call_args_list]
    assert messages[0].service_type == "GET"
    assert messages[1].service_type == "SET"
    assert messages[1].params == dict(temperature_format="CELSIUS", function=function,
        mode="AUTOMATIC", program_number="3", use_date_and_time_validity="FALSE",
        end_date_and_time_validity="", init_date_and_time_validity="")
    # ACK does not prove that a device applied a change. No optimistic mode update.
    assert t.status.mode == override


@pytest.mark.parametrize("number", [None, "0", "invalid"])
def test_unknown_program_never_sends_set(modules, number):
    m = modules
    params = dict(mode="PROTECTION", function="HEATING", program_number=number)
    t = setup_thermostat(m, params, [response(m, "device_state", **params)])
    with pytest.raises(RuntimeError, match="No confirmed automatic program"):
        asyncio.run(t.set_mode("AUTOMATIC"))
    assert t._conn.send_command.call_count == 1


def test_manual_program_number_is_not_proof_of_previous_schedule(modules):
    m = modules
    params = dict(mode="MANUAL", function="HEATING", program_number="9")
    t = setup_thermostat(m, params, [response(m, "device_state", **params)])
    with pytest.raises(RuntimeError, match="No confirmed automatic program"):
        asyncio.run(t.set_mode("AUTOMATIC"))
    assert t._conn.send_command.call_count == 1


def test_new_program_selected_in_app_replaces_cached_number(modules):
    m = modules
    t = setup_thermostat(m, dict(mode="AUTOMATIC", function="HEATING", program_number="2"),
        [response(m, "device_state", mode="AUTOMATIC", function="HEATING", program_number="7"),
         response(m)])
    asyncio.run(t.set_mode("AUTOMATIC"))
    sent = m.protocol.parse_message(t._conn.send_command.call_args.args[0])
    assert sent.params["program_number"] == "7"


def test_heating_schedule_not_reused_for_cooling(modules):
    m = modules
    t = setup_thermostat(m, dict(mode="AUTOMATIC", function="HEATING", program_number="2"),
        [response(m, "device_state", mode="PROTECTION", function="COOLING")])
    with pytest.raises(RuntimeError, match="No confirmed automatic program for COOLING"):
        asyncio.run(t.set_mode("AUTOMATIC", function="COOLING"))
    assert t._conn.send_command.call_count == 1


@pytest.mark.parametrize("action", ["NackMsg", "AckMsg", "unexpected"])
def test_only_ack_means_accepted(modules, action):
    m = modules
    t = setup_thermostat(m, {}, [response(m, action)])
    assert asyncio.run(t.set_mode("MANUAL", setpoint=20)) is (action == "AckMsg")


def test_failed_get_never_sends_automatic_set(modules):
    m = modules
    t = setup_thermostat(m, dict(mode="AUTOMATIC", function="HEATING", program_number="2"),
                        [response(m, "NackMsg")])
    with pytest.raises(RuntimeError, match="did not return device_state"):
        asyncio.run(t.set_mode("AUTOMATIC"))
    assert t._conn.send_command.call_count == 1


def test_explicit_program_remains_supported(modules):
    m = modules
    t = setup_thermostat(m, {}, [response(m)])
    assert asyncio.run(t.set_mode("AUTOMATIC", program_number=4))
    assert t._conn.send_command.call_count == 1
    assert m.protocol.parse_message(t._conn.send_command.call_args.args[0]).params["program_number"] == "4"


def entity(m, accepted=True):
    t = types.SimpleNamespace(
        status=m.models.ThermostatStatus(function="COOLING", mode="PROTECTION"),
        set_mode=AsyncMock(return_value=accepted))
    entry = types.SimpleNamespace(data={"host": "offline.invalid"})
    return m.climate.BticinoClimateEntity(t, entry), t


@pytest.mark.parametrize("command", ["off", "protection", "auto", "none", "heat", "temperature", "boost"])
def test_climate_preserves_function_and_surfaces_rejection(modules, command):
    m = modules
    e, t = entity(m, accepted=False)
    if command in ("off", "auto", "heat"):
        call = e.async_set_hvac_mode(m.Modes(command))
    elif command == "temperature":
        call = e.async_set_temperature(temperature=20)
    else:
        call = e.async_set_preset_mode("boost_30" if command == "boost" else command)
    with pytest.raises(m.HAError, match="did not acknowledge"):
        asyncio.run(call)
    assert t.set_mode.call_args.kwargs["function"] == "COOLING"
    assert t.status.mode == "PROTECTION"


@pytest.mark.parametrize("function,mode,expected", [
    ("HEATING", "MANUAL", "heat"), ("HEATING", "BOOST", "heat"), (None, "MANUAL", "heat"),
    ("COOLING", "MANUAL", "cool"), ("COOLING", "BOOST", "cool"),
    ("COOLING", "AUTOMATIC", "auto"), ("COOLING", "OFF", "off"), ("COOLING", "PROTECTION", "off")])
def test_manual_control_is_reported_as_heat_or_cool_by_function(modules, function, mode, expected):
    m = modules
    e, t = entity(m)
    t.status.function, t.status.mode = function, mode
    assert e.hvac_mode == m.Modes(expected)


@pytest.mark.parametrize("function,manual", [("HEATING", "heat"), (None, "heat"), ("COOLING", "cool")])
def test_offered_modes_follow_the_current_function(modules, function, manual):
    m = modules
    e, t = entity(m)
    t.status.function = function
    assert e.hvac_modes == [m.Modes.OFF, m.Modes.AUTO, m.Modes(manual)]


@pytest.mark.parametrize("function", ["HEATING", "COOLING"])
@pytest.mark.parametrize("requested", ["heat", "cool"])
def test_heat_and_cool_both_mean_manual_and_never_change_function(modules, function, requested):
    m = modules
    e, t = entity(m)
    t.status.function, t.status.setpoint = function, 21.5
    asyncio.run(e.async_set_hvac_mode(m.Modes(requested)))
    t.set_mode.assert_awaited_once_with(mode="MANUAL", function=function)


def test_missing_schedule_error_is_visible_in_ha(modules):
    m = modules
    e, t = entity(m)
    t.set_mode.side_effect = RuntimeError("No confirmed automatic program")
    with pytest.raises(m.HAError, match="No confirmed automatic program"):
        asyncio.run(e.async_set_hvac_mode(m.Modes.AUTO))


def test_function_select_surfaces_rejection(modules):
    m = modules
    e, t = entity(m, accepted=False)
    select = m.select.BticinoFunctionSelect(t, e._entry)
    with pytest.raises(m.HAError, match="did not acknowledge"):
        asyncio.run(select.async_select_option("heating"))


def test_diagnostic_attributes(modules):
    e, t = entity(modules)
    t.status.program_number = 3
    t.status.use_date_and_time_validity = "FALSE"
    assert e.extra_state_attributes["program_number"] == 3
    assert e.extra_state_attributes["use_date_and_time_validity"] == "FALSE"


def boost_state(minutes, function="HEATING"):
    """device_state report for an active boost: no boostTime is echoed back."""
    return dict(mode="BOOST", function=function, use_date_and_time_validity="TRUE",
                init_date_and_time_validity="2026-12-18T10:00:00",
                end_date_and_time_validity=(
                    f"2026-12-18T{10 + minutes // 60:02}:{minutes % 60:02}:00"))


@pytest.mark.parametrize("minutes,preset", [(30, "boost_30"), (60, "boost_60"),
                                            (90, "boost_90")])
def test_boost_preset_follows_device_timer(modules, minutes, preset):
    m = modules
    t = setup_thermostat(m, boost_state(minutes))
    e = m.climate.BticinoClimateEntity(t, types.SimpleNamespace(data={"host": "x"}))
    assert e.preset_mode == preset


@pytest.mark.parametrize("raw,preset", [("60", "boost_60"), ("90.0", "boost_90"),
                                        ("garbage", "boost_30")])
def test_boost_preset_prefers_reported_boost_time(modules, raw, preset):
    m = modules
    t = setup_thermostat(m, dict(mode="BOOST", function="HEATING", boostTime=raw))
    e = m.climate.BticinoClimateEntity(t, types.SimpleNamespace(data={"host": "x"}))
    assert e.preset_mode == preset


PRESETS = {"temperature_format": "CELSIUS",
           "heating": {"DAY": 18.0, "NIGHT": 16.0, "AWAY": 14.0, "PROTECTION": 11.0},
           "cooling": {"DAY": 24.0, "NIGHT": 26.0, "AWAY": 28.0, "PROTECTION": 35.0}}


def manual_setpoint(m, state, function, presets=PRESETS):
    """Send MANUAL without a setpoint; return the one that reached the device."""
    t = setup_thermostat(m, state, [response(m, "device_state", **state), response(m)])
    t.read_temperature_presets = AsyncMock(
        side_effect=presets if isinstance(presets, Exception) else None, return_value=presets)
    assert asyncio.run(t.set_mode("MANUAL", function=function)) is True
    sent = m.protocol.parse_message(t._conn.send_command.call_args.args[0])
    assert sent.params["mode"] == "MANUAL" and sent.params["function"] == function
    return float(sent.params["setpoint"])


@pytest.mark.parametrize("mode", ["OFF", "PROTECTION"])
@pytest.mark.parametrize("function,protection,day", [("HEATING", "11.0", 18.0), ("COOLING", "35.0", 24.0)])
def test_manual_from_off_starts_at_the_day_temperature(modules, mode, function, protection, day):
    # An X8000 answers MANUAL at the protection temperature by going to PROTECTION.
    state = dict(mode=mode, function=function, setpoint=protection)
    assert manual_setpoint(modules, state, function) == day


@pytest.mark.parametrize("mode", ["AUTOMATIC", "MANUAL", "BOOST"])
def test_manual_keeps_a_setpoint_that_is_in_use(modules, mode):
    state = dict(mode=mode, function="HEATING", setpoint="20.5")
    assert manual_setpoint(modules, state, "HEATING") == 20.5
    assert manual_setpoint(modules, state, "HEATING", RuntimeError("no reply")) == 20.5


def test_manual_during_a_protection_slot_starts_at_the_day_temperature(modules):
    state = dict(mode="AUTOMATIC", function="HEATING", setpoint="11.0")
    assert manual_setpoint(modules, state, "HEATING") == 18.0


@pytest.mark.parametrize("current,new,day", [("HEATING", "COOLING", 24.0), ("COOLING", "HEATING", 18.0)])
def test_switching_function_in_manual_does_not_carry_the_temperature_over(modules, current, new, day):
    state = dict(mode="MANUAL", function=current, setpoint="19.0")
    assert manual_setpoint(modules, state, new) == day


def test_day_temperature_is_converted_for_a_fahrenheit_thermostat(modules):
    presets = {"temperature_format": "FAHRENHEIT",
               "heating": {"DAY": 68.0, "NIGHT": 60.0, "AWAY": 57.0, "PROTECTION": 45.0}}
    state = dict(mode="OFF", function="HEATING", setpoint="7.2")
    assert manual_setpoint(modules, state, "HEATING", presets) == 20.0


@pytest.mark.parametrize("error", [RuntimeError("no reply"), ValueError("bad file")])
def test_manual_from_off_is_not_sent_without_a_temperature(modules, error):
    m = modules
    state = dict(mode="OFF", function="HEATING", setpoint="11.0")
    t = setup_thermostat(m, state, [response(m, "device_state", **state)])
    t.read_temperature_presets = AsyncMock(side_effect=error)
    with pytest.raises(RuntimeError, match="Set a temperature"):
        asyncio.run(t.set_mode("MANUAL"))
    assert t._conn.send_command.call_count == 1  # only the status was read


def test_entities_leave_the_manual_temperature_to_the_thermostat(modules):
    m = modules
    e, t = entity(m)
    asyncio.run(e.async_set_hvac_mode(m.Modes.HEAT))
    assert t.set_mode.call_args.kwargs == dict(mode="MANUAL", function="COOLING")
    t.status.mode = "MANUAL"
    asyncio.run(m.select.BticinoFunctionSelect(t, e._entry).async_select_option("heating"))
    assert t.set_mode.call_args.kwargs == dict(mode="MANUAL", function="HEATING")


def test_function_switch_keeps_boost_duration(modules):
    m = modules
    t = setup_thermostat(m, boost_state(90))
    t.set_mode = AsyncMock(return_value=True)
    select = m.select.BticinoFunctionSelect(t, types.SimpleNamespace(data={"host": "x"}))
    select.async_write_ha_state = MagicMock()
    asyncio.run(select.async_select_option("cooling"))
    assert t.set_mode.call_args.kwargs["boost_minutes"] == 90
    assert t.set_mode.call_args.kwargs["function"] == "COOLING"
