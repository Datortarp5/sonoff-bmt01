"""Credential-free diagnostics for BMT01 support reports."""

from homeassistant.core import HomeAssistant

from . import BMT01ConfigEntry


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: BMT01ConfigEntry,
) -> dict:
    """Whitelist operational values; never export entry data or crypto material."""
    return entry.runtime_data.diagnostics()
