"""Persistent, authenticated BLE connection to a Sonoff BMT01."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import logging
import struct
import uuid

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback

from .const import (
    AUTH_TIMEOUT,
    BATTERY_INTERVAL,
    BATTERY_RETRY,
    NOTIFY2_UUID,
    NOTIFY_UUID,
    RECONNECT_DELAYS,
    RESPONSE_TIMEOUT,
    SYNC_TIMEOUT,
    TELEMETRY_TIMEOUT,
    TICKET_MAX_AGE,
    TICKET_TIMEOUT,
    WRITE_UUID,
)
from .protocol import (
    AUTH_ACCEPTED,
    AUTH_CHALLENGE,
    AUTH_CONFIRM,
    AUTH_REQUEST,
    CMD_BATTERY_LEVEL_REQUEST,
    CMD_BATTERY_LEVEL_RESPONSE,
    CMD_CALIBRATION_REQUEST,
    CMD_CALIBRATION_RESPONSE,
    CMD_CALIBRATION_SET,
    CMD_COMMON_RESPONSE,
    CMD_PROBE_TEMPERATURE_RESPONSE,
    CMD_UNIT_REQUEST,
    CMD_UNIT_RESPONSE,
    CMD_UNIT_SET,
    FLAG_RESPONSE,
    FLAG_STREAM,
    HEARTBEAT,
    PROBE_COUNT,
    SYNC_REQUEST,
    SYNC_RESPONSE,
    BMT01Crypto,
    FrameBuffer,
    ProbeValue,
    UNIT_NAMES,
    build_control,
    decode_probe_frame,
    decode_calibration,
    encode_calibration,
    parse_control,
    validate_offset,
)

_LOGGER = logging.getLogger(__name__)
CHUNK_SIZE = 20


class BMT01AuthError(Exception):
    """The thermometer rejected the key."""


class BMT01CommandError(Exception):
    """A device operation failed or could not be verified."""


class BMT01Client:
    """Connect, authenticate, receive probe data and read the battery."""

    def __init__(self, hass: HomeAssistant, address: str, key: str) -> None:
        """Initialise."""
        self.hass = hass
        self.address = address.upper()
        self.crypto = BMT01Crypto(key)
        self.probes: list[ProbeValue] = [None] * PROBE_COUNT
        self.battery: int | None = None
        self.unit: int | None = None
        self.calibration_offsets: tuple[int, ...] | None = None
        self.calibration_valid = False
        self.staged_offsets: list[int | None] = [None] * PROBE_COUNT
        self.calibration_busy = False
        self.session_state = "disconnected"
        self.last_error_code: str | None = None
        self.connection_attempts = 0
        self.command_timeouts = 0
        self.command_failures = 0
        self._entry: ConfigEntry | None = None
        self._client: BleakClientWithServiceCache | None = None
        self._task: asyncio.Task | None = None
        self._battery_task: asyncio.Task | None = None
        self._confirm_task: asyncio.Task | None = None
        self._stopping = False
        self._authenticated = False
        self._synced = False
        self._app_uuid = ""
        self._rx_buffers: dict[int, FrameBuffer] = {}
        self._auth_event = asyncio.Event()
        self._sync_event = asyncio.Event()
        self._auth_error: Exception | None = None
        self._disconnected = asyncio.Event()
        self._last_tsn: int | None = None
        self._ticket_generation = 0
        self._consumed_generation = 0
        self._ticket_time = 0.0
        self._last_telemetry_time = 0.0
        self._tsn_event = asyncio.Event()
        self._command_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._battery_future: asyncio.Future[int] | None = None
        self._battery_tsn: int | None = None
        self._command_future: asyncio.Future | None = None
        self._expected_command: int | None = None
        self._expected_tsn: int | None = None
        self._listeners: list[CALLBACK_TYPE] = []

    def diagnostics(self) -> dict:
        """Return a whitelist that cannot expose the key or its MD5 derivative."""
        age = None
        if self.connected and any(value is not None for value in self.probes):
            age = round(max(0, self.hass.loop.time() - self._last_telemetry_time), 1)
        return {
            "connected": self.connected,
            "session_state": self.session_state,
            "telemetry_age_seconds": age,
            "connection_attempts": self.connection_attempts,
            "command_timeouts": self.command_timeouts,
            "command_failures": self.command_failures,
            "last_error_code": self.last_error_code,
            "device_unit": UNIT_NAMES.get(self.unit),
            "calibration_valid": self.calibration_valid,
            "calibration_offsets_c": self.calibration_offsets,
            "calibration_pending_probes": [
                i + 1 for i, value in enumerate(self.staged_offsets) if value is not None
            ],
            "calibration_busy": self.calibration_busy,
        }

    @property
    def connected(self) -> bool:
        """True while the current link is authenticated and synchronized."""
        return bool(
            self._authenticated
            and self._synced
            and self._client is not None
            and self._client.is_connected
            and not self._disconnected.is_set()
        )

    @callback
    def async_add_listener(self, update_callback: CALLBACK_TYPE) -> Callable[[], None]:
        """Register an update callback."""
        self._listeners.append(update_callback)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._listeners.remove(update_callback)

        return remove

    @callback
    def _notify_listeners(self) -> None:
        for update_callback in list(self._listeners):
            update_callback()

    def start(self, entry: ConfigEntry) -> None:
        """Start the background connection loop."""
        self._entry = entry
        self._task = entry.async_create_background_task(
            self.hass, self._run(), f"sonoff_bmt01_{self.address}"
        )

    async def stop(self) -> None:
        """Cancel the connection loop and all session work."""
        self._stopping = True
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._cleanup_session()

    async def _run(self) -> None:
        attempt = 0
        while not self._stopping:
            try:
                await self._session()
                attempt = 0
            except asyncio.CancelledError:
                raise
            except BMT01AuthError as err:
                _LOGGER.error("%s: %s", self.address, err)
                self.last_error_code = "authentication_failed"
                self.session_state = "reauth_required"
                self._notify_listeners()
                if self._entry:
                    self._entry.async_start_reauth(self.hass)
                    return
                attempt = len(RECONNECT_DELAYS) - 1
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("%s: %s", self.address, err)
                if self.last_error_code is None:
                    self.last_error_code = "connection_failed"
            if self._stopping:
                break
            delay = RECONNECT_DELAYS[min(attempt, len(RECONNECT_DELAYS) - 1)]
            attempt += 1
            await asyncio.sleep(delay)

    def _reset_session_state(self) -> None:
        self._disconnected = asyncio.Event()
        self._auth_event = asyncio.Event()
        self._sync_event = asyncio.Event()
        self._auth_error = None
        self._authenticated = False
        self._synced = False
        self._app_uuid = ""
        self._rx_buffers.clear()
        self.probes = [None] * PROBE_COUNT
        self._clear_device_settings()
        self._last_tsn = None
        self._ticket_generation = 0
        self._consumed_generation = 0
        self._ticket_time = 0.0
        self._last_telemetry_time = 0.0
        self._tsn_event = asyncio.Event()

    def _check_connection(self) -> None:
        if (
            self._stopping
            or self._disconnected.is_set()
            or self._client is None
            or not self._client.is_connected
        ):
            raise BleakError("thermometer disconnected")

    async def _session(self) -> None:
        self._reset_session_state()
        self.connection_attempts += 1
        self.session_state = "connecting"
        self.last_error_code = None
        self._notify_listeners()
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if ble_device is None:
            raise RuntimeError("not in range of any connectable adapter or proxy")

        client = await establish_connection(
            BleakClientWithServiceCache,
            ble_device,
            f"BMT01 {self.address}",
            disconnected_callback=self._on_disconnect,
            max_attempts=3,
        )
        self._client = client

        # Bind callbacks to this client so delayed notifications cannot affect
        # the next session after a reconnect.
        def notify(characteristic, data: bytearray) -> None:
            if self._client is client and not self._disconnected.is_set():
                self._on_notify(characteristic, data)

        try:
            await client.start_notify(NOTIFY_UUID, notify)
            try:
                await client.start_notify(NOTIFY2_UUID, notify)
            except BleakError as err:
                _LOGGER.debug("%s: secondary notify unavailable: %s", self.address, err)

            self._app_uuid = str(uuid.uuid4())
            self.session_state = "authenticating"
            self._notify_listeners()
            await self._send_session(
                AUTH_REQUEST, self.crypto.aes_encrypt_b64(self._app_uuid)
            )
            try:
                await asyncio.wait_for(self._auth_event.wait(), AUTH_TIMEOUT)
            except TimeoutError as err:
                raise RuntimeError(
                    "authentication timed out; check key, link and app connection"
                ) from err
            self._check_connection()
            if self._auth_error:
                raise self._auth_error

            self._authenticated = True
            self.session_state = "syncing"
            self._notify_listeners()
            await self._send_session(SYNC_REQUEST, b"")
            await asyncio.wait_for(self._sync_event.wait(), SYNC_TIMEOUT)
            self._check_connection()
            self._synced = True
            self.session_state = "ready"
            self._last_telemetry_time = self.hass.loop.time()
            _LOGGER.info("%s: connected", self.address)
            self._notify_listeners()

            if self._entry:
                self._battery_task = self._entry.async_create_background_task(
                    self.hass, self._battery_loop(), f"sonoff_bmt01_battery_{self.address}"
                )

            while not self._disconnected.is_set():
                remaining = TELEMETRY_TIMEOUT - (
                    self.hass.loop.time() - self._last_telemetry_time
                )
                if remaining <= 0:
                    self.last_error_code = "telemetry_timeout"
                    raise RuntimeError("probe telemetry timed out; reconnecting")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._disconnected.wait(), remaining)
            _LOGGER.info("%s: disconnected", self.address)
        finally:
            await self._cleanup_session()

    async def _cleanup_session(self) -> None:
        self._authenticated = False
        self._synced = False
        self.probes = [None] * PROBE_COUNT
        self._clear_device_settings()
        self.session_state = "disconnected"
        self._disconnected.set()
        self._auth_event.set()
        self._sync_event.set()
        self._tsn_event.set()
        if self._battery_future and not self._battery_future.done():
            self._battery_future.cancel()
        self._battery_future = None
        self._battery_tsn = None
        if self._command_future and not self._command_future.done():
            self._command_future.set_exception(BleakError("thermometer disconnected"))
        for name in ("_battery_task", "_confirm_task"):
            task = getattr(self, name)
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                setattr(self, name, None)
        client, self._client = self._client, None
        if client and client.is_connected:
            with contextlib.suppress(Exception):
                await client.disconnect()
        self._rx_buffers.clear()
        self._notify_listeners()

    def _on_disconnect(self, client) -> None:
        if client is not self._client:
            return
        self._authenticated = False
        self._synced = False
        self.probes = [None] * PROBE_COUNT
        self._clear_device_settings()
        self.session_state = "disconnected"
        self._disconnected.set()
        self._auth_event.set()
        self._sync_event.set()
        self._tsn_event.set()
        if self._battery_future and not self._battery_future.done():
            self._battery_future.cancel()
        if self._command_future and not self._command_future.done():
            self._command_future.set_exception(BleakError("thermometer disconnected"))
        self._notify_listeners()

    async def _battery_loop(self) -> None:
        # These are read-only and optional: failures must not stop telemetry.
        for read in (self.async_read_calibration, self.async_read_unit):
            try:
                await read()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.debug("%s: initial device-settings read failed", self.address)
        while True:
            try:
                await self.async_request_battery()
                await asyncio.sleep(BATTERY_INTERVAL)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("%s: battery read failed: %s", self.address, err)
                await asyncio.sleep(BATTERY_RETRY)

    async def _next_ticket(self) -> int:
        """Consume one stream generation received after this command started."""
        minimum_generation = self._ticket_generation + 1
        deadline = self.hass.loop.time() + TICKET_TIMEOUT
        while True:
            self._check_connection()
            self._tsn_event.clear()
            if (
                self._last_tsn is not None
                and self._ticket_generation >= minimum_generation
                and self._ticket_generation > self._consumed_generation
                and self.hass.loop.time() - self._ticket_time <= TICKET_MAX_AGE
            ):
                self._consumed_generation = self._ticket_generation
                return self._last_tsn
            remaining = deadline - self.hass.loop.time()
            if remaining <= 0:
                raise TimeoutError("no fresh stream ticket")
            await asyncio.wait_for(self._tsn_event.wait(), remaining)

    async def async_request_battery(self, attempts: int = 3) -> int:
        """Read battery with a serialized, ticket-matched transaction."""
        async with self._command_lock:
            if not self.connected:
                raise BleakError("thermometer is not ready")
            for _ in range(attempts):
                tsn = await self._next_ticket()
                self._battery_tsn = tsn
                future = self.hass.loop.create_future()
                self._battery_future = future
                try:
                    await self._write(
                        build_control(self.crypto, CMD_BATTERY_LEVEL_REQUEST, tsn)
                    )
                    return await asyncio.wait_for(future, RESPONSE_TIMEOUT)
                except TimeoutError:
                    self.command_timeouts += 1
                    self.last_error_code = "command_timeout"
                    continue
                finally:
                    if not future.done():
                        future.cancel()
                    self._battery_future = None
                    self._battery_tsn = None
            raise RuntimeError(f"no battery response after {attempts} attempts")

    def _clear_device_settings(self) -> None:
        self.unit = None
        self.calibration_offsets = None
        self.calibration_valid = False
        self.staged_offsets = [None] * PROBE_COUNT
        self.calibration_busy = False

    def _require_ready(self) -> None:
        if not self.connected:
            raise BleakError("thermometer is not ready")

    async def _request(
        self, command: int, expected: int, payload: bytes = b"", attempts: int = 3,
    ):
        """Run under _command_lock; a write and every readback get fresh tickets."""
        self._require_ready()
        for _ in range(attempts):
            tsn = await self._next_ticket()
            future = self.hass.loop.create_future()
            client = self._client
            self._command_future = future
            self._expected_command, self._expected_tsn = expected, tsn
            try:
                await self._write(build_control(self.crypto, command, tsn, payload))
                frame = await asyncio.wait_for(future, RESPONSE_TIMEOUT)
                self._check_connection()
                if self._client is not client:
                    raise BleakError("session changed during device operation")
                return frame
            except TimeoutError:
                self.command_timeouts += 1
                self.last_error_code = "command_timeout"
            finally:
                if not future.done():
                    future.cancel()
                # Retrieve a disconnect error even if the write failed first.
                elif not future.cancelled():
                    future.exception()
                self._command_future = None
                self._expected_command = self._expected_tsn = None
        self._notify_listeners()
        raise TimeoutError("no matching device response")

    async def _read_unit_locked(self) -> int:
        try:
            frame = await self._request(CMD_UNIT_REQUEST, CMD_UNIT_RESPONSE)
        except Exception:
            self.unit = None
            self._notify_listeners()
            raise
        if len(frame.payload) != 1 or frame.payload[0] not in UNIT_NAMES:
            self.unit = None
            self.last_error_code = "invalid_unit_readback"
            self._notify_listeners()
            raise BMT01CommandError("invalid unit readback")
        self.unit = frame.payload[0]
        self._notify_listeners()
        return self.unit

    async def async_read_unit(self) -> int:
        """Read the device display unit; telemetry remains Celsius."""
        async with self._command_lock:
            return await self._read_unit_locked()

    async def async_set_unit(self, value: int) -> None:
        """Set a unit once and verify it, including when its ack is lost."""
        if type(value) is not int or value not in UNIT_NAMES:
            raise ValueError("unsupported unit")
        async with self._command_lock:
            self._require_ready()
            self.unit = None
            self._notify_listeners()
            try:
                await self._request(
                    CMD_UNIT_SET, CMD_COMMON_RESPONSE, bytes([value]), attempts=1
                )
            except TimeoutError:
                pass
            actual = await self._read_unit_locked()
            if actual != value:
                self.command_failures += 1
                self.last_error_code = "unit_verify_mismatch"
                self._notify_listeners()
                raise BMT01CommandError("device unit did not match requested unit")
            self.last_error_code = None
            self._notify_listeners()

    async def _read_calibration_locked(self) -> tuple[int, ...]:
        try:
            frame = await self._request(CMD_CALIBRATION_REQUEST, CMD_CALIBRATION_RESPONSE)
        except Exception:
            self.calibration_offsets = None
            self.calibration_valid = False
            self._notify_listeners()
            raise
        try:
            offsets = decode_calibration(frame.payload)
        except ValueError as err:
            self.calibration_offsets = None
            self.calibration_valid = False
            self.last_error_code = "invalid_calibration_readback"
            self._notify_listeners()
            raise BMT01CommandError("unsupported calibration readback") from err
        self.calibration_offsets = offsets
        self.calibration_valid = True
        self._notify_listeners()
        return offsets

    async def async_read_calibration(self) -> tuple[int, ...]:
        """Read and validate all four stored Celsius offsets."""
        async with self._command_lock:
            return await self._read_calibration_locked()

    def stage_offset(self, index: int, value: int) -> None:
        """Edit a draft only; this method performs no BLE operation."""
        if type(index) is not int or not 0 <= index < PROBE_COUNT:
            raise ValueError("invalid probe index")
        validate_offset(value)
        self._require_ready()
        if not self.calibration_valid or self.calibration_busy:
            raise BMT01CommandError("calibration is unavailable or busy")
        self.staged_offsets[index] = value
        self._notify_listeners()

    def discard_calibration(self) -> None:
        """Discard drafts without a write."""
        if self.calibration_busy:
            raise BMT01CommandError("calibration is busy")
        self.staged_offsets = [None] * PROBE_COUNT
        self._notify_listeners()

    async def async_apply_calibration(self) -> None:
        """Apply explicit drafts to a fresh read, preserving untouched probes."""
        self._require_ready()
        if self.calibration_busy:
            raise BMT01CommandError("calibration is busy")
        changes = tuple(self.staged_offsets)
        if all(value is None for value in changes):
            return
        client = self._client
        self.calibration_busy = True
        self._notify_listeners()
        try:
            async with self._command_lock:
                self._require_ready()
                if self._client is not client:
                    raise BleakError("session changed before calibration apply")
                current = await self._read_calibration_locked()
                target = tuple(
                    current[i] if value is None else validate_offset(value)
                    for i, value in enumerate(changes)
                )
                expected = encode_calibration(target)
                # Once a write may reach the device, the previous read is no
                # longer authoritative, even if cancellation prevents verification.
                self.calibration_offsets = None
                self.calibration_valid = False
                self._notify_listeners()
                try:
                    await self._request(
                        CMD_CALIBRATION_SET, CMD_COMMON_RESPONSE, expected, attempts=1
                    )
                except TimeoutError:
                    # A lost common ack does not justify a second settings write.
                    pass
                actual = await self._read_calibration_locked()
                if encode_calibration(actual) != expected:
                    self.command_failures += 1
                    self.last_error_code = "calibration_verify_mismatch"
                    raise BMT01CommandError("calibration readback did not match drafts")
                self.staged_offsets = [None] * PROBE_COUNT
                self.last_error_code = None
        finally:
            self.calibration_busy = False
            self._notify_listeners()

    async def _write(
        self,
        data: bytes,
        *,
        session_type: int | None = None,
        expected_client: BleakClientWithServiceCache | None = None,
    ) -> None:
        client = expected_client if expected_client is not None else self._client
        async with self._write_lock:
            self._check_connection()
            if client is not self._client:
                raise BleakError("session changed before write")
            characteristic = client.services.get_characteristic(WRITE_UUID)
            if characteristic is None:
                raise BleakError("BMT01 write characteristic is missing")
            properties = characteristic.properties
            response = "write" in properties
            if not response and "write-without-response" not in properties:
                raise BleakError("BMT01 characteristic does not support writes")

            limit = (
                max(20, min(512, client.mtu_size - 3))
                if response
                else characteristic.max_write_without_response_size
            )
            # Preserve the packet boundaries captured from the working app when
            # the adapter supports them; retain small-MTU fragmentation otherwise.
            if session_type == AUTH_REQUEST and len(data) <= limit:
                packets = [data]
            elif session_type == AUTH_CONFIRM and limit >= 70 and len(data) == 112:
                packets = [data[:70], data[70:73], data[73:]]
            elif session_type is None and (
                len(data) <= limit or (response and len(data) <= 512)
            ):
                # Settings frames are complete GATT writes, as in the validated
                # client. In particular, never split a 22-byte calibration table.
                packets = [data]
            elif data[:2] == struct.pack("<H", CMD_CALIBRATION_SET):
                self.last_error_code = "calibration_write_size_unsupported"
                raise BMT01CommandError("adapter cannot send a complete calibration frame")
            else:
                size = min(CHUNK_SIZE, limit)
                if size <= 0:
                    raise BleakError("invalid GATT write size")
                packets = [data[i : i + size] for i in range(0, len(data), size)]
            for packet in packets:
                self._check_connection()
                if self._client is not client:
                    raise BleakError("session changed during write")
                await client.write_gatt_char(characteristic, packet, response=response)
                await asyncio.sleep(0.05)
            _LOGGER.debug("%s: TX type=0x%02X len=%s", self.address, data[0], len(data))

    async def _send_session(
        self, frame_type: int, body: bytes, *, expected_client=None
    ) -> None:
        header = bytes([frame_type, 0x00]) + struct.pack("<H", len(body))
        await self._write(
            header + body, session_type=frame_type, expected_client=expected_client
        )

    def _on_notify(self, characteristic, data: bytearray) -> None:
        handle = characteristic.handle
        buffer = self._rx_buffers.setdefault(handle, FrameBuffer())
        try:
            frames = buffer.feed(bytes(data))
        except ValueError as err:
            _LOGGER.debug("%s: invalid notification on %s: %s", self.address, handle, err)
            return
        for frame in frames:
            if frame[1] == 0x00:
                if frame[0] == AUTH_CHALLENGE:
                    self._handle_challenge(frame)
                else:
                    self._handle_session(frame)
            else:
                self._handle_control(frame)

    def _handle_challenge(self, frame: bytes) -> None:
        if self._confirm_task is not None or not self._app_uuid:
            return
        try:
            device_uuid = self.crypto.aes_decrypt_b64(frame[4:].rstrip(b"\x00"))
            uuid.UUID(device_uuid)
        except (ValueError, UnicodeError):
            self._auth_error = BMT01AuthError(
                "could not decrypt a valid device challenge; check the key"
            )
            self._auth_event.set()
            return
        confirm = self.crypto.aes_encrypt_b64(f"{self._app_uuid}_{device_uuid}")
        self._confirm_task = self.hass.async_create_task(
            self._send_confirmation(confirm, self._client)
        )

    async def _send_confirmation(self, confirm: bytes, client) -> None:
        try:
            await self._send_session(AUTH_CONFIRM, confirm, expected_client=client)
        except Exception as err:  # noqa: BLE001
            self._auth_error = err
            self._auth_event.set()

    def _handle_session(self, data: bytes) -> None:
        if (
            len(data) < 4
            or struct.unpack_from("<H", data, 2)[0] != len(data) - 4
        ):
            return
        if data[0] == AUTH_ACCEPTED:
            if self._confirm_task is None or len(data) != 5:
                return
            if data[4] != 0:
                self._auth_error = BMT01AuthError(
                    "the thermometer rejected authentication"
                )
            self._auth_event.set()
        elif data[0] == SYNC_RESPONSE:
            if self._authenticated and len(data) == 7:
                self._sync_event.set()
        elif data[0] != HEARTBEAT:
            _LOGGER.debug("%s: unhandled session frame 0x%02X", self.address, data[0])

    def _handle_control(self, data: bytes) -> None:
        if not self._authenticated:
            return
        frame = parse_control(self.crypto, data)
        if frame is None:
            _LOGGER.debug("%s: malformed control frame ignored", self.address)
            return
        if (
            self._command_future is not None
            and not self._command_future.done()
            and frame.flags == FLAG_RESPONSE
            and frame.command == self._expected_command
            and frame.tsn == self._expected_tsn
        ):
            self._command_future.set_result(frame)
        if frame.command == CMD_PROBE_TEMPERATURE_RESPONSE:
            probes = decode_probe_frame(self.crypto, frame)
            if probes is None:
                _LOGGER.debug(
                    "%s: unsupported probe frame flags=0x%02X",
                    self.address,
                    frame.flags,
                )
                return
            self.probes = probes
            self._last_telemetry_time = self.hass.loop.time()
            if frame.flags == FLAG_STREAM:
                self._last_tsn = frame.tsn
                self._ticket_generation += 1
                self._ticket_time = self._last_telemetry_time
                self._tsn_event.set()
            self._notify_listeners()
        elif (
            frame.command == CMD_BATTERY_LEVEL_RESPONSE
            and frame.flags == FLAG_RESPONSE
            and len(frame.payload) == 1
            and frame.tsn == self._battery_tsn
            and self._battery_future is not None
            and not self._battery_future.done()
        ):
            level = frame.payload[0]
            if 0 <= level <= 100:
                self.battery = level
                self._battery_future.set_result(level)
                self._notify_listeners()

