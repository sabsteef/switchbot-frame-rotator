"""Frame Rotator: bewaart onbeperkt foto's en zet ze een voor een op een
SwitchBot AI Art Frame. Bluetooth via een ESPHome-proxy, beelden via de SwitchBot cloud."""

import asyncio
import hmac
import ipaddress
import json
import logging
import os
import random
import re
import shutil
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from aiohttp import ClientSession
from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel, Field

import imaging
import rules
from framelink import FrameConfig, FrameLink
from imaging import Edits
from presence import Presence, PresenceError

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # HEIC is optioneel
    pass

log = logging.getLogger("frame")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# ---------- configuratie ----------
DATA = Path(os.getenv("DATA_DIR", "/data"))
PHOTOS = DATA / "photos"
DB_PATH = DATA / "frame.db"
API_TOKEN = os.getenv("API_TOKEN", "")
ORIENTATION = os.getenv("FRAME_ORIENTATION", "landscape").lower()
FIT_MODE = os.getenv("FIT_MODE", "fill").lower()  # fill = bijsnijden, fit = witte randen
MAX_BYTES = int(os.getenv("MAX_BYTES", "600000"))  # SwitchBot weigert boven ~650 KB
DEFAULT_INTERVAL = int(os.getenv("DEFAULT_INTERVAL_MIN", "720"))
COOKIE = "frame_token"
TZ = ZoneInfo(os.getenv("TZ", "Europe/Amsterdam"))
HA_URL = os.getenv("HA_URL", "").strip()
HA_TOKEN = os.getenv("HA_TOKEN", "").strip()
FRAME_W, FRAME_H = (1600, 1200) if ORIENTATION == "landscape" else (1200, 1600)

PLACEHOLDER_TOKENS = frozenset({"vervang-mij-door-een-lange-code"})  # uit oude .env.example-versies
if not API_TOKEN or len(API_TOKEN) < 16:
    raise SystemExit("API_TOKEN ontbreekt of is korter dan 16 tekens")
if API_TOKEN in PLACEHOLDER_TOKENS:
    raise SystemExit("API_TOKEN is nog de voorbeeldcode: maak een eigen code (openssl rand -hex 24)")


# ---------- database ----------
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db() -> None:
    PHOTOS.mkdir(parents=True, exist_ok=True)
    with db() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS photos(
                id TEXT PRIMARY KEY, name TEXT, created_at REAL,
                last_shown_at REAL, show_count INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS albums(
                id TEXT PRIMARY KEY, name TEXT, created_at REAL);
            """
        )
        cols = [r["name"] for r in con.execute("PRAGMA table_info(photos)")]
        if "album_id" not in cols:
            con.execute("ALTER TABLE photos ADD COLUMN album_id TEXT DEFAULT ''")
        if "edits" not in cols:
            con.execute("ALTER TABLE photos ADD COLUMN edits TEXT DEFAULT '{}'")
        if "position" not in cols:
            con.execute("ALTER TABLE photos ADD COLUMN position INTEGER DEFAULT 0")
            con.execute("UPDATE photos SET position=(SELECT COUNT(*) FROM photos q WHERE q.created_at<=photos.created_at)")
        if "position" not in [r["name"] for r in con.execute("PRAGMA table_info(albums)")]:
            con.execute("ALTER TABLE albums ADD COLUMN position INTEGER DEFAULT 0")
            con.execute(
                "UPDATE albums SET position=(SELECT COUNT(*) FROM albums q"
                " WHERE q.name COLLATE NOCASE<=albums.name COLLATE NOCASE)"
            )
        defaults = {
            "active_album": "",  # leeg = alle foto's
            "enabled": "1",
            "interval_min": str(DEFAULT_INTERVAL),
            "mode": "sequential",
            "current_id": "",
            "last_change": "0",
            "last_error": "",
            "paused_reason": "",
            "quiet_enabled": "1",
            "quiet_start": "23:00",
            "quiet_end": "08:00",
            "presence_enabled": "1",
            "presence_people": "",  # JSON-lijst met person.*; leeg = iedereen telt
        }
        for k, v in defaults.items():
            con.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))
        known = {r["id"] for r in con.execute("SELECT id FROM photos")}
    remove_orphans(known)


def remove_orphans(known: set[str]) -> None:
    """Folders left by an upload that never finished (for example a crash): no photo uses them."""
    for folder in PHOTOS.iterdir():
        if folder.is_dir() and PHOTO_ID.fullmatch(folder.name) and folder.name not in known:
            shutil.rmtree(folder, ignore_errors=True)
            log.info("Losse map opgeruimd: %s", folder.name)


def get_settings() -> dict:
    with db() as con:
        return {r["key"]: r["value"] for r in con.execute("SELECT * FROM settings")}


def set_setting(**kw) -> None:
    with db() as con:
        for k, v in kw.items():
            con.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(v)))


# ---------- beeldbewerking ----------
PHOTO_ID = re.compile(r"[0-9a-f]{12}")


def photo_dir(pid: str) -> Path:
    """Folder of a photo. The id ends up in file paths, so only accept our own format."""
    if not PHOTO_ID.fullmatch(pid):
        raise HTTPException(404, "Foto bestaat niet")
    return PHOTOS / pid


def load_source(folder: Path) -> Image.Image:
    """The kept original; photos from before originals were kept fall back to frame.jpg."""
    path = folder / "original.jpg"
    if not path.exists():
        path = folder / "frame.jpg"
    if not path.exists():
        raise HTTPException(404, "Foto bestaat niet")
    with Image.open(path) as im:
        return im.convert("RGB")


def write_frame(im: Image.Image, edits: Edits, folder: Path) -> None:
    frame = imaging.render(im, edits, (FRAME_W, FRAME_H), FIT_MODE)
    (folder / "frame.jpg").write_bytes(imaging.frame_jpeg(frame, MAX_BYTES))
    (folder / "thumb.jpg").write_bytes(imaging.thumbnail(frame))


PROCESS_LOCK = asyncio.Semaphore(1)


def process(raw: bytes, folder: Path) -> None:
    im = imaging.open_upload(raw)
    (folder / "original.jpg").write_bytes(imaging.to_jpeg(im))
    write_frame(im, Edits(), folder)


def photo_edits(pid: str) -> Edits:
    with db() as con:
        row = con.execute("SELECT edits FROM photos WHERE id=?", (pid,)).fetchone()
    if row is None:
        raise HTTPException(404, "Foto bestaat niet")
    return Edits.model_validate_json(row["edits"] or "{}")


# ---------- lijst ----------
show_lock = asyncio.Lock()
link: FrameLink | None = None  # None = lijst niet ingesteld in .env


async def push_to_frame(photo_id: str) -> None:
    if link is None:
        raise RuntimeError("Lijst niet ingesteld: vul .env aan (" + ", ".join(FrameConfig.missing(os.environ)) + ")")
    path = photo_dir(photo_id) / "frame.jpg"
    if not path.exists():
        raise RuntimeError("Foto bestaat niet meer")

    async with show_lock:
        result = await link.show(path.read_bytes())
        log.info("Lijst: %s", {k: result.get(k) for k in ("image_id", "deleted_image_id", "trimmed", "image_ids")})

        now = time.time()
        with db() as con:
            con.execute(
                "UPDATE photos SET last_shown_at=?, show_count=show_count+1 WHERE id=?",
                (now, photo_id),
            )
        set_setting(current_id=photo_id, last_change=now, last_error="")
        log.info("Foto %s staat op de lijst", photo_id)


# Rotation and grid order: albums in their set order, photos without an album last.
ORDER_ALL = "LEFT JOIN albums a ON a.id=p.album_id ORDER BY a.position IS NULL, a.position, p.position, p.created_at"
ORDER_ALBUM = "WHERE p.album_id=? ORDER BY p.position, p.created_at"


def ordered_photos(con: sqlite3.Connection, album: str | None, cols: str = "p.*") -> list[sqlite3.Row]:
    if album is None:
        return con.execute(f"SELECT {cols} FROM photos p {ORDER_ALL}").fetchall()
    return con.execute(f"SELECT {cols} FROM photos p {ORDER_ALBUM}", (album,)).fetchall()


def pick_next() -> str | None:
    s = get_settings()
    with db() as con:
        rows = ordered_photos(con, s["active_album"] or None, "p.id, p.last_shown_at")
    if not rows:
        return None
    ids = [r["id"] for r in rows]
    if s["mode"] == "random":
        by_age = sorted(rows, key=lambda r: r["last_shown_at"] or 0)
        pool = [r["id"] for r in by_age if r["id"] != s["current_id"]] or ids
        return random.choice(pool[: max(1, len(pool) // 2)])  # willekeurig uit minst recent getoond
    if s["current_id"] not in ids:
        return ids[0]
    return ids[(ids.index(s["current_id"]) + 1) % len(ids)]


async def rotate() -> None:
    pid = pick_next()
    if not pid:
        return
    try:
        await push_to_frame(pid)
    except Exception as e:  # noqa: BLE001
        log.error("Wisselen mislukt: %s", e)
        # niet direct opnieuw proberen: wacht 15 min
        retry_at = time.time() - int(get_settings()["interval_min"]) * 60 + 900
        set_setting(last_error=str(e)[:500], last_change=retry_at)


presence: Presence | None = None  # None = HA_URL/HA_TOKEN niet ingesteld
http: ClientSession | None = None


def counted_people(s: dict) -> list[str] | None:
    return json.loads(s["presence_people"]) if s["presence_people"] else None


async def blocked_reason(s: dict) -> str:
    """Why the scheduler must wait now ("" = it may change the photo). Manual changes are never blocked."""
    now = datetime.now(TZ).time()
    if s["quiet_enabled"] == "1" and rules.in_quiet_hours(now, s["quiet_start"], s["quiet_end"]):
        return f"Stille uren tot {s['quiet_end']}"
    if s["presence_enabled"] == "1" and presence is not None:
        try:
            people = await presence.people(http)
        except PresenceError as e:
            log.warning("%s: wissel gaat gewoon door", e)  # without HA the frame must keep working
            return ""
        if not rules.anyone_home(people, counted_people(s)):
            return "Niemand thuis"
    return ""


async def scheduler_tick() -> None:
    s = get_settings()
    if s["enabled"] != "1":
        return
    if time.time() < float(s["last_change"]) + int(s["interval_min"]) * 60:
        return
    reason = await blocked_reason(s)
    if reason != s["paused_reason"]:
        set_setting(paused_reason=reason)
    if not reason:
        await rotate()


async def scheduler() -> None:
    while True:
        await asyncio.sleep(30)
        try:
            await scheduler_tick()
        except Exception:  # the loop must survive anything
            log.exception("Planner-fout")


# ---------- app ----------
@asynccontextmanager
async def lifespan(_: FastAPI):
    global link, presence, http
    init_db()
    http = ClientSession()
    if HA_URL and HA_TOKEN:
        presence = Presence(HA_URL, HA_TOKEN)
    if missing := FrameConfig.missing(os.environ):
        log.warning("Lijst niet ingesteld, ontbreekt: %s", ", ".join(missing))
    else:
        link = FrameLink(FrameConfig.from_env(os.environ, DATA))
        await link.start()
    task = asyncio.create_task(scheduler())
    yield
    task.cancel()
    if link is not None:
        await link.stop()
    await http.close()


app = FastAPI(title="Frame Rotator", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

# ---------- poortwachter: code controleren en grootte begrenzen vóór het inlezen ----------
MAX_JSON_BYTES = 64 * 1024
MAX_UPLOAD_BYTES = 60 * 1024 * 1024  # per upload-verzoek (de app stuurt één foto per verzoek)
OPEN_API_PATHS = frozenset({"/api/login", "/api/logout"})


class GuardMiddleware:
    """FastAPI reads the whole body before route dependencies run, so check the code
    from the headers first and cap the body, for every /api request."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            return await self.inner(scope, receive, send)
        request = Request(scope)
        if scope["path"] not in OPEN_API_PATHS:
            try:
                auth(request)
            except HTTPException as e:
                return await JSONResponse({"detail": e.detail}, e.status_code)(scope, receive, send)
        limit = MAX_UPLOAD_BYTES if (scope["method"], scope["path"]) == ("POST", "/api/photos") else MAX_JSON_BYTES
        declared = request.headers.get("content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > limit):
            return await JSONResponse({"detail": "Te groot"}, 413)(scope, receive, send)
        seen = 0

        async def limited_receive():
            nonlocal seen
            message = await receive()
            seen += len(message.get("body", b""))
            if seen > limit:
                raise HTTPException(413, "Te groot")
            return message

        await self.inner(scope, limited_receive, send)


# ---------- slot tegen raden ----------
FAIL_LIMIT = 10  # foute codes per IP-adres...
FAIL_WINDOW_S = 900  # ...binnen 15 minuten, daarna 15 minuten geblokkeerd
MAX_TRACKED_IPS = 10_000  # bovengrens: oudste adres gaat eruit
# Adressen van de Cloudflare-tunnel (cloudflared). Alleen van hen geloven we CF-Connecting-IP.
TRUSTED_PROXIES = frozenset(p.strip() for p in os.getenv("TRUSTED_PROXIES", "").split(",") if p.strip())
_failures: dict[str, list[float]] = {}


def client_ip(request: Request) -> str:
    """The address wrong codes are counted against; a client cannot choose it.

    Only a request that really comes from the tunnel may name the client address
    (CF-Connecting-IP); everyone else is counted by their own connection address.
    """
    peer = request.client.host if request.client else "?"
    if peer not in TRUSTED_PROXIES:
        return peer
    try:
        return str(ipaddress.ip_address(request.headers.get("cf-connecting-ip", "").strip()))
    except ValueError:
        return peer


def _recent_failures(ip: str) -> list[float]:
    cutoff = time.time() - FAIL_WINDOW_S
    recent = [t for t in _failures.get(ip, []) if t > cutoff]
    if recent:
        _failures[ip] = recent
    else:
        _failures.pop(ip, None)
    return recent


def _record_failure(ip: str) -> int:
    if ip not in _failures and len(_failures) >= MAX_TRACKED_IPS:
        _failures.pop(next(iter(_failures)))
    _failures[ip] = [*_recent_failures(ip), time.time()]
    return len(_failures[ip])


def check_code(request: Request, token: str, message: str) -> None:
    """Compare a presented code; block an IP after FAIL_LIMIT wrong codes."""
    ip = client_ip(request)
    if len(_recent_failures(ip)) >= FAIL_LIMIT:
        raise HTTPException(429, "Te vaak een verkeerde code. Probeer het over 15 minuten opnieuw.")
    if hmac.compare_digest(token.encode(), API_TOKEN.encode()):
        return
    if token:  # no cookie yet (first visit) is not a guess
        log.warning("Verkeerde code vanaf %s (%d/%d)", ip, _record_failure(ip), FAIL_LIMIT)
    raise HTTPException(401, message)


def auth(request: Request) -> None:
    token = request.cookies.get(COOKIE, "")
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:]
    check_code(request, token, "Niet ingelogd")


class Login(BaseModel):
    token: str = Field(max_length=256)


class SettingsIn(BaseModel):
    enabled: bool | None = None
    interval_min: int | None = None
    mode: str | None = None
    active_album: str | None = None
    quiet_enabled: bool | None = None
    quiet_start: str | None = Field(None, pattern=rules.HHMM.pattern)
    quiet_end: str | None = Field(None, pattern=rules.HHMM.pattern)
    presence_enabled: bool | None = None
    presence_people: list[str] | None = Field(None, max_length=50)


class AlbumIn(BaseModel):
    name: str


class MoveIn(BaseModel):
    album_id: str


class OrderIn(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=2000)


def set_order(table: Literal["photos", "albums"], ids: list[str]) -> None:
    """Give the listed rows positions 1..n in the given order."""
    if len(set(ids)) != len(ids):
        raise HTTPException(400, "Dubbele id in volgorde")
    with db() as con:
        marks = ",".join("?" * len(ids))
        known = con.execute(f"SELECT COUNT(*) FROM {table} WHERE id IN ({marks})", ids).fetchone()[0]
        if known != len(ids):
            raise HTTPException(400, "Onbekende id in volgorde")
        con.executemany(f"UPDATE {table} SET position=? WHERE id=?", list(enumerate(ids, 1)))


def next_position(con: sqlite3.Connection, table: Literal["photos", "albums"]) -> int:
    return con.execute(f"SELECT COALESCE(MAX(position), 0) + 1 FROM {table}").fetchone()[0]


class BulkIn(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=1000)
    action: Literal["delete", "move"]
    album_id: str = ""


@app.post("/api/login")
def login(body: Login, request: Request, response: Response):
    check_code(request, body.token, "Verkeerde code")
    response.set_cookie(
        COOKIE, body.token, max_age=31536000, httponly=True, samesite="strict",
        secure=os.getenv("COOKIE_SECURE", "1") == "1",
    )
    return {"ok": True}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/albums", dependencies=[Depends(auth)])
def list_albums():
    with db() as con:
        rows = con.execute(
            """SELECT a.id, a.name, COUNT(p.id) AS count,
                      (SELECT id FROM photos WHERE album_id=a.id ORDER BY created_at DESC LIMIT 1) AS cover
               FROM albums a LEFT JOIN photos p ON p.album_id=a.id
               GROUP BY a.id ORDER BY a.position, a.name COLLATE NOCASE"""
        ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/albums", dependencies=[Depends(auth)])
def create_album(body: AlbumIn):
    name = body.name.strip()[:60]
    if not name:
        raise HTTPException(400, "Naam is leeg")
    aid = uuid.uuid4().hex[:10]
    with db() as con:
        con.execute(
            "INSERT INTO albums(id,name,created_at,position) VALUES(?,?,?,?)",
            (aid, name, time.time(), next_position(con, "albums")),
        )
    return {"id": aid, "name": name}


@app.put("/api/albums/order", dependencies=[Depends(auth)])
def order_albums(body: OrderIn):
    set_order("albums", body.ids)
    return {"ok": True}


@app.put("/api/albums/{aid}", dependencies=[Depends(auth)])
def rename_album(aid: str, body: AlbumIn):
    with db() as con:
        con.execute("UPDATE albums SET name=? WHERE id=?", (body.name.strip()[:60], aid))
    return {"ok": True}


@app.delete("/api/albums/{aid}", dependencies=[Depends(auth)])
def delete_album(aid: str, with_photos: bool = False):
    with db() as con:
        ids = [r["id"] for r in con.execute("SELECT id FROM photos WHERE album_id=?", (aid,))]
        if with_photos:
            con.execute("DELETE FROM photos WHERE album_id=?", (aid,))
        else:
            con.execute("UPDATE photos SET album_id='' WHERE album_id=?", (aid,))
        con.execute("DELETE FROM albums WHERE id=?", (aid,))
    if with_photos:
        for pid in ids:
            shutil.rmtree(PHOTOS / pid, ignore_errors=True)
    if get_settings()["active_album"] == aid:
        set_setting(active_album="")
    return {"ok": True}


@app.get("/api/photos", dependencies=[Depends(auth)])
def list_photos(album: str | None = None):
    with db() as con:
        rows = ordered_photos(con, album)
    return [{**dict(r), "edits": json.loads(r["edits"] or "{}")} for r in rows]


@app.put("/api/photos/order", dependencies=[Depends(auth)])
def order_photos(body: OrderIn):
    set_order("photos", body.ids)
    return {"ok": True}


def move_photos(ids: list[str], album_id: str) -> None:
    """Moved photos go to the end of their new album, in the given order."""
    with db() as con:
        start = next_position(con, "photos")
        con.executemany(
            "UPDATE photos SET album_id=?, position=? WHERE id=? AND album_id IS NOT ?",
            [(album_id, start + i, pid, album_id) for i, pid in enumerate(ids)],
        )


@app.put("/api/photos/{pid}/album", dependencies=[Depends(auth)])
def move_photo(pid: str, body: MoveIn):
    photo_dir(pid)
    move_photos([pid], body.album_id)
    return {"ok": True}


@app.post("/api/photos", dependencies=[Depends(auth)])
async def upload(files: list[UploadFile] = File(...), album: str = ""):
    added, failed = [], []
    for f in files:
        raw = await f.read()
        pid = uuid.uuid4().hex[:12]
        folder = PHOTOS / pid
        folder.mkdir(parents=True)
        try:
            async with PROCESS_LOCK:  # one big photo in memory at a time
                await asyncio.to_thread(process, raw, folder)
        except Exception as e:  # noqa: BLE001
            shutil.rmtree(folder, ignore_errors=True)
            failed.append({"name": f.filename, "error": str(e)})
            continue
        with db() as con:
            con.execute(
                "INSERT INTO photos(id,name,created_at,album_id,position) VALUES(?,?,?,?,?)",
                (pid, f.filename, time.time(), album, next_position(con, "photos")),
            )
        added.append(pid)
    return {"added": added, "failed": failed}


@app.delete("/api/photos/{pid}", dependencies=[Depends(auth)])
def delete(pid: str):
    delete_photos([pid])
    return {"ok": True}


def delete_photos(ids: list[str]) -> None:
    folders = [photo_dir(pid) for pid in ids]
    with db() as con:
        con.executemany("DELETE FROM photos WHERE id=?", [(pid,) for pid in ids])
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)


@app.post("/api/photos/bulk", dependencies=[Depends(auth)])
def bulk(body: BulkIn):
    for pid in body.ids:
        photo_dir(pid)
    if body.action == "delete":
        delete_photos(body.ids)
    else:
        move_photos(body.ids, body.album_id)
    return {"ok": True, "count": len(body.ids)}


@app.put("/api/photos/{pid}/edits", dependencies=[Depends(auth)])
async def save_edits(pid: str, edits: Edits):
    folder = photo_dir(pid)
    photo_edits(pid)  # 404 if unknown
    im = await asyncio.to_thread(load_source, folder)
    try:
        await asyncio.to_thread(write_frame, im, edits, folder)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    with db() as con:
        con.execute("UPDATE photos SET edits=? WHERE id=?", (edits.model_dump_json(), pid))
    return {"ok": True, "edits": edits.model_dump()}


def _preview(folder: Path, edits: Edits, whole: bool) -> bytes:
    im = load_source(folder)
    im.thumbnail((imaging.PREVIEW_SIDE * 2, imaging.PREVIEW_SIDE * 2))
    if whole:
        out = imaging.render_whole(im, edits, imaging.PREVIEW_SIDE)
    else:
        out = imaging.render(im, edits, imaging.preview_size((FRAME_W, FRAME_H)), FIT_MODE)
    return imaging.to_jpeg(out, 82)


@app.post("/api/photos/{pid}/preview", dependencies=[Depends(auth)])
async def preview(pid: str, edits: Edits, whole: bool = False):
    """whole=true: the full photo (rotated, colours), for the app's drag-to-crop frame."""
    folder = photo_dir(pid)
    data = await asyncio.to_thread(_preview, folder, edits, whole)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/photos/{pid}/show", dependencies=[Depends(auth)])
async def show_now(pid: str):
    photo_dir(pid)
    try:
        await push_to_frame(pid)
    except Exception as e:  # noqa: BLE001
        set_setting(last_error=str(e)[:500])
        raise HTTPException(502, str(e)) from e
    return {"ok": True}


@app.post("/api/next", dependencies=[Depends(auth)])
async def next_now():
    pid = pick_next()
    if not pid:
        raise HTTPException(404, "Geen foto's")
    return await show_now(pid)


@app.get("/api/photos/{pid}/{kind}", dependencies=[Depends(auth)])
def image(pid: str, kind: str):
    if kind not in ("thumb", "frame", "original"):
        raise HTTPException(404)
    path = photo_dir(pid) / f"{kind}.jpg"
    if kind == "original" and not path.exists():
        path = path.with_name("frame.jpg")
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/status", dependencies=[Depends(auth)])
def status():
    s = get_settings()
    with db() as con:
        count = con.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
    return {
        "enabled": s["enabled"] == "1",
        "interval_min": int(s["interval_min"]),
        "mode": s["mode"],
        "active_album": s["active_album"],
        "current_id": s["current_id"],
        "last_change": float(s["last_change"]),
        "next_change": float(s["last_change"]) + int(s["interval_min"]) * 60,
        "last_error": s["last_error"],
        "count": count,
        "frame_configured": link is not None,
        "frame_battery": (link.last_status.get("battery") if link else None),
        "orientation": ORIENTATION,
        "fit_mode": FIT_MODE,
        "frame_ratio": FRAME_W / FRAME_H,
        "paused_reason": s["paused_reason"],
        "quiet_enabled": s["quiet_enabled"] == "1",
        "quiet_start": s["quiet_start"],
        "quiet_end": s["quiet_end"],
        "presence_enabled": s["presence_enabled"] == "1",
        "presence_configured": presence is not None,
    }


@app.put("/api/settings", dependencies=[Depends(auth)])
def update_settings(body: SettingsIn):
    upd = {}
    if body.enabled is not None:
        upd["enabled"] = "1" if body.enabled else "0"
    if body.interval_min is not None:
        if not 30 <= body.interval_min <= 10080:
            raise HTTPException(400, "Interval moet tussen 30 min en 7 dagen liggen")
        upd["interval_min"] = body.interval_min
    if body.mode is not None:
        if body.mode not in ("sequential", "random"):
            raise HTTPException(400, "Onbekende modus")
        upd["mode"] = body.mode
    if body.active_album is not None:
        upd["active_album"] = body.active_album
    for key in ("quiet_enabled", "presence_enabled"):
        if (value := getattr(body, key)) is not None:
            upd[key] = "1" if value else "0"
    for key in ("quiet_start", "quiet_end"):
        if (value := getattr(body, key)) is not None:
            upd[key] = value
    if body.presence_people is not None:
        if not all(re.fullmatch(r"person\.[a-z0-9_]+", p) for p in body.presence_people):
            raise HTTPException(400, "Onbekende persoon")
        upd["presence_people"] = json.dumps(body.presence_people)
    set_setting(**upd)
    return status()


@app.get("/api/presence", dependencies=[Depends(auth)])
async def presence_list():
    if presence is None:
        return {"configured": False, "people": [], "error": ""}
    counted = counted_people(get_settings())
    try:
        people = await presence.people(http)
    except PresenceError as e:
        return {"configured": True, "people": [], "error": str(e)}
    return {
        "configured": True,
        "error": "",
        "people": [{**p, "counts": counted is None or p["entity_id"] in counted} for p in people],
    }


@app.get("/healthz")
def health():
    return {"ok": True}


app.add_middleware(GuardMiddleware)
app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
