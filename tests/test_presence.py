import pytest
from aiohttp import ClientConnectionError

import presence as presence_mod
from presence import Presence, PresenceError


class FakeResponse:
    def __init__(self, status, text):
        self.status = status
        self._text = text

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, status=200, text="", error=None):
        self.status, self.text, self.error = status, text, error
        self.calls = []

    def post(self, url, json, headers, timeout):
        self.calls.append((url, json, headers))
        if self.error:
            raise self.error
        return FakeResponse(self.status, self.text)


async def test_people_parsed_from_template():
    session = FakeSession(text="person.alice|Alice|home\nperson.car|Car|not_home\n\n")

    people = await Presence("http://ha:8123/", "tok").people(session)

    assert people == [
        {"entity_id": "person.alice", "name": "Alice", "state": "home"},
        {"entity_id": "person.car", "name": "Car", "state": "not_home"},
    ]
    url, body, headers = session.calls[0]
    assert url == "http://ha:8123/api/template"
    assert headers["Authorization"] == "Bearer tok"


async def test_people_cached_for_a_minute(monkeypatch):
    session = FakeSession(text="person.a|A|home\n")
    p = Presence("http://ha", "t")
    await p.people(session)
    await p.people(session)
    assert len(session.calls) == 1

    real = presence_mod.time.monotonic()
    monkeypatch.setattr(presence_mod.time, "monotonic", lambda: real + presence_mod.CACHE_S + 1)
    await p.people(session)
    assert len(session.calls) == 2


async def test_http_error_raises_presence_error():
    with pytest.raises(PresenceError, match="HTTP 401"):
        await Presence("http://ha", "t").people(FakeSession(status=401))


async def test_unreachable_raises_presence_error():
    with pytest.raises(PresenceError, match="niet bereikbaar"):
        await Presence("http://ha", "t").people(FakeSession(error=ClientConnectionError("down")))
