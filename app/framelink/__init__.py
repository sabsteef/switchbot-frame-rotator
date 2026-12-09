"""Talk to the SwitchBot AI Art Frame without Home Assistant.

Bluetooth goes through an ESPHome Bluetooth proxy (bleak-esphome), images through
SwitchBot's cloud. Import order matters: habluetooth must swap bleak's client classes
before PySwitchbot is imported, or PySwitchbot keeps the host's own Bluetooth client.
"""

from habluetooth.usage import install_multiple_bleak_catcher

install_multiple_bleak_catcher()

from .link import FrameConfig, FrameLink  # noqa: E402

__all__ = ["FrameConfig", "FrameLink"]
