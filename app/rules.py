"""When the scheduler may change the photo: quiet hours and presence."""

from __future__ import annotations

import re
from datetime import time

HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def parse_hhmm(value: str) -> time:
    if not HHMM.fullmatch(value):
        raise ValueError(f"Geen geldige tijd: {value!r} (gebruik UU:MM)")
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def in_quiet_hours(now: time, start: str, end: str) -> bool:
    """True between start and end; handles a window past midnight (23:00-08:00)."""
    begin, finish = parse_hhmm(start), parse_hhmm(end)
    if begin == finish:
        return False
    if begin < finish:
        return begin <= now < finish
    return now >= begin or now < finish


def anyone_home(people: list[dict], counted: list[str] | None) -> bool:
    """people: [{"entity_id", "state"}]. counted None = everyone counts."""
    return any(
        p["state"] == "home" for p in people if counted is None or p["entity_id"] in counted
    )
