"""Celsius offset drafts. Editing a number never writes to the thermometer."""

import math

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import EntityCategory, UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import BMT01ConfigEntry
from .entity import BMT01Entity
from .protocol import OFFSET_MAX, OFFSET_MIN, PROBE_COUNT


async def async_setup_entry(hass, entry: BMT01ConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([
        BMT01OffsetDraft(entry.runtime_data, index) for index in range(PROBE_COUNT)
    ])


class BMT01OffsetDraft(BMT01Entity, NumberEntity):
    """An explicit pending value, applied only by the Apply button."""

    _attr_native_min_value = OFFSET_MIN
    _attr_native_max_value = OFFSET_MAX
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:tune"

    def __init__(self, client, index: int) -> None:
        super().__init__(
            client, f"probe_{index + 1}_offset_draft", f"Probe {index + 1} offset draft"
        )
        self._index = index

    @property
    def available(self) -> bool:
        return (
            self._client.connected and self._client.calibration_valid
            and not self._client.calibration_busy
        )

    @property
    def native_value(self) -> int | None:
        draft = self._client.staged_offsets[self._index]
        if draft is not None:
            return draft
        offsets = self._client.calibration_offsets
        return offsets[self._index] if offsets is not None else None

    @property
    def extra_state_attributes(self) -> dict:
        return {"pending": self._client.staged_offsets[self._index] is not None}

    async def async_set_native_value(self, value: float) -> None:
        if isinstance(value, bool) or not math.isfinite(value) or value != int(value):
            raise HomeAssistantError("Offset must be a whole Celsius degree")
        try:
            self._client.stage_offset(self._index, int(value))
        except Exception as err:
            raise HomeAssistantError(
                "Cannot stage offset; check limits and calibration readback"
            ) from err
