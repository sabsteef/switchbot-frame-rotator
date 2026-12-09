"""SwitchBot's public Cloud API (v1.1): finding the frame and uploading an image.

Uploading only puts the image in the frame's cloud album. The frame fetches it
itself once told to over Bluetooth (see workflow.py).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
import uuid
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

API = "https://api.switch-bot.com/v1.1"
OK = 100
UPLOAD_TIMEOUT_S = 90
ART_FRAME_TYPES = ("AI Art Frame", "Art Frame")


class OpenApiError(Exception):
    """The Cloud API refused or failed."""


def sign_headers(token: str, secret: str, now_ms: int | None = None, nonce: str | None = None) -> dict[str, str]:
    """Headers for one request, signed as SwitchBot's API v1.1 requires."""
    t = str(now_ms if now_ms is not None else int(time.time() * 1000))
    nonce = nonce or str(uuid.uuid4())
    digest = hmac.new(secret.encode(), f"{token}{t}{nonce}".encode(), hashlib.sha256).digest()
    return {
        "Authorization": token,
        "sign": base64.b64encode(digest).decode(),
        "t": t,
        "nonce": nonce,
        "Content-Type": "application/json; charset=utf8",
    }


class OpenApi:
    def __init__(self, session: ClientSession, token: str, secret: str) -> None:
        self._session = session
        self._token = token
        self._secret = secret

    async def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        try:
            async with self._session.request(
                method,
                f"{API}{path}",
                json=body,
                headers=sign_headers(self._token, self._secret),
                timeout=ClientTimeout(total=UPLOAD_TIMEOUT_S),
            ) as resp:
                data = await resp.json(content_type=None)
                status = resp.status
        except (ClientError, TimeoutError, ValueError) as err:
            raise OpenApiError(f"SwitchBot Cloud API {path}: {str(err) or type(err).__name__}") from err
        if status >= 400 or not isinstance(data, dict) or data.get("statusCode") != OK:
            message = data.get("message") if isinstance(data, dict) else None
            raise OpenApiError(f"SwitchBot Cloud API {path}: HTTP {status}, {message}")
        return data.get("body")

    async def find_frame_id(self, mac: str) -> str:
        """The frame's deviceId: the one matching its MAC, else the only Art Frame."""
        body = await self._request("GET", "/devices") or {}
        frames = [
            d for d in body.get("deviceList") or []
            if any(t in str(d.get("deviceType", "")) for t in ART_FRAME_TYPES)
        ]
        wanted = mac.replace(":", "").upper()
        for d in frames:
            if str(d.get("deviceId", "")).upper() == wanted:
                return d["deviceId"]
        if len(frames) == 1:
            return frames[0]["deviceId"]
        raise OpenApiError(f"No single Art Frame in this SwitchBot account (found {len(frames)})")

    async def upload_image(self, device_id: str, jpeg: bytes) -> None:
        data_uri = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()
        await self._request(
            "POST",
            f"/devices/{device_id}/commands",
            {"command": "uploadImage", "parameter": {"imageBase64": data_uri}, "commandType": "command"},
        )
