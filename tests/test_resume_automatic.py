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


CHALLENGE = (
    '<OWNMsg Profile="V3" Version="Official"><Payload><Service TYPE="SET"/>'
    '<SeqID ID="8996ADCB-C71A-49C4-B442-67FAB7F5E21B" Progress="0"/><Address/>'
    '<ActionID>RandomStringHMAC</ActionID><ParamList>'
    f'<Params Random="{"01" * 64}"/></ParamList></Payload></OWNMsg>').encode()
NACK = (
    '<OWNMsg Profile="V3" Version="Official"><Payload><Service TYPE="RSP"/>'
    '<SeqID ID="8996ADCB-C71A-49C4-B442-67FAB7F5E21B" Progress="1"/><Address/>'
    '<ActionID>NackMsg</ActionID><ParamList/></Payload></OWNMsg>').encode()
CLOSED = b""


class HandshakePeer:
    """Fake thermostat stream for the login handshake; no socket involved."""

    def __init__(self, greeting=b"*#*1##", challenge=CHALLENGE, after_digest=CLOSED):
        self.incoming = asyncio.Queue()
        self.incoming.put_nowait(greeting)
        self.challenge, self.after_digest = challenge, after_digest
        self.sent = []

    async def read(self, _size):
        return await self.incoming.get()

    def write(self, raw):
        text = raw.decode()
        self.sent.append(text)
        if "OWNSetProtocol" in text:
            self.incoming.put_nowait(self.challenge)
        elif "ClientHandshakeHMAC" in text:
            self.incoming.put_nowait(self.after_digest)

    async def drain(self):
        pass

    def is_closing(self):
        return False


def authenticate(m, peer):
    conn = m.connection.XOpenConnection("offline.invalid", password="0")
    conn._reader = conn._writer = peer
    conn._buffer = ""
    asyncio.run(conn._authenticate())


@pytest.mark.parametrize("after_digest", [CLOSED, NACK], ids=["closed", "nack"])
def test_refused_pin_is_an_authentication_failure(modules, after_digest):
    # Seen on a Smarther X8000: with another thermostat's PIN it closes the
    # connection right after the client digest instead of answering NackMsg.
    peer = HandshakePeer(after_digest=after_digest)
    with pytest.raises(modules.connection.AuthenticationError):
        authenticate(modules, peer)
    assert any("ClientHandshakeHMAC" in text for text in peer.sent)


@pytest.mark.parametrize("peer_kwargs", [{"greeting": CLOSED}, {"challenge": CLOSED}],
                         ids=["before-greeting", "before-challenge"])
def test_connection_closed_before_the_digest_is_not_blamed_on_the_pin(modules, peer_kwargs):
    # Closed before any PIN-derived data was sent: e.g. the thermostat's only
    # local session is taken. The PIN cannot be the cause.
    with pytest.raises(modules.connection.ConnectionError) as raised:
        authenticate(modules, HandshakePeer(**peer_kwargs))
    assert not isinstance(raised.value, modules.connection.AuthenticationError)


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


def test_function_switch_keeps_boost_duration(modules):
    m = modules
    t = setup_thermostat(m, boost_state(90))
    t.set_mode = AsyncMock(return_value=True)
    select = m.select.BticinoFunctionSelect(t, types.SimpleNamespace(data={"host": "x"}))
    select.async_write_ha_state = MagicMock()
    asyncio.run(select.async_select_option("cooling"))
    assert t.set_mode.call_args.kwargs["boost_minutes"] == 90
    assert t.set_mode.call_args.kwargs["function"] == "COOLING"
