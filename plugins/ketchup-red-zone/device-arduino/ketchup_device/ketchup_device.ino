/*
  Ketchup Red Zone device firmware (ESP32, Arduino IDE).

  Runs the LED strip and the servo for the Ketchup bottle. The Pi's plugin sends
  commands over HTTP. The device owns the LED pattern, servo timing, travel
  limits, and the return to upright.

  Endpoints:
    GET  /status      state and current settings, for logging
    POST /pour        start a pour. 409 if already moving; the request is dropped
    POST /reset       return upright now and apply the idle light setting
    POST /config      JSON settings (partial updates allowed). 409 if moving
    POST /test/leds   run the pour lights for 6 s, servo untouched
    POST /test/servo  move to pour and back. Refused unless servo_enabled is true
    POST /ambient/on  lights on at ambient brightness (set by the game schedule)
    POST /ambient/off lights off, unless Alexa has them on
    Alexa             "Ketchup Lights" on/off (Espalexa). Stays on until turned off.

  Libraries (Arduino Library Manager):
    Adafruit NeoPixel, ArduinoJson (v7), Espalexa

  Copy wifi_secrets.h.example to wifi_secrets.h and fill in your WiFi details.
*/

#include <WiFi.h>
#include <ESPmDNS.h>
#include <WebServer.h>
#include <Preferences.h>
#include <ArduinoOTA.h>
#include <Adafruit_NeoPixel.h>
#include <ArduinoJson.h>
#include <Espalexa.h>
#include "wifi_secrets.h"

#ifndef OTA_PASSWORD
#error "Add OTA_PASSWORD to wifi_secrets.h (see wifi_secrets.h.example)"
#endif

// ── Hardware ──────────────────────────────────────────────────────────────────
const int LED_PIN = 23;      // WS2812B data (through the 3.3V->5V level shifter)
const int SERVO_PIN = 25;    // Servo signal (contract 0.6.1). Yellow lead.
const int MAX_LEDS = 600;
const char* MDNS_HOSTNAME = "ketchup-device";  // also the OTA port name

// ── Settings (defaults; overridden by POST /config, saved in flash) ──────────
struct Settings {
  int ledCount = 160;
  int redStart = 5, redEnd = 159;
  int whiteStart = 0, whiteEnd = 4;
  float maxBrightness = 0.25f;     // red during a pour (power cap)
  float whiteBrightness = 0.15f;
  bool idleDim = false;            // false = lights off between events
  float idleBrightness = 0.16f;    // ambient and idle dim level (about 40 of 255)
  int boostStart = 90, boostEnd = 100;  // pixels that get extra brightness in every mode
  float boostBrightness = 0.05f;   // added to the normal level for the boost pixels
  bool servoEnabled = false;       // keep false until calibrated
  float uprightDeg = 0, pourDeg = 90;
  float servoMinDeg = -9, servoMaxDeg = 180;  // -9 deg = 505 us, the lowest position above the 500 us servo limit
  float pourMoveSec = 5.5f;        // time to travel rest -> pour
  float returnMoveSec = 5.5f;      // time to travel pour -> rest (same pace as the pour)
  float lightsOffSec = 0.5f;       // lights go off this long before the return starts
  float holdSec = 120;             // time the bottle stays in the pour position before returning to zero
} cfg;

// ── State machine ────────────────────────────────────────────────────────────
// RESTING_LIT: bottle back at zero, lights and RED ZONE banner still on, waiting for /reset.
enum State { IDLE, MOVING, HOLDING, LIGHTS_OFF, RETURNING, RESTING_LIT, LED_TEST };
State state = IDLE;
bool showLights = true;       // false for /test/servo
unsigned long holdMs = 120000;  // how long this pour stays tilted (servo test uses TEST_HOLD_MS)
const unsigned long TEST_HOLD_MS = 2000;
bool resetRequested = false;  // reset makes lights go idle immediately
float servoAngle = 0;
float servoTarget = 0;
unsigned long stateStartMs = 0;
unsigned long pourStartMs = 0;
unsigned long testUntilMs = 0;
unsigned long lastStepMs = 0;
unsigned long moveStartMs = 0;

// Ambient light: two separate flags, so the game schedule can't turn off lights you set from Alexa.
bool ambientByGame = false;   // POST /ambient/on and /ambient/off (the plugin's schedule)
bool ambientByAlexa = false;  // Alexa on/off
bool networkStarted = false;  // web server and Alexa device are running
bool ambientOn() { return ambientByGame || ambientByAlexa; }

Adafruit_NeoPixel strip(MAX_LEDS, LED_PIN, NEO_GRB + NEO_KHZ800);
// Servo drive: plain LEDC PWM at 50 Hz, the same as the bench test. No servo library.
const int SERVO_FREQ_HZ = 50;
const int SERVO_RES_BITS = 16;
const int SERVO_MIN_US = 300;   // lowest pulse sent (covers angles below 0)
const int SERVO_MAX_US = 2700;  // highest pulse sent
WebServer server(80);
Espalexa espalexa;
Preferences prefs;

// ── Helpers ──────────────────────────────────────────────────────────────────
float clampAngle(float a) {
  return constrain(a, cfg.servoMinDeg, cfg.servoMaxDeg);
}

const char* stateName() {
  switch (state) {
    case IDLE: return "idle";
    case MOVING: return "moving";
    case HOLDING: return "holding";
    case LIGHTS_OFF: return "lights_off";
    case RESTING_LIT: return "resting_lit";
    case RETURNING: return "returning";
    case LED_TEST: return "led_test";
  }
  return "unknown";
}

void settingsToJson(JsonDocument& d) {
  d["led_count"] = cfg.ledCount;
  d["red_pixels_start"] = cfg.redStart;
  d["red_pixels_end"] = cfg.redEnd;
  d["white_pixels_start"] = cfg.whiteStart;
  d["white_pixels_end"] = cfg.whiteEnd;
  d["max_brightness"] = cfg.maxBrightness;
  d["white_brightness"] = cfg.whiteBrightness;
  d["idle_lights"] = cfg.idleDim ? "dim" : "off";
  d["idle_brightness"] = cfg.idleBrightness;
  d["boost_pixels_start"] = cfg.boostStart;
  d["boost_pixels_end"] = cfg.boostEnd;
  d["boost_brightness"] = cfg.boostBrightness;
  d["servo_enabled"] = cfg.servoEnabled;
  d["servo_upright_deg"] = cfg.uprightDeg;
  d["servo_pour_deg"] = cfg.pourDeg;
  d["servo_min_deg"] = cfg.servoMinDeg;
  d["servo_max_deg"] = cfg.servoMaxDeg;
  d["pour_move_seconds"] = cfg.pourMoveSec;
  d["return_move_seconds"] = cfg.returnMoveSec;
  d["lights_off_seconds"] = cfg.lightsOffSec;
  d["pour_hold_seconds"] = cfg.holdSec;
}

// Applies any keys present in the object. Missing keys keep their current value.
void applyJson(JsonObjectConst o) {
  if (o["led_count"].is<int>()) cfg.ledCount = constrain(o["led_count"].as<int>(), 1, MAX_LEDS);
  if (o["red_pixels_start"].is<int>()) cfg.redStart = o["red_pixels_start"].as<int>();
  if (o["red_pixels_end"].is<int>()) cfg.redEnd = o["red_pixels_end"].as<int>();
  if (o["white_pixels_start"].is<int>()) cfg.whiteStart = o["white_pixels_start"].as<int>();
  if (o["white_pixels_end"].is<int>()) cfg.whiteEnd = o["white_pixels_end"].as<int>();
  if (o["max_brightness"].is<float>()) cfg.maxBrightness = constrain(o["max_brightness"].as<float>(), 0.0f, 1.0f);
  if (o["white_brightness"].is<float>()) cfg.whiteBrightness = constrain(o["white_brightness"].as<float>(), 0.0f, 1.0f);
  if (o["idle_lights"].is<const char*>()) cfg.idleDim = strcmp(o["idle_lights"], "dim") == 0;
  if (o["idle_brightness"].is<float>()) cfg.idleBrightness = constrain(o["idle_brightness"].as<float>(), 0.0f, 1.0f);
  if (o["boost_pixels_start"].is<int>()) cfg.boostStart = o["boost_pixels_start"].as<int>();
  if (o["boost_pixels_end"].is<int>()) cfg.boostEnd = o["boost_pixels_end"].as<int>();
  if (o["boost_brightness"].is<float>()) cfg.boostBrightness = constrain(o["boost_brightness"].as<float>(), 0.0f, 1.0f);
  if (o["servo_enabled"].is<bool>()) cfg.servoEnabled = o["servo_enabled"].as<bool>();
  if (o["servo_upright_deg"].is<float>()) cfg.uprightDeg = o["servo_upright_deg"].as<float>();
  if (o["servo_pour_deg"].is<float>()) cfg.pourDeg = o["servo_pour_deg"].as<float>();
  if (o["servo_min_deg"].is<float>()) cfg.servoMinDeg = o["servo_min_deg"].as<float>();
  if (o["servo_max_deg"].is<float>()) cfg.servoMaxDeg = o["servo_max_deg"].as<float>();
  if (o["pour_move_seconds"].is<float>()) cfg.pourMoveSec = constrain(o["pour_move_seconds"].as<float>(), 1.0f, 30.0f);
  if (o["return_move_seconds"].is<float>()) cfg.returnMoveSec = constrain(o["return_move_seconds"].as<float>(), 1.0f, 30.0f);
  if (o["lights_off_seconds"].is<float>()) cfg.lightsOffSec = constrain(o["lights_off_seconds"].as<float>(), 0.0f, 10.0f);
  if (o["pour_hold_seconds"].is<float>()) cfg.holdSec = constrain(o["pour_hold_seconds"].as<float>(), 0.0f, 3600.0f);

  // Keep the pixel ranges inside the strip.
  cfg.redEnd = constrain(cfg.redEnd, 0, cfg.ledCount - 1);
  cfg.whiteEnd = constrain(cfg.whiteEnd, 0, cfg.ledCount - 1);
  cfg.redStart = constrain(cfg.redStart, 0, cfg.ledCount - 1);
  cfg.whiteStart = constrain(cfg.whiteStart, 0, cfg.ledCount - 1);
  cfg.boostStart = constrain(cfg.boostStart, 0, cfg.ledCount - 1);
  cfg.boostEnd = constrain(cfg.boostEnd, 0, cfg.ledCount - 1);
  cfg.uprightDeg = clampAngle(cfg.uprightDeg);
  cfg.pourDeg = clampAngle(cfg.pourDeg);
}

void saveSettings() {
  JsonDocument d;
  settingsToJson(d);
  String out;
  serializeJson(d, out);
  prefs.putString("cfg", out);
}

void loadSettings() {
  String saved = prefs.getString("cfg", "");
  if (saved.length() == 0) return;
  JsonDocument d;
  if (deserializeJson(d, saved) == DeserializationError::Ok) {
    applyJson(d.as<JsonObjectConst>());
  }
}

// ── Servo ────────────────────────────────────────────────────────────────────
// Degrees to pulse width (0 deg = 600 us, 180 deg = 2500 us). Keeps every position at or above 500 us.
// Writing pulse widths directly lets angles go below 0, matching the bench test.
int angleToMicros(float angle) {
  return 600 + (int)(angle / 180.0f * 1900.0f);  // 0 deg = 600 us, 180 deg = 2500 us
}

// Sends a pulse width in microseconds to the servo, limited to the safe range.
void writeServoMicros(int us) {
  us = constrain(us, SERVO_MIN_US, SERVO_MAX_US);
  const uint32_t maxDuty = (1UL << SERVO_RES_BITS) - 1;
  const float periodUs = 1000000.0f / SERVO_FREQ_HZ;
  ledcWrite(SERVO_PIN, (uint32_t)((us / periodUs) * maxDuty));
}

void writeServo(float angle) {
  servoAngle = angle;
  if (cfg.servoEnabled) writeServoMicros(angleToMicros(angle));
}

// Bottle travel between upright and pour, in servo degrees.
float travelDeg() {
  return max(1.0f, fabs(cfg.pourDeg - cfg.uprightDeg));
}

// Moves toward servoTarget at degPerSec. Returns true when the move is finished.
// With the servo disabled, the move still takes moveSec, so the light timing is the same.
bool stepServo(unsigned long nowMs, float degPerSec, float moveSec) {
  if (!cfg.servoEnabled) {
    servoAngle = servoTarget;
    return (nowMs - moveStartMs) >= moveSec * 1000.0f;
  }
  // Guard against time going backwards (unsigned math would wrap and jump the horn to the target).
  float dt = (nowMs > lastStepMs) ? (nowMs - lastStepMs) / 1000.0f : 0.0f;
  lastStepMs = nowMs;
  float step = degPerSec * dt;
  float diff = servoTarget - servoAngle;
  if (fabs(diff) <= step) {
    writeServo(servoTarget);
    return true;
  }
  writeServo(servoAngle + (diff > 0 ? step : -step));
  return false;
}

// ── Lights ───────────────────────────────────────────────────────────────────
// Brightness (0-1) to a 0-255 level, plus the boost for pixels in the boost range.
uint8_t levelFor(int i, float brightness) {
  if (i >= cfg.boostStart && i <= cfg.boostEnd) brightness += cfg.boostBrightness;
  return (uint8_t)(255 * constrain(brightness, 0.0f, 1.0f));
}

void renderLights() {
  strip.clear();
  bool pourLights = (state == MOVING || state == HOLDING || state == RESTING_LIT || state == LED_TEST ||
                     (state == RETURNING && !resetRequested)) && (showLights || state == LED_TEST);

  if (pourLights) {
    for (int i = cfg.redStart; i <= cfg.redEnd; i++) strip.setPixelColor(i, strip.Color(levelFor(i, cfg.maxBrightness), 0, 0));
    for (int i = cfg.whiteStart; i <= cfg.whiteEnd; i++) {
      uint8_t w = levelFor(i, cfg.whiteBrightness);
      strip.setPixelColor(i, strip.Color(w, w, w));
    }
  } else if (ambientOn() || cfg.idleDim) {
    // Ambient and idle dim share one look: dim red at idleBrightness.
    for (int i = cfg.redStart; i <= cfg.redEnd; i++) strip.setPixelColor(i, strip.Color(levelFor(i, cfg.idleBrightness), 0, 0));
  }
  strip.show();
}

// ── State machine ────────────────────────────────────────────────────────────
void enterState(State s, unsigned long nowMs) {
  state = s;
  stateStartMs = nowMs;
}

void updateStateMachine(unsigned long nowMs) {
  switch (state) {
    case IDLE:
      break;

    case MOVING:
      if (stepServo(nowMs, travelDeg() / cfg.pourMoveSec, cfg.pourMoveSec)) enterState(HOLDING, nowMs);
      break;

    case HOLDING:
      // Hold the pour position, then return to zero with the lights still on.
      if ((nowMs - stateStartMs) >= holdMs) {
        servoTarget = clampAngle(cfg.uprightDeg);
        lastStepMs = nowMs;
        moveStartMs = nowMs;
        enterState(RETURNING, nowMs);
      }
      break;

    case LIGHTS_OFF:
      // Lights are already off (idle). Wait, then start the slow return.
      if ((nowMs - stateStartMs) >= cfg.lightsOffSec * 1000.0f) {
        servoTarget = clampAngle(cfg.uprightDeg);
        lastStepMs = nowMs;
        moveStartMs = nowMs;
        enterState(RETURNING, nowMs);
      }
      break;

    case RETURNING:
      if (stepServo(nowMs, travelDeg() / cfg.returnMoveSec, cfg.returnMoveSec)) {
        // After a reset, or for the servo test, go idle. Otherwise stay lit until /reset.
        bool goIdle = resetRequested || !showLights;
        resetRequested = false;
        enterState(goIdle ? IDLE : RESTING_LIT, nowMs);
      }
      break;

    case RESTING_LIT:
      // Bottle is at zero. Lights and banner stay on until /reset.
      break;

    case LED_TEST:
      if (nowMs >= testUntilMs) enterState(IDLE, nowMs);
      break;
  }
}

// Start a pour. Returns false if the device is already busy.
bool startPour(bool withLights) {
  // A new pour may start from idle, or from resting_lit if a reset was missed.
  if (state != IDLE && state != RESTING_LIT) return false;
  unsigned long nowMs = millis();
  showLights = withLights;
  holdMs = withLights ? (unsigned long)(cfg.holdSec * 1000.0f) : TEST_HOLD_MS;
  resetRequested = false;
  pourStartMs = nowMs;
  servoTarget = clampAngle(cfg.pourDeg);
  lastStepMs = nowMs;
  moveStartMs = nowMs;
  enterState(MOVING, nowMs);
  return true;
}

// Lights off now, then return upright at the same pace as a normal pour.
void requestReset() {
  unsigned long nowMs = millis();
  if (state == IDLE) {
    resetRequested = false;
    return;
  }
  if (state == LED_TEST || state == RESTING_LIT) {
    // Bottle is already at zero, so the lights just go off.
    enterState(IDLE, nowMs);
    return;
  }
  resetRequested = true;
  if (state == LIGHTS_OFF || state == RETURNING) return;  // already on the way back
  enterState(LIGHTS_OFF, nowMs);
}

// ── HTTP ─────────────────────────────────────────────────────────────────────
void sendJson(int code, const char* body) {
  server.send(code, "application/json", body);
}

void handleStatus() {
  JsonDocument d;
  d["state"] = stateName();
  d["busy"] = state != IDLE;
  d["servo_enabled"] = cfg.servoEnabled;
  d["servo_angle"] = servoAngle;
  d["led_count"] = cfg.ledCount;
  d["wifi_connected"] = WiFi.status() == WL_CONNECTED;
  d["ip"] = WiFi.localIP().toString();
  d["rssi"] = WiFi.RSSI();
  d["hostname"] = MDNS_HOSTNAME;
  d["ambient_game"] = ambientByGame;
  d["ambient_alexa"] = ambientByAlexa;
  String out;
  serializeJson(d, out);
  sendJson(200, out.c_str());
}

void handleAmbientOn() {
  ambientByGame = true;
  sendJson(200, "{\"ok\":true}");
}

void handleAmbientOff() {
  ambientByGame = false;
  sendJson(200, "{\"ok\":true}");
}

// POST /calibrate/nudge  {"target":"rest"|"pour","deg":2}
// Moves the rest or pour angle by deg. Positive is counter-clockwise, which is the direction
// of the pour, so the same value works whichever way the servo is mounted. Saved to flash.
void handleCalibrateNudge() {
  if (state != IDLE) {
    sendJson(409, "{\"ok\":false,\"error\":\"busy\"}");
    return;
  }
  JsonDocument d;
  if (deserializeJson(d, server.arg("plain")) != DeserializationError::Ok) {
    sendJson(400, "{\"ok\":false,\"error\":\"bad json\"}");
    return;
  }
  String target = d["target"] | "";
  float deg = d["deg"] | 0.0f;
  float sign = (cfg.pourDeg >= cfg.uprightDeg) ? 1.0f : -1.0f;
  if (target == "rest") {
    cfg.uprightDeg = clampAngle(cfg.uprightDeg + sign * deg);
    if (cfg.servoEnabled) writeServo(cfg.uprightDeg);  // move the horn to the new rest now
  } else if (target == "pour") {
    cfg.pourDeg = clampAngle(cfg.pourDeg + sign * deg);
  } else {
    sendJson(400, "{\"ok\":false,\"error\":\"target must be rest or pour\"}");
    return;
  }
  saveSettings();
  JsonDocument out;
  out["ok"] = true;
  out["upright_deg"] = cfg.uprightDeg;
  out["pour_deg"] = cfg.pourDeg;
  String body;
  serializeJson(out, body);
  sendJson(200, body.c_str());
}

// Called by Espalexa when Alexa turns the light on or off. Any brightness above 0 counts as on.
void onAlexaBrightness(uint8_t brightness) {
  ambientByAlexa = brightness > 0;
  Serial.printf("Alexa: lights %s\n", ambientByAlexa ? "on" : "off");
}

// Starts the web server (through Espalexa) and the Alexa device. Needs WiFi, so it runs once WiFi is up.
// Espalexa only sees Hue API requests through the web server's not-found hook, and it does not
// set that hook when given an existing server. So we pass them on ourselves.
void handleNotFoundForAlexa() {
  if (!espalexa.handleAlexaApiCall(server.uri(), server.arg(0))) {
    server.send(404, "text/plain", "Not Found");
  }
}

void startNetworkServices() {
  espalexa.addDevice("Ketchup Lights", onAlexaBrightness, 0);
  server.onNotFound(handleNotFoundForAlexa);
  espalexa.begin(&server);  // also starts the web server
  networkStarted = true;
  Serial.println("Web server and Alexa device \"Ketchup Lights\" started");
}

void handlePour() {
  if (!startPour(true)) {
    sendJson(409, "{\"ok\":false,\"error\":\"busy\"}");
    return;
  }
  sendJson(200, "{\"ok\":true}");
}

void handleReset() {
  requestReset();
  sendJson(200, "{\"ok\":true}");
}

void handleConfig() {
  if (state != IDLE) {
    sendJson(409, "{\"ok\":false,\"error\":\"busy\"}");
    return;
  }
  JsonDocument d;
  if (deserializeJson(d, server.arg("plain")) != DeserializationError::Ok) {
    sendJson(400, "{\"ok\":false,\"error\":\"bad json\"}");
    return;
  }
  int oldCount = cfg.ledCount;
  applyJson(d.as<JsonObjectConst>());
  // Resize only when the LED count changes, and never call strip.begin() again: a second begin()
  // stops the LED output on this ESP32 core until the next reboot. begin() runs once, in setup().
  if (cfg.ledCount != oldCount) {
    strip.clear();
    strip.show();
    strip.updateLength(cfg.ledCount);
  }
  saveSettings();
  sendJson(200, "{\"ok\":true}");
}

void handleTestLeds() {
  if (state != IDLE) {
    sendJson(409, "{\"ok\":false,\"error\":\"busy\"}");
    return;
  }
  testUntilMs = millis() + 6000;
  enterState(LED_TEST, millis());
  sendJson(200, "{\"ok\":true}");
}

void handleTestServo() {
  if (!cfg.servoEnabled) {
    sendJson(403, "{\"ok\":false,\"error\":\"servo disabled\"}");
    return;
  }
  if (!startPour(false)) {
    sendJson(409, "{\"ok\":false,\"error\":\"busy\"}");
    return;
  }
  sendJson(200, "{\"ok\":true}");
}

// ── Setup and loop ───────────────────────────────────────────────────────────
// Prints the connection details and starts the mDNS name (ketchup-device.local).
void onWifiUp() {
  Serial.printf("WiFi connected to %s, IP %s, signal %d dBm\n",
                WIFI_SSID, WiFi.localIP().toString().c_str(), WiFi.RSSI());
  if (MDNS.begin(MDNS_HOSTNAME)) {
    Serial.printf("mDNS name: %s.local\n", MDNS_HOSTNAME);
  } else {
    Serial.println("mDNS failed to start; use the IP address instead");
  }
}

void connectWifi() {
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.printf("Connecting to WiFi %s", WIFI_SSID);
  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < 20000) {
    delay(250);
    Serial.print(".");
  }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) {
    onWifiUp();
  } else {
    Serial.println("WiFi not connected yet; will keep retrying in loop()");
  }
}

void setup() {
  Serial.begin(115200);

  prefs.begin("ketchup", false);
  loadSettings();

  strip.updateLength(cfg.ledCount);
  strip.begin();
  strip.setBrightness(255);
  strip.clear();
  strip.show();

  if (!ledcAttach(SERVO_PIN, SERVO_FREQ_HZ, SERVO_RES_BITS)) {
    Serial.println("ERROR: servo PWM attach failed");
  }
  if (cfg.servoEnabled) {
    servoAngle = cfg.uprightDeg;
    writeServoMicros(angleToMicros(servoAngle));
  }

  connectWifi();

  server.on("/status", HTTP_GET, handleStatus);
  server.on("/pour", HTTP_POST, handlePour);
  server.on("/reset", HTTP_POST, handleReset);
  server.on("/config", HTTP_POST, handleConfig);
  server.on("/test/leds", HTTP_POST, handleTestLeds);
  server.on("/test/servo", HTTP_POST, handleTestServo);
  server.on("/ambient/on", HTTP_POST, handleAmbientOn);
  server.on("/ambient/off", HTTP_POST, handleAmbientOff);
  server.on("/calibrate/nudge", HTTP_POST, handleCalibrateNudge);
  if (WiFi.status() == WL_CONNECTED) startNetworkServices();  // otherwise loop() starts them when WiFi comes up
  Serial.println("Ketchup device ready");
}

// ── Over-the-air updates ─────────────────────────────────────────────────────
// Flash over WiFi from the Arduino IDE (Tools > Port > network port "ketchup-device").
// The first flash has to be over USB. Keep a USB cable handy in case an update is interrupted.
bool otaStarted = false;

void startOta() {
  ArduinoOTA.setHostname(MDNS_HOSTNAME);
  ArduinoOTA.setPassword(OTA_PASSWORD);
  ArduinoOTA.onStart([]() {
    // Lights off during the upload. The servo keeps holding its last position.
    strip.clear();
    strip.show();
    Serial.println("OTA update starting");
  });
  ArduinoOTA.onEnd([]() { Serial.println("OTA update finished, rebooting"); });
  ArduinoOTA.onError([](ota_error_t error) { Serial.printf("OTA error %u\n", error); });
  ArduinoOTA.begin();
  otaStarted = true;
  Serial.println("OTA ready as ketchup-device");
}

unsigned long lastRenderMs = 0;
unsigned long lastWifiTryMs = 0;
bool wifiWasUp = false;

void loop() {
  unsigned long nowMs = millis();

  bool wifiUp = WiFi.status() == WL_CONNECTED;
  if (wifiUp && !wifiWasUp) {
    onWifiUp();  // connection (re)gained
  } else if (!wifiUp && wifiWasUp) {
    Serial.println("WiFi lost, retrying every 10 s");
  }
  wifiWasUp = wifiUp;

  if (!wifiUp && nowMs - lastWifiTryMs > 10000) {
    lastWifiTryMs = nowMs;
    Serial.println("WiFi reconnect attempt");
    WiFi.reconnect();
  }

  if (!otaStarted && wifiUp) startOta();
  if (!networkStarted && wifiUp) startNetworkServices();
  ArduinoOTA.handle();

  if (networkStarted) espalexa.loop();
  server.handleClient();
  updateStateMachine(millis());  // fresh time: a /pour handled above sets its own start time

  if (nowMs - lastRenderMs >= 20) {
    lastRenderMs = nowMs;
    renderLights();
  }
}
