# Ketchup device firmware (Arduino)

Runs the Ketchup bottle's LED strip and servo on one ESP32. The Pi's plugin sends HTTP commands. The device owns the pattern, the servo timing, the travel limits, and the return to upright.

## Setup

1. Install the ESP32 board package in the Arduino IDE.
2. Install these libraries from the Library Manager: **Adafruit NeoPixel**, **ESP32Servo**, **ArduinoJson** (v7).
3. Copy `ketchup_device/wifi_secrets.h.example` to `ketchup_device/wifi_secrets.h` and fill in your WiFi details.
4. Open `ketchup_device/ketchup_device.ino` and upload to the ESP32.
5. Open the serial monitor at 115200 to see the device's IP address.

## Updating over WiFi

After the first USB flash, the device accepts updates over WiFi. In the Arduino IDE, choose **Tools > Port** and select the network port named `ketchup-device`. The upload asks for the `OTA_PASSWORD` from `wifi_secrets.h`.

- Add `#define OTA_PASSWORD "..."` to `wifi_secrets.h`. The sketch won't build without it.
- If an update is interrupted by a power loss, the device may not start until a successful update. Keep a USB cable handy.
- The lights go off during an update. The servo holds its last position.

## Pins

- `LED_PIN` (GPIO23): WS2812B data, through the 3.3V→5V level shifter.
- `SERVO_PIN` (GPIO25): servo signal, the yellow lead. Matches INTERFACE.md 0.6.1.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/status` | State, busy flag, servo angle, LED count |
| POST | `/pour` | Start a pour. 409 if busy, and the request is dropped |
| POST | `/reset` | Return upright now and apply the idle light setting |
| POST | `/config` | JSON settings. Partial updates allowed. 409 if busy |
| POST | `/test/leds` | Run the pour lights for 6 seconds. Servo not touched |
| POST | `/test/servo` | Move to pour and back. 403 unless `servo_enabled` is true |

The plugin pushes settings to `/config`. Settings are saved in flash, so they survive a reboot.

## Safety defaults

- `servo_enabled` starts **false**. Nothing moves until you turn it on.
- `max_brightness` starts at 0.25, which keeps the red pour within the USB-C power budget. Raise it only after measuring current.
- The pour always ends after `pour_hold_seconds` (default 120 s), even if the Pi never sends a reset.

## Calibration (bench, before the bottle is mounted)

1. Confirm `/test/leds` lights the expected pixels and colors.
2. With `servo_enabled` set to true and the bottle detached, set `servo_upright_deg`, `servo_pour_deg`, `servo_min_deg`, and `servo_max_deg` until the horn travels without binding.
3. Mount the bottle and check the bottle reaches about 120° of travel at `servo_pour_deg`.
4. Test `/test/servo` and confirm the return to upright.
