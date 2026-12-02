"""Exercise HA entity and config-flow adapters without a running HA instance."""

import json
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from support import client_module, load_module, make_client, package


class Entity:
    def async_on_remove(self, remove):
        self.remove_callback = remove

    def async_write_ha_state(self):
        pass


class HomeAssistantError(Exception):
    pass


class Flow:
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__()

    def async_show_form(self, **kwargs):
        return {"type": "form", **kwargs}


def load_adapters():
    stubs = {}
    stubs[f"{package.__name__}.client"] = client_module
    for name in (
        "homeassistant", "homeassistant.core", "homeassistant.components",
        "homeassistant.components.sensor", "homeassistant.components.select",
        "homeassistant.components.number", "homeassistant.components.button",
        "homeassistant.components.bluetooth", "homeassistant.const",
        "homeassistant.exceptions", "homeassistant.helpers",
        "homeassistant.helpers.entity", "homeassistant.helpers.device_registry",
        "homeassistant.helpers.entity_platform", "homeassistant.helpers.selector",
        "homeassistant.config_entries", "voluptuous",
    ):
        stubs[name] = ModuleType(name)
    for platform, cls in (
        ("sensor", "SensorEntity"), ("select", "SelectEntity"),
        ("number", "NumberEntity"), ("button", "ButtonEntity"),
    ):
        setattr(stubs[f"homeassistant.components.{platform}"], cls, type(cls, (), {}))
    stubs["homeassistant.components.number"].NumberMode = SimpleNamespace(BOX="box")
    stubs["homeassistant.components.sensor"].SensorDeviceClass = SimpleNamespace(
        ENUM="enum", TEMPERATURE="temperature", BATTERY="battery",
    )
    stubs["homeassistant.components.sensor"].SensorStateClass = SimpleNamespace(
        MEASUREMENT="measurement",
    )
    stubs["homeassistant.const"].EntityCategory = SimpleNamespace(
        CONFIG="config", DIAGNOSTIC="diagnostic",
    )
    stubs["homeassistant.const"].UnitOfTemperature = SimpleNamespace(CELSIUS="°C")
    stubs["homeassistant.const"].CONF_ADDRESS = "address"
    stubs["homeassistant.const"].PERCENTAGE = "%"
    stubs["homeassistant.core"].HomeAssistant = object
    stubs["homeassistant.exceptions"].HomeAssistantError = HomeAssistantError
    stubs["homeassistant.helpers.entity"].Entity = Entity
    stubs["homeassistant.helpers.device_registry"].CONNECTION_BLUETOOTH = "bluetooth"
    stubs["homeassistant.helpers.device_registry"].DeviceInfo = dict
    stubs["homeassistant.helpers.entity_platform"].AddEntitiesCallback = object
    stubs["homeassistant.config_entries"].ConfigFlow = Flow
    stubs["homeassistant.config_entries"].ConfigFlowResult = dict
    stubs["homeassistant.components.bluetooth"].async_discovered_service_info = (
        lambda *args, **kwargs: []
    )
    selectors = stubs["homeassistant.helpers.selector"]
    for name in ("SelectOptionDict", "SelectSelectorConfig", "TextSelectorConfig"):
        setattr(selectors, name, lambda **kwargs: kwargs)
    for name in ("SelectSelector", "TextSelector"):
        setattr(selectors, name, lambda value: value)
    selectors.SelectSelectorMode = SimpleNamespace(DROPDOWN="dropdown")
    selectors.TextSelectorType = SimpleNamespace(PASSWORD="password")
    stubs["voluptuous"].Schema = lambda value: value
    stubs["voluptuous"].Required = lambda value: value
    package.BMT01ConfigEntry = object
    with patch.dict("sys.modules", stubs):
        load_module("entity")
        return {
            name: load_module(name) for name in
            ("sensor", "select", "number", "button", "diagnostics", "config_flow")
        }


modules = load_adapters()


class EntityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = make_client()
        self.client.calibration_valid = True
        self.client.calibration_offsets = (0, 0, 0, 0)

    async def asyncTearDown(self):
        await self.client.stop()

    async def test_draft_changes_local_state_only_and_stored_sensor_stays_actual(self):
        draft = modules["number"].BMT01OffsetDraft(self.client, 3)
        actual = modules["sensor"].BMT01OffsetSensor(self.client, 3)
        await draft.async_set_native_value(5)
        self.assertEqual(draft.native_value, 5)
        self.assertEqual(actual.native_value, 0)
        self.assertTrue(draft.extra_state_attributes["pending"])
        self.assertEqual(self.client._client.writes, [])
        self.assertEqual(draft._attr_native_min_value, -10)
        self.assertEqual(draft._attr_native_max_value, 10)

    async def test_draft_rejects_fractional_and_nonfinite_values(self):
        draft = modules["number"].BMT01OffsetDraft(self.client, 0)
        for value in (0.5, float("nan"), float("inf"), True, -11, 11):
            with self.assertRaises(HomeAssistantError):
                await draft.async_set_native_value(value)
        self.assertEqual(self.client.staged_offsets, [None] * 4)

    async def test_apply_requires_pending_changes_and_reads_verified_actual(self):
        button = modules["button"].BMT01ApplyCalibration(self.client)
        self.assertFalse(button.available)
        self.client.stage_offset(0, 1)
        self.assertTrue(button.available)
        self.client.calibration_busy = True
        self.assertFalse(button.available)
        self.assertFalse(modules["number"].BMT01OffsetDraft(self.client, 0).available)

    async def test_discard_button_never_writes_device(self):
        self.client.stage_offset(0, 2)
        await modules["button"].BMT01DiscardCalibration(self.client).async_press()
        self.assertEqual(self.client.staged_offsets, [None] * 4)
        self.assertEqual(self.client._client.writes, [])

    async def test_unit_select_does_not_change_temperature_entity_unit(self):
        self.client.unit = 1
        select = modules["select"].BMT01UnitSelect(self.client)
        temperature = modules["sensor"].BMT01ProbeSensor(self.client, 0)
        self.client.probes[0] = 26.0
        self.assertEqual(select.current_option, "Fahrenheit")
        self.assertEqual(temperature.native_value, 26.0)
        self.assertEqual(temperature._attr_native_unit_of_measurement, "°C")

    async def test_select_and_apply_surface_errors_in_ha(self):
        select = modules["select"].BMT01UnitSelect(self.client)
        self.client.async_set_unit = AsyncMock(side_effect=RuntimeError("test"))
        with self.assertRaises(HomeAssistantError):
            await select.async_select_option("Fahrenheit")
        self.client.async_set_unit.assert_awaited_once_with(1)
        self.client.async_apply_calibration = AsyncMock(side_effect=RuntimeError("test"))
        with self.assertRaises(HomeAssistantError):
            await modules["button"].BMT01ApplyCalibration(self.client).async_press()

    async def test_refresh_tries_both_reads_when_first_fails(self):
        self.client.async_read_calibration = AsyncMock(side_effect=RuntimeError("test"))
        self.client.async_read_unit = AsyncMock(return_value=0)
        with self.assertRaises(HomeAssistantError):
            await modules["button"].BMT01RefreshSettings(self.client).async_press()
        self.client.async_read_unit.assert_awaited_once()

    async def test_diagnostic_download_does_not_include_config_entry_data(self):
        entry = SimpleNamespace(
            runtime_data=self.client, data={"key": "private-key", "address": "private-mac"}
        )
        result = await modules["diagnostics"].async_get_config_entry_diagnostics(None, entry)
        serialized = json.dumps(result)
        self.assertNotIn("private-key", serialized)
        self.assertNotIn("private-mac", serialized)
        self.assertIn("session_state", result)


class KeyReplacementTests(unittest.IsolatedAsyncioTestCase):
    def make_flow(self):
        flow = modules["config_flow"].BMT01ConfigFlow()
        entry = SimpleNamespace(
            data={"address": "AA:BB:CC:DD:EE:FF", "key": "old-secret"},
            entry_id="existing-entry",
        )
        flow._get_reconfigure_entry = lambda: entry
        flow._get_reauth_entry = lambda: entry
        flow.async_update_reload_and_abort = Mock(return_value={"type": "abort"})
        return flow, entry

    async def test_reconfigure_only_updates_key_and_keeps_entry(self):
        flow, entry = self.make_flow()
        await flow.async_step_reconfigure({"key": "  new-secret  "})
        flow.async_update_reload_and_abort.assert_called_once_with(
            entry, data_updates={"key": "new-secret"}
        )

    async def test_reauth_does_not_create_new_entities(self):
        flow, entry = self.make_flow()
        form = await flow.async_step_reauth(entry.data)
        self.assertEqual(form["step_id"], "reauth_confirm")
        self.assertNotIn("old-secret", json.dumps(form))
        await flow.async_step_reauth_confirm({"key": "replacement"})
        flow.async_update_reload_and_abort.assert_called_once_with(
            entry, data_updates={"key": "replacement"}
        )

    async def test_empty_replacement_does_not_reload_or_prefill_secret(self):
        flow, _ = self.make_flow()
        form = await flow.async_step_reconfigure({"key": "  "})
        self.assertEqual(form["errors"], {"key": "invalid_key"})
        flow.async_update_reload_and_abort.assert_not_called()
        self.assertNotIn("old-secret", json.dumps(form))
