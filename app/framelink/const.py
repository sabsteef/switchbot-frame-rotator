"""Art Frame constants, from github.com/se0siris/ha-switchbot-art-frame v0.8.0 (MIT)."""

from typing import Final

# The frame stores at most this many images locally.
MAX_LOCAL_IMAGES: Final = 10

# Bluetooth commands, sent encrypted like every other Art Frame command.
COMMAND_DELETE_IMAGE: Final = "570F7A0102{:02X}"
COMMAND_START_WIFI: Final = "570F7A00"  # wake Wi-Fi so the frame can fetch from the cloud
COMMAND_DOWNLOAD_IMAGE: Final = "570F7A0101{:02X}"  # download, store under this ID
COMMAND_DOWNLOAD_STATUS: Final = "570F7B00"  # progress; polled once a second

# Fields of the COMMAND_DOWNLOAD_STATUS reply (after the result byte).
STATUS_STATE: Final = 2  # 0 idle, 1 downloading, 2 finished, 3 failed
STATUS_COUNT: Final = 3
STATUS_IDS: Final = slice(4, 14)
STATUS_PERCENT: Final = 14

# The frame lists images oldest first, so first == oldest and last == newest.
IMAGE_FIRST: Final = "first"
IMAGE_LAST: Final = "last"
IMAGE_OLDEST: Final = "oldest"
IMAGE_NEWEST: Final = "newest"
IMAGE_CURRENT: Final = "current"
