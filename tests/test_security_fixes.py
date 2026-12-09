"""Regression tests for the findings of security audit run-1 (December 2026)."""

import os
import subprocess
import sys
import time

import pytest
import starlette
from fastapi.testclient import TestClient

import main

AUTH = {"Authorization": "Bearer test-token-0123456789"}
APP_DIR = os.path.join(os.path.dirname(__file__), "..", "app")


@pytest.fixture
def client():
    with TestClient(main.app) as c:
        yield c


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    main._failures.clear()
    monkeypatch.setattr(main, "TRUSTED_PROXIES", frozenset())
    yield
    main._failures.clear()


# --- lockout key cannot be chosen by the client ------------------------------------------

def test_spoofed_cf_header_does_not_escape_lockout(client):
    for n in range(main.FAIL_LIMIT):
        client.post("/api/login", json={"token": "raden"}, headers={"CF-Connecting-IP": f"198.51.100.{n}"})
    r = client.post("/api/login", json={"token": "raden"}, headers={"CF-Connecting-IP": "198.51.100.99"})
    assert r.status_code == 429


def test_cannot_lock_out_someone_else_by_header(client):
    for _ in range(main.FAIL_LIMIT):
        client.post("/api/login", json={"token": "raden"}, headers={"CF-Connecting-IP": "203.0.113.50"})
    # the attacker locked only itself (its own peer address), not the address it named
    assert "203.0.113.50" not in main._failures


def test_cf_header_trusted_only_from_known_proxy(client, monkeypatch):
    monkeypatch.setattr(main, "TRUSTED_PROXIES", frozenset({"testclient"}))
    for _ in range(main.FAIL_LIMIT):
        client.post("/api/login", json={"token": "raden"}, headers={"CF-Connecting-IP": "203.0.113.7"})
    assert client.get("/api/status", headers={**AUTH, "CF-Connecting-IP": "203.0.113.7"}).status_code == 429
    assert client.get("/api/status", headers={**AUTH, "CF-Connecting-IP": "203.0.113.8"}).status_code == 200


def test_invalid_header_value_from_proxy_is_not_a_key(client, monkeypatch):
    monkeypatch.setattr(main, "TRUSTED_PROXIES", frozenset({"testclient"}))
    client.post("/api/login", json={"token": "raden"}, headers={"CF-Connecting-IP": "x" * 4096})
    assert all(len(k) <= 45 for k in main._failures)


# --- lockout memory stays bounded --------------------------------------------------------

def test_requests_without_token_leave_no_entry(client):
    for _ in range(20):
        client.get("/api/status")
    assert main._failures == {}


def test_expired_entries_are_removed(client, monkeypatch):
    client.post("/api/login", json={"token": "raden"})
    later = time.time() + main.FAIL_WINDOW_S + 1
    monkeypatch.setattr(main.time, "time", lambda: later)
    client.post("/api/login", json={"token": "test-token-0123456789"})
    assert main._failures == {}


def test_failure_table_is_capped(monkeypatch):
    monkeypatch.setattr(main, "MAX_TRACKED_IPS", 5)
    for n in range(20):
        main._record_failure(f"10.0.0.{n}")
    assert len(main._failures) == 5
    assert "10.0.0.19" in main._failures and "10.0.0.0" not in main._failures


# --- the published example token is refused ----------------------------------------------

def test_example_token_refused_at_startup():
    env = {**os.environ, "API_TOKEN": "vervang-mij-door-een-lange-code", "PYTHONPATH": APP_DIR}
    r = subprocess.run([sys.executable, "-c", "import main"], env=env, capture_output=True, text=True, cwd=APP_DIR)
    assert r.returncode != 0
    assert "voorbeeldcode" in (r.stderr + r.stdout)


# --- no body is read before the code is checked, and bodies are capped -------------------

def test_unauthenticated_body_is_rejected_before_parsing(client):
    r = client.put("/api/settings", content=b'{"mode": xxxxx', headers={"Content-Type": "application/json"})
    assert r.status_code == 401  # 422 would mean the body was parsed first


def test_unauthenticated_upload_rejected(client):
    r = client.post("/api/photos", files={"files": ("a.jpg", b"x" * 2_000_000, "image/jpeg")})
    assert r.status_code == 401


def test_oversized_json_body_rejected(client):
    r = client.put("/api/settings", headers=AUTH, json={"mode": "a" * (main.MAX_JSON_BYTES + 10)})
    assert r.status_code == 413


def test_oversized_login_body_rejected(client):
    assert client.post("/api/login", json={"token": "b" * (main.MAX_JSON_BYTES + 10)}).status_code == 413


def test_overlong_token_rejected_by_model(client):
    assert client.post("/api/login", json={"token": "b" * 300}).status_code == 422


def test_normal_requests_still_work(client):
    assert client.put("/api/settings", headers=AUTH, json={"mode": "random"}).status_code == 200
    assert client.post("/api/login", json={"token": "test-token-0123456789"}).status_code == 200
    assert client.get("/healthz").status_code == 200
    assert client.get("/").status_code == 200


# --- quiet hours accept only exact HH:MM ---------------------------------------------------

@pytest.mark.parametrize("bad", ["x08:00y", '23:00"><img src=x onerror="x">', "08:00 "])
def test_quiet_time_must_be_exact(client, bad):
    assert client.put("/api/settings", headers=AUTH, json={"quiet_start": bad}).status_code == 422


def test_quiet_time_escaped_in_settings_sheet():
    html = open(os.path.join(APP_DIR, "static", "index.html")).read()
    assert 'value="${esc(st.quiet_start)}"' in html and 'value="${esc(st.quiet_end)}"' in html


# --- Starlette without the quadratic Range parsing ----------------------------------------

def test_starlette_has_range_fix():
    major, minor, patch = (int(x) for x in starlette.__version__.split(".")[:3])
    assert (major, minor, patch) >= (0, 49, 1)
