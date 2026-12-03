"""
Device commands for the Ketchup bottle (ESP32 running device-arduino/ketchup_device).

The plugin decides when to act. The device owns the LED pattern, servo timing,
travel limits, and return to upright.

Endpoints used:
- POST /pour     one pour per qualifying event. 409 if the device is already moving; dropped.
- POST /reset    return upright and apply the idle light setting. Always accepted.
- POST /config   push the lighting and servo settings from the plugin config.
- GET  /status   current state, for logging.

Nothing is queued. If the device is offline, the failure is logged and the plugin
keeps running.
"""

import json
import logging
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

DEVICE_TIMEOUT = 2
CONFIG_TIMEOUT = 5

# Red zone events mapped to device commands.
EVENT_COMMANDS: Dict[str, str] = {
    "redzone_enter": "/pour",
    "redzone_exit": "/reset",
    "game_end": "/reset",
}


class Effects:
    def __init__(self, host: str, port: int, logger: logging.Logger) -> None:
        self.host = host
        self.port = port
        self.logger = logger

    def _url(self, path: str) -> str:
        return f"http://{self.host}:{self.port}{path}"

    def _request(self, method: str, path: str, body: Optional[bytes] = None, timeout: float = DEVICE_TIMEOUT) -> Any:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(self._url(path), data=body, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
        return json.loads(raw) if raw else {}

    def on_event(self, event: str) -> None:
        path = EVENT_COMMANDS.get(event)
        if not self.host or not path:
            return
        try:
            self._request("POST", path, body=b"")
            self.logger.info("Ketchup red zone: %s sent to device (%s)", event, path)
        except urllib.error.HTTPError as e:
            if e.code == 409:
                self.logger.warning("Ketchup red zone: %s dropped, device is busy", event)
            else:
                self.logger.warning("Ketchup red zone: %s failed at %s: HTTP %s", event, path, e.code)
        except Exception as e:
            self.logger.warning("Ketchup red zone: %s failed at %s: %s", event, path, e)

    def set_ambient(self, on: bool) -> bool:
        """Game-schedule ambient lights. Alexa's on/off is tracked separately on the device."""
        path = "/ambient/on" if on else "/ambient/off"
        try:
            self._request("POST", path, body=b"")
            self.logger.info("Ketchup red zone: ambient lights %s", "on" if on else "off")
            return True
        except Exception as e:
            self.logger.warning("Ketchup red zone: ambient %s failed: %s", "on" if on else "off", e)
            return False

    def send_config(self, payload: Dict[str, Any]) -> bool:
        """Push settings to the device. Returns False if the device is unreachable or busy."""
        try:
            self._request("POST", "/config", body=json.dumps(payload).encode(), timeout=CONFIG_TIMEOUT)
            return True
        except urllib.error.HTTPError as e:
            self.logger.warning("Ketchup red zone: config rejected by device: HTTP %s (busy?)", e.code)
        except Exception as e:
            self.logger.warning("Ketchup red zone: config push failed: %s", e)
        return False

    def get_status(self) -> Optional[Dict[str, Any]]:
        try:
            return self._request("GET", "/status")
        except Exception as e:
            self.logger.debug("Ketchup red zone: status check failed: %s", e)
            return None
