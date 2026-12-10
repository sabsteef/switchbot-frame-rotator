# SwitchBot AI Art Frame rotator

Show an unlimited number of photos on a **SwitchBot AI Art Frame** (original model), one at a time,
from a small self-hosted web app. **No Home Assistant and no SwitchBot Hub needed.**

The frame itself stores at most 10 images. This app keeps all your photos on your own server and
puts them on the frame one by one, removing the oldest each time.

```
Phone (web app)  ->  Docker container  --ESPHome API-->  ESP32 Bluetooth proxy  --BLE-->  frame
albums, editing      FastAPI + SQLite                    near the frame                    wakes up, downloads
                     SwitchBot cloud upload  ------------------------------------------->  the image over Wi-Fi
```

> **Unofficial.** This uses undocumented SwitchBot Bluetooth commands and app API calls (found by
> others, see Credits). A SwitchBot firmware or server update can break it at any time. Use at your own risk.

## Features

- Albums, multi-upload (HEIC supported), move and delete in bulk, drag and drop on desktop
- Photo editing with live preview: rotate, straighten (±15°), crop with a draggable frame and zoom,
  fill or fit, brightness, contrast, colour, black and white. The original is kept.
- Automatic rotation: interval, sequential or random, one album or all
- Set the order yourself: drag photos within an album, move albums up or down
- Quiet hours (for example no changes between 23:00 and 08:00)
- Optional: only change when someone is home (reads `person.*` from Home Assistant, read-only)
- Keeps the frame at a fixed number of photos (`FRAME_KEEP`, default 8) so it never runs full
- Shows battery level; installable on iPhone/Android as a home-screen app (PWA)
- Login with an access code, lockout after 10 wrong attempts (keyed on the real client address), request size limits checked before the body is read
- User interface in Dutch

## What you need

- A **SwitchBot AI Art Frame** (first generation; tested on the 13.3" with firmware 1.4)
- An **ESP32** running ESPHome, within a few metres of the frame (see `esphome/bt-proxy.yaml`)
- A **SwitchBot account with e-mail and password** (Google/Apple sign-in does not work)
- Your **SwitchBot API token and secret**: SwitchBot app > Profile > Preferences > tap App Version
  10 times > Developer Options
- The frame's **BLE MAC address**: SwitchBot app > frame > settings > device info
- A machine with Docker that can reach the ESP32 on your network

## Setup

1. Add the Bluetooth proxy blocks from `esphome/bt-proxy.yaml` to your ESP32 and flash it.
2. Configure the container:

   ```bash
   cp .env.example .env
   openssl rand -hex 24        # use the result as API_TOKEN
   nano .env                   # fill in ESP, frame and SwitchBot details
   docker compose up -d --build
   docker compose logs -f      # look for "Successful handshake with <your ESP>"
   ```

   Use the ESP's **IP address** for `ESP_HOST`: `name.local` usually does not resolve inside Docker.

3. Open `http://<server>:8080`, log in with your `API_TOKEN` and add photos.

Behind a Cloudflare Tunnel or reverse proxy, set `TRUSTED_PROXIES` to the address the tunnel connector
(cloudflared) or proxy connects from. Find it in the access log (`docker compose logs`) after one request through
the tunnel. Only those requests may pass the visitor address in `CF-Connecting-IP`; all other requests are counted
by their own address for the lockout (10 wrong codes = 15 minutes blocked).

On first use the container fetches the frame's Bluetooth key with your SwitchBot login and stores it,
together with the SwitchBot session, in `./data` (readable by the container user only).

Without HTTPS set `COOKIE_SECURE=0`, otherwise the login cookie is not kept. For access from outside
your home, put it behind HTTPS (for example a Cloudflare Tunnel or a reverse proxy) and set
`COOKIE_SECURE=1`. A change takes about 30 to 60 seconds; allow at least 120 seconds of proxy timeout.

### Optional: only change when someone is home

Set `HA_URL` and `HA_TOKEN` (a long-lived token of a Home Assistant user). In the app's settings
you choose which persons count. If Home Assistant cannot be reached, changes simply go ahead.

## Good to know

- **Battery**: SwitchBot rates about two years at one change per week. Every change wakes Bluetooth
  and Wi-Fi, so frequent changes drain it much faster. Quiet hours help; USB power is best.
- **Close the SwitchBot app** on your phone when not using it: it can keep the Bluetooth connection busy.
- Set the frame to **static** in the SwitchBot app, so it does not rotate on its own.
- `tools/ble_test.py` reads the frame through the ESP without changing anything, handy for troubleshooting.

## Development

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest --cov=app
```

## Credits

- [se0siris/ha-switchbot-art-frame](https://github.com/se0siris/ha-switchbot-art-frame) (MIT): the frame
  download/delete logic in `app/framelink/` and the frame simulator in `tests/sim.py` come from this
  Home Assistant integration.
- [OmegaProj3ct/appletv-switchbot-artframe](https://github.com/OmegaProj3ct/appletv-switchbot-artframe) (MIT):
  showed that it works without Home Assistant.
- [PySwitchbot](https://github.com/sblibs/pySwitchbot) and [bleak-esphome](https://github.com/Bluetooth-Devices/bleak-esphome).

Not affiliated with or endorsed by SwitchBot.

## License

MIT, see `LICENSE`.
