#!/usr/bin/env python3
import time
import json
import sys
import os
import threading
import requests
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from rgbmatrix import RGBMatrix, RGBMatrixOptions, graphics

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

if not CTA_API_KEY or not ROUTE or not STOP_ID:
    print("Error: Missing CTA_API_KEY, CTA_ROUTE, or CTA_STOP_ID.")
    print("Please run ./setup.py first to configure your .env file.")
    sys.exit(1)

API_URL = "http://www.ctabustracker.com/bustime/api/v2/getpredictions"

# Global state for predictions
predictions = []
fetch_error = False
first_fetch_done = False
last_wakeup_time = 0
wakeup_event = threading.Event()
start_time = time.time()

# Matrix Rotation: 0, 90, 180, or 270 (Counter-clockwise is 270)
MATRIX_ROTATION = 270

def is_active_hours():
    """Returns True if within scheduled hours or if manually woken up recently."""
    global last_wakeup_time
    
    # Check manual wakeup (10 minutes = 600 seconds)
    if time.time() - last_wakeup_time < 600:
        return True
        
    now = datetime.now()
    
    # Check if weekend (5 = Saturday, 6 = Sunday)
    if now.weekday() >= 5:
        return False
        
    time_val = now.hour * 100 + now.minute
    return 630 <= time_val < 830

bus_cache = {}

def fetch_cta_data():
    global predictions, fetch_error, first_fetch_done, bus_cache
    while True:
        if not is_active_hours():
            # Wait for up to 60 seconds, or until wakeup_event is set
            wakeup_event.wait(60)
            wakeup_event.clear()
            if not is_active_hours():
                continue
            
        try:
            params = {
                "key": CTA_API_KEY,
                "rt": ROUTE,
                "stpid": STOP_ID,
                "format": "json"
            }
            response = requests.get(API_URL, params=params, timeout=10)
            data = response.json()
            
            if "bustime-response" in data:
                resp = data["bustime-response"]
                current_vids = set()
                
                if "prd" in resp:
                    for prd in resp["prd"]:
                        vid = prd.get("vid", "")
                        prdctdn = prd.get("prdctdn", "").strip()
                        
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
                        
                        bus_cache[uid] = {
                            "text": formatted_time,
                            "sort_val": sort_val,
                            "last_seen": time.time()
                        }
                        current_vids.add(uid)
                
                active_buses = []
                now = time.time()
                
                for uid, bus_data in list(bus_cache.items()):
                    if uid in current_vids:
                        active_buses.append(bus_data)
                    else:
                        # Ghost bus mitigation: if a bus disappears from the API,
                        # keep it on the board for 45 seconds (3 polls) before deleting it.
                        # This perfectly smooths out API drops and cell dead zones.
                        if now - bus_data["last_seen"] < 45:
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
        except Exception as e:
            print(f"Error fetching CTA data: {e}")
            fetch_error = True
            
        first_fetch_done = True
        time.sleep(15) # Poll every 15 seconds

# --- HTTP Server for Homebridge ---
class WakeupHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        global last_wakeup_time, wakeup_event, first_fetch_done, predictions, bus_cache
        if self.path == '/wakeup':
            # If the board is already awake, ignore the ping completely
            # so we don't extend the timer or reset the display.
            if is_active_hours():
                self.send_response(200)
                self.end_headers()
                return

            # If the board is currently asleep, clear old state so we show LOAD 
            # rather than stale predictions from yesterday.
            first_fetch_done = False
            predictions = []
            bus_cache = {}
                
            last_wakeup_time = time.time()
            wakeup_event.set()
            self.send_response(200)
            self.send_header('Content-type', 'text/plain')
            self.end_headers()
            self.wfile.write(b"Woke up for 10 minutes")
        elif self.path == '/status':
            body = json.dumps({
                "uptime_seconds": round(time.time() - start_time, 1),
                "active_hours": is_active_hours(),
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

# Start background threads
http_thread = threading.Thread(target=run_http_server, daemon=True)
http_thread.start()

poll_thread = threading.Thread(target=fetch_cta_data, daemon=True)
poll_thread.start()

# --- Matrix Hardware Configuration ---
options = RGBMatrixOptions()
options.rows = 32
options.cols = 32
options.chain_length = 1
options.parallel = 1
options.hardware_mapping = 'adafruit-hat'
options.gpio_slowdown = 4
options.brightness = 75

if MATRIX_ROTATION != 0:
    options.pixel_mapper_config = f"Rotate:{MATRIX_ROTATION}"

# Load a perfectly crisp BDF pixel font BEFORE creating the matrix 
# (rgbmatrix drops root privileges upon matrix initialization)
font = graphics.Font()
font.LoadFont("/home/jyy/rpi-rgb-led-matrix/fonts/6x10.bdf")

try:
    matrix = RGBMatrix(options=options)
except Exception as e:
    print(f"Failed to initialize RGB Matrix: {e}")
    sys.exit(1)

canvas = matrix.CreateFrameCanvas()
width = matrix.width
height = matrix.height

print(f"Matrix active ({width}x{height}). Tracking CTA Stop {STOP_ID}. Press Ctrl+C to exit.")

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
    
    # If outside active hours (6:30 AM - 8:30 AM M-F), just leave the canvas clear (black)
    if not is_active_hours():
        return
        
    # Draw current time at the top (baseline y=9)
    now = datetime.now()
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
    if fetch_error:
        c_err = graphics.Color(255, 0, 0)
        graphics.DrawText(canvas, font, 1, 19, c_err, "ERR")
    elif not first_fetch_done:
        c_load = graphics.Color(100, 100, 100)
        graphics.DrawText(canvas, font, 1, 19, c_load, "LOAD")
    elif not predictions:
        c_none = graphics.Color(100, 100, 100)
        graphics.DrawText(canvas, font, 1, 19, c_none, "NONE")
    else:
        # First prediction
        c1_bright, c1_dim_leg, c1_dim_arm = get_pred_color(predictions[0])
        w1 = graphics.DrawText(canvas, font, 1, 19, c1_bright, predictions[0])
        
        # Stick figure logic for first prediction
        val = 99
        val_str = predictions[0].replace("m", "")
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
        if len(predictions) > 1:
            c2_bright, _, _ = get_pred_color(predictions[1])
            graphics.DrawText(canvas, font, 1, 29, c2_bright, predictions[1])
            
try:
    while True:
        draw_tracker(canvas)
        canvas = matrix.SwapOnVSync(canvas)
        time.sleep(0.05) # 20 FPS
except KeyboardInterrupt:
    pass
finally:
    matrix.Clear()
    print("\nMatrix cleared. Clean shutdown.")