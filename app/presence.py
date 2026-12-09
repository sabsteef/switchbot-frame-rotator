"""Who is home, read from Home Assistant's person entities (read-only)."""

from __future__ import annotations

import time

from aiohttp import ClientError, ClientSession, ClientTimeout

# One line per person: entity_id|name|state. Light, unlike fetching every state.
TEMPLATE = "{% for p in states.person %}{{ p.entity_id }}|{{ p.name }}|{{ p.state }}\n{% endfor %}"
CACHE_S = 60
TIMEOUT_S = 10


class PresenceError(Exception):
    """Home Assistant could not be asked."""


class Presence:
    def __init__(self, url: str, token: str) -> None:
        self._url = url.rstrip("/")
        self._token = token
        self._cache: tuple[float, list[dict]] | None = None

    async def people(self, session: ClientSession) -> list[dict]:
        """[{"entity_id", "name", "state"}], cached for a minute."""
        if self._cache and time.monotonic() - self._cache[0] < CACHE_S:
            return self._cache[1]
        try:
            async with session.post(
                f"{self._url}/api/template",
                json={"template": TEMPLATE},
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=ClientTimeout(total=TIMEOUT_S),
            ) as resp:
                if resp.status != 200:
                    raise PresenceError(f"Home Assistant gaf HTTP {resp.status}")
                text = await resp.text()
        except (ClientError, TimeoutError) as err:
            raise PresenceError(f"Home Assistant niet bereikbaar: {str(err) or type(err).__name__}") from err
        people = [
            {"entity_id": parts[0], "name": parts[1], "state": parts[2]}
            for line in text.splitlines()
            if len(parts := line.strip().split("|")) == 3
        ]
        self._cache = (time.monotonic(), people)
        return people
