"""Device settings regressions with independent fake-device wire handling."""

import asyncio
import json
import unittest
from unittest.mock import Mock, patch

from support import client_module, make_client, packet, probe_packet, protocol


class CalibrationCodecTests(unittest.TestCase):
    def test_known_plain_words_for_each_slot_and_sign(self):
        for index in range(4):
            for value, expected in ((1, "01000200"), (-1, "01800280")):
                offsets = [0] * 4
                offsets[index] = value
                encoded = protocol.encode_calibration(tuple(offsets))
                self.assertEqual(encoded[4 * index:4 * index + 4].hex(), expected)
                self.assertEqual(
                    encoded[:4 * index] + encoded[4 * index + 4:], bytes(12)
                )
                self.assertEqual(protocol.decode_calibration(encoded), tuple(offsets))

    def test_neutral_is_zero_and_companions_saturate(self):
        self.assertEqual(protocol.encode_calibration((0, 0, 0, 0)), bytes(16))
        for value, word in ((10, "0a000f00"), (-10, "0a800f80"),
                            (15, "0f000f00"), (-15, "0f800f80")):
            data = protocol.encode_calibration((0, 0, 0, value))
            self.assertEqual(data[-4:].hex(), word)
            self.assertEqual(protocol.decode_calibration(data), (0, 0, 0, value))

    def test_wire_material_matches_rotated_digest_xor_offset_words(self):
        crypto = protocol.BMT01Crypto("synthetic-control-key")
        # Independent expected P4 +10 layout, including the saturated F slot.
        plain = bytes.fromhex("0000000000000000000000000a000f00")
        wire = protocol.build_control(crypto, protocol.CMD_CALIBRATION_SET, 9, plain)
        neutral = crypto.key[2:] + crypto.key[:2]
        self.assertEqual(wire[6:], bytes(a ^ b for a, b in zip(neutral, plain)))
        self.assertEqual(
            protocol.parse_control(crypto, wire).payload,
            protocol.encode_calibration((0, 0, 0, 10)),
        )

    def test_every_supported_integer_roundtrips_with_saturated_f(self):
        for value in range(-15, 16):
            offsets = (value, -value, value, -value)
            self.assertEqual(
                protocol.decode_calibration(protocol.encode_calibration(offsets)),
                offsets,
            )

    def test_invalid_material_and_drafts_are_rejected(self):
        for data in (bytes(15), bytes(17),
                     bytes.fromhex("01000100") + bytes(12),
                     bytes.fromhex("00800000") + bytes(12),
                     bytes.fromhex("10000f00") + bytes(12),
                     bytes.fromhex("01010200") + bytes(12)):
            with self.assertRaises(ValueError):
                protocol.decode_calibration(data)
        for value in (-11, 11, 0.5, True, float("nan")):
            with self.assertRaises(ValueError):
                protocol.validate_offset(value)


class SettingsDevice:
    """Independent device model; stores the decrypted calibration bytes."""

    def __init__(self, client):
        self.client = client
        self.unit = 0
        self.calibration = bytes(16)
        self.commands = []
        self.drop_acks = False
        self.reject_calibration = False
        self.reject_unit = False
        self.wrong_ack_first = False
        self.corrupt_read = False
        self.frames = protocol.FrameBuffer()
        client._client.on_write = self.write
        self.seq = 0
        self.stream_task = None

    def start(self):
        self.stream_task = asyncio.create_task(self.stream())

    async def stream(self):
        while True:
            self.seq = (self.seq + 1) & 255
            self.client._handle_control(probe_packet(self.client.crypto, self.seq))
            await asyncio.sleep(0.01)

    async def stop(self):
        if self.stream_task:
            self.stream_task.cancel()
            try:
                await self.stream_task
            except asyncio.CancelledError:
                pass

    def respond(self, command, tsn, payload=b""):
        self.client._handle_control(packet(
            self.client.crypto, command, protocol.FLAG_RESPONSE, tsn, payload
        ))

    def write(self, data):
        for raw in self.frames.feed(data):
            frame = protocol.parse_control(self.client.crypto, raw)
            self.commands.append(frame)
            if frame.command == protocol.CMD_CALIBRATION_REQUEST:
                self.respond(
                    protocol.CMD_CALIBRATION_RESPONSE, frame.tsn,
                    bytes(15) if self.corrupt_read else self.calibration,
                )
            elif frame.command == protocol.CMD_UNIT_REQUEST:
                self.respond(protocol.CMD_UNIT_RESPONSE, frame.tsn, bytes([self.unit]))
            elif frame.command in (protocol.CMD_UNIT_SET, protocol.CMD_CALIBRATION_SET):
                if frame.command == protocol.CMD_UNIT_SET and not self.reject_unit:
                    self.unit = frame.payload[0]
                if frame.command == protocol.CMD_CALIBRATION_SET and not self.reject_calibration:
                    self.calibration = frame.payload
                if self.wrong_ack_first:
                    self.respond(protocol.CMD_COMMON_RESPONSE, (frame.tsn + 1) & 255)
                if not self.drop_acks:
                    # This tail is not a success/failure status.
                    self.respond(protocol.CMD_COMMON_RESPONSE, frame.tsn, b"\x0f\x28")


class SettingsClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = make_client()
        self.device = SettingsDevice(self.client)
        self.device.start()

    async def asyncTearDown(self):
        await self.device.stop()
        await self.client.stop()

    async def prime(self):
        await self.client.async_read_calibration()

    def stage(self, index, value):
        self.client.stage_offset(index, value)

    async def test_calibration_read_is_optional_and_read_only(self):
        self.device.calibration = bytes.fromhex("01000200") + bytes(12)
        self.assertEqual(await self.client.async_read_calibration(), (1, 0, 0, 0))
        self.assertTrue(self.client.calibration_valid)
        self.assertTrue(all(c.command == 0x0113 for c in self.device.commands))

    async def test_stage_and_discard_never_write(self):
        await self.prime()
        count = len(self.device.commands)
        self.stage(3, 5)
        self.assertEqual(self.client.calibration_offsets, (0, 0, 0, 0))
        self.assertEqual(self.client.staged_offsets, [None, None, None, 5])
        self.client.discard_calibration()
        self.assertEqual(self.client.staged_offsets, [None] * 4)
        self.assertEqual(len(self.device.commands), count)

    async def test_apply_freezes_drafts_while_waiting_for_other_command(self):
        await self.prime()
        self.stage(3, 5)
        await self.client._command_lock.acquire()
        task = asyncio.create_task(self.client.async_apply_calibration())
        await asyncio.sleep(0)
        self.assertTrue(self.client.calibration_busy)
        with self.assertRaises(client_module.BMT01CommandError):
            self.stage(3, 2)
        with self.assertRaises(client_module.BMT01CommandError):
            self.client.discard_calibration()
        self.client._command_lock.release()
        await task
        self.assertEqual(self.client.calibration_offsets, (0, 0, 0, 5))

    async def test_cancelled_apply_never_writes_or_leaves_busy_state(self):
        await self.prime()
        self.stage(3, 5)
        count = len(self.device.commands)
        await self.client._command_lock.acquire()
        task = asyncio.create_task(self.client.async_apply_calibration())
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.client._command_lock.release()
        self.assertFalse(self.client.calibration_busy)
        self.assertEqual(len(self.device.commands), count)

    async def test_cancel_after_calibration_write_invalidates_old_readback(self):
        await self.prime()
        self.stage(3, 5)
        task = asyncio.create_task(self.client.async_apply_calibration())
        while True:
            data = await asyncio.wait_for(self.client._client.written.get(), 1)
            if data[:2] == bytes.fromhex("1101"):
                break
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(self.client.calibration_valid)
        self.assertIsNone(self.client.calibration_offsets)
        self.assertEqual(await self.client.async_read_calibration(), (0, 0, 0, 5))

    async def test_cancel_after_unit_write_invalidates_old_unit(self):
        self.client.unit = 0
        task = asyncio.create_task(self.client.async_set_unit(1))
        data = await asyncio.wait_for(self.client._client.written.get(), 1)
        self.assertEqual(data[:2], bytes.fromhex("1b01"))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(self.client.unit)
        self.assertEqual(await self.client.async_read_unit(), 1)

    async def test_apply_rereads_and_preserves_untouched_remote_offsets(self):
        await self.prime()
        self.stage(3, 2)
        # Change on the device after the UI draft was made.
        self.device.calibration = bytes.fromhex("03800580000000000000000000000000")
        await self.client.async_apply_calibration()
        self.assertEqual(self.client.calibration_offsets, (-3, 0, 0, 2))
        self.assertEqual(self.client.staged_offsets, [None] * 4)
        self.assertEqual(self.device.calibration.hex(), "03800580000000000000000002000400")
        commands = [c.command for c in self.device.commands[-3:]]
        self.assertEqual(commands, [0x0113, 0x0111, 0x0113])
        self.assertEqual(len({c.tsn for c in self.device.commands[-3:]}), 3)

    async def test_apply_all_drafts_in_one_write(self):
        await self.prime()
        for i, value in enumerate((1, -1, 10, -10)):
            self.stage(i, value)
        await self.client.async_apply_calibration()
        self.assertEqual(self.client.calibration_offsets, (1, -1, 10, -10))
        self.assertEqual(sum(c.command == 0x0111 for c in self.device.commands), 1)
        writes = [data for data, _ in self.client._client.writes
                  if data[:2] == bytes.fromhex("1101")]
        self.assertEqual(len(writes), 1)
        self.assertEqual(len(writes[0]), 22)

    async def test_calibration_rejects_small_no_response_link_without_partial_write(self):
        await self.prime()
        self.stage(3, 5)
        self.client._client.characteristic.properties = ("write-without-response",)
        with self.assertRaises(client_module.BMT01CommandError):
            await self.client.async_apply_calibration()
        self.assertFalse(any(c.command == 0x0111 for c in self.device.commands))
        self.assertEqual(self.device.calibration, bytes(16))
        self.assertEqual(self.client.last_error_code, "calibration_write_size_unsupported")

    async def test_ack_loss_reads_back_without_repeating_calibration_write(self):
        await self.prime()
        self.stage(3, 5)
        self.device.drop_acks = True
        with patch.object(client_module, "RESPONSE_TIMEOUT", 0.01):
            await self.client.async_apply_calibration()
        self.assertEqual(self.client.calibration_offsets, (0, 0, 0, 5))
        self.assertEqual(sum(c.command == 0x0111 for c in self.device.commands), 1)
        self.assertGreater(self.client.command_timeouts, 0)

    async def test_mismatch_keeps_drafts_and_reports_actual_readback(self):
        await self.prime()
        self.stage(3, 5)
        self.device.reject_calibration = True
        with self.assertRaises(client_module.BMT01CommandError):
            await self.client.async_apply_calibration()
        self.assertEqual(self.client.calibration_offsets, (0, 0, 0, 0))
        self.assertEqual(self.client.staged_offsets[3], 5)
        self.assertEqual(self.client.last_error_code, "calibration_verify_mismatch")
        self.assertFalse(self.client.calibration_busy)

    async def test_invalid_fresh_read_prevents_write(self):
        await self.prime()
        self.stage(3, 5)
        self.device.corrupt_read = True
        with self.assertRaises(client_module.BMT01CommandError):
            await self.client.async_apply_calibration()
        self.assertFalse(self.client.calibration_valid)
        self.assertFalse(any(c.command == 0x0111 for c in self.device.commands))
        self.assertEqual(self.client.staged_offsets[3], 5)

    async def test_preserve_existing_offset_outside_draft_range(self):
        self.device.calibration = bytes.fromhex("0f000f00") + bytes(12)
        await self.prime()
        self.stage(3, 1)
        await self.client.async_apply_calibration()
        self.assertEqual(self.client.calibration_offsets, (15, 0, 0, 1))

    async def test_unit_switch_verifies_both_directions_and_keeps_celsius(self):
        await self.client.async_read_unit()
        for target in (1, 0):
            await self.client.async_set_unit(target)
            self.assertEqual(self.client.unit, target)
            self.assertEqual(self.client.probes[0], 26.0)
        self.assertEqual(self.device.calibration, bytes(16))
        self.assertFalse(any(c.command == 0x0111 for c in self.device.commands))

    async def test_unit_mismatch_uses_verified_actual_state(self):
        self.device.reject_unit = True
        with self.assertRaises(client_module.BMT01CommandError):
            await self.client.async_set_unit(1)
        self.assertEqual(self.client.unit, 0)
        self.assertEqual(self.client.last_error_code, "unit_verify_mismatch")

    async def test_unit_ack_loss_still_verifies(self):
        self.device.drop_acks = True
        with patch.object(client_module, "RESPONSE_TIMEOUT", 0.01):
            await self.client.async_set_unit(1)
        self.assertEqual(self.client.unit, 1)
        self.assertEqual(sum(c.command == 0x011B for c in self.device.commands), 1)

    async def test_wrong_common_reply_does_not_finish_pending_command(self):
        self.device.wrong_ack_first = True
        self.device.drop_acks = True
        with patch.object(client_module, "RESPONSE_TIMEOUT", 0.01):
            await self.client.async_set_unit(1)
        self.assertEqual(self.client.command_timeouts, 1)
        self.assertEqual(self.client.unit, 1)

    async def test_settings_commands_are_serialized_with_battery(self):
        # Give the fake device its existing battery operation too.
        old_write = self.device.write
        def write(data):
            # A battery request fits a single packet.
            if data[:2] == bytes.fromhex("0101"):
                frame = protocol.parse_control(self.client.crypto, data)
                self.device.respond(0x0102, frame.tsn, b"\x64")
            else:
                old_write(data)
        self.client._client.on_write = write
        battery, unit = await asyncio.gather(
            self.client.async_request_battery(), self.client.async_read_unit()
        )
        self.assertEqual((battery, unit), (100, 0))

    async def test_disconnect_clears_drafts_and_verified_settings(self):
        await self.prime()
        self.stage(3, 5)
        self.client._on_disconnect(self.client._client)
        self.assertIsNone(self.client.calibration_offsets)
        self.assertIsNone(self.client.unit)
        self.assertEqual(self.client.staged_offsets, [None] * 4)

    async def test_invalid_inputs_never_reach_device(self):
        await self.prime()
        count = len(self.device.commands)
        for value in (11, -11, 1.5, True):
            with self.assertRaises(ValueError):
                self.client.stage_offset(0, value)
        with self.assertRaises(ValueError):
            await self.client.async_set_unit(2)
        self.assertEqual(len(self.device.commands), count)

    async def test_diagnostics_do_not_export_credentials_or_key_material(self):
        await self.prime()
        encoded = json.dumps(self.client.diagnostics())
        self.assertNotIn("synthetic-test-key", encoded)
        self.assertNotIn(self.client.crypto.key.hex(), encoded)
        self.assertNotIn(self.client.address, encoded)
        self.assertNotIn("calibration_material", encoded)
        self.assertIn("calibration_offsets_c", encoded)

    async def test_rejected_authentication_starts_key_repair(self):
        self.client._entry = Mock()
        with patch.object(self.client, "_session",
                          side_effect=client_module.BMT01AuthError("rejected")):
            await self.client._run()
        self.client._entry.async_start_reauth.assert_called_once_with(self.client.hass)
        self.assertEqual(self.client.session_state, "reauth_required")

