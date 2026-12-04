# CTA Bus Tracker (LED Matrix)

A Python script that displays live Chicago Transit Authority (CTA) bus predictions on a 32x32 RGB LED matrix using a Raspberry Pi. 

## Features
- **Live Predictions:** Pulls real-time data from the CTA Bus Tracker API.
- **Dynamic Animation:** Features a custom-built, 8-frame stick figure runner that progressively speeds up (from a stroll to a full sprint) as the bus gets closer to your stop.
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

1. Get a free API Key from the [CTA Bus Tracker Developer Portal](http://www.ctabustracker.com/bustime/home.jsp).
2. Run the interactive setup script on your Raspberry Pi:
   ```bash
   ./setup.py
   ```
3. Follow the prompts to enter your API key, search for your bus route, and select your specific cross-street. The script will automatically resolve the exact `stpid` and save it securely.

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

# Customize LED pixel scale, physical 1:1 4mm pitch size, or export a PNG frame
./cta_tracker.py --emulate --demo --1to1
./cta_tracker.py --emulate --demo --scale 20
./cta_tracker.py --screenshot preview.png
```

### Emulator Window Keyboard Controls
- **`1`–`5`:** Jump to arrival presets (`DUE` sprint, `5m` run, `10m` fast walk, `14m` stroll, `18m` / `DLY`)
- **`6`:** Cycle diagnostic states (`NONE` → `LOAD` → `ERR`)
- **`A`:** Auto-cycle countdown (`16m` → `DUE`) to preview color and animation speed transitions
- **`S`:** Toggle sleep/blank screen (test Homebridge wakeup via `curl http://localhost:8080/wakeup`)
- **`L`:** Switch to live CTA API polling (when `.env` is configured)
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