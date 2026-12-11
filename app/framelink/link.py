"""One object that puts a JPEG on the frame: Bluetooth via an ESPHome proxy, image via the cloud."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import habluetooth
from aiohttp import ClientSession
from bleak_esphome import APIConnectionManager
from switchbot.devices.art_frame import SwitchbotArtFrame

from .account import AuthError, SwitchBotAccount
from .art_frame import async_delete_image, async_refresh
from .const import IMAGE_OLDEST
from .openapi import OpenApi
from .workflow import async_show_image

log = logging.getLogger("frame.link")

ADVERT_WAIT_S = 180  # the frame advertises rarely; give the proxy time to hear it
# The ESP link can stay "connected" while adverts stop arriving. If the frame is not
# heard within this time, reconnect the proxy once and wait again.
STALE_AFTER_S = 90
DEFAULT_KEEP = 8  # photos left on the frame after a change: below 10 avoids the full-frame quirks
REQUIRED = ("ESP_HOST", "FRAME_MAC", "SWITCHBOT_TOKEN", "SWITCHBOT_SECRET", "SWITCHBOT_EMAIL", "SWITCHBOT_PASSWORD")


class FrameError(Exception):
    """Something between the container and the frame went wrong (message is user-facing)."""


@dataclass(frozen=True)
class FrameConfig:
    esp_host: str
    esp_noise_psk: str | None
    frame_mac: str
    token: str
    secret: str
    email: str
    password: str
    data_dir: Path
    device_id: str = ""
    keep: int = DEFAULT_KEEP

    @staticmethod
    def missing(env: Mapping[str, str]) -> list[str]:
        return [k for k in REQUIRED if not env.get(k, "").strip()]

    @classmethod
    def from_env(cls, env: Mapping[str, str], data_dir: Path) -> FrameConfig:
        if missing := cls.missing(env):
            raise ValueError(f"Ontbreekt in .env: {', '.join(missing)}")
        return cls(
            esp_host=env["ESP_HOST"].strip(),
            esp_noise_psk=env.get("ESP_NOISE_PSK", "").strip() or None,
            frame_mac=env["FRAME_MAC"].strip().upper(),
            token=env["SWITCHBOT_TOKEN"].strip(),
            secret=env["SWITCHBOT_SECRET"].strip(),
            email=env["SWITCHBOT_EMAIL"].strip(),
            password=env["SWITCHBOT_PASSWORD"],
            data_dir=data_dir,
            device_id=env.get("SWITCHBOT_DEVICE_ID", "").strip(),
            keep=_keep(env.get("FRAME_KEEP", "")),
        )


IMAGE_LIST_START = 7  # byte where the image IDs start in the basic-info reply


def parse_basic_info(data: bytes) -> dict[str, Any]:
    """PySwitchbot's ArtFrame.get_basic_info parsing, but tolerant of a frame that reports
    more images than its reply holds (it has room for 10 IDs; a full frame sometimes says 11).
    PySwitchbot raises IndexError there; we keep the IDs that are actually in the reply."""
    count = data[6]
    listed = list(data[IMAGE_LIST_START : IMAGE_LIST_START + count])
    if len(listed) < count:
        log.debug("Lijst meldt %d foto's, antwoord bevat er %d", count, len(listed))
    return {
        "battery_charging": bool(data[1] & 0x80),
        "battery": data[1] & 0x7F,
        "firmware": data[2] / 10.0,
        "hardware": data[3],
        "display_size": (data[4] >> 4) & 0x0F,
        "display_mode": (data[4] >> 3) & 0x01,
        "last_network_status": (data[4] >> 2) & 0x01,
        "current_image_index": data[5],
        "total_num_of_images": count,
        "all_images_index": listed,
    }


def _keep(value: str) -> int:
    """FRAME_KEEP: how many photos may be on the frame after a change (2-10, default 8)."""
    if not value.strip():
        return DEFAULT_KEEP
    keep = int(value)
    if not 2 <= keep <= 10:
        raise ValueError("FRAME_KEEP moet tussen 2 en 10 liggen")
    return keep


class _ArtFrame(SwitchbotArtFrame):
    """Tolerant status parsing, and keeps the last basic info
    (PySwitchbot only caches it once it has seen an advertisement)."""

    last_info: dict[str, Any] = {}

    async def get_basic_info(self) -> dict[str, Any] | None:
        data = await self._get_basic_info()
        if not data or len(data) < IMAGE_LIST_START:
            return None
        self.last_info = parse_basic_info(data)
        return self.last_info


class _QuietManager(habluetooth.BluetoothManager):
    """habluetooth's manager without Home Assistant's discovery hook (we don't need it)."""

    def _discover_service_info(self, service_info: habluetooth.BluetoothServiceInfoBleak) -> None:
        return None


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _write_secret_json(path: Path, data: Mapping[str, Any]) -> None:
    """Write a file only the container user can read, atomically."""
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(dict(data), f)
    os.replace(tmp, path)


class FrameLink:
    def __init__(self, cfg: FrameConfig) -> None:
        self.cfg = cfg
        self.last_status: dict[str, Any] = {}
        self._key_file = cfg.data_dir / "frame_key.json"
        self._account_file = cfg.data_dir / "switchbot_account.json"
        self._session: ClientSession | None = None
        self._proxy: APIConnectionManager | None = None
        self._proxy_task: asyncio.Task | None = None
        self._account: SwitchBotAccount | None = None
        self._device_id = cfg.device_id

    # ---------- lifecycle ----------
    async def start(self) -> None:
        self._session = ClientSession()
        await _QuietManager().async_setup()
        self._start_proxy()

    async def stop(self) -> None:
        await self._stop_proxy()
        if self._session is not None:
            await self._session.close()

    def _start_proxy(self) -> None:
        self._proxy = APIConnectionManager({"address": self.cfg.esp_host, "noise_psk": self.cfg.esp_noise_psk})
        # Doesn't block startup: the proxy may be offline; aioesphomeapi keeps reconnecting.
        self._proxy_task = asyncio.create_task(self._proxy.start())
        log.info("Bluetooth-proxy: verbinden met %s", self.cfg.esp_host)

    async def _stop_proxy(self) -> None:
        if self._proxy is not None:
            await self._proxy.stop()
        if self._proxy_task is not None:
            self._proxy_task.cancel()
        self._proxy = self._proxy_task = None

    async def _restart_proxy(self) -> None:
        log.warning("ESP hoort de lijst niet: Bluetooth-proxy opnieuw verbinden")
        await self._stop_proxy()
        self._start_proxy()

    # ---------- helpers ----------
    async def _encryption_key(self) -> tuple[str, str]:
        stored = _read_json(self._key_file)
        if stored.get("mac") == self.cfg.frame_mac and stored.get("key_id") and stored.get("encryption_key"):
            return stored["key_id"], stored["encryption_key"]
        log.info("Sleutel van de lijst ophalen bij SwitchBot")
        try:
            res = await SwitchbotArtFrame.async_retrieve_encryption_key(
                self._session, self.cfg.frame_mac, self.cfg.email, self.cfg.password
            )
        except Exception as err:  # PySwitchbot raises several types here
            raise FrameError(f"Sleutel ophalen mislukt (klopt je SwitchBot e-mail/wachtwoord?): {err}") from err
        _write_secret_json(self._key_file, {"mac": self.cfg.frame_mac, **res})
        return res["key_id"], res["encryption_key"]

    async def _logged_in_account(self) -> SwitchBotAccount:
        if self._account is None:
            self._account = SwitchBotAccount(
                self._session,
                self.cfg.frame_mac,
                tokens=_read_json(self._account_file) or None,
                on_tokens=lambda t: _write_secret_json(self._account_file, t),
            )
        try:
            await self._account.async_list_images()  # also renews the session when needed
        except AuthError:
            log.info("SwitchBot-sessie verlopen: opnieuw inloggen")
            try:
                await self._account.async_login(self.cfg.email, self.cfg.password)
            except AuthError as err:
                raise FrameError(f"Inloggen bij SwitchBot mislukt: {err}") from err
        return self._account

    async def _wait_for_frame(self, seconds: float):
        manager = habluetooth.get_manager()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while (device := manager.async_ble_device_from_address(self.cfg.frame_mac, True)) is None:
            if loop.time() >= deadline:
                return None
            await asyncio.sleep(1)
        return device

    async def _ble_device(self):
        device = await self._wait_for_frame(STALE_AFTER_S)
        if device is None:
            await self._restart_proxy()
            device = await self._wait_for_frame(ADVERT_WAIT_S)
        if device is None:
            raise FrameError(
                f"De ESP ({self.cfg.esp_host}) hoort de lijst niet. Staat de ESP aan en dicht genoeg bij de lijst?"
            )
        return device

    async def _frame(self) -> _ArtFrame:
        key_id, enc_key = await self._encryption_key()
        return _ArtFrame(await self._ble_device(), key_id=key_id, encryption_key=enc_key)

    def _remember(self, frame: _ArtFrame, image_ids: list[int], current: int | None) -> None:
        battery = frame.last_info.get("battery")
        self.last_status = {"battery": battery, "image_ids": image_ids, "current_image_id": current}

    # ---------- public ----------
    async def _trim(self, frame: SwitchbotArtFrame, account: SwitchBotAccount) -> list[int]:
        """Delete the oldest photos until one more fits within `keep` (frame and cloud album)."""
        image_ids = (await async_refresh(frame)).image_ids
        deleted: list[int] = []
        while len(image_ids) >= self.cfg.keep:
            res = await async_delete_image(frame, IMAGE_OLDEST)
            deleted.append(res["deleted_image_id"])
            image_ids = res["remaining_image_ids"]
        if deleted:
            log.info("Lijst opgeruimd tot %d foto's, gewist: %s", len(image_ids), deleted)
            try:
                await account.async_delete_images(deleted)
            except Exception as err:  # the next change tidies the cloud album up again
                log.warning("Wissen uit de SwitchBot-cloud mislukt: %s", err)
        return deleted

    async def show(self, jpeg: bytes) -> dict[str, Any]:
        """Upload a JPEG and put it on the frame, deleting the oldest image if the frame is full."""
        api = OpenApi(self._session, self.cfg.token, self.cfg.secret)
        if not self._device_id:
            self._device_id = await api.find_frame_id(self.cfg.frame_mac)
        account = await self._logged_in_account()
        frame = await self._frame()
        trimmed = await self._trim(frame, account)
        result = await async_show_image(
            frame, account, lambda image: api.upload_image(self._device_id, image), jpeg, make_room=True
        )
        self._remember(frame, result.get("image_ids", []), result.get("current_image_id"))
        return {**result, "trimmed": trimmed}

    async def refresh(self) -> dict[str, Any]:
        """Read the frame's image list and battery over Bluetooth."""
        frame = await self._frame()
        status = await async_refresh(frame)
        self._remember(frame, status.image_ids, status.current)
        return self.last_status
