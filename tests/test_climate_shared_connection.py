"""Offline tests: what the entities of one thermostat share.

- removing the climate entity must not close the shared connection;
- device and entities keep their identity when the thermostat changes address.
"""
import asyncio
import importlib
import pathlib
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_resume_automatic import modules  # noqa: F401  (fixture)


def make_entity(m, conn):
    t = m.thermostat.Thermostat("offline.invalid")
    t._conn = conn
    t.disconnect = AsyncMock(side_effect=t.disconnect)
    entry = types.SimpleNamespace(data={"host": "offline.invalid"})
    entity = m.climate.BticinoClimateEntity(t, entry)
    entity.async_write_ha_state = MagicMock()
    return t, entity


def test_removing_climate_keeps_shared_connection(modules):
    # Sensors/selects/buttons share the thermostat: removing only the climate
    # entity must not close their connection.
    conn = types.SimpleNamespace(authenticated=True, disconnect=AsyncMock())
    t, entity = make_entity(modules, conn)
    # HA's Entity base class provides a no-op hook; the stub in these tests does not.
    remove = getattr(entity, "async_will_remove_from_hass", None)
    if remove:
        asyncio.run(remove())
    t.disconnect.assert_not_called()


# --- identity: the address can change, device and entities must not ---------

def moved_entry(**extra):
    """An entry created at .10 whose thermostat now answers at .20."""
    return types.SimpleNamespace(
        unique_id="192.168.1.10", entry_id="one", title="BTicino Thermostat (192.168.1.10)",
        data={"host": "192.168.1.20", "port": 40000, "pin": "fake-test-pin"}, **extra)


def load_platform(m, monkeypatch, name, stubs):
    for module_name, attrs in stubs.items():
        module = types.ModuleType(module_name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, module.__name__, module)
    return importlib.import_module(m.climate.__package__ + "." + name)


def load_sensor(m, monkeypatch):
    const = sys.modules["homeassistant.const"]
    monkeypatch.setattr(const, "PERCENTAGE", "%", raising=False)
    monkeypatch.setattr(const, "EntityCategory",
                        types.SimpleNamespace(DIAGNOSTIC="diagnostic"), raising=False)
    return load_platform(m, monkeypatch, "sensor", {"homeassistant.components.sensor": {
        "SensorEntity": type("SensorEntity", (), {}),
        "SensorDeviceClass": types.SimpleNamespace(TEMPERATURE="temperature", HUMIDITY="humidity"),
        "SensorStateClass": types.SimpleNamespace(MEASUREMENT="measurement")}})


def test_every_entity_is_registered_under_the_entry_id_not_the_current_host(modules, monkeypatch):
    m = modules
    sensor = load_sensor(m, monkeypatch)
    button = load_platform(m, monkeypatch, "button", {"homeassistant.components.button": {
        "ButtonEntity": type("ButtonEntity", (), {})}})
    entry, t, manager = moved_entry(), MagicMock(), MagicMock()
    entities = [
        m.climate.BticinoClimateEntity(t, entry),
        m.select.BticinoFunctionSelect(t, entry), m.select.BticinoProgramSelect(manager, entry),
        sensor.BticinoTemperatureSensor(t, entry), sensor.BticinoHumiditySensor(t, entry),
        sensor.BticinoSetpointSensor(t, entry), button.BticinoRefreshProgramsButton(manager, entry)]
    assert [e._attr_unique_id for e in entities] == [
        "bticino_192.168.1.10", "bticino_192.168.1.10_function", "bticino_192.168.1.10_program",
        "bticino_192.168.1.10_temperature", "bticino_192.168.1.10_humidity",
        "bticino_192.168.1.10_setpoint", "bticino_192.168.1.10_refresh_programs"]
    for e in entities:
        assert e._attr_device_info["identifiers"] == {("bticino_thermostat", "192.168.1.10")}
    # The name shown for the device follows the address in use.
    assert entities[0]._attr_device_info["name"] == "BTicino Thermostat (192.168.1.20)"


@pytest.mark.parametrize("entry", [
    types.SimpleNamespace(data={"host": "192.168.1.10"}),
    types.SimpleNamespace(unique_id=None, data={"host": "192.168.1.10"}),
    types.SimpleNamespace(unique_id="192.168.1.10", data={"host": "192.168.1.10"})])
def test_identity_is_unchanged_for_entries_that_never_moved(modules, entry):
    entity = modules.climate.BticinoClimateEntity(MagicMock(), entry)
    assert entity._attr_unique_id == "bticino_192.168.1.10"
    assert entity._attr_device_info["identifiers"] == {("bticino_thermostat", "192.168.1.10")}


class FlowAborted(Exception):
    """Stands in for Home Assistant's AbortFlow."""


def load_flow(m, monkeypatch, entries=(), context=None):
    """Config flow on a stub base class that records what Home Assistant would do."""
    class ConfigFlow:
        def __init_subclass__(cls, domain=None, **kwargs):
            super().__init_subclass__(**kwargs)

        def _async_current_entries(self):
            return list(entries)

        def _async_abort_entries_match(self, match):
            for entry in entries:
                if all(entry.data.get(key) == value for key, value in match.items()):
                    raise FlowAborted("already_configured")

        async def async_set_unique_id(self, unique_id):
            self.unique_id = unique_id

        def async_create_entry(self, title, data):
            return {"type": "create_entry", "title": title, "data": data,
                    "unique_id": self.unique_id}

        def async_show_form(self, **kwargs):
            return {"type": "form", **kwargs}

        def async_update_reload_and_abort(self, entry, *, title, data, reason):
            entry.title, entry.data = title, data
            return {"type": "abort", "reason": reason}

    config_entries = sys.modules["homeassistant.config_entries"]
    monkeypatch.setattr(config_entries, "ConfigFlow", ConfigFlow, raising=False)
    monkeypatch.setattr(config_entries, "ConfigFlowResult", dict, raising=False)
    monkeypatch.setattr(config_entries, "SOURCE_IMPORT", "import", raising=False)
    monkeypatch.setattr(sys.modules["homeassistant.const"], "CONF_PORT", "port", raising=False)
    module = importlib.import_module(m.climate.__package__ + ".config_flow")
    module._test_connection = AsyncMock()
    flow = module.BticinoThermostatConfigFlow()
    flow.context = context or {}
    flow.hass = types.SimpleNamespace(config_entries=types.SimpleNamespace(
        async_get_entry=lambda entry_id: next(e for e in entries if e.entry_id == entry_id)))
    return module, flow


def reconfigure(m, monkeypatch, entry):
    return load_flow(m, monkeypatch, [entry], {"entry_id": entry.entry_id})


def test_reconfigure_form_starts_from_the_current_address_and_pin(modules, monkeypatch):
    module, flow = reconfigure(modules, monkeypatch, moved_entry())
    form = asyncio.run(flow.async_step_reconfigure())
    assert form["step_id"] == "reconfigure" and form["errors"] == {}
    assert form["data_schema"]({}) == {"host": "192.168.1.20", "pin": "fake-test-pin"}
    module._test_connection.assert_not_called()


@pytest.mark.parametrize("title,expected", [
    ("BTicino Thermostat (192.168.1.10)", "BTicino Thermostat (192.168.1.30)"),
    ("Soggiorno", "Soggiorno")])
def test_reconfigure_moves_the_entry_and_keeps_its_identity(modules, monkeypatch, title, expected):
    entry = types.SimpleNamespace(unique_id="192.168.1.10", entry_id="one", title=title,
                                  data={"host": "192.168.1.10", "port": 40000, "pin": "fake-test-pin"})
    module, flow = reconfigure(modules, monkeypatch, entry)
    result = asyncio.run(flow.async_step_reconfigure({"host": " 192.168.1.30 ", "pin": "fake-test-pin"}))
    assert result == {"type": "abort", "reason": "reconfigure_successful"}
    module._test_connection.assert_awaited_once_with("192.168.1.30", 40000, "fake-test-pin")
    assert entry.data == {"host": "192.168.1.30", "port": 40000, "pin": "fake-test-pin"}
    assert entry.title == expected
    assert entry.unique_id == "192.168.1.10"
    assert modules.climate.BticinoClimateEntity(MagicMock(), entry)._attr_unique_id == "bticino_192.168.1.10"


def test_reconfigure_without_changes_does_not_open_a_second_session(modules, monkeypatch):
    entry = moved_entry()
    module, flow = reconfigure(modules, monkeypatch, entry)
    result = asyncio.run(flow.async_step_reconfigure({"host": "192.168.1.20", "pin": "fake-test-pin"}))
    assert result["reason"] == "reconfigure_successful"
    module._test_connection.assert_not_called()


@pytest.mark.parametrize("failure,error", [
    ("AuthenticationError", "invalid_auth"), ("BticinoConnectionError", "cannot_connect"),
    ("OSError", "cannot_connect"), ("ValueError", "unknown")])
def test_reconfigure_keeps_the_entry_untouched_when_the_new_address_fails(modules, monkeypatch, failure, error):
    entry = moved_entry()
    module, flow = reconfigure(modules, monkeypatch, entry)
    module._test_connection.side_effect = {
        "AuthenticationError": module.AuthenticationError,
        "BticinoConnectionError": module.BticinoConnectionError,
        "OSError": OSError, "ValueError": ValueError}[failure]
    form = asyncio.run(flow.async_step_reconfigure({"host": "192.168.1.99", "pin": "other-test-pin"}))
    assert form["errors"] == {"base": error}
    # The form comes back with what was typed, the entry is as it was.
    assert form["data_schema"]({}) == {"host": "192.168.1.99", "pin": "other-test-pin"}
    assert entry.data == {"host": "192.168.1.20", "port": 40000, "pin": "fake-test-pin"}
    assert entry.title == "BTicino Thermostat (192.168.1.10)"


def test_new_thermostat_still_gets_its_address_as_id(modules, monkeypatch):
    _, flow = load_flow(modules, monkeypatch)
    result = asyncio.run(flow.async_step_manual({"host": "192.168.1.10", "pin": "fake-test-pin"}))
    assert result["type"] == "create_entry" and result["unique_id"] == "192.168.1.10"


def test_address_in_use_is_still_refused(modules, monkeypatch):
    _, flow = load_flow(modules, monkeypatch, [moved_entry()])
    with pytest.raises(FlowAborted, match="already_configured"):
        asyncio.run(flow.async_step_manual({"host": "192.168.1.20", "pin": "fake-test-pin"}))
    with pytest.raises(FlowAborted, match="already_configured"):
        asyncio.run(flow.async_step_import({"host": "192.168.1.20", "port": 40000, "pin": "fake-test-pin"}))


def test_thermostat_added_at_an_address_left_by_a_moved_entry_gets_its_own_id(modules, monkeypatch):
    # The moved entry now lives at .20 but still owns the id of .10.
    entries = [moved_entry()]
    _, flow = load_flow(modules, monkeypatch, entries)
    first = asyncio.run(flow.async_step_manual({"host": "192.168.1.10", "pin": "fake-test-pin"}))
    assert first["type"] == "create_entry" and first["unique_id"] == "192.168.1.10_2"
    entries.append(types.SimpleNamespace(unique_id="192.168.1.10_2", data={"host": "192.168.1.40"}))
    second = asyncio.run(flow.async_step_import({"host": "192.168.1.10", "port": 40000, "pin": "fake-test-pin"}))
    assert second["unique_id"] == "192.168.1.10_3"


# --- thermostats set up from the cloud keep the name they have there ---------

def bulk_flow(m, monkeypatch, gateways):
    module, flow = load_flow(m, monkeypatch)
    flow.hass.async_create_task = MagicMock()
    flow.hass.config_entries.flow = types.SimpleNamespace(
        async_init=MagicMock(side_effect=lambda domain, context, data: data))
    flow._cloud_results = [
        (module.PlantInfo(plant_id="P1", plant_name=plant, description=description,
                          psw_open="fake-test-pin"), host)
        for plant, description, host in gateways]
    return module, flow


def test_cloud_setup_names_every_entry_after_its_thermostat(modules, monkeypatch):
    _, flow = bulk_flow(modules, monkeypatch, [("Casa", "Sala", "192.168.1.10"),
                                              ("Casa", " Cucina ", "192.168.1.11")])
    first = asyncio.run(flow._async_create_bulk_entries())
    assert first["title"] == "Sala" and first["data"]["name"] == "Sala"
    assert first["unique_id"] == "192.168.1.10"  # identity is still the address
    (handed_over,) = [call.args[0] for call in flow.hass.async_create_task.call_args_list]
    assert handed_over == {"host": "192.168.1.11", "port": 40000,
                           "pin": "fake-test-pin", "name": "Cucina"}
    _, importer = load_flow(modules, monkeypatch)
    second = asyncio.run(importer.async_step_import(handed_over))
    assert second["title"] == "Cucina" and second["data"] == handed_over


@pytest.mark.parametrize("plant,description,title,stored", [
    ("Casa", "", "Casa", "Casa"),                              # gateway without a description
    ("", "", "BTicino Thermostat (192.168.1.10)", None),       # nothing usable from the cloud
])
def test_cloud_setup_falls_back_when_the_gateway_has_no_name(modules, monkeypatch, plant, description, title, stored):
    _, flow = bulk_flow(modules, monkeypatch, [(plant, description, "192.168.1.10")])
    result = asyncio.run(flow._async_create_bulk_entries())
    assert result["title"] == title and result["data"].get("name") == stored


def test_import_and_manual_setup_without_a_name_keep_the_address_in_the_title(modules, monkeypatch):
    _, flow = load_flow(modules, monkeypatch)
    plain = {"host": "192.168.1.10", "port": 40000, "pin": "fake-test-pin"}
    assert asyncio.run(flow.async_step_import(dict(plain)))["title"] == "BTicino Thermostat (192.168.1.10)"
    _, flow = load_flow(modules, monkeypatch)
    manual = asyncio.run(flow.async_step_manual({"host": "192.168.1.10", "pin": "fake-test-pin"}))
    assert manual["title"] == "BTicino Thermostat (192.168.1.10)" and "name" not in manual["data"]


@pytest.mark.parametrize("data,expected", [
    ({"host": "192.168.1.10", "name": "Sala"}, "Sala"),
    ({"host": "192.168.1.10"}, "BTicino Thermostat (192.168.1.10)"),
])
def test_device_is_named_after_the_thermostat_when_the_name_is_known(modules, data, expected):
    thermostat = modules.thermostat.Thermostat("offline.invalid")
    entry = types.SimpleNamespace(unique_id="192.168.1.10", data=data)
    entity = modules.climate.BticinoClimateEntity(thermostat, entry)
    assert entity._attr_device_info["name"] == expected
    assert entity._attr_device_info["identifiers"] == {("bticino_thermostat", "192.168.1.10")}


def test_reconfigure_keeps_the_name_of_a_thermostat_set_up_from_the_cloud(modules, monkeypatch):
    entry = types.SimpleNamespace(
        unique_id="192.168.1.10", entry_id="one", title="Sala",
        data={"host": "192.168.1.10", "port": 40000, "pin": "fake-test-pin", "name": "Sala"})
    _, flow = reconfigure(modules, monkeypatch, entry)
    asyncio.run(flow.async_step_reconfigure({"host": "192.168.1.20", "pin": "fake-test-pin"}))
    assert entry.title == "Sala" and entry.data["name"] == "Sala" and entry.data["host"] == "192.168.1.20"


# --- diagnostic sensors: which thermostat is this device? --------------------

def added_sensors(m, monkeypatch, entry):
    sensor = load_sensor(m, monkeypatch)
    hass = types.SimpleNamespace(data={"bticino_thermostat": {"one": {"thermostat": MagicMock()}}})
    added = []
    asyncio.run(sensor.async_setup_entry(hass, entry, added.extend))
    return {e._attr_unique_id: e for e in added if hasattr(e, "_attr_native_value")}


def test_thermostat_set_up_from_the_cloud_shows_its_name_and_address(modules, monkeypatch):
    entry = moved_entry()
    entry.data["name"] = "Sala"
    info = added_sensors(modules, monkeypatch, entry)
    assert {key: e._attr_native_value for key, e in info.items()} == {
        "bticino_192.168.1.10_ip_address": "192.168.1.20",   # the configured address
        "bticino_192.168.1.10_bticino_name": "Sala"}
    for e in info.values():
        assert e._attr_entity_category == "diagnostic"
        assert e._attr_device_info["identifiers"] == {("bticino_thermostat", "192.168.1.10")}
        assert not hasattr(e, "_attr_state_class")  # text, not a measurement
        assert not isinstance(type(e).__dict__.get("available"), property)  # shown while offline too
    assert {e._attr_translation_key for e in info.values()} == {"ip_address", "bticino_name"}


def test_thermostat_without_a_known_name_only_shows_its_address(modules, monkeypatch):
    info = added_sensors(modules, monkeypatch, moved_entry())
    assert list(info) == ["bticino_192.168.1.10_ip_address"]


@pytest.mark.parametrize("name", ["strings.json", "translations/en.json", "translations/it.json"])
def test_diagnostic_sensors_have_a_translated_name(name):
    import json
    texts = json.loads((pathlib.Path(__file__).resolve().parent.parent / name).read_text(encoding="utf-8"))
    for key in ("ip_address", "bticino_name",
                "heating_regulation_band", "cooling_regulation_band"):
        assert texts["entity"]["sensor"][key]["name"]


# --- regulation bands (hysteresis), read only ---------------------------------

def band_configuration(heating="0.5", cooling="1,0", temperature_format="CELSIUS"):
    return ("<configuration><network><wlan><password>SECRET_WIFI_PASSWORD</password></wlan></network>"
            f"<temperature_format>{temperature_format}</temperature_format><heating_and_cooling>"
            f"<heating_regulation_band>{heating}</heating_regulation_band>"
            f"<cooling_regulation_band>{cooling}</cooling_regulation_band>"
            "</heating_and_cooling></configuration>")


def band_thermostat(m, content=None, connected=True, error=None):
    reply = types.SimpleNamespace(action_id="device_file", file_data=content or band_configuration())
    t = m.thermostat.Thermostat("offline.invalid")
    t._conn = types.SimpleNamespace(
        authenticated=connected, send_command=AsyncMock(return_value=reply, side_effect=error))
    return t


def test_regulation_bands_are_the_only_thing_read_from_the_configuration(modules):
    result = asyncio.run(band_thermostat(modules).read_regulation_bands())
    assert result == {"temperature_format": "CELSIUS", "heating": 0.5, "cooling": 1.0}
    sent = band_thermostat(modules)
    asyncio.run(sent.read_regulation_bands())
    request = sent._conn.send_command.call_args.args[0]
    assert 'TYPE="GET"' in request and 'TYPE="SET"' not in request  # nothing is written


@pytest.mark.parametrize("heating", ["", "abc", "nan"])
def test_a_missing_or_unreadable_band_is_unknown_not_an_error(modules, heating):
    content = band_configuration(heating=heating)
    assert asyncio.run(band_thermostat(modules, content).read_regulation_bands())["heating"] is None
    without = "<configuration><temperature_format>CELSIUS</temperature_format></configuration>"
    assert asyncio.run(band_thermostat(modules, without).read_regulation_bands()) == {
        "temperature_format": "CELSIUS", "heating": None, "cooling": None}


def band_sensors(m, monkeypatch, thermostat):
    sensor = load_sensor(m, monkeypatch)
    monkeypatch.setattr(sys.modules["homeassistant.const"].UnitOfTemperature, "FAHRENHEIT", "F", raising=False)
    bands = sensor.RegulationBands(thermostat)
    entities = [sensor.BticinoRegulationBandSensor(thermostat, moved_entry(), bands, function)
                for function in ("heating", "cooling")]
    for entity in entities:
        entity.async_write_ha_state = MagicMock()
    return entities


def test_both_band_sensors_share_one_read_of_the_configuration(modules, monkeypatch):
    t = band_thermostat(modules)
    heating, cooling = band_sensors(modules, monkeypatch, t)

    async def refresh_both():
        await asyncio.gather(heating._async_refresh(), cooling._async_refresh())

    asyncio.run(refresh_both())
    assert (heating.native_value, cooling.native_value) == (0.5, 1.0)
    assert heating.native_unit_of_measurement == "C"
    assert t._conn.send_command.await_count == 1
    assert [e._attr_unique_id for e in (heating, cooling)] == [
        "bticino_192.168.1.10_heating_regulation_band", "bticino_192.168.1.10_cooling_regulation_band"]
    assert heating._attr_entity_category == "diagnostic"
    heating.async_write_ha_state.assert_called()
    cooling.async_write_ha_state.assert_called()


def test_band_follows_the_thermostat_temperature_format(modules, monkeypatch):
    t = band_thermostat(modules, band_configuration(temperature_format="FAHRENHEIT"))
    heating, _ = band_sensors(modules, monkeypatch, t)
    asyncio.run(heating._async_refresh())
    assert heating.native_unit_of_measurement == "F"


@pytest.mark.parametrize("connected,error", [(False, None), (True, RuntimeError("no reply"))])
def test_band_stays_unknown_and_is_read_again_later_when_the_read_fails(modules, monkeypatch, connected, error):
    t = band_thermostat(modules, connected=connected, error=error)
    heating, _ = band_sensors(modules, monkeypatch, t)
    asyncio.run(heating._async_refresh())
    assert heating.native_value is None
    t._conn = band_thermostat(modules)._conn  # the thermostat answers now
    asyncio.run(heating._async_refresh())
    assert heating.native_value == 0.5

