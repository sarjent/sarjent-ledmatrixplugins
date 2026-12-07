# Ketchup Red Zone

When the Pittsburgh Steelers enter the red zone with the ball, the LEDMatrix shows a blinking **RED ZONE** banner (interrupting the Vegas ticker), the strip lights up, and the bottle pours. The bottle stays in the pour position for `pour_hold_seconds` (2 minutes by default), then returns to zero. The lights and banner stay on through the return. When the drive leaves the red zone or the game ends, the lights turn off and the banner stops. The bottle is already at zero, so it doesn't move. The Vegas ticker resumes where it was.

## How it works

- The Steelers are fixed as **PIT**. Games without PIT are ignored.
- **Red zone enter** fires when PIT has possession and ESPN reports the ball in the red zone. The plugin sends `/pour`. The device lights the strip and tilts the bottle. The LEDMatrix starts the RED ZONE banner.
- **During the hold,** the lights and the banner stay on for the whole red zone stretch.
- **Red zone exit** fires when that stops being true. The plugin sends `/reset`. The lights turn off. If the bottle is still in the pour position, such as during the hold, it returns to zero at the same pace as a normal pour. If it has already returned to zero, nothing moves.
- **Game end** sends `/reset` too.
- Each red zone entry is one pour. A pour that's already moving drops any new `/pour` request, so nothing stacks.
- On startup, the plugin records the current state without firing. A restart in the red zone won't replay a pour.

A red zone exit also happens on turnovers and missed field goals, so the bottle resets mid-drive. That's the current rule.

### LEDMatrix display

- The plugin's `has_live_content()` is true for the whole red zone stretch. The display controller uses this to switch to the plugin's `ketchup_red_zone` mode and pauses Vegas. Vegas resumes when the plugin goes quiet.
- **RED ZONE** blinks in red at the **Blink Period** rate (default 1 second per cycle).
- Outside a red zone, the plugin's rotation slot is short (0.1 s) so it doesn't take screen time.

### Polling

ESPN is only polled for the Steelers' game during a live game. Otherwise the plugin does one schedule lookup every `schedule_check_minutes` (default 60). Lookups become more frequent as kickoff approaches.

| Situation | ESPN calls |
|---|---|
| No Steelers game in the next 7 days | One schedule lookup per `schedule_check_minutes` |
| Steelers kickoff within 2 hours | One lookup every 5 minutes |
| Steelers kickoff within 15 minutes | One lookup every 60 seconds |
| Steelers game live | One scoreboard call every `live_poll_seconds` (minimum 10) |
| Steelers game final | None until the next schedule lookup |

Errors back off exponentially, up to `max_backoff_seconds`.

## Duplicates, retries, and offline devices

- **Duplicate score updates:** the plugin only acts on state changes, so repeated polls send nothing.
- **Startup:** the first snapshot is recorded silently.
- **Retries:** none for pour and reset. A late pour after the play is over is worse than a missed one. Failures are logged.
- **Device busy (409):** the command is dropped and logged. Nothing is queued.
- **Device offline:** the plugin logs the failure and keeps polling.
- **Settings:** the plugin pushes its device settings on startup and after any config change. If the device is unreachable or busy, it retries every 60 seconds.

## Hardware

- **Controller:** ELEGOO ESP32 (ESP-WROOM-32, USB-C). Runs the Arduino firmware in `device-arduino/`.
- **LED strip:** WS2812B-type, 5V, 160 pixels/m. Set `led_count` to the number of pixels you use.
- **Level shifter:** 3.3V→5V shifter (SN74AHCT125 or similar) on the data line, with a 330 Ω resistor on DIN.
- **Capacitor:** 1,000 µF / 10 V across the strip's power input.
- **Servo:** ZOSKAY 25 kg/0.13 s metal-gear digital servo, 6.8 V rated, 20 kg control-angle-180 variant. Mounted in a printed cradle on the wall backer, driving a pushrod to the bottle's bearing-mounted shaft.
- **Power:** a 5V / 3A USB-C charger is the current plan, but it's probably too small. The servo is rated for 6.8 V, so at 5 V it has less torque, and it can draw well over 3 A at stall. A 5V / 5A supply is the safer choice before the servo runs in the bottle.

GPIO23 is the LED data pin, and GPIO25 is the servo signal.

## Setup

1. Install the firmware. See [device-arduino/README.md](device-arduino/README.md) for the libraries, the WiFi secrets file, and the upload steps.
2. Find the device's IP address or hostname and set it as `device_host`.
3. Enable the plugin.
4. Calibrate the servo on the bench before enabling motion. Keep `servo_enabled` **off** until the linkage and endpoints are checked.

## Configuration

See `config_schema.json`. The main settings:

- **Display:** `live_priority`, `display_duration`, `banner_color` (red by default), `banner_blink` (slow flash, on by default) and `blink_seconds` (1 s on, 1 s off by default). The letters are pixel art from `glyphs.py` (18 x 28 bitmaps, 4 px strokes), drawn at the largest whole-number size that fits the panel layout read from LEDMatrix's `config.json`, and centred. Panels too small for them use drawn block letters.
- **Testing:** `simulate_red_zone` shows the banner on a timer with no ESPN or device traffic: off for most of each `simulate_every_seconds` cycle (120 s), then on for `simulate_on_seconds` (20 s). Use it to watch the Vegas ticker pause and resume within one run of the service. Turn it off after testing.
- **Simulated game:** `simulate_game` runs a scripted Steelers game instead of ESPN, through the real tracker, bottle, lights and banner: kickoff after `simulate_game_start_delay_seconds` (30 s), then `simulate_game_cycles` (3) red zone visits of `simulate_game_red_zone_seconds` (45 s) with `simulate_game_between_seconds` (45 s) between them, then the final whistle. Needs `device_host`. Runs once per service restart. Turn it off after testing.
- **Device:** `device_host`, `device_port`.
- **Lights:** `led_count`, `red_pixels_start`/`red_pixels_end`, `white_pixels_start`/`white_pixels_end` (white is meant for pixels behind the cap), `max_brightness`, `white_brightness`, `idle_lights` (off or dim), `idle_brightness`, and `boost_pixels_start`/`boost_pixels_end`/`boost_brightness` (extra brightness for one section of the strip, in every mode).
- **Servo:** `servo_enabled`, `servo_upright_deg`, `servo_pour_deg` (about 120° of bottle travel), `servo_min_deg`, `servo_max_deg`, `pour_move_seconds` and `return_move_seconds` (default 5.5 s each, so the bottle moves slowly and returns at the same pace), `lights_off_seconds` (lights go off before the return starts), `pour_hold_seconds` (default 120 s, 2 minutes): how long the bottle stays in the pour position before it returns to zero.
- **Polling:** `live_poll_seconds`, `schedule_check_minutes`, `max_backoff_seconds`.

The pixel ranges are 0-based and inclusive. The default white range is pixels 0–4, which assumes the cap is at the start of the strip. Confirm that on the bench.

## Device endpoints

The plugin uses these. See [device-arduino/README.md](device-arduino/README.md) for the full list.

- `POST /pour`, `POST /reset`, `POST /config`, `GET /status`
- `POST /test/leds` runs the lights for 6 seconds without touching the servo.
- `POST /test/servo` runs the servo only if `servo_enabled` is on.

## Data source

ESPN public NFL scoreboard (`site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard`). No API key required.

## Sync

This plugin syncs with plugin-sync like any other plugin. It must be installed on the source Pi as well as on each destination Pi, or the destination will delete its copy during sync. The device must be reachable from every Pi where the plugin is enabled.
