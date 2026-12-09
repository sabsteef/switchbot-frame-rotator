import base64
import hashlib
import hmac

import pytest

from framelink.openapi import OpenApi, OpenApiError, sign_headers


def test_sign_headers_follow_switchbot_v11_scheme():
    headers = sign_headers("tok", "sec", now_ms=1700000000000, nonce="n-1")

    expected = base64.b64encode(hmac.new(b"sec", b"tok1700000000000n-1", hashlib.sha256).digest()).decode()
    assert headers["sign"] == expected
    assert headers["Authorization"] == "tok"
    assert headers["t"] == "1700000000000"
    assert headers["nonce"] == "n-1"


def _api_with(body):
    api = OpenApi(session=None, token="t", secret="s")
    calls = []

    async def fake_request(method, path, payload=None):
        calls.append((method, path, payload))
        return body

    api._request = fake_request
    return api, calls


async def test_find_frame_id_prefers_device_matching_mac():
    api, _ = _api_with({"deviceList": [
        {"deviceId": "AAAAAAAAAAAA", "deviceType": "AI Art Frame"},
        {"deviceId": "AABBCCDDEEFF", "deviceType": "AI Art Frame"},
        {"deviceId": "CCCCCCCCCCCC", "deviceType": "Hub Mini"},
    ]})

    assert await api.find_frame_id("AA:BB:CC:DD:EE:FF") == "AABBCCDDEEFF"


async def test_find_frame_id_falls_back_to_only_frame():
    api, _ = _api_with({"deviceList": [{"deviceId": "XYZ", "deviceType": "AI Art Frame"}]})

    assert await api.find_frame_id("AA:BB:CC:DD:EE:FF") == "XYZ"


async def test_find_frame_id_fails_without_frame():
    api, _ = _api_with({"deviceList": [{"deviceId": "HUB", "deviceType": "Hub Mini"}]})

    with pytest.raises(OpenApiError):
        await api.find_frame_id("AA:BB:CC:DD:EE:FF")


async def test_upload_image_sends_jpeg_as_data_uri():
    api, calls = _api_with(None)

    await api.upload_image("DEV1", b"\xff\xd8jpeg")

    method, path, payload = calls[0]
    assert (method, path) == ("POST", "/devices/DEV1/commands")
    assert payload["command"] == "uploadImage"
    assert payload["parameter"]["imageBase64"] == "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8jpeg").decode()
