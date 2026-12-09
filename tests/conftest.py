import os
import tempfile

# main.py reads its settings at import time.
os.environ.setdefault("API_TOKEN", "test-token-0123456789")
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="frame-test-"))
for key in ("ESP_HOST", "FRAME_MAC", "SWITCHBOT_TOKEN", "SWITCHBOT_SECRET", "SWITCHBOT_EMAIL", "SWITCHBOT_PASSWORD"):
    os.environ.pop(key, None)

# The simulated frame from se0siris's tests (see sim.py).
from sim import art_frame_device, fast_polling, frame  # noqa: E402,F401
