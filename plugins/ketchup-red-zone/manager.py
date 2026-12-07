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

import json
import math
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from PIL import Image, ImageDraw

from src.plugin_system.base_plugin import BasePlugin

import glyphs
from effects import Effects
from redzone import (
    FINAL_STATE,
    LIVE_STATE,
    PRE_STATE,
    STEELERS_TEAM_ID,
    GameSnapshot,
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
SCHEDULE_DAYS_AHEAD = 7  # schedule check looks from yesterday through this many days ahead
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
    "boost_pixels_start",
    "boost_pixels_end",
    "boost_brightness",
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

        self._banner_on = True
        self._sim_start = time.monotonic()  # start of the simulate_red_zone test cycle
        self._load_banner_style(config)
        self._panel_wh = self._read_panel_size()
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
        if config.get("simulate_game", False):
            # Scripted game instead of ESPN. Everything else (tracker, bottle, lights, banner) is the real path.
            self._thread = threading.Thread(target=self._run_simulated_game, name="ketchup-red-zone-sim", daemon=True)
            self._thread.start()
            self.logger.info("Ketchup red zone: SIMULATED game starting, device at %s", config.get("device_host"))
            return
        self._thread = threading.Thread(target=self._run, name="ketchup-red-zone", daemon=True)
        self._thread.start()
        self.logger.info("Ketchup red zone: watching PIT, device at %s", config.get("device_host"))

    # ── BasePlugin interface ──────────────────────────────────────────────────

    def update(self) -> None:
        # Polling runs on its own thread (see _run), so there is nothing to do here.
        pass

    def _banner_active(self) -> bool:
        if self._tracker.in_red_zone:
            return True
        if not self.config.get("simulate_red_zone", False):
            return False
        # Test mode, with no ESPN or device traffic: the banner comes on for the last
        # simulate_on_seconds of every simulate_every_seconds cycle. Vegas runs, gets interrupted,
        # and resumes, all in one run of the service (settings changes need a restart).
        every = max(30.0, float(self.config.get("simulate_every_seconds", 120)))
        on = min(every - 10.0, max(5.0, float(self.config.get("simulate_on_seconds", 20))))
        phase = (time.monotonic() - self._sim_start) % every
        return phase >= every - on

    def has_live_content(self) -> bool:
        # True for the whole red zone stretch, so Vegas pauses and resumes with it.
        return self._banner_active()

    def get_live_modes(self) -> List[str]:
        return ["ketchup_red_zone"]

    def display(self, force_clear: bool = False) -> None:
        dm = self.display_manager
        if dm is None:
            return
        # Size from LEDMatrix's panel layout (all chained panels), else from the live matrix.
        if self._panel_wh:
            width, height = self._panel_wh
        else:
            matrix = getattr(dm, "matrix", None)
            width = matrix.width if matrix else dm.width
            height = matrix.height if matrix else dm.height

        # Build the whole frame off-screen, then hand it over in one step. LEDMatrix copies it to its
        # off-screen canvas and swaps on vsync, so the panel never shows a cleared or half-drawn frame.
        img = Image.new("RGB", (width, height), (0, 0, 0))
        if self._banner_active():
            if self._banner_visible(time.monotonic()):
                self._draw_banner(img, width, height)
        else:
            self._blink_last = None  # next red zone starts with the banner on
        dm.image = img
        dm.update_display()

    def _banner_visible(self, now: float) -> bool:
        """Slow flash by design: on for blink_seconds, then off for blink_seconds.
        With banner_blink off, the banner stays on for the whole red zone."""
        if not self._blink_enabled:
            return True
        if self._blink_last is None:
            self._blink_last, self._banner_on = now, True
        elif now - self._blink_last >= self._blink_seconds - 0.05:  # small allowance for refresh jitter
            self._blink_last, self._banner_on = now, not self._banner_on
        return self._banner_on

    # ── Banner drawing ───────────────────────────────────────────────────────
    # Letters are drawn as solid block shapes at the full height available, not a small font scaled up.
    # Every straight stroke is the same width, diagonals are widened so they look the same weight, and
    # PIL draws hard pixels, so there is no anti-aliasing.

    def _banner_metrics(self, h: int) -> Dict[str, int]:
        w = max(5, round(h * 0.62))        # letter width
        s = 4 if h >= 24 else 3            # stroke width in pixels
        s = min(s, max(1, w // 4))
        return {"h": h, "w": w, "s": s, "gap": max(2, round(h * 0.12)), "space": max(3, round(w * 0.6))}

    @staticmethod
    def _line_width(text: str, m: Dict[str, int]) -> int:
        total = 0
        for i, ch in enumerate(text):
            total += m["space"] if ch == " " else m["w"]
            if i < len(text) - 1:
                total += m["gap"]
        return total

    def _banner_layout(self, width: int, height: int) -> Optional[Dict[str, Any]]:
        """Tallest letters that fit, as one line (RED ZONE) or two (RED / ZONE)."""
        margin_x = max(2, round(width * 0.02))
        margin_y = max(1, round(height * 0.06))
        best = None
        for lines in (["RED ZONE"], ["RED", "ZONE"]):
            line_gap = max(2, round(height * 0.08)) if len(lines) > 1 else 0
            h = (height - 2 * margin_y - line_gap * (len(lines) - 1)) // len(lines)
            while h >= 7 and max(self._line_width(t, self._banner_metrics(h)) for t in lines) > width - 2 * margin_x:
                h -= 1
            if h >= 7 and (best is None or h > best["m"]["h"]):
                best = {"lines": lines, "m": self._banner_metrics(h), "line_gap": line_gap}
        return best

    def _draw_banner(self, img: Image.Image, width: int, height: int) -> None:
        """Pixel-art letters at the largest whole-number size that fits; drawn letters on panels too small for them."""
        if not self._draw_pixel_banner(img, width, height):
            self._draw_block_banner(img, width, height)

    @staticmethod
    def _pixel_line_width(text: str) -> int:
        widths = [glyphs.SPACE_W if ch == " " else glyphs.GLYPH_W for ch in text]
        return sum(widths) + glyphs.LETTER_GAP * (len(text) - 1)

    def _draw_pixel_banner(self, img: Image.Image, width: int, height: int) -> bool:
        margin = 2
        best = None
        for lines in (["RED ZONE"], ["RED", "ZONE"]):
            line_gap = glyphs.LETTER_GAP if len(lines) > 1 else 0
            base_w = max(self._pixel_line_width(t) for t in lines)
            base_h = glyphs.GLYPH_H * len(lines) + line_gap * (len(lines) - 1)
            k = min((width - 2 * margin) // base_w, (height - 2 * margin) // base_h)
            if k >= 1 and (best is None or k > best[0]):
                best = (k, lines, line_gap)
        if best is None:
            return False
        k, lines, line_gap = best
        draw = ImageDraw.Draw(img)
        block_h = (glyphs.GLYPH_H * len(lines) + line_gap * (len(lines) - 1)) * k
        y = (height - block_h) // 2
        for text in lines:
            x = (width - self._pixel_line_width(text) * k) // 2
            for i, ch in enumerate(text):
                if ch != " ":
                    for r, row in enumerate(glyphs.GLYPHS[ch]):
                        for c, cell in enumerate(row):
                            if cell == "#":
                                px, py = x + c * k, y + r * k
                                draw.rectangle([px, py, px + k - 1, py + k - 1], fill=self._banner_color)
                x += (glyphs.SPACE_W if ch == " " else glyphs.GLYPH_W) * k
                if i < len(text) - 1:
                    x += glyphs.LETTER_GAP * k
            y += (glyphs.GLYPH_H + line_gap) * k
        return True

    def _draw_block_banner(self, img: Image.Image, width: int, height: int) -> None:
        """Fallback for panels too small for the pixel-art letters."""
        layout = self._banner_layout(width, height)
        if layout is None:
            return
        draw = ImageDraw.Draw(img)
        m, lines = layout["m"], layout["lines"]
        block_h = m["h"] * len(lines) + layout["line_gap"] * (len(lines) - 1)
        y = (height - block_h) // 2
        for text in lines:
            x = (width - self._line_width(text, m)) // 2  # measured width, centred on the full panel
            for i, ch in enumerate(text):
                if ch == " ":
                    x += m["space"]
                else:
                    self._draw_glyph(draw, ch, x, y, m["w"], m["h"], m["s"])
                    x += m["w"]
                if i < len(text) - 1:
                    x += m["gap"]
            y += m["h"] + layout["line_gap"]

    def _draw_glyph(self, draw: ImageDraw.ImageDraw, ch: str, x0: int, y0: int, w: int, h: int, s: int) -> None:
        """One block letter in the box (x0, y0, w, h) with stroke s. Corners are notched for a rounded look."""
        c = self._banner_color

        def bar(x: int, y: int, bw: int, bh: int) -> None:
            if bw > 0 and bh > 0:
                draw.rectangle([x, y, x + bw - 1, y + bh - 1], fill=c)

        def thick(dx: float, dy: float) -> int:
            # Horizontal width a diagonal needs so its perpendicular thickness matches s.
            return max(s, round(s * math.sqrt(1 + (dx / max(1.0, dy)) ** 2)))

        def diag(xa: int, ya: int, xb: int, yb: int, t: int) -> None:
            draw.polygon([(xa, ya), (xa + t - 1, ya), (xb + t - 1, yb), (xb, yb)], fill=c)

        mid = y0 + (h - s) // 2
        if ch == "E":
            bar(x0, y0, s, h)
            bar(x0, y0, w, s)
            bar(x0, mid, w - s, s)
            bar(x0, y0 + h - s, w, s)
        elif ch == "R":
            bar(x0, y0, s, h)
            bar(x0, y0, w - s, s)
            bar(x0 + w - s, y0 + s, s, mid - y0 - s)
            bar(x0, mid, w - s, s)
            xa, ya, yb = x0 + (w - s) // 2, mid + s, y0 + h - 1
            t = thick((x0 + w - s) - xa, yb - ya)
            diag(xa, ya, x0 + w - t, yb, t)
        elif ch == "D":
            bar(x0, y0, s, h)
            bar(x0, y0, w - s, s)
            bar(x0, y0 + h - s, w - s, s)
            bar(x0 + w - s, y0 + s, s, h - 2 * s)
        elif ch == "O":
            bar(x0 + s, y0, w - 2 * s, s)
            bar(x0 + s, y0 + h - s, w - 2 * s, s)
            bar(x0, y0 + s, s, h - 2 * s)
            bar(x0 + w - s, y0 + s, s, h - 2 * s)
        elif ch == "Z":
            bar(x0, y0, w, s)
            bar(x0, y0 + h - s, w, s)
            t = thick(w - s, h - 1)
            diag(x0 + w - t, y0, x0, y0 + h - 1, t)
        elif ch == "N":
            bar(x0, y0, s, h)
            bar(x0 + w - s, y0, s, h)
            t = thick(w - s, h - 1)
            diag(x0, y0, x0 + w - t, y0 + h - 1, t)  # runs corner to corner, so it joins both uprights

    def _read_panel_size(self) -> Optional[tuple]:
        """Total (width, height) of all panels, from LEDMatrix's config.json display.hardware section.
        The plugin lives in plugin-repos/<id>/, so LEDMatrix's config is two levels up."""
        try:
            cfg_path = Path(__file__).resolve().parents[2] / "config" / "config.json"
            with open(cfg_path, encoding="utf-8") as f:
                hw = json.load(f)["display"]["hardware"]
            rows, cols = int(hw["rows"]), int(hw["cols"])
            chain, parallel = int(hw.get("chain_length", 1)), int(hw.get("parallel", 1))
            size = (cols * chain, rows * parallel)
            self.logger.info("Ketchup red zone: panel layout %dx%d (cols %d x chain %d, rows %d x parallel %d)",
                             size[0], size[1], cols, chain, rows, parallel)
            return size
        except Exception as e:
            self.logger.warning("Ketchup red zone: could not read panel layout from config.json: %s", e)
            return None

    def _load_banner_style(self, config: Dict[str, Any]) -> None:
        """Banner colour and flash settings. The letter size comes from the panel layout."""
        colour = config.get("banner_color", {"r": 255, "g": 0, "b": 0})
        self._banner_color = (colour.get("r", 255), colour.get("g", 0), colour.get("b", 0))
        self._blink_enabled = bool(config.get("banner_blink", True))
        self._blink_seconds = max(0.5, float(config.get("blink_seconds", 1.0)))
        self._blink_last = None

    def on_config_change(self, new_config: Dict[str, Any]) -> None:
        super().on_config_change(new_config)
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

    def _fetch_schedule_events(self, now: datetime) -> List[Dict[str, Any]]:
        """Scoreboard events from yesterday through 7 days ahead, one request per day.

        ESPN stopped accepting a YYYYMMDD-YYYYMMDD range (HTTP 400, "Failed to get
        events endpoint") but still answers a single date. Yesterday is included
        because ESPN dates are US Eastern and `now` is UTC, so a night game that is
        still running after midnight UTC belongs to the previous date.
        """
        events: Dict[str, Dict[str, Any]] = {}
        failures = 0
        last_error: Optional[Exception] = None
        for offset in range(-1, SCHEDULE_DAYS_AHEAD + 1):
            day = (now + timedelta(days=offset)).strftime("%Y%m%d")
            try:
                for event in fetch_scoreboard({"dates": day}):
                    events.setdefault(str(event.get("id")), event)
            except Exception as e:  # one bad day shouldn't hide the rest of the week
                failures += 1
                last_error = e
        if failures and not events:
            raise last_error
        if failures:
            self.logger.warning("Ketchup red zone: %d of %d schedule days failed to load: %s",
                                failures, SCHEDULE_DAYS_AHEAD + 2, last_error)
        return list(events.values())

    def _check_schedule(self, now: datetime) -> None:
        events = self._fetch_schedule_events(now)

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

    # ── Simulated game ───────────────────────────────────────────────────────
    def _sim_timeline(self) -> List[tuple]:
        """(seconds from start, game state, Steelers in red zone, label) for the scripted game."""
        cycles = max(1, int(self.config.get("simulate_game_cycles", 3)))
        rz = max(10.0, float(self.config.get("simulate_game_red_zone_seconds", 45)))
        between = max(10.0, float(self.config.get("simulate_game_between_seconds", 45)))
        kickoff = max(0.0, float(self.config.get("simulate_game_start_delay_seconds", 30)))  # time to get in position
        steps = [(kickoff, LIVE_STATE, False, "kickoff")]
        at = kickoff + between
        for i in range(cycles):
            steps.append((at, LIVE_STATE, True, f"red zone entry {i + 1} of {cycles}"))
            steps.append((at + rz, LIVE_STATE, False, f"red zone exit {i + 1} of {cycles}"))
            at += rz + between
        steps.append((at, FINAL_STATE, False, "final whistle"))
        return steps

    def _sim_step(self, state: str, in_red_zone: bool) -> List[str]:
        """Feed one scripted snapshot through the same handling as a real game."""
        snap = GameSnapshot(event_id="simulated", state=state, kickoff=None,
                            possession_team_id=STEELERS_TEAM_ID if in_red_zone else None,
                            is_red_zone=in_red_zone)
        self._live_event_id = "simulated" if state == LIVE_STATE else None
        self._kickoff = None
        events = self._tracker.update(snap)
        for event_name in events:
            self.logger.info("Ketchup red zone: %s (simulated)", event_name)
            self._effects.on_event(event_name)
        self._sync_ambient(datetime.now(timezone.utc))
        return events

    def _run_simulated_game(self) -> None:
        self._push_device_config(time.monotonic())
        start = time.monotonic()
        for at, state, in_red_zone, label in self._sim_timeline():
            if self._stop.wait(max(0.0, start + at - time.monotonic())):
                return
            self.logger.info("Ketchup red zone: simulated %s", label)
            self._sim_step(state, in_red_zone)
        self.logger.info("Ketchup red zone: simulated game finished. Restart the service to run it again.")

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
