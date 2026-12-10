"""Order of albums and photos: set in the app, followed by the rotation."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

import main
from test_main import AUTH, _upload


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Fresh, empty database and photo folder for every test."""
    monkeypatch.setattr(main, "DB_PATH", tmp_path / "frame.db")
    monkeypatch.setattr(main, "PHOTOS", tmp_path / "photos")
    with TestClient(main.app) as c:
        yield c


def _album(client, name: str) -> str:
    return client.post("/api/albums", headers=AUTH, json={"name": name}).json()["id"]


def _upload_to(client, album: str) -> str:
    pid = _upload(client)
    client.put(f"/api/photos/{pid}/album", headers=AUTH, json={"album_id": album})
    return pid


def _ids(client, album: str | None = None) -> list[str]:
    q = "" if album is None else f"?album={album}"
    return [p["id"] for p in client.get("/api/photos" + q, headers=AUTH).json()]


def test_new_photos_are_listed_in_upload_order(client):
    a, b, c = _upload(client), _upload(client), _upload(client)

    assert _ids(client, "") == [a, b, c]


def test_photo_order_can_be_set(client):
    a, b, c = _upload(client), _upload(client), _upload(client)

    r = client.put("/api/photos/order", headers=AUTH, json={"ids": [c, a, b]})

    assert r.status_code == 200
    assert _ids(client, "") == [c, a, b]


def test_album_order_can_be_set(client):
    x, y, z = _album(client, "B"), _album(client, "A"), _album(client, "C")
    assert [a["id"] for a in client.get("/api/albums", headers=AUTH).json()] == [x, y, z]

    r = client.put("/api/albums/order", headers=AUTH, json={"ids": [z, x, y]})

    assert r.status_code == 200
    assert [a["id"] for a in client.get("/api/albums", headers=AUTH).json()] == [z, x, y]


def test_all_view_follows_album_order_then_photo_order(client):
    x, y = _album(client, "X"), _album(client, "Y")
    loose = _upload(client)
    x1, y1, x2 = _upload_to(client, x), _upload_to(client, y), _upload_to(client, x)
    client.put("/api/albums/order", headers=AUTH, json={"ids": [y, x]})

    assert _ids(client) == [y1, x1, x2, loose]


def test_moved_photo_goes_to_end_of_new_album(client):
    x, y = _album(client, "X"), _album(client, "Y")
    y1 = _upload_to(client, y)
    x1 = _upload_to(client, x)
    y2 = _upload_to(client, y)
    client.post("/api/photos/bulk", headers=AUTH, json={"ids": [y1], "action": "move", "album_id": x})

    assert _ids(client, x) == [x1, y1]
    assert _ids(client, y) == [y2]


def test_order_rejects_unknown_ids(client):
    a = _upload(client)

    assert client.put("/api/photos/order", headers=AUTH, json={"ids": [a, "ffffffffffff"]}).status_code == 400
    assert client.put("/api/albums/order", headers=AUTH, json={"ids": ["nope"]}).status_code == 400


def test_order_rejects_duplicates_and_needs_auth(client):
    a = _upload(client)

    assert client.put("/api/photos/order", headers=AUTH, json={"ids": [a, a]}).status_code == 400
    assert client.put("/api/photos/order", json={"ids": [a]}).status_code == 401


def test_sequential_rotation_follows_order_and_wraps(client):
    a, b, c = _upload(client), _upload(client), _upload(client)
    client.put("/api/photos/order", headers=AUTH, json={"ids": [b, c, a]})
    main.set_setting(mode="sequential", active_album="", current_id="")

    seen = []
    for _ in range(4):
        pid = main.pick_next()
        seen.append(pid)
        main.set_setting(current_id=pid)

    assert seen == [b, c, a, b]


def test_sequential_rotation_stays_in_active_album(client):
    x, y = _album(client, "X"), _album(client, "Y")
    x1, _y1, x2 = _upload_to(client, x), _upload_to(client, y), _upload_to(client, x)
    main.set_setting(mode="sequential", active_album=x, current_id=x2)

    assert main.pick_next() == x1


def test_existing_database_gets_positions(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript(
        """CREATE TABLE photos(id TEXT PRIMARY KEY, name TEXT, created_at REAL,
               last_shown_at REAL, show_count INTEGER DEFAULT 0, album_id TEXT DEFAULT '', edits TEXT DEFAULT '{}');
           CREATE TABLE albums(id TEXT PRIMARY KEY, name TEXT, created_at REAL);
           INSERT INTO photos(id, created_at) VALUES ('p2', 2), ('p1', 1);
           INSERT INTO albums VALUES ('ab', 'b', 1), ('aa', 'A', 2);"""
    )
    con.commit()
    con.close()
    monkeypatch.setattr(main, "DB_PATH", path)

    main.init_db()

    with main.db() as c:
        photos = [r["id"] for r in c.execute("SELECT id FROM photos ORDER BY position")]
        albums = [r["id"] for r in c.execute("SELECT id FROM albums ORDER BY position")]
    assert photos == ["p1", "p2"]
    assert albums == ["aa", "ab"]
