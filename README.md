# ikea-tradfri-esp32h2

Turn an inexpensive **ESP32-H2** board (such as an ESP32-H2 SuperMini) into a standalone **USB Zigbee 3.0 coordinator** for **IKEA TRÅDFRI** bulbs, LED drivers (10 W / 30 W), and 5-button remotes (E1810 / E1524) — controlled over USB serial from a **Raspberry Pi** or Linux PC with **zero third-party Python dependencies**.

Unlike cloud hubs or heavy Zigbee stacks, everything runs locally over a simple line-based USB serial protocol while keeping your physical IKEA remote working directly alongside software control — and letting you repurpose unused remote buttons (like `<` and `>` on an E1810) to trigger shell commands, webhooks, or other smart lights.

## Features

- **Pure ESP-IDF Zigbee Coordinator (`main/`)** — runs on an ESP32-H2 over native USB Serial/JTAG (`/dev/ttyACM0`, no UART bridge needed). Persists the Zigbee network, paired devices, and group subscriptions across reboots and unplugging.
- **Legacy IKEA Device Support** — works cleanly with both modern Zigbee 3.0 bulbs/remotes and older ZLL/HA 1.2 hardware (e.g. TRADFRI Driver 30W, E1810 `SWBuildID 1.2.223`) without TCLK join drops.
- **Remote + Host Coexistence** — physical IKEA remotes keep controlling lights directly (even if the Raspberry Pi is off), while the ESP32-H2 listens in on the group and streams every press as structured `EVT remote` lines.
- **Separate Interactive Pairing Wizards (`host/pair_light.py`, `host/pair_remote.py`)** — dedicated step-by-step tools for lights/drivers and remotes, with live ACK checks, firmware/binding diagnostics, and Touchlink steal detection.
- **Button-Event Daemon & Serial Multiplexer (`host/tradfrid.py`)** — single systemd user service that owns the USB serial port, debounces router rebroadcasts, hot-reloads `actions.json` on edit, and serves a local Unix socket so CLI commands and live `watch` streams never fight over `/dev/ttyACM0`.
- **Offline Solar & Fixed-Time Scheduler (`host/schedule.py`)** — optional pure-stdlib NOAA sunrise/sunset + weekday scheduler (`systemd` timer) for automatic morning/sunset/midnight lighting with zero internet dependency.
- **Zero Python Dependencies** — every script in `host/` uses only the Python 3 standard library.

## Hardware

- **Board:** ESP32-H2 (tested on ESP32-H2 SuperMini / ESP32-H2FH4 with 4 MB flash)
  - USB-C native USB Serial/JTAG (`/dev/serial/by-id/usb-Espressif_USB_JTAG*` or `/dev/ttyACM*`)
  - Blue LED on `GPIO13` pulses only while transmitting Zigbee frames (`GPIO8` RGB LED unused)
  - `BOOT` button (`GPIO9`) opens Zigbee joining (`permit`) for 180 seconds
- **Host:** Raspberry Pi (tested on RPi 5) or any Linux machine with Python 3.9+
- **Tested Zigbee Devices:** IKEA TRADFRI Driver 30W, IKEA TRADFRI bulbs, IKEA TRADFRI Remote Control E1810 (5-button round)

## Quick Start

### 1. Build and Flash Firmware

Requires **ESP-IDF v5.4+** (`espressif/esp-zigbee-lib` 1.6.x is fetched automatically via `main/idf_component.yml`):

```bash
source ~/esp/esp-idf/export.sh
idf.py set-target esp32h2   # first time only
idf.py build
idf.py -p /dev/serial/by-id/usb-Espressif_USB_JTAG* flash
```

On first boot, the ESP32-H2 forms a Zigbee network on the quietest channel (11–26) and saves it to NVS + `zb_storage`. Flashing updates preserves your paired devices; run `tradfri.py factory-reset` (or `idf.py erase-flash`) only when you want a fresh network.

### 2. Verify USB Connection

Make sure your user can access `/dev/ttyACM*` (usually via the `dialout` or `plugdev` group):

```bash
python3 host/tradfri.py ping
# OK pong
python3 host/tradfri.py status
```

### 3. Pair Lights and Remotes (Separate Wizards)

Stop `tradfri.service` first if it is already running so the wizard has exclusive access to the serial port.

**Pair lights or LED drivers:**

```bash
python3 host/pair_light.py
```

- Walks you through resetting bulbs or TRADFRI 10 W / 30 W drivers, verifies join + authorization, tests live `off` / `on` ACKs, and optionally adds new lights to an existing Zigbee group.

**Pair and bind a remote (leaves paired lights untouched):**

```bash
python3 host/pair_remote.py
```

- Reads the remote's `SWBuildID` and ZDO binding table, then automatically picks the right strategy for its firmware:
  - **Legacy E1810 (`fw < 2.3.014`, e.g. `1.2.223`):** adds lights and coordinator to the remote's default broadcast group (`group add all 0x<gid>`).
  - **E1810 `fw 2.3.014–2.3.074` & `24.4.5+`:** clears conflicting entries and sets an exclusive group bind (`bind-group`).
  - **E1810 `fw 2.3.075–2.3.080`:** direct unicast bind to the light (`bind <remote> <light>`).
  - **Fallback:** coordinator bind + software relay (`bind-self` + `relay on all`).

### Multiple Lights & Remotes

The ESP32-H2 firmware supports up to **16 paired Zigbee devices** (`MAX_DEVICES` / `MAX_CHILDREN` in `main/`) in any combination of lights, LED drivers, and remotes:

- **Multiple lights:** run `python3 host/pair_light.py` as many times as needed (it loops to pair multiple lights in one session and lets you assign each light to an existing Zigbee group or leave it independent).
- **Multiple remotes / separate rooms:** run `python3 host/pair_remote.py` and choose `new` (or pass `--new`) to add another remote without removing existing ones. Each remote can be bound to `all` lights, a specific subset of light IDs (e.g. `0,2` on its own Zigbee group so Room A and Room B stay independent), or `none` (button-only remote for host actions).
- **Per-remote custom actions:** in `~/.config/tradfri/actions.json`, scope any button to a specific remote ID (`"1:right"`, `"3:right"`) — `tradfrid.py` tracks debounce and hold/release state independently per remote.
- **Persistent group subscriptions:** on reboot, the coordinator automatically re-subscribes to every distinct Zigbee group across all paired lights so `EVT remote` events keep arriving from all remotes.

## CLI Usage (`host/tradfri.py`)

`tradfri.py` automatically uses the `tradfrid.py` Unix socket when the service is running, or falls back to direct USB serial (`--port` or `$TRADFRI_PORT` forces direct serial):

```bash
tradfri ping                    # OK pong
tradfri status                  # network PAN, channel, device count, uptime
tradfri list                    # paired lights and remotes with IDs and groups
tradfri on all                  # turn all paired lights on
tradfri off all                 # turn all paired lights off
tradfri toggle 0                # toggle device id 0
tradfri level 50% all 10        # dim to 50% over 1.0 s (10 deciseconds)
tradfri ct 2700K all            # color temperature (Kelvin or mireds)
tradfri color 0.31 0.33 0       # CIE xy color
tradfri state 0                 # query current on/off, level, color temp
tradfri permit 180              # open joining for 180 s (or press BOOT)
tradfri watch                   # stream live EVT and decoded BTN events
```

Daemon-only commands (when `tradfri.service` is running):

```bash
tradfri actions                 # list active button-to-action mappings
tradfri reload                  # reload actions.json immediately
tradfri trigger right           # simulate a button press to test an action
```

Exit codes: `0` on `OK`, `1` on `ERR` or timeout, `2` on serial/socket connection error.

## Background Service & Custom Button Actions (`host/tradfrid.py`)

Running `tradfrid.py` as a lingering `systemd` user service gives you:

1. **Single serial owner** — auto-reconnects if the ESP32-H2 is unplugged, and multiplexes `tradfri` CLI commands + multiple `tradfri watch` clients over `$XDG_RUNTIME_DIR/tradfri/tradfri.sock`.
2. **Button decoding & debounce** — decodes E1810 presses into readable names and suppresses duplicate frames rebroadcast by Zigbee router lights (default `350 ms`).
3. **Hot-reloaded actions (`~/.config/tradfri/actions.json`)** — edit the JSON file and the very next press runs your updated action (no restart required).

### Install on Raspberry Pi / Linux

```bash
mkdir -p ~/.local/share/tradfri ~/.config/tradfri ~/.config/systemd/user ~/.local/bin
cp host/tradfri.py host/tradfrid.py host/schedule.py ~/.local/share/tradfri/
chmod +x ~/.local/share/tradfri/*.py
ln -sf ~/.local/share/tradfri/tradfri.py ~/.local/bin/tradfri
ln -sf ~/.local/share/tradfri/schedule.py ~/.local/bin/tradfri-schedule
cp host/actions.example.json ~/.config/tradfri/actions.json
cp host/systemd/tradfri.service ~/.config/systemd/user/

# Enable start-on-boot without login
loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now tradfri.service
```

Check logs live:

```bash
journalctl _SYSTEMD_USER_UNIT=tradfri.service -f
```

### E1810 Button Names & `actions.json`

| Remote Button | Decoded Name | Raw ZCL Frame |
| --- | --- | --- |
| Center power | `power` | `cluster=0x0006 cmd=0x02` |
| Brightness up / down tap | `bright_up`, `bright_down` | `cluster=0x0008 cmd=0x06 / 0x02` |
| Brightness up / down hold & release | `bright_up_hold`, `bright_down_hold`, `bright_up_release`, `bright_down_release` | `cluster=0x0008 cmd=0x05 / 0x01 / 0x07 / 0x03` |
| Right arrow (`>`) tap | `right` | `cluster=0x0005 cmd=0x07 manuf=1 payload=00010d00` |
| Left arrow (`<`) tap | `left` | `cluster=0x0005 cmd=0x07 manuf=1 payload=01010d00` |
| Arrow hold & release | `right_hold`, `left_hold`, `right_release`, `left_release` | `cluster=0x0005 cmd=0x08 / 0x09 manuf=1` |

Each action in `~/.config/tradfri/actions.json` can be:

- **Shell command string:** `"echo Pressed $TRADFRI_BUTTON"`
- **Argv list (no shell):** `["/usr/local/bin/my-script", "arg"]`
- **Zigbee coordinator command:** `{"tradfri": "level 50% all 5"}`
- **HTTP webhook (stdlib `urllib`):** `{"http": "http://127.0.0.1:8123/api/webhook/btn", "method": "POST", "body": {"button": "right"}}`
- **Multi-step list:** `[{"tradfri": "on all"}, {"cmd": "my-other-lights on"}]`
- **Per-remote or catch-all key:** `"1:right"` (remote `id=1` only) or `"*"` (every press)

Shell actions receive environment variables: `TRADFRI_BUTTON`, `TRADFRI_REMOTE_ID`, `TRADFRI_SHORT`, `TRADFRI_CLUSTER`, `TRADFRI_CMD`, `TRADFRI_PAYLOAD`, `TRADFRI_HOLD_MS`, `TRADFRI_RAW`, and `TRADFRI_SOCKET`.

## Optional Offline Solar Scheduler (`host/schedule.py`)

Turn lights on/off automatically on weekdays, around local sunrise/sunset (computed offline via NOAA solar math), and at midnight:

```bash
cp host/schedule.example.json ~/.config/tradfri/schedule.json
# Edit timezone, latitude, longitude, and rules in ~/.config/tradfri/schedule.json
cp host/systemd/tradfri-schedule.service host/systemd/tradfri-schedule.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now tradfri-schedule.timer

tradfri-schedule status           # show today's and tomorrow's computed trigger times
tradfri-schedule --dry-run run on # preview commands without executing
```

Commands are idempotent (`on`/`off`), so manual toggles from remotes or phone apps never get inverted, and `skip_if_after_sunrise_off` skips fixed morning turn-ons in summer when it is already daylight.

## Hardware Reset & Troubleshooting Notes

- **TRADFRI Driver 10 W / 30 W:** hold the tiny recessed pinhole beside the 24 V LED sockets for ~5–10 s with a paperclip while powered ON until the lights pulse, then release. *(Note: IKEA ANSLUTA drivers look similar but are not Zigbee.)*
- **TRADFRI Bulbs:** start ON, toggle OFF (~0.5 s) → ON (~1 s) **6 times**, and leave ON on the 6th until the bulb pulses.
- **IKEA E1810 Remote:** keep it close to the ESP32-H2 and away from nearby lights, then press the pair button under the battery cover **4 quick times within ~4 s**. **Do not hold** — holding triggers ZLL Touchlink and can steal nearby lights off your coordinator.
- **Stale frame counter after Touchlink steal:** if a light repeatedly fails to finish joining (`device update` loop or `nlme status=0x09`), run `python3 host/pair_light.py --factory-reset` and re-pair cleanly.

## Serial Protocol Summary

Plain text lines ending in `\n` over USB Serial/JTAG (no echo). Each command returns zero or more `DEV ...` lines followed by exactly one `OK ...` or `ERR ...` line. Asynchronous events arrive at any time prefixed with `EVT `.

| Command | Description |
| --- | --- |
| `ping` / `status` / `list` | Health check, coordinator status, and saved device list |
| `permit [sec]` | Open joining for `sec` seconds (default `180`, `0` closes) |
| `on\|off\|toggle [target]` | On/Off cluster (`target`: id `0`, `0x1a2b`, `g:1`, or `all`) |
| `level <0-254\|0-100%> [target] [ds]` | Move to level with optional transition in tenths of a second |
| `ct <mireds\|kelvinK> [target] [ds]` | Color temperature (153–500 mireds) |
| `color <x> <y> [target] [ds]` | CIE xy color (`0.0..1.0` or `0..65279`) |
| `state [target]` / `identify [target] [sec]` | Query light attributes (`EVT state`) or flash light |
| `discover <target>` / `swver <target>` / `bindings <target>` | Inspect endpoints, clusters, `SWBuildID`, and ZDO binding table |
| `group add\|del <target> <gid>` | Manage Zigbee group membership (coordinator auto-subscribes) |
| `bind\|unbind <remote> <light\|g:gid\|self>` / `bind-group <remote> [gid]` / `bind-self <remote>` | Configure remote ZDO bindings |
| `relay on [target]` / `relay off` | Software-relay coordinator-bound remote presses to lights |
| `forget <target>` / `debug on\|off` / `factory-reset` | Device cleanup, verbose stack logs, or full NVS/Zigbee wipe |

## Project Layout

```text
.
├── .clang-format                 # C formatting rules for main/
├── CMakeLists.txt                # ESP-IDF project root
├── partitions.csv                # NVS + zb_storage flash partitions
├── sdkconfig.defaults            # ESP32-H2 Zigbee coordinator defaults
├── main/
│   ├── main.c                    # Boot sequence and BOOT button permit-join task
│   ├── zb_tradfri.{c,h}          # Zigbee coordinator, discovery, binding, remote events
│   ├── serial_cli.{c,h}          # USB Serial/JTAG line command parser
│   ├── device_store.{c,h}        # Persistent NVS device registry (up to 16 devices)
│   └── led.{c,h}                 # GPIO13 TX activity LED pulse
└── host/
    ├── tradfri.py                # Standalone CLI (Unix socket or direct USB serial)
    ├── tradfrid.py               # Background daemon, button decoder, debouncer, IPC server
    ├── pair_common.py            # Shared pairing session and live verification helpers
    ├── pair_light.py             # Interactive light / LED driver pairing wizard
    ├── pair_remote.py            # Interactive remote pairing, inspection & binding wizard
    ├── schedule.py               # Offline NOAA sunrise/sunset + fixed-time scheduler
    ├── actions.example.json      # Starter button-to-action mapping config
    ├── schedule.example.json     # Starter solar schedule config
    ├── test_tradfrid.py          # Unit & integration tests (stdlib unittest)
    └── systemd/                  # Systemd user units for daemon and solar timer
```

## Development

Format firmware C sources with `clang-format`:

```bash
clang-format -i -style=file main/*.c main/*.h
```

Run host daemon tests:

```bash
python3 -m unittest discover -s host -p 'test_*.py' -v
```

## License

[MIT](LICENSE)
