"""Verified control of the BMT01 display unit."""

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import BMT01ConfigEntry
from .entity import BMT01Entity
from .protocol import UNIT_NAMES


async def async_setup_entry(hass, entry: BMT01ConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([BMT01UnitSelect(entry.runtime_data)])


class BMT01UnitSelect(BMT01Entity, SelectEntity):
    """The device display unit; HA temperature sensors remain Celsius."""

    _attr_options = list(UNIT_NAMES.values())
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:temperature-celsius"

    def __init__(self, client) -> None:
        super().__init__(client, "device_unit", "Device temperature unit")

    @property
    def available(self) -> bool:
        return self._client.connected and self._client.unit in UNIT_NAMES

    @property
    def current_option(self) -> str | None:
        return UNIT_NAMES.get(self._client.unit)

    async def async_select_option(self, option: str) -> None:
        choices = {name: value for value, name in UNIT_NAMES.items()}
        if option not in choices:
            raise HomeAssistantError("Unsupported device unit")
        try:
            await self._client.async_set_unit(choices[option])
        except Exception as err:
            raise HomeAssistantError(
                "Could not verify the device unit; check connection diagnostics"
            ) from err
