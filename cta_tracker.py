#!/usr/bin/env python3
import argparse
import time
import json
import sys
import os
import threading
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import requests
except ImportError:
    requests = None

_FORCE_EMULATE = (
    "--emulate" in sys.argv
    or "--demo" in sys.argv
    or "--1to1" in sys.argv
    or "--screenshot" in sys.argv
    or os.environ.get("CTA_EMULATE", "").lower() in ("1", "true", "yes")
)

if _FORCE_EMULATE:
    from led_emulator import RGBMatrix, RGBMatrixOptions, graphics, set_key_handler, set_window_subtitle
    EMULATOR_MODE = True
else:
    try:
        from rgbmatrix import RGBMatrix, RGBMatrixOptions, graphics
        EMULATOR_MODE = False
        set_key_handler = None
        set_window_subtitle = None
    except ImportError:
        from led_emulator import RGBMatrix, RGBMatrixOptions, graphics, set_key_handler, set_window_subtitle
        EMULATOR_MODE = True

# --- Load Environment Variables ---
env_path = os.path.join(os.path.dirname(__file__), '.env')
if os.path.exists(env_path):
    with open(env_path) as f:
        for line in f:
            if line.strip() and not line.startswith('#'):
                key, val = line.strip().split('=', 1)
                os.environ[key] = val

# --- CTA API Configuration ---
CTA_API_KEY = os.environ.get("CTA_API_KEY")
ROUTE = os.environ.get("CTA_ROUTE")
STOP_ID = os.environ.get("CTA_STOP_ID")

API_URL = "http://www.ctabustracker.com/bustime/api/v2/getpredictions"

# Informational CTA BusTime messages that indicate an empty schedule/feed rather than an API failure
BENIGN_CTA_ERRORS = frozenset({
    "no arrival times",
    "no service scheduled",
})

# Global state for predictions (guarded by state_lock)
state_lock = threading.Lock()
predictions = []
fetch_error = False
first_fetch_done = False
last_wakeup_time = 0
wakeup_event = threading.Event()
start_time = time.time()
bus_cache = {}
font = None

# Emulator / preview state (inactive in production hardware mode)
always_active = False
demo_mode = None  # None = live API, "auto" = countdown demo, "preset" = manual state
demo_diag_idx = 0

# Matrix Rotation: 0, 90, 180, or 270 (Counter-clockwise is 270)
MATRIX_ROTATION = 270

def _reset_state_locked():
    """Clears cached and displayed prediction state. Must be called with state_lock held."""
    global predictions, fetch_error, first_fetch_done, bus_cache
    predictions = []
    fetch_error = False
    first_fetch_done = False
    bus_cache = {}

def is_active_hours(now_dt=None, now_ts=None):
    """Returns True if within scheduled hours or if manually woken up recently."""
    if always_active:
        return True

    if now_ts is None:
        now_ts = time.time()

    # Check manual wakeup (10 minutes = 600 seconds)
    if now_ts - last_wakeup_time < 600:
        return True

    if now_dt is None:
        now_dt = datetime.now()

    # Check if weekend (5 = Saturday, 6 = Sunday)
    if now_dt.weekday() >= 5:
        return False

    time_val = now_dt.hour * 100 + now_dt.minute
    return 630 <= time_val < 830

def _inactive_wait_seconds(now_dt=None):
    """Returns sleep duration while inactive so scheduled 6:30 AM wakeups trigger promptly."""
    if now_dt is None:
        now_dt = datetime.now()

    if now_dt.weekday() < 5:
        wake_target = now_dt.replace(hour=6, minute=30, second=0, microsecond=0)
        remaining = (wake_target - now_dt).total_seconds()
        if remaining > 0:
            return max(0.05, min(60.0, remaining))

    return 60.0

def _parse_cta_predictions(data):
    """Parses CTA getpredictions JSON into [(uid, formatted_time, sort_val), ...].
    Raises ValueError or RuntimeError on malformed payloads or real CTA API errors.
    """
    if not isinstance(data, dict) or "bustime-response" not in data:
        raise ValueError("Invalid response payload: missing 'bustime-response'")

    resp = data["bustime-response"]
    if not isinstance(resp, dict):
        raise ValueError("Invalid 'bustime-response' payload")

    raw_errors = resp.get("error", [])
    if isinstance(raw_errors, dict):
        raw_errors = [raw_errors]

    api_errors = []
    for err in raw_errors:
        if isinstance(err, dict):
            msg = str(err.get("msg", "")).strip()
        else:
            msg = str(err).strip()
        if not msg:
            api_errors.append("Unknown CTA API error")
        elif msg.lower() not in BENIGN_CTA_ERRORS:
            api_errors.append(msg)

    raw_prds = resp.get("prd", [])
    if isinstance(raw_prds, dict):
        raw_prds = [raw_prds]

    if api_errors and not raw_prds:
        raise RuntimeError("; ".join(api_errors))
    if api_errors:
        print(f"CTA API partial error: {'; '.join(api_errors)}")

    parsed = []
    for prd in raw_prds:
        vid = prd.get("vid", "")
        prdctdn = str(prd.get("prdctdn", "")).strip()

        # Parse time: handle numbers (including negatives) and text (DUE, DLY)
        try:
            val = int(prdctdn)
            if val < 0:
                continue  # Skip negative predictions (bus has already passed)
            formatted_time = f"{val}m"
            sort_val = val
        except ValueError:
            if prdctdn == "DUE":
                formatted_time = "DUE"
                sort_val = 0
            elif prdctdn == "DLY":
                formatted_time = "DLY"
                sort_val = 99
            else:
                formatted_time = prdctdn
                sort_val = 99

        # Use the tablockid as a fallback if vid is empty
        uid = vid if vid else prd.get("tablockid", str(sort_val))
        parsed.append((uid, formatted_time, sort_val))

    return parsed

def _update_predictions_locked(parsed_buses, now_ts=None):
    """Updates bus_cache and top predictions. Must be called with state_lock held."""
    global predictions, fetch_error, first_fetch_done
    if now_ts is None:
        now_ts = time.time()

    current_vids = set()
    for uid, formatted_time, sort_val in parsed_buses:
        bus_cache[uid] = {
            "text": formatted_time,
            "sort_val": sort_val,
            "last_seen": now_ts,
        }
        current_vids.add(uid)

    active_buses = []
    for uid, bus_data in list(bus_cache.items()):
        if uid in current_vids:
            active_buses.append(bus_data)
        else:
            # Ghost bus mitigation: if a bus disappears from the API,
            # keep it on the board for 45 seconds (3 polls) before deleting it.
            # This perfectly smooths out API drops and cell dead zones.
            if now_ts - bus_data["last_seen"] < 45:
                # If it was very close when it dropped, ensure it says DUE
                if bus_data["sort_val"] <= 2:
                    bus_data["text"] = "DUE"
                    bus_data["sort_val"] = 0
                active_buses.append(bus_data)
            else:
                del bus_cache[uid]

    # Sort by arrival time
    active_buses.sort(key=lambda x: x["sort_val"])

    # Take top 2 predictions
    predictions = [b["text"] for b in active_buses[:2]]
    fetch_error = False
    first_fetch_done = True

def _http_get_json(url, params, timeout=10):
    """Fetches JSON from CTA API using requests if installed, or stdlib urllib."""
    if requests is not None:
        response = requests.get(url, params=params, timeout=timeout)
        response.raise_for_status()
        return response.json()

    query = urllib.parse.urlencode(params)
    full_url = f"{url}?{query}"
    with urllib.request.urlopen(full_url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))

def fetch_cta_data():
    global fetch_error, first_fetch_done
    while True:
        with state_lock:
            in_demo = demo_mode is not None
            active = is_active_hours()
            if not active and not in_demo:
                _reset_state_locked()

        if in_demo:
            wakeup_event.wait(1.0)
            wakeup_event.clear()
            continue

        if not active:
            # Wait up to 60s (or exact seconds until 6:30 AM M-F), or until wakeup_event is set
            wakeup_event.wait(_inactive_wait_seconds())
            wakeup_event.clear()
            continue

        wakeup_event.clear()

        try:
            params = {
                "key": CTA_API_KEY,
                "rt": ROUTE,
                "stpid": STOP_ID,
                "format": "json"
            }
            data = _http_get_json(API_URL, params=params, timeout=10)
            parsed_buses = _parse_cta_predictions(data)

            with state_lock:
                if demo_mode is not None:
                    continue
                if not is_active_hours():
                    _reset_state_locked()
                    continue
                _update_predictions_locked(parsed_buses)
        except Exception as e:
            print(f"Error fetching CTA data: {e}")
            with state_lock:
                if demo_mode is not None:
                    continue
                if not is_active_hours():
                    _reset_state_locked()
                    continue
                fetch_error = True
                first_fetch_done = True

        wakeup_event.wait(15) # Poll every 15 seconds

# --- HTTP Server for Homebridge ---
class WakeupHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        global last_wakeup_time
        if self.path == '/wakeup':
            with state_lock:
                # If the board is already awake, ignore the ping completely
                # so we don't extend the timer or reset the display.
                if is_active_hours():
                    already_active = True
                else:
                    already_active = False
                    # Clear old state so we show LOAD rather than stale predictions
                    _reset_state_locked()
                    last_wakeup_time = time.time()
                    wakeup_event.set()

            if already_active:
                self.send_response(200)
                self.end_headers()
                return

            self.send_response(200)
            self.send_header('Content-type', 'text/plain')
            self.end_headers()
            self.wfile.write(b"Woke up for 10 minutes")
        elif self.path == '/status':
            with state_lock:
                active = is_active_hours()
            body = json.dumps({
                "uptime_seconds": round(time.time() - start_time, 1),
                "active_hours": active,
            }).encode()
            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_HEAD(self):
        # Some HTTP switches (and health checks) send HEAD instead of GET.
        if self.path in ('/wakeup', '/status'):
            self.send_response(200)
        else:
            self.send_response(404)
        self.end_headers()

    def log_message(self, format, *args):
        pass # Suppress logging to keep console clean

def run_http_server():
    http_port = int(os.environ.get("HTTP_PORT", 8080))
    server_address = ('', http_port)
    try:
        ThreadingHTTPServer.allow_reuse_address = True
        ThreadingHTTPServer.daemon_threads = True
        httpd = ThreadingHTTPServer(server_address, WakeupHandler)
        httpd.serve_forever()
    except Exception as e:
        print(f"Failed to start HTTP server: {e}")

def get_pred_color(pred_str):
    if pred_str == "DUE":
        return graphics.Color(255, 0, 0), graphics.Color(125, 0, 0), graphics.Color(160, 0, 0)
    
    val_str = pred_str.replace("m", "")
    if val_str.isdigit():
        val = int(val_str)
        if val <= 10:
            return graphics.Color(255, 0, 0), graphics.Color(125, 0, 0), graphics.Color(160, 0, 0)
        elif val <= 15:
            return graphics.Color(0, 255, 0), graphics.Color(0, 125, 0), graphics.Color(0, 160, 0)
            
    return graphics.Color(255, 255, 255), graphics.Color(125, 125, 125), graphics.Color(160, 160, 160)

def draw_stick_figure_large(canvas, cx, y, frame_idx, color_bright, color_dim_leg, color_dim_arm):
    # 8-frame animation data
    # (lfx, lfy, ltx, lty, rfx, rfy, rtx, rty, lhx, lhy, rhx, rhy, h_off)
    frames = [
        (-3, 0,-4, 0,    3,-1, 3, 0,    3,-8, -3,-8,   0), # F0: Contact
        (-1, 0,-2, 0,    1,-2, 1,-1,    1,-7, -1,-7,   1), # F1: Down
        ( 0, 0,-1, 0,   -1,-3,-2,-2,    0,-6,  0,-6,   0), # F2: Pass
        ( 2, 0, 1, 0,   -3,-1,-4,-1,   -2,-8,  2,-8,  -1), # F3: Up
        ( 3,-1, 3, 0,   -3, 0,-4, 0,   -3,-8,  3,-8,   0), # F4: Contact
        ( 1,-2, 1,-1,   -1, 0,-2, 0,   -1,-7,  1,-7,   1), # F5: Down
        (-1,-3,-2,-2,    0, 0,-1, 0,    0,-6,  0,-6,   0), # F6: Pass
        (-3,-1,-4,-1,    2, 0, 1, 0,    2,-8, -2,-8,  -1)  # F7: Up
    ]
    
    lfx, lfy, ltx, lty, rfx, rfy, rtx, rty, lhx, lhy, rhx, rhy, h_off = frames[frame_idx % 8]
    
    hy = y - 16 + h_off
    sy = hy + 2 # Shoulder
    
    # 1. Background Limbs (Right Arm & Leg - Drawn first and dimmed)
    # The arm gets a slightly brighter dim color to compensate for being 1-pixel thin
    graphics.DrawLine(canvas, cx, sy, cx+rhx, y+rhy, color_dim_arm) # R Arm
    graphics.DrawLine(canvas, cx, y-7, cx+rfx, y+rfy, color_dim_leg) # R Leg
    graphics.DrawLine(canvas, cx+rfx, y+rfy, cx+rtx, y+rty, color_dim_leg) # R Foot
    
    # 2. Head & Body (Foreground - Bright)
    graphics.DrawLine(canvas, cx-1, hy-2, cx+1, hy-2, color_bright)
    graphics.DrawLine(canvas, cx-1, hy-1, cx+1, hy-1, color_bright)
    graphics.DrawLine(canvas, cx-1, hy,   cx+1, hy,   color_bright)
    graphics.DrawLine(canvas, cx, hy+1, cx, y-7, color_bright) # Spine
    
    # 3. Foreground Limbs (Left Arm & Leg - Bright)
    graphics.DrawLine(canvas, cx, sy, cx+lhx, y+lhy, color_bright) # L Arm
    graphics.DrawLine(canvas, cx, y-7, cx+lfx, y+lfy, color_bright) # L Leg
    graphics.DrawLine(canvas, cx+lfx, y+lfy, cx+ltx, y+lty, color_bright) # L Foot

def draw_tracker(canvas):
    canvas.Clear()

    now = datetime.now()
    with state_lock:
        # If outside active hours (6:30 AM - 8:30 AM M-F, or manual wakeup),
        # reset any stale state and leave the canvas clear (black).
        if not is_active_hours(now_dt=now):
            if first_fetch_done or predictions or fetch_error or bus_cache:
                _reset_state_locked()
            return

        preds = list(predictions)
        has_error = fetch_error
        fetch_done = first_fetch_done
        
    # Draw current time at the top (baseline y=9)
    hh_str = now.strftime("%H")
    mm_str = now.strftime("%M")
    c_time = graphics.Color(255, 180, 0) # Amber/Yellow
    
    # Draw hours
    w_hh = graphics.DrawText(canvas, font, 1, 9, c_time, hh_str)
    
    # Blinking colon: switch color to black every other second
    c_colon = c_time if now.second % 2 == 0 else graphics.Color(0, 0, 0)
    
    # Shift the colon 1 pixel to the left so it sits closer to the hours
    colon_x = 1 + w_hh - 1
    w_col = graphics.DrawText(canvas, font, colon_x, 8, c_colon, ":")
    
    # Shift the minutes 1 pixel to the left so they sit closer to the colon
    min_x = colon_x + w_col - 1
    graphics.DrawText(canvas, font, min_x, 9, c_time, mm_str)
    
    # Draw predictions below the time (baseline y=19, y=29)
    if has_error:
        c_err = graphics.Color(255, 0, 0)
        graphics.DrawText(canvas, font, 1, 19, c_err, "ERR")
    elif not fetch_done:
        c_load = graphics.Color(100, 100, 100)
        graphics.DrawText(canvas, font, 1, 19, c_load, "LOAD")
    elif not preds:
        c_none = graphics.Color(100, 100, 100)
        graphics.DrawText(canvas, font, 1, 19, c_none, "NONE")
    else:
        # First prediction
        c1_bright, c1_dim_leg, c1_dim_arm = get_pred_color(preds[0])
        graphics.DrawText(canvas, font, 1, 19, c1_bright, preds[0])
        
        # Stick figure logic for first prediction
        val = 99
        val_str = preds[0].replace("m", "")
        if val_str.isdigit():
            val = int(val_str)
        elif val_str == "DUE":
            val = 0
            
        if val <= 15:
            # Determine animation speed based on time left (using 20 FPS base)
            if val <= 3:
                delay = 1 # Sprint
            elif val <= 7:
                delay = 2 # Run
            elif val <= 11:
                delay = 3 # Fast walk
            else:
                delay = 4 # Stroll
                
            tick = int(time.time() * 20)
            frame_idx = (tick // delay) % 8
            
            draw_stick_figure_large(canvas, 27, 29, frame_idx, c1_bright, c1_dim_leg, c1_dim_arm)

        # Second prediction (if exists)
        if len(preds) > 1:
            c2_bright, _, _ = get_pred_color(preds[1])
            graphics.DrawText(canvas, font, 1, 29, c2_bright, preds[1])

DEMO_PRESETS = {
    "1": (["DUE", "8m"], "Preset 1: Sprint (DUE)"),
    "2": (["5m", "13m"], "Preset 2: Run (5m)"),
    "3": (["10m", "18m"], "Preset 3: Fast Walk (10m)"),
    "4": (["14m", "24m"], "Preset 4: Stroll (14m)"),
    "5": (["18m", "DLY"], "Preset 5: Far / Delayed"),
}

def _update_emulator_subtitle(mode_label):
    if set_window_subtitle is not None:
        set_window_subtitle(f"{mode_label}  [1-6 Presets | A Auto | S Sleep | Q Quit]")

def _step_auto_demo():
    """Updates predictions in auto-cycle demo mode so user can preview every color & pace."""
    global fetch_error, first_fetch_done
    with state_lock:
        if demo_mode != "auto" or not is_active_hours():
            return
        # Step down from 16m -> 0m (DUE) at ~1.5s per simulated minute
        step = int(time.time() / 1.5) % 18
        lead_min = 16 - step
        first_str = "DUE" if lead_min <= 0 else f"{lead_min}m"
        second_min = max(lead_min + 9, 4)
        predictions[:] = [first_str, f"{second_min}m"]
        fetch_error = False
        first_fetch_done = True

def _handle_emulator_key(ch):
    """Keyboard handler for switching preview presets and sleep state in the local window."""
    global always_active, last_wakeup_time, demo_mode, demo_diag_idx, predictions, fetch_error, first_fetch_done
    key = ch.lower()

    if key in DEMO_PRESETS:
        preds_list, label = DEMO_PRESETS[key]
        with state_lock:
            always_active = True
            demo_mode = "preset"
            predictions = list(preds_list)
            fetch_error = False
            first_fetch_done = True
        _update_emulator_subtitle(label)
    elif key == "6":
        with state_lock:
            always_active = True
            demo_mode = "preset"
            state_kind = demo_diag_idx % 3
            demo_diag_idx += 1
            if state_kind == 0:
                predictions = []
                fetch_error = False
                first_fetch_done = True
                label = "Preset 6: NONE"
            elif state_kind == 1:
                predictions = []
                fetch_error = False
                first_fetch_done = False
                label = "Preset 6: LOAD"
            else:
                predictions = []
                fetch_error = True
                first_fetch_done = True
                label = "Preset 6: ERR"
        _update_emulator_subtitle(label)
    elif key == "a":
        with state_lock:
            always_active = True
            demo_mode = "auto"
        _step_auto_demo()
        _update_emulator_subtitle("Demo: Auto Countdown")
    elif key == "s":
        with state_lock:
            if is_active_hours():
                always_active = False
                last_wakeup_time = 0
                _reset_state_locked()
                sleeping = True
            else:
                always_active = True
                if demo_mode is None and not (CTA_API_KEY and ROUTE and STOP_ID):
                    demo_mode = "auto"
                wakeup_event.set()
                sleeping = False
        if not sleeping and demo_mode == "auto":
            _step_auto_demo()
        _update_emulator_subtitle("Sleeping (Blank / curl :8080/wakeup)" if sleeping else "Awake")
    elif key == "l":
        if CTA_API_KEY and ROUTE and STOP_ID:
            with state_lock:
                always_active = True
                demo_mode = None
                _reset_state_locked()
                wakeup_event.set()
            _update_emulator_subtitle(f"Live Stop {STOP_ID}")
        else:
            print("Live mode unavailable: configure .env via ./setup.py first.")

def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="CTA Bus Tracker for 32x32 RGB LED Matrix")
    parser.add_argument(
        "--emulate",
        action="store_true",
        help="Force local desktop LED matrix emulator window",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run with simulated bus countdowns (no CTA API key required)",
    )
    parser.add_argument(
        "--scale",
        type=int,
        default=int(os.environ.get("CTA_EMULATOR_SCALE", "15")),
        help="Pixel size per LED in the emulator window (default: 15)",
    )
    parser.add_argument(
        "--1to1",
        dest="one_to_one",
        action="store_true",
        help="Size the emulator window to physical 1:1 4mm pitch (128mm x 128mm) using display DPI",
    )
    parser.add_argument(
        "--respect-schedule",
        action="store_true",
        help="In emulator mode, obey the 6:30-8:30 AM M-F blanking schedule at startup",
    )
    parser.add_argument(
        "--screenshot",
        metavar="PATH",
        help="Render a single emulator frame to a PNG file and exit",
    )
    return parser.parse_args(argv)

def _resolve_font_path():
    candidates = [
        os.environ.get("CTA_FONT_PATH", ""),
        "/home/jyy/rpi-rgb-led-matrix/fonts/6x10.bdf",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", "6x10.bdf"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return candidates[-1]

def main():
    global font, always_active, demo_mode, fetch_error, first_fetch_done

    args = _parse_args()
    has_credentials = bool(CTA_API_KEY and ROUTE and STOP_ID)

    if not EMULATOR_MODE and not has_credentials:
        print("Error: Missing CTA_API_KEY, CTA_ROUTE, or CTA_STOP_ID.")
        print("Please run ./setup.py first to configure your .env file.")
        sys.exit(1)

    if EMULATOR_MODE:
        always_active = not args.respect_schedule
        if set_key_handler is not None:
            set_key_handler(_handle_emulator_key)

        if args.demo or not has_credentials:
            demo_mode = "auto"
            _step_auto_demo()
            _update_emulator_subtitle("Demo: Auto Countdown")
            if not has_credentials and not args.demo:
                print("No .env credentials found — starting emulator in Demo mode.")
        else:
            _update_emulator_subtitle(f"Live Stop {STOP_ID}")

    # Start background threads (skip if just exporting a one-shot screenshot in demo mode)
    if not (args.screenshot and demo_mode is not None):
        http_thread = threading.Thread(target=run_http_server, daemon=True)
        http_thread.start()

        poll_thread = threading.Thread(target=fetch_cta_data, daemon=True)
        poll_thread.start()

    # --- Matrix Hardware / Emulator Configuration ---
    options = RGBMatrixOptions()
    options.rows = 32
    options.cols = 32
    options.chain_length = 1
    options.parallel = 1
    options.hardware_mapping = 'adafruit-hat'
    options.gpio_slowdown = 4
    options.brightness = 75

    if EMULATOR_MODE:
        options.emulator_scale = args.scale
        options.emulator_1to1 = args.one_to_one
        if args.screenshot:
            options.emulator_headless = True

    if MATRIX_ROTATION != 0:
        options.pixel_mapper_config = f"Rotate:{MATRIX_ROTATION}"

    # Load a perfectly crisp BDF pixel font BEFORE creating the matrix
    # (rgbmatrix drops root privileges upon matrix initialization)
    font = graphics.Font()
    font.LoadFont(_resolve_font_path())

    try:
        matrix = RGBMatrix(options=options)
    except Exception as e:
        print(f"Failed to initialize RGB Matrix: {e}")
        sys.exit(1)

    canvas = matrix.CreateFrameCanvas()
    width = matrix.width
    height = matrix.height

    if args.screenshot and EMULATOR_MODE:
        if demo_mode == "auto":
            with state_lock:
                predictions[:] = ["5m", "13m"]
                fetch_error = False
                first_fetch_done = True
        draw_tracker(canvas)
        matrix.SwapOnVSync(canvas)
        matrix.save_screenshot(args.screenshot)
        matrix.Clear()
        print(f"Saved LED matrix preview screenshot to {args.screenshot}")
        return

    if EMULATOR_MODE:
        mode_desc = f"Demo mode" if demo_mode else f"CTA Stop {STOP_ID} (Route {ROUTE})"
        print(f"LED Matrix Emulator active ({width}x{height}) — {mode_desc}.")
        print("Window controls: [1-5] Arrival presets | [6] NONE/LOAD/ERR | [A] Auto countdown | [S] Sleep/Wake | [L] Live API | [Q/Esc] Quit")
    else:
        print(f"Matrix active ({width}x{height}). Tracking CTA Stop {STOP_ID}. Press Ctrl+C to exit.")

    try:
        while True:
            if EMULATOR_MODE and demo_mode == "auto":
                _step_auto_demo()
            draw_tracker(canvas)
            canvas = matrix.SwapOnVSync(canvas)
            time.sleep(0.05) # 20 FPS
    except KeyboardInterrupt:
        pass
    finally:
        matrix.Clear()
        print("\nMatrix cleared. Clean shutdown.")

if __name__ == "__main__":
    main()