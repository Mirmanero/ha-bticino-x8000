"""Identity of a thermostat's device and entities."""
from homeassistant.const import CONF_HOST


def stable_id(entry) -> str:
    """Return the id that device and entities are registered under.

    It is the config entry's unique id: the address the entry was created
    with. Unlike the current host it does not change when the thermostat is
    moved to another address, so entities, history and automations are kept.
    Entries without a unique id fall back to their host.
    """
    return getattr(entry, "unique_id", None) or entry.data[CONF_HOST]
