"""Big phone photos must not push the container past its memory limit (512 MB)."""

import io
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import imaging
import main
from test_main import AUTH, _upload

APP = Path(__file__).resolve().parent.parent / "app"

# Decodes the file and reports how much extra memory the process needed at its peak.
PEAK_SCRIPT = """
import resource, sys
sys.path.insert(0, sys.argv[2])
import imaging
raw = open(sys.argv[1], "rb").read()
before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
im = imaging.open_upload(raw)
after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
unit = 1 if sys.platform == "darwin" else 1024
print((after - before) * unit // (1024 * 1024), im.size[0], im.size[1])
"""


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", tmp_path / "frame.db")
    monkeypatch.setattr(main, "PHOTOS", tmp_path / "photos")
    with TestClient(main.app) as c:
        yield c


def _rotated_jpeg(width: int, height: int) -> bytes:
    """A JPEG stored sideways with EXIF orientation 6, like an iPhone portrait photo."""
    exif = Image.Exif()
    exif[0x0112] = 6
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (200, 80, 40)).save(buf, "JPEG", quality=80, exif=exif)
    return buf.getvalue()


def test_48mp_photo_is_decoded_without_a_memory_spike(tmp_path):
    path = tmp_path / "big.jpg"
    path.write_bytes(_rotated_jpeg(8064, 6048))

    out = subprocess.run([sys.executable, "-c", PEAK_SCRIPT, str(path), str(APP)],
                         capture_output=True, text=True, check=True).stdout.split()
    peak_mb, width, height = (int(v) for v in out)

    assert peak_mb < 150, f"{peak_mb} MB extra nodig"
    assert (width, height) == (2400, imaging.MAX_ORIGINAL_SIDE)  # upright and reduced


def test_upright_small_photo_keeps_its_size():
    im = imaging.open_upload(_rotated_jpeg(400, 300))

    assert im.size == (300, 400)
    assert im.mode == "RGB"


def test_upload_failure_leaves_no_empty_folder(client):
    r = client.post("/api/photos", headers=AUTH, files={"files": ("x.jpg", b"nope", "image/jpeg")})

    assert r.json()["failed"]
    assert list(main.PHOTOS.iterdir()) == []


def test_startup_removes_folders_without_a_photo(client):
    keep = _upload(client)
    (main.PHOTOS / "aaaaaaaaaaaa").mkdir()
    (main.PHOTOS / "bbbbbbbbbbbb").mkdir()
    (main.PHOTOS / "bbbbbbbbbbbb" / "original.jpg").write_bytes(b"x")

    main.init_db()

    assert sorted(p.name for p in main.PHOTOS.iterdir()) == [keep]
