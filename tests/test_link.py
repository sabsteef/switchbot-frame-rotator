import json
import stat

import pytest

import framelink.link as link_mod
from framelink.account import AuthError
from framelink.link import FrameConfig, FrameError, FrameLink, _write_secret_json

ENV = {
    "ESP_HOST": "esp-proxy.local",
    "ESP_NOISE_PSK": "psk",
    "FRAME_MAC": "aa:bb:cc:dd:ee:ff",
    "SWITCHBOT_TOKEN": "tok",
    "SWITCHBOT_SECRET": "sec",
    "SWITCHBOT_EMAIL": "a@b.c",
    "SWITCHBOT_PASSWORD": "pw",
}


def test_missing_lists_empty_settings():
    assert FrameConfig.missing({**ENV, "SWITCHBOT_TOKEN": " "}) == ["SWITCHBOT_TOKEN"]


def test_from_env_normalises_mac_and_optional_psk(tmp_path):
    cfg = FrameConfig.from_env({**ENV, "ESP_NOISE_PSK": ""}, tmp_path)

    assert cfg.frame_mac == "AA:BB:CC:DD:EE:FF"
    assert cfg.esp_noise_psk is None


def test_from_env_rejects_incomplete_config(tmp_path):
    with pytest.raises(ValueError, match="FRAME_MAC"):
        FrameConfig.from_env({k: v for k, v in ENV.items() if k != "FRAME_MAC"}, tmp_path)


def test_secret_files_are_owner_only(tmp_path):
    path = tmp_path / "s.json"

    _write_secret_json(path, {"a": 1})

    assert json.loads(path.read_text()) == {"a": 1}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.fixture
def link(tmp_path):
    return FrameLink(FrameConfig.from_env(ENV, tmp_path))


async def test_encryption_key_is_cached(link, monkeypatch):
    _write_secret_json(link._key_file, {"mac": "AA:BB:CC:DD:EE:FF", "key_id": "k1", "encryption_key": "e1"})

    async def boom(*_a, **_k):
        raise AssertionError("should not fetch the key again")

    monkeypatch.setattr(link_mod.SwitchbotArtFrame, "async_retrieve_encryption_key", boom)

    assert await link._encryption_key() == ("k1", "e1")


async def test_encryption_key_fetched_once_and_stored(link, monkeypatch):
    async def fetch(_session, mac, email, password):
        assert (mac, email, password) == ("AA:BB:CC:DD:EE:FF", "a@b.c", "pw")
        return {"key_id": "k2", "encryption_key": "e2"}

    monkeypatch.setattr(link_mod.SwitchbotArtFrame, "async_retrieve_encryption_key", fetch)

    assert await link._encryption_key() == ("k2", "e2")
    assert json.loads(link._key_file.read_text())["key_id"] == "k2"


async def test_encryption_key_failure_is_user_facing(link, monkeypatch):
    async def fail(*_a, **_k):
        raise RuntimeError("bad login")

    monkeypatch.setattr(link_mod.SwitchbotArtFrame, "async_retrieve_encryption_key", fail)

    with pytest.raises(FrameError, match="Sleutel ophalen mislukt"):
        await link._encryption_key()


class FakeAccount:
    def __init__(self, fail_first=True):
        self.fail_first = fail_first
        self.logins = []

    async def async_list_images(self):
        if self.fail_first:
            self.fail_first = False
            raise AuthError("expired")
        return []

    async def async_login(self, email, password):
        self.logins.append((email, password))


async def test_account_logs_in_again_when_session_expired(link):
    link._account = FakeAccount()

    assert await link._logged_in_account() is link._account
    assert link._account.logins == [("a@b.c", "pw")]


async def test_show_uploads_to_frame_and_remembers_battery(link, monkeypatch):
    class FakeFrame:
        last_info = {"battery": 69}

    uploaded = []

    async def find_frame_id(self, mac):
        return "DEV1"

    async def upload_image(self, device_id, jpeg):
        uploaded.append((device_id, jpeg))

    async def fake_workflow(device, account, upload, image, make_room):
        assert make_room is True
        await upload(image)
        return {"image_id": 7, "image_ids": [1, 7], "current_image_id": 7, "deleted_image_id": 3}

    async def fake_account():
        return FakeAccount(fail_first=False)

    async def fake_frame():
        return FakeFrame()

    monkeypatch.setattr(link_mod.OpenApi, "find_frame_id", find_frame_id)
    monkeypatch.setattr(link_mod.OpenApi, "upload_image", upload_image)
    monkeypatch.setattr(link_mod, "async_show_image", fake_workflow)
    monkeypatch.setattr(link, "_logged_in_account", fake_account)
    monkeypatch.setattr(link, "_frame", fake_frame)

    async def no_trim(frame, account):
        return []

    monkeypatch.setattr(link, "_trim", no_trim)

    result = await link.show(b"jpeg")

    assert uploaded == [("DEV1", b"jpeg")]
    assert result["deleted_image_id"] == 3
    assert link.last_status == {"battery": 69, "image_ids": [1, 7], "current_image_id": 7}


from framelink.link import _ArtFrame, parse_basic_info  # noqa: E402

# A real reply from a 13.3" frame (9 images), and the same with count 11 in a full 10-slot reply.
REAL = bytes.fromhex("01400e01102a098da25f1c788741e62a00")
FULL_SAYS_11 = bytes.fromhex("01400e01102a0b8da25f1c788741e62a55")


def test_parse_real_reply():
    info = parse_basic_info(REAL)
    assert info["battery"] == 64 and info["firmware"] == 1.4
    assert info["current_image_index"] == 0x2A
    assert info["all_images_index"] == [0x8D, 0xA2, 0x5F, 0x1C, 0x78, 0x87, 0x41, 0xE6, 0x2A]


def test_parse_tolerates_count_larger_than_reply():
    info = parse_basic_info(FULL_SAYS_11)
    assert info["total_num_of_images"] == 11
    assert len(info["all_images_index"]) == 10


async def test_art_frame_uses_tolerant_parsing():
    frame = _ArtFrame.__new__(_ArtFrame)

    async def reply():
        return FULL_SAYS_11

    frame._get_basic_info = reply
    info = await frame.get_basic_info()
    assert len(info["all_images_index"]) == 10
    assert frame.last_info is info


async def test_art_frame_empty_reply_is_none():
    frame = _ArtFrame.__new__(_ArtFrame)

    async def reply():
        return b"\x01\x40"

    frame._get_basic_info = reply
    assert await frame.get_basic_info() is None


class _Status:
    def __init__(self, ids):
        self.image_ids = ids


class _CloudAccount:
    def __init__(self, fail=False):
        self.deleted, self.fail = [], fail

    async def async_delete_images(self, ids):
        if self.fail:
            raise RuntimeError("cloud weg")
        self.deleted.extend(ids)


def _fake_frame_ops(monkeypatch, ids):
    state = {"ids": list(ids)}

    async def refresh(frame):
        return _Status(list(state["ids"]))

    async def delete(frame, target):
        assert target == "oldest"
        gone = state["ids"].pop(0)
        return {"deleted_image_id": gone, "remaining_image_ids": list(state["ids"])}

    monkeypatch.setattr(link_mod, "async_refresh", refresh)
    monkeypatch.setattr(link_mod, "async_delete_image", delete)
    return state


async def test_trim_keeps_room_for_one_more(link, monkeypatch):
    state = _fake_frame_ops(monkeypatch, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
    account = _CloudAccount()

    deleted = await link._trim(object(), account)

    assert deleted == [1, 2, 3]  # 7 left, the new photo makes 8
    assert state["ids"] == [4, 5, 6, 7, 8, 9, 10]
    assert account.deleted == [1, 2, 3]


async def test_trim_does_nothing_below_limit(link, monkeypatch):
    _fake_frame_ops(monkeypatch, [1, 2, 3])
    account = _CloudAccount()

    assert await link._trim(object(), account) == []
    assert account.deleted == []


async def test_trim_survives_cloud_failure(link, monkeypatch):
    _fake_frame_ops(monkeypatch, list(range(1, 9)))

    assert await link._trim(object(), _CloudAccount(fail=True)) == [1]


@pytest.mark.parametrize("value, keep", [("", 8), ("5", 5), (" 10 ", 10)])
def test_frame_keep_setting(tmp_path, value, keep):
    assert FrameConfig.from_env({**ENV, "FRAME_KEEP": value}, tmp_path).keep == keep


@pytest.mark.parametrize("bad", ["1", "11", "acht"])
def test_frame_keep_rejects_bad_values(tmp_path, bad):
    with pytest.raises(ValueError):
        FrameConfig.from_env({**ENV, "FRAME_KEEP": bad}, tmp_path)


class _FakeManager:
    """habluetooth manager that hears the frame only after `heard_after_restarts` proxy restarts."""

    def __init__(self, link, heard_after_restarts):
        self.link, self.heard_after = link, heard_after_restarts

    def async_ble_device_from_address(self, mac, connectable):
        return "device" if self.link.restarts >= self.heard_after else None


def _fake_proxy(link, monkeypatch, heard_after_restarts):
    link.restarts = 0

    async def restart():
        link.restarts += 1

    monkeypatch.setattr(link, "_restart_proxy", restart)
    monkeypatch.setattr(link_mod.habluetooth, "get_manager", lambda: _FakeManager(link, heard_after_restarts))
    monkeypatch.setattr(link_mod, "STALE_AFTER_S", 0)
    monkeypatch.setattr(link_mod, "ADVERT_WAIT_S", 0)


async def test_frame_heard_without_restart(link, monkeypatch):
    _fake_proxy(link, monkeypatch, heard_after_restarts=0)

    assert await link._ble_device() == "device"
    assert link.restarts == 0


async def test_stuck_proxy_is_reconnected_once(link, monkeypatch):
    _fake_proxy(link, monkeypatch, heard_after_restarts=1)

    assert await link._ble_device() == "device"
    assert link.restarts == 1


async def test_not_heard_after_reconnect_gives_clear_error(link, monkeypatch):
    _fake_proxy(link, monkeypatch, heard_after_restarts=99)

    with pytest.raises(FrameError, match="hoort de lijst niet"):
        await link._ble_device()
    assert link.restarts == 1
