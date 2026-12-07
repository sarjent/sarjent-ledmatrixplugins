"""
Red zone detection for the Pittsburgh Steelers. No network I/O in this module.

Turns ESPN scoreboard snapshots into red zone edge events
("redzone_enter", "redzone_exit", "game_end").
"""

import json
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

STEELERS_TEAM_ID = "23"  # ESPN team id for PIT
STEELERS_ABBR = "PIT"

LIVE_STATE = "in"
FINAL_STATE = "post"
PRE_STATE = "pre"

SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
REQUEST_TIMEOUT = 10


@dataclass
class GameSnapshot:
    event_id: str
    state: str                      # "pre", "in", or "post"
    kickoff: Optional[datetime]     # timezone-aware
    possession_team_id: Optional[str]
    is_red_zone: bool


def parse_event(event: Dict[str, Any]) -> Optional[GameSnapshot]:
    """Return a snapshot if the event involves the Steelers, else None."""
    comps = event.get("competitions") or []
    if not comps:
        return None
    comp = comps[0]
    if not any(c.get("team", {}).get("id") == STEELERS_TEAM_ID for c in comp.get("competitors", [])):
        return None

    situation = comp.get("situation") or {}
    kickoff = None
    raw_date = event.get("date")
    if raw_date:
        try:
            kickoff = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        except ValueError:
            kickoff = None

    return GameSnapshot(
        event_id=str(event.get("id", "")),
        state=event.get("status", {}).get("type", {}).get("state", ""),
        kickoff=kickoff,
        possession_team_id=situation.get("possession"),
        is_red_zone=bool(situation.get("isRedZone")),
    )


def fetch_scoreboard(params: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    """Fetch the NFL scoreboard. `params` may include a single `dates` day like YYYYMMDD.

    ESPN rejects a YYYYMMDD-YYYYMMDD range with HTTP 400, so ask one day at a time.
    """
    url = SCOREBOARD_URL
    if params:
        url += "?" + "&".join(f"{k}={v}" for k, v in params.items())
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
        return json.loads(resp.read()).get("events", [])


class RedZoneTracker:
    """Emits an event only when the Steelers' red zone status changes.

    The first snapshot after startup only records the current state. That way a
    restart while the Steelers are already in the red zone doesn't replay a pour.
    """

    def __init__(self) -> None:
        self.in_red_zone = False
        self._seeded = False

    def update(self, snap: GameSnapshot) -> List[str]:
        now_in = (
            snap.state == LIVE_STATE
            and snap.possession_team_id == STEELERS_TEAM_ID
            and snap.is_red_zone
        )

        if not self._seeded:
            self._seeded = True
            self.in_red_zone = now_in
            return []

        if snap.state == FINAL_STATE:
            events = ["redzone_exit"] if self.in_red_zone else []
            events.append("game_end")
            self.in_red_zone = False
            return events

        if now_in and not self.in_red_zone:
            events = ["redzone_enter"]
        elif self.in_red_zone and not now_in:
            events = ["redzone_exit"]
        else:
            events = []
        self.in_red_zone = now_in
        return events
