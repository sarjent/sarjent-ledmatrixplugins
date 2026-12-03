/*
  WS2812B strip test (standalone, not part of the production firmware).

  Wiring for this test:
    Strip DIN -> GPIO23 (D23), through the 3.3V->5V level shifter and 330 ohm resistor
    Level shifter OE pin tied to GND (SN74AHCT125 OE is active low)
    Strip +5V and GND from the supply, common ground with the ESP32
    Servo disconnected

  On startup:
    1. Connect to WiFi (credentials from wifi_secrets.h in this folder)
    2. Clear all pixels
    3. Light pixels 0, 1, and 2 dim red
    4. Hold until power is removed

  Over the network:
    GET  /status   WiFi details and LED test state
    OTA            optional. Enabled when OTA_PASSWORD is set in wifi_secrets.h.

  Strip: 160 pixels, GRB order, 800 kHz.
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

const char* MDNS_HOSTNAME = "ketchup-led-test";
const int LED_PIN = 23;            // D23, WS2812B data
const int LED_COUNT = 160;         // pixels on the strip
const uint8_t DIM_RED = 40;        // dim red, 0-255

Adafruit_NeoPixel strip(LED_COUNT, LED_PIN, NEO_GRB + NEO_KHZ800);
WebServer server(80);
String ledState = "starting";

void showDimRed() {
  strip.clear();
  for (int i = 0; i < 3; i++) {
    strip.setPixelColor(i, strip.Color(DIM_RED, 0, 0));
  }
  strip.show();
  ledState = "pixels 0-2 dim red";
}

void handleStatus() {
  String json = "{";
  json += "\"led_state\":\"" + ledState + "\",";
  json += "\"led_count\":" + String(LED_COUNT) + ",";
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

void setup() {
  Serial.begin(115200);
  delay(500);
  Serial.printf("LED test starting: GPIO%d, %d pixels\n", LED_PIN, LED_COUNT);

  strip.begin();
  strip.clear();
  strip.show();
  showDimRed();

  connectWifi();
  server.on("/status", HTTP_GET, handleStatus);
  server.begin();
  Serial.printf("LED state: %s\n", ledState.c_str());
}

bool wifiWasUp = false;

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
