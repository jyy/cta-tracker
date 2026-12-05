# CTA Bus Tracker (LED Matrix)

A Python script that displays live Chicago Transit Authority (CTA) bus predictions on a 32x32 RGB LED matrix using a Raspberry Pi. 

## Features
- **Pluggable CTA APIs (GTFS-Realtime & Legacy BusTime):** Supports both CTA's official **GTFS-Realtime** (`TripUpdates.pb`) feed via `CTA_GTFS_API_KEY` (decoded in pure Python with zero extra dependencies, retaining downstream stop arrivals along each trip) and the legacy **CTA Bus Tracker v2** REST API via `CTA_API_KEY`, plus a built-in `--compare-apis` validation mode.
- **Two Toggleable Display Views (`corridor` & `classic`):**
  - **Western Ave Corridor View (`corridor`, default):** Shows a top-right live clock (`7:34`) alongside a full-height North-to-South Western Ave spine on `x=0` (`y=0..30`) scaled by arrival time — **Berteau** (`8189`) at the bright-blue vertical midpoint (`y=15`) and **Western & Addison / Lane Tech** (`8195`) as a 2×2 Myrtle Green & Old Gold square at the bottom (`y=30..31`) — with single-pixel bus markers, unique-column H-V-H leader lines across a 9px gutter (`x=1..9`), Lane Tech ETAs (`7:43`), and right-aligned Berteau countdowns (`6`, `<1`) color-coded around when to walk out the door (`4–7m` = Green "Leave Now", `2–3m` = Orange "Hurry", `≤1m` = Red, `≥8m` = White, past Berteau = Bright Blue).
  - **Classic Runner View (`classic`):** Displays large `6x10` arrival countdowns alongside an 8-frame running stick figure that speeds up as the bus approaches.
- **Ghost Bus Debouncing:** Intelligently caches vehicle IDs to prevent the matrix from flickering when buses temporarily drop off the CTA API due to cell dead zones.
- **Automated Commute Schedule:** Designed to run 24/7 as a `systemd` background service, but automatically blanks the screen and pauses API polling outside of morning commute hours (6:30 AM to 8:30 AM, Monday-Friday) to save power and prevent LED burn-in.
- **Local LED Matrix Emulator:** Includes a zero-dependency desktop window emulator (`led_emulator.py` + bundled `fonts/6x10.bdf`) to preview the 32x32 LED display, animations, and color transitions locally on macOS or Linux without Raspberry Pi hardware.

## Hardware Requirements
- Raspberry Pi (tested on Pi 4)
- [Adafruit 32x32 RGB LED Matrix Panel - 4mm Pitch (PID 607)](https://www.adafruit.com/product/607)
- [Adafruit RGB Matrix HAT + RTC for Raspberry Pi (PID 2345)](https://www.adafruit.com/product/2345) (or equivalent hardware mapping)

## Prerequisites
This project requires the excellent [rpi-rgb-led-matrix](https://github.com/hzeller/rpi-rgb-led-matrix) library to drive the hardware. Ensure the Python bindings are installed on your system.

Install additional Python dependencies:
```bash
pip3 install requests pillow python-dotenv
```

## Setup & Configuration
Instead of hardcoding your API key and stop information, this project uses an interactive setup script to generate a `.env` file.

1. Request a free API key from either (or both):
   - **CTA GTFS-Realtime (Recommended):** [CTA GTFS Realtime Portal](https://www.transitchicago.com/developers/gtfs/) (`CTA_GTFS_API_KEY`)
   - **Legacy CTA Bus Tracker:** [CTA Bus Tracker Developer Portal](http://www.ctabustracker.com/bustime/home.jsp) (`CTA_API_KEY`)
2. Run the interactive setup script:
   ```bash
   ./setup.py
   ```
3. Follow the prompts to enter your API key(s), search for your bus route, and select your specific cross-street. The script validates your key(s) and writes `CTA_GTFS_API_KEY` / `CTA_API_KEY`, `CTA_ROUTE`, and `CTA_STOP_ID` to `.env`.

### Selecting or Comparing API Providers
By default (`CTA_API_PROVIDER=auto`), the tracker uses `gtfs` when `CTA_GTFS_API_KEY` is present in `.env`, falling back to `bustime` when `CTA_API_KEY` is set. You can explicitly select a provider or compare both live feeds side-by-side:

```bash
# Force a specific API provider
./cta_tracker.py --emulate --provider gtfs
./cta_tracker.py --emulate --provider bustime

# Compare live predictions from GTFS-Realtime and Legacy BusTime side-by-side
./cta_tracker.py --compare-apis
./cta_tracker.py --compare-apis --compare-watch 15
```

## Web Control UI & Config Persistence
The built-in HTTP server (port `8080`, configurable via `HTTP_PORT`) serves a mobile-friendly web dashboard at `http://<YOUR_PI_IP_ADDRESS>:8080/` (or `http://localhost:8080/` in emulator mode):
- **Live Brightness & Bloom Control:** Adjust hardware LED **Panel Brightness** (`5–100%`) and **Small Font Text Brightness** (`30–100%`, dimming `3×5` clock/ETAs independently of bus dots and leaders) in real time without restarting.
- **Full Live & Demo Controls:** Switch between `Corridor` / `Classic` views, toggle `Past-Berteau ETA`, switch **Bus Position Mode** (`ETA` vs. live `GPS` scaled from Western & Lawrence → Berteau → Addison / Lane Tech), switch `GTFS-RT` / `BusTime` providers, trigger Presets `1`–`5`, `Auto Demo`, diagnostics (`NONE` / `LOAD` / `ERR`), and `Wake` / `Sleep`.
- **Config Persistence:** Click **Save Config** to atomically persist your preferred brightness, view, past-Berteau ETA, GPS position mode, and provider to `~/.config/cta-tracker/cta-tracker.json` (override path via `CTA_CONFIG_PATH`). On Raspberry Pi, root privileges are dropped to the normal user after GPIO init so the file stays cleanly owned and writable by you.

## Homebridge Motion Sensor Integration
You can optionally configure the matrix to wake up automatically when motion is detected using Homebridge. The script runs a lightweight HTTP server on port `8080` (or `HTTP_PORT` via `.env`) with a `/wakeup` endpoint. Hitting this endpoint instantly powers on the matrix and begins fetching live data for 10 minutes.

### Homebridge Configuration
1. Install the `homebridge-http-switch` plugin via your Homebridge UI.
2. Add the switch to your Homebridge config:
```json
{
    "accessory": "HTTP-SWITCH",
    "name": "CTA Matrix Wakeup",
    "switchType": "stateless",
    "onUrl": "http://<YOUR_PI_IP_ADDRESS>:8080/wakeup"
}
```
3. Open the **Apple Home app**, navigate to your Motion Sensor, and create a new Automation:
   - **When:** Motion is Detected
   - **Do:** Turn ON the "CTA Matrix Wakeup" switch.

## Local Preview (LED Matrix Emulator)
You can preview the LED matrix locally in a desktop window without Raspberry Pi hardware or third-party GUI packages. When `rgbmatrix` is not installed (or `--emulate` is passed), `cta_tracker.py` automatically launches the local window emulator:

```bash
# Preview with simulated countdowns (no .env / API key required)
./cta_tracker.py --emulate --demo

# Preview with live CTA API data (if .env is configured)
./cta_tracker.py --emulate

# Switch between 'corridor' (Western Ave map) and 'classic' (stick-figure runner) views
./cta_tracker.py --emulate --demo --view corridor
./cta_tracker.py --emulate --demo --view classic

# Customize LED pixel scale, physical 1:1 4mm pitch size, or export a PNG frame
./cta_tracker.py --emulate --demo --1to1
./cta_tracker.py --emulate --demo --scale 20
./cta_tracker.py --screenshot preview.png
```

### Emulator Window Keyboard Controls
- **`V`:** Toggle live between **Western Ave Corridor** view and **Classic Runner** view
- **`B`:** Toggle whether buses already past Berteau show their Lane Tech ETA text or appear as silent moving dots (default: show ETA)
- **`G`:** Toggle live bus position mode between ETA-based scaling and GPS coordinates (Lawrence → Berteau → Addison)
- **`-` / `+`:** Decrease / increase panel brightness by 5% live
- **`1`–`5`:** Jump to arrival presets (ideal `6m` leave window + en-route bus, bunched `5m` & `7m` buses, `2m` hurry, `DUE` at Berteau, `10m` & `18m` wait inside)
- **`6`:** Cycle diagnostic states (`NONE` → `LOAD` → `ERR`)
- **`A`:** Auto-cycle countdown (`16m` → `DUE`) to preview color and animation speed transitions
- **`S`:** Toggle sleep/blank screen (test Homebridge wakeup via `curl http://localhost:8080/wakeup`)
- **`L`:** Switch to live CTA API polling (when `.env` is configured)
- **`P`:** Hot-swap live between `GTFS` and `BUSTIME` providers (when both keys are in `.env`)
- **`Q` / `Esc`:** Close the emulator cleanly

## Running the Tracker
Because direct hardware access to the GPIO pins is required to drive the physical LED matrix on a Raspberry Pi, run the script with `sudo`:

```bash
sudo ./cta_tracker.py
```

### Running as a Service
To have the display start automatically when you plug in the Raspberry Pi, you can set it up as a `systemd` service:

1. Create a service file (`/etc/systemd/system/cta-tracker.service`):
```ini
[Unit]
Description=CTA Bus Tracker LED Matrix
After=network.target

[Service]
ExecStart=/usr/bin/python3 /home/pi/cta-tracker/cta_tracker.py
WorkingDirectory=/home/pi/cta-tracker
StandardOutput=journal
StandardError=journal
Restart=always
User=root

[Install]
WantedBy=multi-user.target
```
2. Enable and start the service:
```bash
sudo systemctl daemon-reload
sudo systemctl enable cta-tracker.service
sudo systemctl start cta-tracker.service
```