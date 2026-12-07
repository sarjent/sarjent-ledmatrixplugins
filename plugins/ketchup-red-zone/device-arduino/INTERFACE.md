# Ketchup Device Interface

**Version:** 0.11.0 (2026-12-04)

This file is the shared contract between the hardware side and the plugin side. Both sides build against this version. If you change anything in this file, bump the version and say which side needs to update.

Owners:
- **Hardware (wiring, pins, power, firmware internals):** hardware agent
- **Plugin (Pi-side behavior, config, event mapping):** plugin agent
- **Shared sections** (endpoints, config keys, states): either side may propose a change. The user approves it before the file is edited.

---

## 1. Hardware

| Part | Detail |
|---|---|
| Controller | ELEGOO ESP32 dev board, ESP-WROOM-32, USB-C |
| LED strip | WS2812B-type, 5V, 160 pixels/m, GRB order, 800 kHz. Pixel count is set by `led_count`. |
| LED data pin | GPIO23, through a 3.3V→5V level shifter (SN74AHCT125 or similar) |
| Data resistor | 330 Ω in series at the strip's DIN |
| Strip power filter | 1,000 µF / 10 V across the strip's 5V and GND |
| Servo | ZOSKAY 25 kg/0.13 s metal-gear digital servo, 6.8 V rated, 20 kg control-angle-180 variant. 0–180° control. |
| Servo signal pin | GPIO25 (yellow lead). Confirmed by the user. |
| Servo drive | Plain LEDC PWM at 50 Hz, no servo library. Angle mapping 0° = 600 µs, 180° = 2500 µs (10.56 µs per degree). Pulses limited to 300–2700 µs. |
| Power | 5V. Plan is a 5V / 5A supply. A 5V / 3A USB-C charger is **not** enough for the servo at stall. Open item. |
| Grounds | ESP32, LED strip, and servo share ground |

Mechanical:
- The bottle rotates on a bearing-mounted 8 mm shaft. The servo drives it through a pushrod from a printed cradle on the fixed wall backer.
- **Bottle angle reference (clock face, viewed from the front):** rest is **12 o'clock = 0°**, upright. The pour travels **counter-clockwise to 8 o'clock = 120°**. The rest and pour angles are set by `servo_upright_deg` and `servo_pour_deg` during calibration, not by firmware. The firmware only sends servo degrees, so the direction of travel depends on how the horn and pushrod are mounted. Record which way the servo angle needs to go to reach 8 o'clock.
- Servo angle and bottle angle are not 1:1. Calibrate on the bench and record the angle pairs in this file.
- **Calibrated (2026-12-03):** rest (level) = servo **44°** (about 1064 µs). Pour = servo **164°** (about 2331 µs), 120° from rest. On this mounting, increasing servo angle turns the bottle counter-clockwise, toward the pour. `servo_min_deg` = -9.

---

## 2. Endpoints

Base URL: `http://<device_host>:<device_port>` (port 80 by default). Bodies are JSON.

| Method | Path | Success | Errors | Purpose |
|---|---|---|---|---|
| GET | `/status` | 200 `{state, busy, servo_enabled, servo_angle, led_count, wifi_connected, ip, rssi, hostname}` | — | Read state and network health for logging and checks |
| POST | `/pour` | 200 `{"ok":true}` | 409 `{"ok":false,"error":"busy"}` | Start a pour. Dropped if busy. Not queued. |
| POST | `/reset` | 200 `{"ok":true}` | — | Return upright now. Lights go to the idle setting immediately. Always accepted. |
| POST | `/config` | 200 `{"ok":true}` | 400 bad JSON, 409 busy | Apply settings. Partial bodies allowed. Saved to flash. |
| POST | `/test/leds` | 200 `{"ok":true}` | 409 busy | Run the pour lights for 6 s. Servo not touched. |
| POST | `/test/servo` | 200 `{"ok":true}` | 403 servo disabled, 409 busy | Move to pour and back. Lights off. |
| POST | `/ambient/on` | 200 `{"ok":true}` | — | Game-schedule ambient on. Lights show dim red at `idle_brightness`. Sent by the plugin 15 minutes before kickoff. |
| POST | `/ambient/off` | 200 `{"ok":true}` | — | Game-schedule ambient off. Lights stay on if Alexa has them on. |
| POST | `/calibrate/nudge` | 200 `{ok, upright_deg, pour_deg}` | 400 bad body, 409 busy | Body `{"target":"rest"\|"pour","deg":2}`. Moves the rest or pour angle by `deg`. Positive is counter-clockwise (the pour direction). Saved to flash. |
| Alexa | "Ketchup Lights" | — | — | Espalexa device on the LAN. On/off only. Stays on until turned off. Separate flag from `/ambient`. |

Rules:
- `/pour` only starts from `IDLE`. Anything received while moving is refused with 409, with no queue.
- `/config` is refused while not `IDLE`. The plugin retries.

---

## 3. Config keys

These names are the contract. The plugin sends only the keys listed here (`DEVICE_CONFIG_KEYS` in `manager.py`). Any key not sent keeps its current value on the device.

| Key | Type | Device default | Range / values | Meaning |
|---|---|---|---|---|
| `led_count` | int | 160 | 1–600 | Pixels on the strip |
| `red_pixels_start` | int | 5 | 0..led_count-1 | First red pixel (0-based, inclusive) |
| `red_pixels_end` | int | 159 | 0..led_count-1 | Last red pixel (inclusive) |
| `white_pixels_start` | int | 0 | 0..led_count-1 | First white pixel behind the cap |
| `white_pixels_end` | int | 4 | 0..led_count-1 | Last white pixel behind the cap |
| `max_brightness` | float | 0.25 | 0–1 | Red brightness during a pour. Power cap. |
| `white_brightness` | float | 0.15 | 0–1 | White brightness during a pour |
| `idle_lights` | string | `"off"` | `"off"` or `"dim"` | Lights between events |
| `idle_brightness` | float | 0.16 | 0–1 | Dim red level for ambient and for `idle_lights` `"dim"` (about 40 of 255) |
| `boost_pixels_start` | int | 90 | 0..led_count-1 | First pixel that gets extra brightness in every mode |
| `boost_pixels_end` | int | 100 | 0..led_count-1 | Last pixel (inclusive) that gets extra brightness |
| `boost_brightness` | float | 0.05 | 0–1 | Added to the normal level for boost pixels (pour, white, ambient, idle dim). Capped at 1. |
| `servo_enabled` | bool | false | — | Allow servo motion. Keep false until calibrated. |
| `servo_upright_deg` | float | 0 | 0–180 | Servo angle, bottle upright |
| `servo_pour_deg` | float | 90 | 0–180 | Servo angle that gives 120° bottle travel. Calibrate. |
| `servo_min_deg` | float | -9 | -90–180 | Hard lower limit for servo motion. -9° = 505 µs, the lowest position above the servo's 500 µs limit. |
| `servo_max_deg` | float | 180 | 0–180 | Hard upper limit for servo motion |
| `pour_move_seconds` | float | 5.5 | 1–30 | Time to travel rest → pour. Speed is travel ÷ this time. |
| `return_move_seconds` | float | 5.5 | 1–30 | Time to travel pour → rest. Same pace as the pour by default. |
| `lights_off_seconds` | float | 0.5 | 0–10 | Lights go off this long before the return starts |
| `pour_hold_seconds` | float | 120 | 0–3600 | Time the bottle stays in the pour position before returning to zero. The lights stay on for this time. `/test/servo` uses 2 s instead. |

Notes:
- The device clamps values into range. It doesn't reject them.
- Pixel ranges are inclusive. A range where start > end lights nothing.
- Plugin-side keys (`device_host`, `device_port`, `live_priority`, `blink_period_seconds`, polling settings) are never sent to the device.

---

## 4. Device states

| State | Entered by | Leaves to |
|---|---|---|
| `idle` | Startup, end of return, LED test end | `moving` (via `/pour`), `led_test` (via `/test/leds`) |
| `moving` | `/pour` or `/test/servo` | `holding` when the servo reaches pour angle after `pour_move_seconds` (timed the same when the servo is disabled) |
| `holding` | Arrival at pour angle | `returning` after `pour_hold_seconds`, or `lights_off` at once on `/reset` (red zone exit or game end). `/test/servo` returns after 2 s. |
| `returning` | End of hold (lights stay on), or end of `lights_off` after a reset | After a hold: `resting_lit` when the servo reaches upright. After a reset: `idle`. The servo test ends at `idle`. |
| `resting_lit` | End of a normal return | Bottle is at zero, lights and RED ZONE banner stay on. Waits for `/reset`, which goes to `idle` at once with no servo movement. A new `/pour` is accepted here, in case a reset was missed. |
| `lights_off` | `/reset` while moving or holding | `returning` after `lights_off_seconds`. The servo returns at the same pace as a normal pour. |
| `led_test` | `/test/leds` | `idle` after 6 s |

Lights:
- `moving`, `holding`, and `led_test` show the pour pattern.
- `resting_lit` shows the pour pattern. Lights stay on until `/reset`.
- `lights_off` shows the idle pattern.
- `returning` shows the idle pattern.
- `idle` shows the idle pattern (off, or dim per `idle_lights`).
- `/test/servo` never shows lights.

---

## 5. Plugin behavior (what the device can rely on)

| Plugin event | Sent to device | Notes |
|---|---|---|
| `redzone_enter` | `POST /pour` | One pour per red zone entry |
| `redzone_exit` | `POST /reset` | Immediate |
| `game_end` | `POST /reset` | Immediate |

- No retries for pour or reset. A 409 or a timeout is logged and dropped.
- Settings are pushed on Pi startup and after any plugin config change. If the push fails, the plugin retries every 60 s.
- The plugin's request timeout is 2 s for pour and reset, and 5 s for config.
- On startup, the plugin records the current red zone state silently. It does not send a pour for a red zone that was already in progress.

---

## 6. Open items

| Item | Owner | Status |
|---|---|---|
| Servo signal pin: GPIO25 confirmed. Bench sketch `servo_bench` uses it. Not yet powered. | Hardware | Open, pending bench power-up |
| Servo travel mapping: servo degrees to bottle degrees, with rest at 12 o'clock and pour at 8 o'clock (counter-clockwise, 120°) | Hardware | Open, bench calibration |
| Power supply: 5V / 5A vs 3A. Measure stall current at 5 V. | Hardware | Open |
| Confirm which end of the strip is the cap (default white pixels are 0–4) | Hardware | Open |
| Confirm `is<float>()` accepts integer JSON values in `/config` | Hardware (firmware) | To verify with smoke test |
| Pour on touchdown only vs every red zone entry | Plugin / user | Decided: every entry |
| Exit resets immediately | Plugin / user | Decided: yes |
| Lights off between events | Plugin / user | Decided: off by default, dim available |

---

## 7. Change log

- **0.10.5 (2026-12-03):** `/config` no longer re-initializes the LED driver. A second `strip.begin()` stopped the LED output until the next reboot, so the strip went dark after any settings push, including the plugin's push on connect. The strip is now resized only when `led_count` changes. Verified: LED test and pour lights work after a settings push.
- **0.10.4 (2026-12-03):** Alexa discovery fixed. Espalexa is given the existing web server, so the device adds a not-found hook that passes Hue API requests (`/api/...`) to Espalexa. Timing fix: the state machine takes a fresh timestamp each loop, and step timing can't run backwards, so the pour no longer jumps to the target. Verified: Alexa on/off works and the pour takes about 6 s.
- **0.10.3 (2026-12-03):** the ESP32Servo library is removed. The servo is driven by plain LEDC PWM at 50 Hz (the bench method), with pulses limited to 300–2700 µs.
- **0.10.2 (2026-12-03):** angle mapping moved so 0° = 600 µs and 180° = 2500 µs. Every position stays at or above the servo's 500 µs lower limit. `servo_min_deg` default -9. Rest and pour calibrated to 44° and 164°.
- **0.10.1 (2026-12-03):** servo attach range 300–2700 µs so pulses below 500 µs reach the servo. `servo_min_deg` default -10 (389 µs). Without the wider attach range, the library clamped small counter-clockwise steps to 0°.
- **0.10.0 (2026-12-03):** servo written as pulse widths on the 500–2500 µs scale (0° = 500 µs, 180° = 2500 µs), so angles can go below 0. `servo_min_deg` default is -45. The bench test used the same scale.
- **0.9.0 (2026-12-03):** `/calibrate/nudge` lets rest or pour be trimmed by a few degrees from the app side, without moving the horn. Positive is counter-clockwise.
- **0.8.0 (2026-12-03):** ambient lights. `/ambient/on` and `/ambient/off` from the game schedule, plus an Alexa device "Ketchup Lights" (Espalexa). Two separate flags, so the game schedule can't turn off lights set from Alexa. Dim red default raised to 0.16 for ambient and idle. Pour stays at 0.25.
- **0.7.0 (2026-11-30):** `/status` adds `wifi_connected`, `ip`, `rssi`, and `hostname`. The device advertises `ketchup-device.local` over mDNS. Serial output reports connect, drop, and reconnect attempts.
- **0.6.1 (2026-11-30):** servo signal pin changed from GPIO18 to GPIO25, approved by the user. Production firmware `SERVO_PIN` updated to match.
- **0.6.0 (2026-11-30):** after the hold, the bottle returns to zero but the lights stay on until the red zone exit or game end. New `resting_lit` state. `/reset` from `resting_lit` turns the lights off at once with no servo movement.
- **0.5.0 (2026-11-30):** the pour holds for `pour_hold_seconds` (default 120 s), then returns to zero. `pour_max_seconds` is removed, since the hold timer now covers a lost reset. A red zone exit or game end turns the lights off at once and returns the bottle only if it's still tilted.
- **0.4.0 (2026-11-30):** the pour now holds until `/reset` (red zone exit or game end), not for a fixed time. `pour_hold_seconds` is removed. `pour_max_seconds` remains the safety limit. `/test/servo` still returns after 2 s.
- **0.3.0 (2026-11-30):** slow servo motion. `servo_speed_deg_per_s` is replaced by `pour_move_seconds` and `return_move_seconds` (5.5 s each), plus `lights_off_seconds` (0.5 s). New `lights_off` state: after a pour or a reset, the lights go off first, then the bottle returns at the same pace.
- **0.2.1 (2026-11-28):** clarified the bottle angle reference. Rest is 12 o'clock (0°), and the pour goes counter-clockwise to 8 o'clock (120°). The rest angle is not slightly past 0°.
- **0.2.0 (2026-11-28):** servo confirmed as ZOSKAY 25 kg/0.13 s (DS3218MG removed). Pour target set to 120° bottle travel, with the upright rest position allowed slightly past 0°. Servo pin GPIO18 kept, pending bench test.
- **0.1.0 (2026-11-28):** first version. Arduino sketch `ketchup_device/ketchup_device.ino`, plugin `effects.py` and `manager.py`, 160-pixel default.
