"""Explicit Apply/Discard actions and read-only refresh of device settings."""

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import BMT01ConfigEntry
from .entity import BMT01Entity


async def async_setup_entry(hass, entry: BMT01ConfigEntry,
                            async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([
        BMT01ApplyCalibration(entry.runtime_data),
        BMT01DiscardCalibration(entry.runtime_data),
        BMT01RefreshSettings(entry.runtime_data),
    ])


class BMT01ApplyCalibration(BMT01Entity, ButtonEntity):
    """Write all pending drafts as one verified operation."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:check"

    def __init__(self, client) -> None:
        super().__init__(client, "apply_calibration", "Apply calibration")

    @property
    def available(self) -> bool:
        return (
            self._client.connected and self._client.calibration_valid
            and not self._client.calibration_busy
            and any(value is not None for value in self._client.staged_offsets)
        )

    async def async_press(self) -> None:
        try:
            await self._client.async_apply_calibration()
        except Exception as err:
            raise HomeAssistantError(
                "Calibration was not verified; inspect stored offsets before retrying"
            ) from err


class BMT01DiscardCalibration(BMT01Entity, ButtonEntity):
    """Clear local drafts without changing device calibration."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:undo"

    def __init__(self, client) -> None:
        super().__init__(client, "discard_calibration", "Discard calibration drafts")

    @property
    def available(self) -> bool:
        return (
            not self._client.calibration_busy
            and any(value is not None for value in self._client.staged_offsets)
        )

    async def async_press(self) -> None:
        self._client.discard_calibration()


class BMT01RefreshSettings(BMT01Entity, ButtonEntity):
    """Read settings again, including after a failed or unsupported read."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:refresh"

    def __init__(self, client) -> None:
        super().__init__(client, "refresh_settings", "Refresh device settings")

    @property
    def available(self) -> bool:
        return self._client.connected and not self._client.calibration_busy

    async def async_press(self) -> None:
        errors = []
        for read in (self._client.async_read_calibration, self._client.async_read_unit):
            try:
                await read()
            except Exception:
                errors.append(True)
        if errors:
            raise HomeAssistantError(
                "Some device settings could not be read; check diagnostics"
            )
