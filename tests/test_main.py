import io
import time

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import main

AUTH = {"Authorization": "Bearer test-token-0123456789"}


@pytest.fixture
def client():
    with TestClient(main.app) as c:
        yield c


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (800, 600), "red").save(buf, "JPEG")
    return buf.getvalue()


def _upload(client) -> str:
    r = client.post("/api/photos", headers=AUTH, files={"files": ("a.jpg", _jpeg(), "image/jpeg")})
    return r.json()["added"][0]


class FakeLink:
    def __init__(self, fail=False):
        self.fail = fail
        self.shown = []
        self.last_status = {"battery": 55}

    async def show(self, jpeg):
        if self.fail:
            raise RuntimeError("ESP hoort de lijst niet")
        self.shown.append(jpeg)
        return {"image_id": 1, "image_ids": [1]}

    async def stop(self):
        pass


def test_status_reports_frame_not_configured(client):
    st = client.get("/api/status", headers=AUTH).json()

    assert st["frame_configured"] is False
    assert st["frame_battery"] is None


def test_show_without_config_gives_clear_error(client):
    pid = _upload(client)

    r = client.post(f"/api/photos/{pid}/show", headers=AUTH)

    assert r.status_code == 502
    assert "Lijst niet ingesteld" in r.json()["detail"]


def test_show_sends_processed_jpeg_and_updates_state(client, monkeypatch):
    fake = FakeLink()
    monkeypatch.setattr(main, "link", fake)
    pid = _upload(client)

    r = client.post(f"/api/photos/{pid}/show", headers=AUTH)

    assert r.status_code == 200
    assert fake.shown == [(main.PHOTOS / pid / "frame.jpg").read_bytes()]
    st = client.get("/api/status", headers=AUTH).json()
    assert st["current_id"] == pid
    assert st["frame_battery"] == 55
    assert st["last_error"] == ""


async def test_rotate_failure_records_error_and_retries_later(client, monkeypatch):
    monkeypatch.setattr(main, "link", FakeLink(fail=True))
    _upload(client)

    await main.rotate()

    s = main.get_settings()
    assert "hoort de lijst niet" in s["last_error"]
    next_try = float(s["last_change"]) + int(s["interval_min"]) * 60
    assert 800 < next_try - time.time() < 1000  # opnieuw over ~15 min


def test_requires_login(client):
    assert client.get("/api/status").status_code == 401


def test_login_sets_cookie_and_rejects_wrong_code(client):
    assert client.post("/api/login", json={"token": "wrong"}).status_code == 401
    r = client.post("/api/login", json={"token": "test-token-0123456789"})
    assert r.status_code == 200 and "frame_token" in r.cookies
    assert client.post("/api/logout").status_code == 200


def test_album_lifecycle(client):
    aid = client.post("/api/albums", headers=AUTH, json={"name": "Vakantie"}).json()["id"]
    pid = _upload(client)
    client.put(f"/api/photos/{pid}/album", headers=AUTH, json={"album_id": aid})
    client.put(f"/api/albums/{aid}", headers=AUTH, json={"name": "Zomer"})
    client.put("/api/settings", headers=AUTH, json={"active_album": aid})

    albums = client.get("/api/albums", headers=AUTH).json()
    assert [(a["name"], a["count"]) for a in albums if a["id"] == aid] == [("Zomer", 1)]
    assert [p["id"] for p in client.get(f"/api/photos?album={aid}", headers=AUTH).json()] == [pid]

    client.delete(f"/api/albums/{aid}?with_photos=true", headers=AUTH)
    assert client.get("/api/status", headers=AUTH).json()["active_album"] == ""
    assert not (main.PHOTOS / pid).exists()


def test_empty_album_name_rejected(client):
    assert client.post("/api/albums", headers=AUTH, json={"name": "  "}).status_code == 400


def test_settings_validation(client):
    assert client.put("/api/settings", headers=AUTH, json={"interval_min": 5}).status_code == 400
    assert client.put("/api/settings", headers=AUTH, json={"mode": "chaos"}).status_code == 400
    st = client.put("/api/settings", headers=AUTH, json={"enabled": False, "interval_min": 60, "mode": "random"}).json()
    assert (st["enabled"], st["interval_min"], st["mode"]) == (False, 60, "random")


def test_photo_images_and_delete(client):
    pid = _upload(client)
    assert client.get(f"/api/photos/{pid}/thumb", headers=AUTH).headers["content-type"] == "image/jpeg"
    assert client.get(f"/api/photos/{pid}/other", headers=AUTH).status_code == 404

    client.delete(f"/api/photos/{pid}", headers=AUTH)
    assert client.get(f"/api/photos/{pid}/frame", headers=AUTH).status_code == 404


def test_invalid_upload_reported_as_failed(client):
    r = client.post("/api/photos", headers=AUTH, files={"files": ("x.jpg", b"not an image", "image/jpeg")})
    assert r.json()["added"] == [] and r.json()["failed"][0]["error"] == "Geen geldige afbeelding"


def test_next_shows_least_recently_shown(client, monkeypatch):
    fake = FakeLink()
    monkeypatch.setattr(main, "link", fake)
    _upload(client)

    assert client.post("/api/next", headers=AUTH).status_code == 200
    assert len(fake.shown) == 1


def test_upload_keeps_original(client):
    pid = _upload(client)
    assert (main.PHOTOS / pid / "original.jpg").exists()
    assert client.get(f"/api/photos/{pid}/original", headers=AUTH).status_code == 200


def test_save_edits_rerenders_and_is_listed(client):
    pid = _upload(client)
    before = (main.PHOTOS / pid / "frame.jpg").read_bytes()

    r = client.put(f"/api/photos/{pid}/edits", headers=AUTH, json={"bw": True, "rotate": 90})

    assert r.status_code == 200
    assert (main.PHOTOS / pid / "frame.jpg").read_bytes() != before
    photo = next(p for p in client.get("/api/photos", headers=AUTH).json() if p["id"] == pid)
    assert photo["edits"]["bw"] is True and photo["edits"]["rotate"] == 90


def test_edits_are_validated(client):
    pid = _upload(client)
    assert client.put(f"/api/photos/{pid}/edits", headers=AUTH, json={"rotate": 45}).status_code == 422


def test_preview_returns_small_jpeg_without_saving(client):
    pid = _upload(client)
    before = (main.PHOTOS / pid / "frame.jpg").read_bytes()

    r = client.post(f"/api/photos/{pid}/preview", headers=AUTH, json={"brightness": 30})

    assert r.headers["content-type"] == "image/jpeg"
    assert max(Image.open(io.BytesIO(r.content)).size) == 900
    assert (main.PHOTOS / pid / "frame.jpg").read_bytes() == before


def test_old_photo_without_original_can_still_be_edited(client):
    pid = _upload(client)
    (main.PHOTOS / pid / "original.jpg").unlink()
    assert client.put(f"/api/photos/{pid}/edits", headers=AUTH, json={"bw": True}).status_code == 200
    assert client.get(f"/api/photos/{pid}/original", headers=AUTH).status_code == 200


def test_bulk_move_and_delete(client):
    a, b = _upload(client), _upload(client)
    aid = client.post("/api/albums", headers=AUTH, json={"name": "Bulk"}).json()["id"]

    client.post("/api/photos/bulk", headers=AUTH, json={"ids": [a, b], "action": "move", "album_id": aid})
    assert {p["id"] for p in client.get(f"/api/photos?album={aid}", headers=AUTH).json()} == {a, b}

    client.post("/api/photos/bulk", headers=AUTH, json={"ids": [a, b], "action": "delete"})
    assert client.get(f"/api/photos?album={aid}", headers=AUTH).json() == []
    assert not (main.PHOTOS / a).exists()


@pytest.mark.parametrize("bad_id", ["..", "../../etc", "ABCDEF123456", "abc"])
def test_photo_ids_cannot_escape_data_dir(client, bad_id):
    assert client.delete(f"/api/photos/{bad_id}", headers=AUTH).status_code in (404, 405)
    r = client.post("/api/photos/bulk", headers=AUTH, json={"ids": [bad_id], "action": "delete"})
    assert r.status_code == 404
    assert main.DATA.exists()


@pytest.fixture(autouse=True)
def _reset_failures():
    main._failures.clear()
    yield
    main._failures.clear()


def test_wrong_codes_block_the_ip(client):
    for _ in range(main.FAIL_LIMIT):
        assert client.post("/api/login", json={"token": "raden"}).status_code == 401
    r = client.post("/api/login", json={"token": "test-token-0123456789"})
    assert r.status_code == 429 and "15 minuten" in r.json()["detail"]


def test_block_is_per_ip(client, monkeypatch):
    monkeypatch.setattr(main, "TRUSTED_PROXIES", frozenset({"testclient"}))  # request comes via the tunnel
    for _ in range(main.FAIL_LIMIT):
        client.get("/api/status", headers={"Authorization": "Bearer fout", "CF-Connecting-IP": "203.0.113.9"})
    assert client.get("/api/status", headers={**AUTH, "CF-Connecting-IP": "203.0.113.9"}).status_code == 429
    assert client.get("/api/status", headers={**AUTH, "CF-Connecting-IP": "198.51.100.7"}).status_code == 200


def test_visit_without_cookie_is_not_counted(client):
    for _ in range(main.FAIL_LIMIT + 5):
        assert client.get("/api/status").status_code == 401
    assert client.get("/api/status", headers=AUTH).status_code == 200


def test_old_failures_expire(client, monkeypatch):
    for _ in range(main.FAIL_LIMIT):
        client.post("/api/login", json={"token": "raden"})
    later = time.time() + main.FAIL_WINDOW_S + 1
    monkeypatch.setattr(main.time, "time", lambda: later)
    assert client.post("/api/login", json={"token": "test-token-0123456789"}).status_code == 200


class FakePresence:
    def __init__(self, people=None, error=None):
        self._people, self._error = people or [], error

    async def people(self, _session):
        if self._error:
            raise PresenceError(self._error)
        return self._people


from datetime import datetime  # noqa: E402

from presence import PresenceError  # noqa: E402


def _at(monkeypatch, hour, minute=0):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, hour, minute, tzinfo=tz)

    monkeypatch.setattr(main, "datetime", FixedDateTime)


def _due(monkeypatch, presence=None):
    main.set_setting(enabled="1", last_change=0, paused_reason="")
    monkeypatch.setattr(main, "presence", presence)
    shown = []

    async def fake_rotate():
        shown.append(True)

    monkeypatch.setattr(main, "rotate", fake_rotate)
    return shown


async def test_no_change_during_quiet_hours(client, monkeypatch):
    shown = _due(monkeypatch)
    _at(monkeypatch, 2)

    await main.scheduler_tick()

    assert shown == []
    assert main.get_settings()["paused_reason"] == "Stille uren tot 08:00"


async def test_change_after_quiet_hours(client, monkeypatch):
    shown = _due(monkeypatch)
    _at(monkeypatch, 8, 1)

    await main.scheduler_tick()

    assert shown == [True]
    assert main.get_settings()["paused_reason"] == ""


async def test_no_change_when_nobody_home(client, monkeypatch):
    shown = _due(monkeypatch, FakePresence([{"entity_id": "person.a", "name": "A", "state": "not_home"}]))
    _at(monkeypatch, 12)

    await main.scheduler_tick()

    assert shown == []
    assert main.get_settings()["paused_reason"] == "Niemand thuis"


async def test_car_at_home_does_not_count_when_excluded(client, monkeypatch):
    people = [{"entity_id": "person.a", "name": "A", "state": "not_home"},
              {"entity_id": "person.car", "name": "Car", "state": "home"}]
    shown = _due(monkeypatch, FakePresence(people))
    _at(monkeypatch, 12)
    client.put("/api/settings", headers=AUTH, json={"presence_people": ["person.a"]})

    await main.scheduler_tick()

    assert shown == []


async def test_ha_down_does_not_stop_the_frame(client, monkeypatch):
    shown = _due(monkeypatch, FakePresence(error="HA weg"))
    _at(monkeypatch, 12)

    await main.scheduler_tick()

    assert shown == [True]


async def test_quiet_hours_can_be_turned_off(client, monkeypatch):
    shown = _due(monkeypatch)
    _at(monkeypatch, 2)
    client.put("/api/settings", headers=AUTH, json={"quiet_enabled": False})

    await main.scheduler_tick()

    assert shown == [True]


async def test_not_due_does_nothing(client, monkeypatch):
    shown = _due(monkeypatch)
    main.set_setting(last_change=time.time())
    _at(monkeypatch, 12)

    await main.scheduler_tick()

    assert shown == []


def test_quiet_and_presence_settings_round_trip(client):
    st = client.put("/api/settings", headers=AUTH, json={
        "quiet_start": "22:30", "quiet_end": "07:15", "presence_enabled": False}).json()
    assert (st["quiet_start"], st["quiet_end"], st["presence_enabled"]) == ("22:30", "07:15", False)
    client.put("/api/settings", headers=AUTH, json={"quiet_start": "23:00", "quiet_end": "08:00",
                                                     "presence_enabled": True, "quiet_enabled": True,
                                                     "presence_people": []})
    main.set_setting(presence_people="")


@pytest.mark.parametrize("bad", [{"quiet_start": "25:00"}, {"quiet_end": "8u"}, {"presence_people": ["zone.home"]}])
def test_bad_quiet_or_presence_settings_rejected(client, bad):
    assert client.put("/api/settings", headers=AUTH, json=bad).status_code in (400, 422)


def test_presence_list_marks_who_counts(client, monkeypatch):
    monkeypatch.setattr(main, "presence", FakePresence([
        {"entity_id": "person.a", "name": "A", "state": "home"},
        {"entity_id": "person.car", "name": "Car", "state": "home"}]))
    main.set_setting(presence_people='["person.a"]')

    r = client.get("/api/presence", headers=AUTH).json()

    main.set_setting(presence_people="")
    assert r["configured"] is True
    assert [(p["entity_id"], p["counts"]) for p in r["people"]] == [("person.a", True), ("person.car", False)]


def test_presence_list_without_ha(client, monkeypatch):
    monkeypatch.setattr(main, "presence", None)
    assert client.get("/api/presence", headers=AUTH).json() == {"configured": False, "people": [], "error": ""}


def test_presence_list_reports_ha_error(client, monkeypatch):
    monkeypatch.setattr(main, "presence", FakePresence(error="HA weg"))
    assert client.get("/api/presence", headers=AUTH).json()["error"] == "HA weg"


def test_whole_preview_is_uncropped_photo(client):
    buf = io.BytesIO()
    Image.new("RGB", (600, 1200), "blue").save(buf, "JPEG")
    pid = client.post("/api/photos", headers=AUTH, files={"files": ("p.jpg", buf.getvalue(), "image/jpeg")}).json()["added"][0]

    r = client.post(f"/api/photos/{pid}/preview?whole=true", headers=AUTH, json={"zoom": 2})

    assert Image.open(io.BytesIO(r.content)).size == (450, 900)
    assert client.get("/api/status", headers=AUTH).json()["frame_ratio"] == pytest.approx(4 / 3)
