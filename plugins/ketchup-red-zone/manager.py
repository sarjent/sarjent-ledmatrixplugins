"""
Ketchup Red Zone Plugin for LEDMatrix

Pours a bottle and runs a red pouring animation on the LED strip when the Pittsburgh Steelers enter the red zone
with the ball. The team is fixed to PIT.

Polling guards:
- A schedule lookup (one ESPN call covering the next 7 days) runs every
  schedule_check_minutes. It runs more often as kickoff approaches.
- The live game is polled only while a Steelers game is in progress.
- Live polling never goes below 10 seconds.
- Errors back off exponentially up to max_backoff_seconds.

The polling runs on its own thread, so the display loop is never blocked.
"""

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from PIL import Image, ImageDraw, ImageFont

from src.plugin_system.base_plugin import BasePlugin

from effects import Effects
from redzone import (
    FINAL_STATE,
    LIVE_STATE,
    PRE_STATE,
    RedZoneTracker,
    fetch_scoreboard,
    parse_event,
)

MIN_LIVE_POLL_SECONDS = 10.0
MIN_SCHEDULE_MINUTES = 5
MIN_BACKOFF_SECONDS = 60
MIN_BACKOFF_START_SECONDS = 10.0
KICKOFF_FAST_POLL_WINDOW = timedelta(minutes=15)
KICKOFF_MEDIUM_POLL_WINDOW = timedelta(hours=2)
AMBIENT_LEAD = timedelta(minutes=15)  # lights come on this long before kickoff
CONFIG_RETRY_SECONDS = 60
RED_ZONE_TEXT = "RED ZONE"

# Settings forwarded to the device. Names match the device's /config keys.
DEVICE_CONFIG_KEYS: List[str] = [
    "led_count",
    "red_pixels_start",
    "red_pixels_end",
    "white_pixels_start",
    "white_pixels_end",
    "max_brightness",
    "white_brightness",
    "idle_lights",
    "idle_brightness",
    "servo_enabled",
    "servo_upright_deg",
    "servo_pour_deg",
    "servo_min_deg",
    "servo_max_deg",
    "pour_move_seconds",
    "return_move_seconds",
    "lights_off_seconds",
    "pour_hold_seconds",
]


class KetchupRedZonePlugin(BasePlugin):

    def __init__(
        self,
        plugin_id: str,
        config: Dict[str, Any],
        display_manager: Any,
        cache_manager: Any,
        plugin_manager: Any,
    ) -> None:
        super().__init__(plugin_id, config, display_manager, cache_manager, plugin_manager)

        requested_poll = float(config.get("live_poll_seconds", 15))
        if requested_poll < MIN_LIVE_POLL_SECONDS:
            self.logger.warning(
                "Ketchup red zone: live_poll_seconds %s is below %s, using %s",
                requested_poll, MIN_LIVE_POLL_SECONDS, MIN_LIVE_POLL_SECONDS,
            )
        self.live_poll_seconds: float = max(MIN_LIVE_POLL_SECONDS, requested_poll)
        self.schedule_minutes: int = max(MIN_SCHEDULE_MINUTES, int(config.get("schedule_check_minutes", 60)))
        self.max_backoff: int = max(MIN_BACKOFF_SECONDS, int(config.get("max_backoff_seconds", 300)))

        self._effects = Effects(
            host=config.get("device_host", ""),
            port=int(config.get("device_port", 80)),
            logger=self.logger,
        )

        self._blink_period = max(0.2, float(config.get("blink_period_seconds", 1.0)))
        self._load_banner_style(config)
        self._device_config_synced = False
        self._next_config_push = 0.0

        self._tracker = RedZoneTracker()
        self._ambient_on_sent = False
        self._live_event_id: Optional[str] = None
        self._kickoff: Optional[datetime] = None
        self._next_schedule_check = datetime.now(timezone.utc)  # look up the schedule right away
        self._backoff = 0.0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        if not self.enabled:
            return
        if not config.get("device_host"):
            self.logger.warning("Ketchup red zone: device_host is not set, plugin will stay idle")
            return
        self._thread = threading.Thread(target=self._run, name="ketchup-red-zone", daemon=True)
        self._thread.start()
        self.logger.info("Ketchup red zone: watching PIT, device at %s", config.get("device_host"))

    # ── BasePlugin interface ──────────────────────────────────────────────────

    def update(self) -> None:
        # Polling runs on its own thread (see _run), so there is nothing to do here.
        pass

    def _banner_active(self) -> bool:
        # simulate_red_zone forces the banner for matrix tests, with no ESPN or device traffic.
        return self._tracker.in_red_zone or bool(self.config.get("simulate_red_zone", False))

    def has_live_content(self) -> bool:
        # True for the whole red zone stretch, so Vegas pauses and resumes with it.
        return self._banner_active()

    def get_live_modes(self) -> List[str]:
        return ["ketchup_red_zone"]

    def display(self, force_clear: bool = False) -> None:
        dm = self.display_manager
        if dm is None:
            return
        # Size the frame from the matrix, as nfl-draft-ticker does.
        matrix = getattr(dm, "matrix", None)
        width = matrix.width if matrix else dm.width
        height = matrix.height if matrix else dm.height

        img = Image.new("RGB", (width, height), (0, 0, 0))
        if self._banner_active():
            phase = time.monotonic() % self._blink_period
            if phase < self._blink_period / 2:
                draw = ImageDraw.Draw(img)
                left, top, right, bottom = draw.textbbox((0, 0), RED_ZONE_TEXT, font=self._banner_font)
                x = (width - (right - left)) // 2 - left
                y = (height - (bottom - top)) // 2 - top
                draw.text((x, y), RED_ZONE_TEXT, font=self._banner_font, fill=self._banner_color)
        dm.image = img
        dm.update_display()

    def _load_banner_style(self, config: Dict[str, Any]) -> None:
        """Font and colour for the banner. Same font settings as nfl-draft-ticker."""
        self._banner_font = self._load_font(
            config.get("font", "PressStart2P-Regular.ttf"),
            int(config.get("banner_font_size", 8)),
        )
        colour = config.get("banner_color", {"r": 255, "g": 0, "b": 0})
        self._banner_color = (colour.get("r", 255), colour.get("g", 0), colour.get("b", 0))

    def _load_font(self, font_name: str, size: int) -> ImageFont.ImageFont:
        """Load a font from LEDMatrix's assets/fonts, falling back to PIL's default."""
        try:
            font_path = Path("assets/fonts") / font_name
            if font_path.exists():
                return ImageFont.truetype(str(font_path), size)
            self.logger.warning("Ketchup red zone: font %s not found, using default", font_name)
        except Exception as e:
            self.logger.warning("Ketchup red zone: could not load font %s at %d: %s", font_name, size, e)
        return ImageFont.load_default()

    def on_config_change(self, new_config: Dict[str, Any]) -> None:
        super().on_config_change(new_config)
        self._blink_period = max(0.2, float(new_config.get("blink_period_seconds", 1.0)))
        self._load_banner_style(new_config)
        self._device_config_synced = False
        self._next_config_push = 0.0

    def get_info(self) -> Dict[str, Any]:
        return {
            "team": "PIT",
            "live_event_id": self._live_event_id,
            "in_red_zone": self._tracker.in_red_zone,
            "next_kickoff": self._kickoff.isoformat() if self._kickoff else None,
            "device_config_synced": self._device_config_synced,
        }

    def cleanup(self) -> None:
        self._stop.set()

    # ── Device settings ───────────────────────────────────────────────────────

    def _device_payload(self) -> Dict[str, Any]:
        return {key: self.config[key] for key in DEVICE_CONFIG_KEYS if key in self.config}

    def _push_device_config(self, now_mono: float) -> None:
        """Send settings to the device. Retries every CONFIG_RETRY_SECONDS until it accepts."""
        if self._device_config_synced or not self.config.get("device_host") or now_mono < self._next_config_push:
            return
        if self._effects.send_config(self._device_payload()):
            self._device_config_synced = True
            self.logger.info("Ketchup red zone: device settings applied")
        else:
            self._next_config_push = now_mono + CONFIG_RETRY_SECONDS

    # ── Polling loop ──────────────────────────────────────────────────────────

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                delay = self._tick()
                self._backoff = 0.0
            except Exception as e:
                self._backoff = min(self.max_backoff, max(MIN_BACKOFF_START_SECONDS, self._backoff * 2))
                delay = self._backoff
                self.logger.warning("Ketchup red zone: poll failed, retrying in %ds: %s", delay, e)
            self._stop.wait(delay)

    def _tick(self) -> float:
        now = datetime.now(timezone.utc)
        self._push_device_config(time.monotonic())

        if self._live_event_id is None and now >= self._next_schedule_check:
            self._check_schedule(now)

        if self._live_event_id is not None:
            self._poll_live(now)

        self._sync_ambient(now)

        if self._live_event_id is not None:
            return self.live_poll_seconds
        return max(1.0, (self._next_schedule_check - now).total_seconds())

    def _ambient_wanted(self, now: datetime) -> bool:
        """Ambient lights are on from 15 minutes before kickoff until the game is final."""
        if self._live_event_id is not None:
            return True
        return self._kickoff is not None and now >= self._kickoff - AMBIENT_LEAD

    def _sync_ambient(self, now: datetime) -> None:
        wanted = self._ambient_wanted(now)
        if wanted == self._ambient_on_sent:
            return
        if self._effects.set_ambient(wanted):
            self._ambient_on_sent = wanted

    def _check_schedule(self, now: datetime) -> None:
        start = now.strftime("%Y%m%d")
        end = (now + timedelta(days=7)).strftime("%Y%m%d")
        events = fetch_scoreboard({"dates": f"{start}-{end}"})

        games = []
        for event in events:
            snap = parse_event(event)
            if snap and snap.state in (LIVE_STATE, PRE_STATE):
                games.append(snap)

        live = next((g for g in games if g.state == LIVE_STATE), None)
        if live:
            self._live_event_id = live.event_id
            self._kickoff = live.kickoff
            self.logger.info("Ketchup red zone: Steelers game is live, polling every %ss", self.live_poll_seconds)
            return

        upcoming = min(games, key=lambda g: g.kickoff or datetime.max.replace(tzinfo=timezone.utc), default=None)
        self._kickoff = upcoming.kickoff if upcoming else None
        self._next_schedule_check = now + timedelta(seconds=self._schedule_wait(now))

    def _schedule_wait(self, now: datetime) -> float:
        base = self.schedule_minutes * 60
        if self._kickoff is None:
            return base
        until_kickoff = self._kickoff - now
        if until_kickoff <= KICKOFF_FAST_POLL_WINDOW:
            return 60
        if until_kickoff <= KICKOFF_MEDIUM_POLL_WINDOW:
            # Wake exactly at kickoff minus 15 minutes, so the ambient lights come on on time.
            return min(300, (until_kickoff - KICKOFF_FAST_POLL_WINDOW).total_seconds())
        return min(base, (until_kickoff - KICKOFF_MEDIUM_POLL_WINDOW).total_seconds())

    def _poll_live(self, now: datetime) -> None:
        snap = None
        for event in fetch_scoreboard():
            parsed = parse_event(event)
            if parsed and parsed.event_id == self._live_event_id:
                snap = parsed
                break

        if snap is None:
            # The game dropped off the scoreboard. Stop tracking it and re-check the schedule soon.
            self.logger.warning("Ketchup red zone: live game %s not on scoreboard, stopping", self._live_event_id)
            if self._tracker.in_red_zone:
                self._effects.on_event("redzone_exit")
                self._tracker.in_red_zone = False
            self._live_event_id = None
            self._kickoff = None
            self._next_schedule_check = now + timedelta(seconds=60)
            return

        for event_name in self._tracker.update(snap):
            self.logger.info("Ketchup red zone: %s", event_name)
            self._effects.on_event(event_name)

        if snap.state == FINAL_STATE:
            self._live_event_id = None
            self._kickoff = None
            self._next_schedule_check = now + timedelta(seconds=self._schedule_wait(now))
