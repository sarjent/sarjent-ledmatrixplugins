"""
Offline checks for the Ketchup Red Zone plugin. No network, no hardware.

Run from anywhere:
    python plugins/ketchup-red-zone/tests/test_ketchup_red_zone.py

If LEDMatrix is checked out next to this repo, set LEDMATRIX_SRC to the LEDMatrix root
(the folder that contains src/) to run the plugin against LEDMatrix's real BasePlugin.
LEDMatrix's own requirements must be installed for that to import:
    LEDMATRIX_SRC=C:\\path\\to\\LEDMatrix python plugins/ketchup-red-zone/tests/test_ketchup_red_zone.py
"""

import logging
from PIL import Image
import os
import sys
import types
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))

LEDMATRIX_SRC = os.environ.get("LEDMATRIX_SRC")
if LEDMATRIX_SRC:
    sys.path.insert(0, LEDMATRIX_SRC)
else:
    # Stub LEDMatrix's BasePlugin so manager.py imports outside the LEDMatrix tree.
    class _BasePlugin:
        def __init__(self, plugin_id, config, display_manager, cache_manager, plugin_manager):
            self.plugin_id = plugin_id
            self.config = config
            self.display_manager = display_manager
            self.logger = logging.getLogger("test")
            self.enabled = config.get("enabled", True)

        def on_config_change(self, new_config):
            self.config = new_config

    for name in ["src", "src.plugin_system", "src.plugin_system.base_plugin"]:
        sys.modules[name] = types.ModuleType(name)
    sys.modules["src.plugin_system.base_plugin"].BasePlugin = _BasePlugin

import redzone  # noqa: E402
import effects  # noqa: E402
import manager  # noqa: E402

logging.basicConfig(level=logging.WARNING, format="%(message)s")

REAL_ON_EVENT = effects.Effects.on_event
fired = []
effects.Effects.on_event = lambda self, ev: fired.append(ev)


def event(eid, state, poss=None, rz=False, date="2026-11-29T18:00Z", steelers=True):
    comps = [{"team": {"id": "23", "abbreviation": "PIT"}}] if steelers else []
    comps.append({"team": {"id": "99", "abbreviation": "XXX"}})
    comp = {"competitors": comps, "situation": {"possession": poss, "isRedZone": rz}}
    return {"id": eid, "date": date, "status": {"type": {"state": state}}, "competitions": [comp]}


def make(extra=None):
    cfg = {"device_host": "", "enabled": True}
    cfg.update(extra or {})
    return manager.KetchupRedZonePlugin("ketchup-red-zone", cfg, None, None, None)


class FakeDisplay:
    """Stands in for LEDMatrix's display manager. The plugin sets .image and calls update_display()."""

    width = 64
    height = 32

    def __init__(self):
        self.image = None
        self.updates = 0

    def update_display(self):
        self.updates += 1


failures = 0


def check(label, cond):
    global failures
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        failures += 1


now = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)

# 1. Red zone edges, with the tracker already seeded by a first quiet snapshot
t = redzone.RedZoneTracker()
check("first snapshot seeds silently", t.update(redzone.parse_event(event("1", "in", "99", False))) == [])
check("enter fires once", t.update(redzone.parse_event(event("1", "in", "23", True))) == ["redzone_enter"])
check("repeat in red zone is silent", t.update(redzone.parse_event(event("1", "in", "23", True))) == [])
check("opponent ball in red zone is not Steelers RZ", t.update(redzone.parse_event(event("1", "in", "99", True))) == ["redzone_exit"])
check("opponent ball stays silent", t.update(redzone.parse_event(event("1", "in", "99", True))) == [])
check("steelers back in RZ fires enter", t.update(redzone.parse_event(event("1", "in", "23", True))) == ["redzone_enter"])
check("halftime (no situation) exits", t.update(redzone.parse_event(event("1", "in", None, False))) == ["redzone_exit"])
t.update(redzone.parse_event(event("1", "in", "23", True)))
check("final while in RZ exits then game_end", t.update(redzone.parse_event(event("1", "post", "23", True))) == ["redzone_exit", "game_end"])

# 2. Restart mid red zone must not replay a pour
t2 = redzone.RedZoneTracker()
check("restart in red zone seeds silently", t2.update(redzone.parse_event(event("9", "in", "23", True))) == [])
check("restart in red zone still reports state", t2.in_red_zone is True)
check("restart: next quiet poll exits without pour", t2.update(redzone.parse_event(event("9", "in", "23", False))) == ["redzone_exit"])

# 3. Non-Steelers games are ignored by parse
check("non-PIT game returns None", redzone.parse_event(event("2", "in", "99", True, steelers=False)) is None)

# 4. Schedule wait tiers
p = make()
p._kickoff = None
check("no game -> base interval", p._schedule_wait(now) == 3600)
p._kickoff = now + timedelta(minutes=10)
check("kickoff in 10 min -> 60s", p._schedule_wait(now) == 60)
p._kickoff = now + timedelta(hours=1)
check("kickoff in 1 h -> 300s", p._schedule_wait(now) == 300)
p._kickoff = now + timedelta(hours=6)
check("kickoff in 6 h -> wait until 2h before, capped at base", p._schedule_wait(now) == 3600)
p._kickoff = now + timedelta(hours=2, minutes=30)
check("kickoff in 2.5 h -> wait 30 min", p._schedule_wait(now) == 1800)

# 5. live_poll_seconds clamp
p2 = make({"live_poll_seconds": 2})
check("live poll clamped to 10", p2.live_poll_seconds == 10.0)

# 6. Schedule check: one dated call, no live id for a pre game
calls = []


def fake_fetch(params=None):
    calls.append(params)
    return [event("5", "pre", None, False, date="2026-11-29T18:00Z")]


manager.fetch_scoreboard = fake_fetch
p3 = make()
p3._check_schedule(now)
check("schedule check asks one day at a time, yesterday through 7 days ahead",
      len(calls) == 9 and all(len(c.get("dates", "")) == 8 for c in calls))
check("schedule check never sends a date range", not any("-" in c["dates"] for c in calls))
check("pre game sets kickoff, no live id", p3._live_event_id is None and p3._kickoff is not None)

# 7. Live game: schedule finds it, live poll tracks edges, final stops polling
state = {"events": [event("7", "in", "23", False)]}
manager.fetch_scoreboard = lambda params=None: (calls.append(params) or state["events"])
fired.clear()
p4 = make()
p4._check_schedule(now)
check("live game found by schedule", p4._live_event_id == "7")
p4._poll_live(now)  # seeds silently at no red zone
state["events"] = [event("7", "in", "23", True)]
p4._poll_live(now)
check("live poll fires redzone_enter", fired == ["redzone_enter"])
check("has_live_content true during red zone", p4.has_live_content() is True)
state["events"] = [event("7", "post", "23", True)]
p4._poll_live(now)
check("final fires exit + game_end and clears live id", fired[-2:] == ["redzone_exit", "game_end"] and p4._live_event_id is None)
check("has_live_content false after final", p4.has_live_content() is False)

# 8. Live priority wiring
check("live modes point at the plugin's display mode", p4.get_live_modes() == ["ketchup_red_zone"])

# 9. Display: blinks RED ZONE only while in the red zone, and always updates
def is_blank(img):
    return all(px == (0, 0, 0) for px in img.getdata())


def has_red(img):
    return any(px[0] > 0 and px[1] == 0 and px[2] == 0 for px in img.getdata())


fd = FakeDisplay()
p5 = make()
p5.display_manager = fd
p5._tracker.in_red_zone = False
p5.display()
check("outside red zone: frame is blank and updated", is_blank(fd.image) and fd.updates == 1)
check("frame matches the matrix size (64x32)", fd.image.size == (64, 32))

p5._tracker.in_red_zone = True
fake_clock = {'t': 100.0}
manager.time.monotonic = lambda: fake_clock['t']
seq = []
for _ in range(6):
    p5.display()
    seq.append(has_red(fd.image))
    fake_clock['t'] += 1.0  # display refresh is about once a second
check('in red zone: banner flashes slowly (1 s on, 1 s off)', seq == [True, False, True, False, True, False])

seq = []
for _ in range(4):
    p5.display()
    seq.append(has_red(fd.image))
    fake_clock['t'] += 0.3  # faster refreshes must not speed up the flash
check('flash timing follows blink_seconds, not the refresh rate', seq.count(True) >= 3 or seq.count(False) >= 3)

p_steady = make({'banner_blink': False})
p_steady.display_manager = FakeDisplay()
p_steady._tracker.in_red_zone = True
steady = []
for _ in range(4):
    p_steady.display()
    steady.append(has_red(p_steady.display_manager.image))
    fake_clock['t'] += 1.0
check('banner_blink off: banner stays lit', steady == [True, True, True, True])

# Drawing quality: hard pixels only, and centred on the full panel width
q = make()
q_img = Image.new('RGB', (192, 32), (0, 0, 0))
q._draw_banner(q_img, 192, 32)
lit = [p for p in q_img.getdata() if p != (0, 0, 0)]
check('no anti-aliasing: every lit pixel is the banner colour', len(lit) > 0 and all(p == (255, 0, 0) for p in lit))
cols = [x for x in range(192) if any(q_img.getpixel((x, y)) != (0, 0, 0) for y in range(32))]
left, right = cols[0], 191 - cols[-1]
check('banner centred left to right (within 1 px)', abs(left - right) <= 1)
rows = [y for y in range(32) if any(q_img.getpixel((x, y)) != (0, 0, 0) for x in range(192))]
check('192x32: letters use most of the height', len(rows) >= 24)

p5._load_banner_style({"banner_color": {"r": 0, "g": 255, "b": 0}})
p5._tracker.in_red_zone = True
g_img = Image.new("RGB", (64, 32), (0, 0, 0))
p5._draw_banner(g_img, 64, 32)
check("banner colour from config is used", any(px[1] > 0 and px[0] == 0 and px[2] == 0 for px in g_img.getdata()))

# 10. Device config payload carries only device keys, in the same names as the firmware
p6 = make({"led_count": 160, "red_pixels_start": 5, "servo_enabled": False, "device_host": "10.0.0.5", "live_priority": True})
payload = p6._device_payload()
check("payload has led_count and servo_enabled", payload.get("led_count") == 160 and payload.get("servo_enabled") is False)
check("payload excludes Pi-only keys", "live_priority" not in payload and "device_host" not in payload)


# 11. Effects: real HTTP paths, 409 handling, offline handling
sent = []
busy = {"on": False, "offline": False}


class _Resp:
    def __init__(self, body=b"{}"):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(req, timeout=None):
    sent.append((req.get_method(), req.full_url))
    if busy["offline"]:
        raise urllib.error.URLError("unreachable")
    if busy["on"] and req.full_url.endswith("/pour"):
        raise urllib.error.HTTPError(req.full_url, 409, "busy", None, None)
    return _Resp(b'{"ok":true}')


effects.urllib.request.urlopen = fake_urlopen
eff = effects.Effects("10.0.0.5", 80, logging.getLogger("test"))
effects.Effects.on_event = REAL_ON_EVENT

sent.clear()
eff.on_event("redzone_enter")
check("enter POSTs /pour", sent == [("POST", "http://10.0.0.5:80/pour")])

sent.clear()
eff.on_event("redzone_exit")
check("exit POSTs /reset", sent == [("POST", "http://10.0.0.5:80/reset")])

sent.clear()
eff.on_event("game_end")
check("game_end POSTs /reset", sent == [("POST", "http://10.0.0.5:80/reset")])

busy["on"] = True
try:
    eff.on_event("redzone_enter")
    check("busy 409 is swallowed, not raised", True)
except Exception:
    check("busy 409 is swallowed, not raised", False)
busy["on"] = False

busy["offline"] = True
try:
    eff.on_event("redzone_enter")
    check("offline device is swallowed, not raised", True)
except Exception:
    check("offline device is swallowed, not raised", False)
busy["offline"] = False

sent.clear()
ok = eff.send_config({"led_count": 160})
check("send_config POSTs /config and reports success", ok and sent == [("POST", "http://10.0.0.5:80/config")])

# 12. Config push retries while the device is unreachable, then stops once accepted
busy["offline"] = True
p7 = make({"led_count": 160, "device_host": "10.0.0.5"})
p7._effects = effects.Effects("10.0.0.5", 80, logging.getLogger("test"))
p7._push_device_config(0.0)
check("offline: not synced, retry scheduled", p7._device_config_synced is False and p7._next_config_push > 0)
busy["offline"] = False
p7._push_device_config(0.0)  # too early, should be skipped by the retry timer
check("retry timer respected", p7._device_config_synced is False)
p7._push_device_config(p7._next_config_push + 1)
check("after retry window: synced", p7._device_config_synced is True)

# 13. simulate_red_zone forces the banner and live priority, with no tracker state
p8 = make({"simulate_red_zone": True})  # cycle: 120 s, banner on for the last 20 s
start = fake_clock['t']
fake_clock['t'] = start + 10
check("simulate_red_zone: banner off early in the cycle (Vegas runs)", p8.has_live_content() is False)
fake_clock['t'] = start + 110
check("simulate_red_zone: banner on near the end of the cycle", p8.has_live_content() is True and p8._tracker.in_red_zone is False)
fd8 = FakeDisplay()
p8.display_manager = fd8
p8.display()
check("simulate_red_zone: banner drawn", has_red(fd8.image))
fake_clock['t'] = start + 125
check("simulate_red_zone: banner off again in the next cycle (Vegas resumes)", p8.has_live_content() is False)
p9 = make()
check("simulate off: no live content", p9.has_live_content() is False)

# 14. Ambient lights: on from 15 minutes before kickoff until final, sent once per change
p10 = make({"device_host": "10.0.0.5"})
p10._effects = eff
sent.clear()
p10._kickoff = now + timedelta(minutes=20)
p10._live_event_id = None
check("ambient: 20 min before kickoff is not wanted", p10._ambient_wanted(now) is False)
p10._sync_ambient(now)
check("ambient: nothing sent before the window", sent == [] and p10._ambient_on_sent is False)

later = now + timedelta(minutes=6)  # 14 minutes before kickoff
sent.clear()
p10._sync_ambient(later)
p10._sync_ambient(later)
check("ambient: POSTs /ambient/on once inside the window", sent == [("POST", "http://10.0.0.5:80/ambient/on")])

p10._live_event_id = "42"  # game live
p10._kickoff = None
sent.clear()
p10._sync_ambient(now + timedelta(hours=3))
check("ambient: stays on while the game is live, nothing new sent", sent == [] and p10._ambient_wanted(now) is True)

p10._live_event_id = None  # game final
sent.clear()
p10._sync_ambient(now + timedelta(hours=3))
check("ambient: POSTs /ambient/off after final", sent == [("POST", "http://10.0.0.5:80/ambient/off")] and p10._ambient_on_sent is False)

# 15. Schedule wakes at kickoff minus 15 minutes
p11 = make()
p11._kickoff = now + timedelta(minutes=16)
check("wake: 16 min before kickoff -> 60 s (reaches -15 on time)", p11._schedule_wait(now) == 60)
p11._kickoff = now + timedelta(minutes=45)
check("wake: 45 min before kickoff -> 300 s", p11._schedule_wait(now) == 300)

# 16. Simulated game: scripted kickoff, three red zone visits, final whistle, through the real path
class FakeBottle:
    def __init__(self):
        self.log = []
    def on_event(self, ev):
        self.log.append(ev)
    def set_ambient(self, on):
        self.log.append("ambient_on" if on else "ambient_off")
        return True
    def send_config(self, payload):
        return True

ps = make({"simulate_game": True})
ps._effects = FakeBottle()
tl = ps._sim_timeline()
check("sim timeline: kickoff, 3 entries, 3 exits, final", [s[3].split(" ")[0] for s in tl] ==
      ["kickoff", "red", "red", "red", "red", "red", "red", "final"])
check("sim timeline: kickoff after the 30 s start delay", tl[0][0] == 30)
check("sim timeline: times always increase", all(tl[i][0] < tl[i + 1][0] for i in range(len(tl) - 1)))
for _, state, in_rz, _ in tl:
    ps._sim_step(state, in_rz)
check("sim game: bottle gets ambient, 3 pours with resets, then game end",
      ps._effects.log == ["ambient_on",
                          "redzone_enter", "redzone_exit",
                          "redzone_enter", "redzone_exit",
                          "redzone_enter", "redzone_exit",
                          "game_end", "ambient_off"])
check("sim game: banner off after the final whistle", ps.has_live_content() is False)

print("\nFAILURES:", failures)
sys.exit(1 if failures else 0)
