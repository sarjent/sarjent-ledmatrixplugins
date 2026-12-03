/*
  Combined bench test: WS2812B strip and servo pour simulation (standalone, not production firmware).

  Wiring:
    Strip DIN -> GPIO23 (D23) through the 3.3V->5V level shifter and 330 ohm resistor
    Level shifter OE tied to GND
    Servo signal (yellow) -> GPIO25
    Servo and strip +5V and GND from the supply, common ground with the ESP32

  On startup:
    1. Light all 160 pixels dim red, and keep them on for the whole test
    2. Connect to WiFi (credentials from wifi_secrets.h in this folder)
    3. Start the servo at rest (REST_US, 12 o'clock)
    4. Travel to the pour position (POUR_US, 8 o'clock, to the left) over 5.5 s
    5. Hold at the pour position for 60 s
    6. Travel back to rest over 5.5 s

  Over the network:
    GET  /status   WiFi details, LED state, servo step and pulse width
    OTA            enabled when OTA_PASSWORD is set in wifi_secrets.h

  Serial monitor at 115200 shows each step.
*/

#include <WiFi.h>
#include <ESPmDNS.h>
#include <WebServer.h>
#include <Adafruit_NeoPixel.h>
#include "wifi_secrets.h"

#ifdef OTA_PASSWORD
#include <ArduinoOTA.h>
#endif

const char* MDNS_HOSTNAME = "ketchup-device";

// LED strip
const int LED_PIN = 23;            // D23, WS2812B data
const int LED_COUNT = 160;         // pixels on the strip
const uint8_t DIM_RED = 40;        // brightness of every pixel, 0-255

// Servo
const bool RUN_POUR_SIMULATION = true;
const int SERVO_PIN = 25;          // GPIO25, servo signal
const int SERVO_FREQ_HZ = 50;
const int PWM_RES_BITS = 16;
// Servo range is 500-2500 us for 0-180 degrees, about 0.09 degrees per us.
// 120 degrees of horn travel is about 1333 us.
const int REST_US = 1000;          // rest: 12 o'clock. Set the horn to match this by eye.
const int POUR_US = 2333;          // pour: 8 o'clock, counter-clockwise (left).
const unsigned long POUR_MOVE_MS = 5500;
const unsigned long HOLD_MS = 60000;
const unsigned long RETURN_MOVE_MS = 5500;
const unsigned long UPDATE_MS = 20;

Adafruit_NeoPixel strip(LED_COUNT, LED_PIN, NEO_GRB + NEO_KHZ800);
WebServer server(80);
String ledState = "starting";
String servoStep = "starting";
int currentUs = REST_US;

// ── LEDs ─────────────────────────────────────────────────────────────────────
void lightAllDim() {
  for (int i = 0; i < LED_COUNT; i++) {
    strip.setPixelColor(i, strip.Color(DIM_RED, 0, 0));
  }
  strip.show();
  ledState = "all pixels dim red";
}

// ── Servo ────────────────────────────────────────────────────────────────────
uint32_t usToDuty(int us) {
  const uint32_t maxDuty = (1UL << PWM_RES_BITS) - 1;
  const float periodUs = 1000000.0f / SERVO_FREQ_HZ;
  return (uint32_t)((us / periodUs) * maxDuty);
}

void writePulse(int us) {
  currentUs = us;
  ledcWrite(SERVO_PIN, usToDuty(us));
}

// Serves HTTP and OTA while the servo moves.
void serviceNetwork() {
  server.handleClient();
#ifdef OTA_PASSWORD
  ArduinoOTA.handle();
#endif
}

void moveTimed(int from, int to, unsigned long durationMs) {
  unsigned long start = millis();
  while (true) {
    unsigned long elapsed = millis() - start;
    if (elapsed >= durationMs) break;
    float t = (float)elapsed / (float)durationMs;
    writePulse(from + (int)((to - from) * t));
    serviceNetwork();
    delay(UPDATE_MS);
  }
  writePulse(to);
}

void holdTimed(unsigned long durationMs) {
  unsigned long start = millis();
  while (millis() - start < durationMs) {
    serviceNetwork();
    delay(50);
  }
}

void runPourSimulation() {
  servoStep = "rest";
  Serial.printf("Servo: rest at %d us\n", REST_US);
  writePulse(REST_US);
  delay(2000);

  servoStep = "pouring";
  Serial.printf("Servo: travel to %d us over %lu ms\n", POUR_US, POUR_MOVE_MS);
  moveTimed(REST_US, POUR_US, POUR_MOVE_MS);

  servoStep = "holding";
  Serial.printf("Servo: hold for %lu ms\n", HOLD_MS);
  holdTimed(HOLD_MS);

  servoStep = "returning";
  Serial.printf("Servo: return to %d us over %lu ms\n", REST_US, RETURN_MOVE_MS);
  moveTimed(POUR_US, REST_US, RETURN_MOVE_MS);

  servoStep = "done";
  Serial.println("Servo: simulation complete, holding at rest");
}

// ── WiFi and HTTP ────────────────────────────────────────────────────────────
void handleStatus() {
  String json = "{";
  json += "\"led_state\":\"" + ledState + "\",";
  json += "\"led_count\":" + String(LED_COUNT) + ",";
  json += "\"servo_step\":\"" + servoStep + "\",";
  json += "\"pulse_us\":" + String(currentUs) + ",";
  json += "\"wifi_connected\":" + String(WiFi.status() == WL_CONNECTED ? "true" : "false") + ",";
  json += "\"ip\":\"" + WiFi.localIP().toString() + "\",";
  json += "\"rssi\":" + String(WiFi.RSSI()) + ",";
  json += "\"hostname\":\"" + String(MDNS_HOSTNAME) + "\"";
  json += "}";
  server.send(200, "application/json", json);
}

void onWifiUp() {
  Serial.printf("WiFi connected to %s, IP %s, signal %d dBm\n",
                WIFI_SSID, WiFi.localIP().toString().c_str(), WiFi.RSSI());
  if (MDNS.begin(MDNS_HOSTNAME)) {
    Serial.printf("mDNS name: %s.local\n", MDNS_HOSTNAME);
  } else {
    Serial.println("mDNS failed to start; use the IP address instead");
  }
#ifdef OTA_PASSWORD
  ArduinoOTA.setHostname(MDNS_HOSTNAME);
  ArduinoOTA.setPassword(OTA_PASSWORD);
  ArduinoOTA.onStart([]() {
    ledcWrite(SERVO_PIN, usToDuty(REST_US));  // return the servo to rest during an upload
    Serial.println("OTA update starting");
  });
  ArduinoOTA.begin();
  Serial.println("OTA ready");
#endif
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

// ── Setup and loop ───────────────────────────────────────────────────────────
bool wifiWasUp = false;

void setup() {
  Serial.begin(115200);
  delay(500);
  Serial.printf("Combined bench starting: %d LEDs on GPIO%d, servo on GPIO%d\n",
                LED_COUNT, LED_PIN, SERVO_PIN);

  strip.begin();
  strip.clear();
  lightAllDim();

  if (!ledcAttach(SERVO_PIN, SERVO_FREQ_HZ, PWM_RES_BITS)) {
    Serial.println("ERROR: LEDC attach failed");
    while (true) delay(1000);
  }

  connectWifi();
  server.on("/status", HTTP_GET, handleStatus);
  server.begin();

  if (RUN_POUR_SIMULATION) {
    runPourSimulation();
  } else {
    servoStep = "simulation disabled";
    Serial.println("Pour simulation disabled (RUN_POUR_SIMULATION = false)");
  }
}

void loop() {
#ifdef OTA_PASSWORD
  ArduinoOTA.handle();
#endif
  server.handleClient();

  bool wifiUp = WiFi.status() == WL_CONNECTED;
  if (wifiUp && !wifiWasUp) onWifiUp();
  if (!wifiUp && wifiWasUp) Serial.println("WiFi lost");
  wifiWasUp = wifiUp;
  delay(10);
}
