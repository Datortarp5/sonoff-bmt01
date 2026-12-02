<img src="custom_components/sonoff_bmt01/brand/icon@2x.png" alt="" width="128" align="right">

# Sonoff BMT01 BBQ Thermometer for Home Assistant

A Home Assistant custom integration for the **SONOFF BMT01** Bluetooth BBQ meat thermometer. It connects directly over Bluetooth (local adapter or ESPHome Bluetooth proxy), with no cloud and no eWeLink app needed after setup.

> **Unofficial.** Sonoff does not publish the BMT01 protocol. This integration is based on community reverse engineering and is not affiliated with or supported by SONOFF / ITEAD.

## Features

- Live temperature for all **4 probes**, pushed by the thermometer about **every 2 seconds**
- Per-probe **status** (`ok`, `not_connected`, `too_high`, `too_low`, `invalid`)
- **Battery** level
- **Connected** status, so you can alert when the thermometer drops off
- Verified **device display unit** selection (Celsius/Fahrenheit)
- Per-probe **stored calibration offsets** and separate drafts with an explicit **Apply calibration** button
- **Key replacement** without recreating entities, plus credential-free **diagnostics**
- Works through **ESPHome Bluetooth proxies**, giving whole-house range
- Automatic reconnect when the thermometer is switched back on

## Requirements

- Home Assistant **2025.2** or newer (the integration icon shows from **2026.3**)
- A **connectable** Bluetooth path to the thermometer, either:
  - an ESPHome Bluetooth proxy in **active** mode (recommended), or
  - a Bluetooth adapter on the Home Assistant host
- The thermometer **paired once in the eWeLink app**. This is only to obtain its key; see below.
- The **eWeLink app closed** while Home Assistant is connected. The BMT01 accepts only one connection at a time.

ESPHome proxy configuration:

```yaml
esp32_ble_tracker:
  scan_parameters:
    active: true

bluetooth_proxy:
  active: true
```

## Step 1: Get the eWeLink key

The thermometer only sends data after a challenge-response handshake encrypted with your **eWeLink account `apikey`**. No phone root is needed. The easiest way to get it is through [AlexxIT SonoffLAN](https://github.com/AlexxIT/SonoffLAN), which caches your eWeLink device list on your Home Assistant server.

1. Install **Sonoff LAN** from HACS, restart, then add the **Sonoff** integration. Log in with the eWeLink account the BMT01 is paired to.
2. Open the **Terminal & SSH** app (add-on) and run:

   ```bash
   jq '.. | objects | select((.productModel? // "") == "BMT01" or ((.name? // "") | test("bmt|thermo|bbq";"i"))) | {name, deviceid, productModel, apikey, devicekey}' /config/.storage/sonoff/*.json
   ```

3. Note the raw account `apikey` (UUID format) and the `deviceid`. The integration derives MD5 itself: do not paste an already-derived digest. Device-key authentication was observed during pairing, but is not a guaranteed alternative for normal bound operation.
4. You can remove SonoffLAN afterwards if you don't otherwise use it.

> Treat the key like a password: it belongs to your eWeLink account.

> The `mac` / `apmac` values in the eWeLink data are **not** the Bluetooth address. The config flow finds the right one for you.

## Step 2: Install

### HACS (custom repository)

1. HACS → ⋮ → **Custom repositories**
2. Add `https://github.com/Datortarp5/sonoff-bmt01`, category **Integration**
3. Download **Sonoff BMT01 BBQ Thermometer**, then restart Home Assistant

### Manual

Copy `custom_components/sonoff_bmt01` into `/config/custom_components/`, then restart Home Assistant.

## Step 3: Add the thermometer

1. Switch the BMT01 on and **close the eWeLink app**.
2. **Settings → Devices & services → Add integration → Sonoff BMT01 BBQ Thermometer**.
3. **Bluetooth address**: pick the device named `ck_<deviceid>` from the list, or type the address shown for it under *Settings → Devices & services → Bluetooth → Advertisement monitor*.
4. **eWeLink key**: paste the `apikey`.

Within a few seconds the **Connected** sensor turns on and the probes start reporting.

## Entities

One device, **BMT01**, with the entities below (entity IDs are the defaults).

| Entity | Example ID | Unit | Updates | Notes |
|---|---|---|---|---|
| Probe 1–4 | `sensor.bmt01_probe_1` | °C | ~every 2 s | Unavailable unless that probe reports a temperature |
| Probe 1–4 status | `sensor.bmt01_probe_1_status` | – | ~every 2 s | See the status values below |
| Battery | `sensor.bmt01_battery` | % | on connect, then every 30 min | Diagnostic; keeps its last value while the thermometer is off |
| Connected | `binary_sensor.bmt01_connected` | – | on change | Diagnostic; on after authentication and sync |
| Connection stage | `sensor.bmt01_connection_stage` | – | on change | Connecting, authenticating, syncing, ready, disconnected or reauth required |
| Device temperature unit | `select.bmt01_device_temperature_unit` | – | verified readback | Changes the thermometer display, not HA sensor units |
| Probe 1–4 offset | `sensor.bmt01_probe_1_offset` | °C difference | readback | Actual stored offset, never an optimistic draft |
| Probe 1–4 offset draft | `number.bmt01_probe_1_offset_draft` | °C difference | local edits | Integer -10..10; editing sends nothing to the device |
| Apply calibration | `button.bmt01_apply_calibration` | – | explicit press | Fresh read, one table write, then verification |
| Discard calibration drafts | `button.bmt01_discard_calibration_drafts` | – | explicit press | Clears local drafts without writing |
| Refresh device settings | `button.bmt01_refresh_device_settings` | – | explicit press | Reads current unit and calibration again |

### Device settings and calibration

After sync, the integration attempts read-only calibration and unit requests.
Telemetry keeps working if either optional read fails. Use **Refresh device
settings** to retry. Unit changes are shown only after a readback confirms the
actual device setting. Probe temperature sensors always remain native Celsius;
Home Assistant can convert those sensors to your preferred display unit.

To calibrate, edit one or more **offset draft** numbers, then press **Apply
calibration** once. These values are absolute stored offsets, not increments.
For example, choosing +2 replaces that probe's offset with +2 °C.
The operation rereads the complete table, preserves probes without explicit
drafts, writes one table, and checks its readback using a new telemetry ticket.
Stored-offset sensors report decoded device readback only. Offset units are
temperature differences and intentionally have no temperature device class.

An unrecognized calibration layout prevents writes. A lost acknowledgement
causes a verification read, not an automatic second write. Failed verification
keeps your drafts; inspect the actual-offset sensors before trying again.
Drafts are discarded on disconnect/reload and never replayed automatically.
Supported stored offsets outside the draft range are preserved on untouched
probes. The Fahrenheit companion saturates at +/-15, as in the validated
Arduino implementation; draft and readback values are always Celsius.

These settings commands were validated in the earlier standalone client and
Arduino implementation. Their HA/ESPHome-proxy port still needs real-device
testing; offline tests are not hardware validation.

### Replacing a key and downloading diagnostics

Use the integration entry's **Reconfigure** action to enter a replacement raw
account apikey after rebinding. A rejected authentication also opens HA's
reauthentication flow. The replacement is saved and the integration reloads;
the next BLE handshake validates it. Existing device/entity identities remain.
An offline device can therefore accept a replacement key, but it does not mean
that key has been successfully authenticated yet.

Download diagnostics from the integration entry for connection stage, telemetry
age, attempt/timeout counters, error codes, unit and offset validity. The
download uses an explicit whitelist: it excludes account keys, MD5 bytes,
calibration wire material, Bluetooth address and raw notifications.

### Probe status values

The status values are passed through exactly as the thermometer reports them:

| Status | Meaning |
|---|---|
| `ok` | Probe connected; its temperature is in the Probe sensor |
| `not_connected` | No probe plugged into that socket |
| `too_high` | Above the measurable range (shown as `HHH` on the display) |
| `too_low` | Below the measurable range, e.g. a probe in a freezer |
| `invalid` | The thermometer reported an invalid reading |

### Timings

| What | Interval |
|---|---|
| Probe temperatures | Pushed by the thermometer about every 2 s, no polling |
| Battery | First read after the optional settings reads, then every 30 min (retries every 60 s on failure) |
| Reconnect | After 5 s, 10 s, 30 s, then every 60 s while the thermometer is off or out of range |

## Good to know

- **One connection only.** While Home Assistant is connected, the eWeLink app can't connect, and vice versa. If you open the app, Home Assistant reconnects once the app lets go.
- **Proxy slot.** The thermometer holds one of the proxy's connection slots (an ESPHome proxy has 3 by default) for as long as it's on.
- **Battery.** A permanent connection uses more power than occasional app use. Switch the thermometer off when you're not cooking.
- **Temperatures are whole °C**, which is the thermometer's resolution. Display °F by changing the entity's unit in Home Assistant; the device's own unit setting isn't used.
- **Fresh readings.** Probe readings are cleared on disconnect and reconnect. A connection that stops delivering valid probe frames for 20 seconds is closed and retried.
- **Cooking alerts.** Build target-temperature alerts in Home Assistant automations or Node-RED using the Probe sensors. The thermometer's built-in alarm settings aren't supported.

## Not supported (yet)

Setting the on-device alarms and reading on-device history. Their formats still
need further capture and validation.

## Troubleshooting

Enable debug logging on the integration card (⋮ → **Enable debug logging**), reproduce the problem, then disable it to download the log.

| Log message | Fix |
|---|---|
| `not in range of any connectable adapter or proxy` | Thermometer off or out of range, or the proxy isn't in active mode |
| `authentication timed out` | The eWeLink app is still connected; close it |
| Authentication rejected / key repair | Replace the raw apikey using Reconfigure or the reauthentication flow; check which account the thermometer is currently bound to |

## Credits

Built on the reverse-engineering work in the Home Assistant Community threads [Sonoff BMT01](https://community.home-assistant.io/t/sonoff-bmt01/799673) and [Sonoff BMT01 – second try](https://community.home-assistant.io/t/sonoff-bmt01-second-try/1009262). Thanks especially to **plans-coding** (authentication and protocol from the eWeLink app), **Greywood** (command tickets and the apikey discovery), and **dennyreiter** (first GATT mapping).

## License

MIT, see [LICENSE](LICENSE).

## Development tests

Run the offline suite with Python 3.12 or newer:

```bash
python -m pip install cryptography
python -m unittest discover -s tests -v
```

The suite executes the protocol and BLE client with synthetic keys and a fake
Bluetooth link. It covers framing, authentication results, sync, request/reply
matching, sequence reuse, reconnect cleanup and telemetry timeouts. Home
Assistant imports are stubbed; these tests do not replace testing on Home
Assistant with a real local adapter and an active ESPHome proxy.

The validated probe format is decoded once using MD5(key), then read as four
little-endian Celsius words. Unsupported frames are rejected rather than
automatically trying a second mask. Additional firmware formats need explicit
packet fixtures before being enabled.

CI also imports every integration platform with the declared minimum Home
Assistant version installed. This checks real API imports, not a running HA
server, frontend behavior or Bluetooth hardware.
