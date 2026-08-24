# CTA Bus Tracker (LED Matrix)

A Python script that displays live Chicago Transit Authority (CTA) bus predictions on a 32x32 RGB LED matrix using a Raspberry Pi. 

## Features
- **Live Predictions:** Pulls real-time data from the CTA Bus Tracker API.
- **Dynamic Animation:** Features a custom-built, 8-frame stick figure runner that progressively speeds up (from a stroll to a full sprint) as the bus gets closer to your stop.
- **Ghost Bus Debouncing:** Intelligently caches vehicle IDs to prevent the matrix from flickering when buses temporarily drop off the CTA API due to cell dead zones.
- **Automated Commute Schedule:** Designed to run 24/7 as a `systemd` background service, but automatically blanks the screen and pauses API polling outside of morning commute hours (6:30 AM to 8:30 AM, Monday-Friday) to save power and prevent LED burn-in.

## Hardware Requirements
- Raspberry Pi (tested on Pi 4)
- 32x32 RGB LED Matrix
- Adafruit RGB Matrix HAT (or equivalent hardware mapping)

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

## Running the Tracker
Because direct hardware access to the GPIO pins is required to drive the LED matrix, you must run the script with `sudo`:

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