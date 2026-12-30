"""Offline tests: the one local session a thermostat accepts.

- climate entity lifecycle vs. the shared thermostat connection;
- the setup flow must not test an address that an entry is already using.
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


def test_added_without_connection_does_not_raise(modules):
    # Thermostat disconnected (_conn None) while the platform adds the entity.
    _, entity = make_entity(modules, None)
    asyncio.run(entity.async_added_to_hass())


def test_added_with_connection_registers_reconnect_callback(modules):
    conn = types.SimpleNamespace(authenticated=True, on_connect=MagicMock(),
                                 send_command=AsyncMock(return_value=None))
    _, entity = make_entity(modules, conn)
    asyncio.run(entity.async_added_to_hass())
    conn.on_connect.assert_called_once_with(entity._on_connect)


# --- setup flow: adding thermostats when some are already configured --------

class FlowAborted(Exception):
    """Stands in for Home Assistant's AbortFlow."""


def load_flow(m, monkeypatch, configured_hosts=()):
    """Config flow on a stub base class; the connection test is a mock."""
    entries = [types.SimpleNamespace(unique_id=host, data={"host": host})
               for host in configured_hosts]

    class ConfigFlow:
        def __init_subclass__(cls, domain=None, **kwargs):
            super().__init_subclass__(**kwargs)

        def _async_current_entries(self):
            return list(entries)

        async def async_set_unique_id(self, unique_id):
            self.unique_id = unique_id

        def _abort_if_unique_id_configured(self):
            if any(entry.unique_id == self.unique_id for entry in entries):
                raise FlowAborted("already_configured")

        def _async_abort_entries_match(self, match):
            for entry in entries:
                if all(entry.data.get(key) == value for key, value in match.items()):
                    raise FlowAborted("already_configured")

        def async_create_entry(self, title, data):
            return {"type": "create_entry", "title": title, "data": data}

        def async_show_form(self, **kwargs):
            return {"type": "form", **kwargs}

        def async_abort(self, reason):
            return {"type": "abort", "reason": reason}

    config_entries = sys.modules["homeassistant.config_entries"]
    monkeypatch.setattr(config_entries, "ConfigFlow", ConfigFlow, raising=False)
    monkeypatch.setattr(config_entries, "ConfigFlowResult", dict, raising=False)
    monkeypatch.setattr(config_entries, "SOURCE_IMPORT", "import", raising=False)
    monkeypatch.setattr(sys.modules["homeassistant.const"], "CONF_PORT", "port", raising=False)
    module = importlib.import_module(m.climate.__package__ + ".config_flow")
    module._test_connection = AsyncMock()
    flow = module.BticinoThermostatConfigFlow()
    flow.hass = types.SimpleNamespace(
        async_create_task=MagicMock(),
        config_entries=types.SimpleNamespace(flow=types.SimpleNamespace(async_init=MagicMock())))
    flow._cloud_gateways = [
        module.PlantInfo(plant_id="P1", plant_name="Casa", description=name,
                         psw_open=f"fake-test-pin-{name}")
        for name in ("Sala", "Cucina")]
    return module, flow


def cleared_field(form):
    """What Home Assistant submits when the user empties the address field."""
    return form["data_schema"]({})


def test_blank_address_skips_the_gateway_after_a_failed_attempt(modules, monkeypatch):
    module, flow = load_flow(modules, monkeypatch)
    module._test_connection.side_effect = module.BticinoConnectionError("no answer")
    failed = asyncio.run(flow.async_step_cloud_gateway({"host": "192.168.1.50"}))
    assert failed["errors"] == {"base": "cannot_connect"}
    assert failed["description_placeholders"]["index"] == "1"
    # The address stays in the field to be corrected, but only as a suggestion.
    (field,) = failed["data_schema"].schema
    assert field.description == {"suggested_value": "192.168.1.50"}
    assert cleared_field(failed) == {}

    following = asyncio.run(flow.async_step_cloud_gateway(cleared_field(failed)))
    assert following["step_id"] == "cloud_gateway" and following["errors"] == {}
    assert following["description_placeholders"]["index"] == "2"
    assert following["description_placeholders"]["gateway_label"] == "Casa - Cucina"
    module._test_connection.assert_awaited_once()


def test_address_of_a_configured_thermostat_is_not_tested_and_can_be_skipped(modules, monkeypatch):
    module, flow = load_flow(modules, monkeypatch, configured_hosts=["192.168.1.10"])
    refused = asyncio.run(flow.async_step_cloud_gateway({"host": "192.168.1.10"}))
    assert refused["errors"] == {"base": "already_configured"}
    assert refused["description_placeholders"]["index"] == "1"
    module._test_connection.assert_not_called()

    following = asyncio.run(flow.async_step_cloud_gateway(cleared_field(refused)))
    assert following["description_placeholders"]["index"] == "2"
    module._test_connection.assert_not_called()


def test_same_address_cannot_be_given_to_two_gateways(modules, monkeypatch):
    module, flow = load_flow(modules, monkeypatch)
    first = asyncio.run(flow.async_step_cloud_gateway({"host": "192.168.1.50"}))
    assert first["description_placeholders"]["index"] == "2"
    second = asyncio.run(flow.async_step_cloud_gateway({"host": "192.168.1.50"}))
    assert second["errors"] == {"base": "already_configured"}
    assert second["description_placeholders"]["index"] == "2"
    module._test_connection.assert_awaited_once_with("192.168.1.50", 40000, "fake-test-pin-Sala")


def test_manual_setup_reports_a_configured_address_without_testing_it(modules, monkeypatch):
    module, flow = load_flow(modules, monkeypatch, configured_hosts=["192.168.1.10"])
    # With the entry connected, the test would be closed by the thermostat.
    module._test_connection.side_effect = module.BticinoConnectionError("closed by remote")
    with pytest.raises(FlowAborted, match="already_configured"):
        asyncio.run(flow.async_step_manual({"host": "192.168.1.10", "pin": "fake-test-pin"}))
    module._test_connection.assert_not_called()


def test_gateways_with_a_working_address_are_still_added(modules, monkeypatch):
    _, flow = load_flow(modules, monkeypatch, configured_hosts=["192.168.1.10"])
    asyncio.run(flow.async_step_cloud_gateway({"host": "192.168.1.50"}))
    result = asyncio.run(flow.async_step_cloud_gateway({"host": " 192.168.1.51 "}))
    assert result["type"] == "create_entry"
    assert result["data"] == {"host": "192.168.1.50", "port": 40000, "pin": "fake-test-pin-Sala"}
    imported = flow.hass.config_entries.flow.async_init.call_args.kwargs["data"]
    assert imported == {"host": "192.168.1.51", "port": 40000, "pin": "fake-test-pin-Cucina"}
