"""Test: reach the SwitchBot Art Frame through the ESP32 Bluetooth proxy, without Home Assistant.

Read-only. It changes nothing on the frame.

  python ble_test.py key    fetch the frame's Bluetooth key once (asks for SwitchBot e-mail + password)
  python ble_test.py info   connect via the ESP32 and read the frame's image list and battery

Settings come from environment variables (see ble-test.env.example).
"""

import asyncio
import getpass
import os
import sys
from pathlib import Path

ADVERT_WAIT_S = 150  # the frame advertises rarely (first heard after ~80 s in a test)
CONNECT_TIMEOUT_S = 15
KEY_FILE = Path(__file__).with_name("ble-test.key.env")


def env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"Missing setting: {name}")
    return value


async def cmd_key() -> None:
    import aiohttp
    from switchbot.devices.art_frame import SwitchbotArtFrame

    mac = env("FRAME_MAC")
    print("Log in with your SwitchBot e-mail and password (Google/Apple login does not work).")
    email = input("E-mail: ").strip()
    password = getpass.getpass("Password: ")
    async with aiohttp.ClientSession() as session:
        result = await SwitchbotArtFrame.async_retrieve_encryption_key(session, mac, email, password)
    KEY_FILE.write_text(
        f"FRAME_KEY_ID={result['key_id']}\nFRAME_ENC_KEY={result['encryption_key']}\n"
    )
    KEY_FILE.chmod(0o600)
    print(f"OK. Key saved in {KEY_FILE.name}. Do not share this file.")


async def connect_proxy():
    import habluetooth
    from bleak_esphome import APIConnectionManager

    manager = APIConnectionManager(
        {"address": env("ESP_HOST"), "noise_psk": os.environ.get("ESP_NOISE_PSK") or None}
    )
    await habluetooth.BluetoothManager().async_setup()
    try:
        await asyncio.wait_for(manager.start(), CONNECT_TIMEOUT_S)
    except (TimeoutError, OSError) as err:
        await manager.stop()
        reason = str(err) or type(err).__name__
        sys.exit(f"FAIL: no connection to the ESP32 at {env('ESP_HOST')} ({reason})")
    print(f"OK: connected to ESP32 {env('ESP_HOST')}")
    return manager


async def find_frame(mac: str):
    # Ask habluetooth's manager directly: BleakScanner via the proxy returned nothing on macOS.
    import habluetooth

    manager = habluetooth.get_manager()
    print(f"Listening up to {ADVERT_WAIT_S} s for the frame ({mac})...")
    deadline = asyncio.get_running_loop().time() + ADVERT_WAIT_S
    while (device := manager.async_ble_device_from_address(mac, True)) is None:
        if asyncio.get_running_loop().time() > deadline:
            sys.exit(
                "FAIL: the ESP32 does not hear the frame. Put it closer, and close the SwitchBot app on your phone."
            )
        await asyncio.sleep(1)
    rssi = manager.async_last_service_info(mac, True)
    print(f"OK: frame heard (signal {rssi.rssi if rssi else '?'} dBm)")
    return device


async def cmd_info() -> None:
    mac = env("FRAME_MAC").upper()
    key_id, enc_key = env("FRAME_KEY_ID"), env("FRAME_ENC_KEY")
    manager = await connect_proxy()
    # Import only now: habluetooth swaps bleak's client for one that routes via the ESP32
    # during setup. Imported earlier, PySwitchbot keeps the local (Mac/Linux) Bluetooth client.
    from switchbot.devices.art_frame import SwitchbotArtFrame

    try:
        device = await find_frame(mac)
        frame = SwitchbotArtFrame(device, key_id=key_id, encryption_key=enc_key)
        info = await frame.get_basic_info()
        if not info:
            sys.exit("FAIL: frame did not answer. Wrong key, or the SwitchBot app still holds the connection?")
        print("OK: frame answered over Bluetooth via the ESP32")
        print(f"  images on frame : {info.get('all_images_index')}")
        print(f"  shown now       : {info.get('current_image_index')}")
        print(f"  battery         : {info.get('battery')}%  charging={info.get('battery_charging')}")
        print(f"  firmware        : {info.get('firmware')}")
    finally:
        await manager.stop()


COMMANDS = {"key": cmd_key, "info": cmd_info}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        sys.exit(__doc__)
    asyncio.run(COMMANDS[sys.argv[1]]())
