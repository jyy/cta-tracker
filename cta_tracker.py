#!/usr/bin/env python3
import argparse
import time
import json
import sys
import os
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cta_providers import (
    BENIGN_CTA_ERRORS,
    BusPrediction,
    BusTimeProvider,
    GtfsRealtimeProvider,
    create_provider,
    format_provider_comparison,
    parse_bustime_predictions,
)

_COMPARE_ONLY = "--compare-apis" in sys.argv and "--emulate" not in sys.argv and "--demo" not in sys.argv
_FORCE_EMULATE = (
    _COMPARE_ONLY
    or "--emulate" in sys.argv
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
CTA_GTFS_API_KEY = os.environ.get("CTA_GTFS_API_KEY")
CTA_API_PROVIDER = os.environ.get("CTA_API_PROVIDER", "auto")
ROUTE = os.environ.get("CTA_ROUTE")
STOP_ID = os.environ.get("CTA_STOP_ID")
# Destination stop along the route (defaults to 8195 = Western & Addison / Lane Tech when tracking 8189)
DEST_STOP_ID = os.environ.get("CTA_DEST_STOP_ID") or ("8195" if STOP_ID == "8189" or not STOP_ID else "")
DISPLAY_MODE_DEFAULT = os.environ.get("CTA_DISPLAY_MODE", "corridor").strip().lower()

# Global state for predictions (guarded by state_lock)
state_lock = threading.Lock()
predictions = []
corridor_buses = []
latest_trip_predictions = []
fetch_error = False
first_fetch_done = False
last_wakeup_time = 0
wakeup_event = threading.Event()
start_time = time.time()
bus_cache = {}
font = None
small_font = None
active_provider = None
display_mode = DISPLAY_MODE_DEFAULT if DISPLAY_MODE_DEFAULT in ("corridor", "classic") else "corridor"
show_past_eta = os.environ.get("CTA_SHOW_PAST_ETA", "1").lower() not in ("0", "false", "no")

# Emulator / preview state (inactive in production hardware mode)
always_active = False
demo_mode = None  # None = live API, "auto" = countdown demo, "preset" = manual state
demo_clock_hm = None  # Optional (hour, minute) override for morning-commute demo previews
demo_diag_idx = 0

# Matrix Rotation: 0, 90, 180, or 270 (Counter-clockwise is 270)
MATRIX_ROTATION = 270

# Western Ave corridor vertical landmarks on x=0 (y=0..30)
CORRIDOR_Y_TOP = 0
CORRIDOR_Y_BERTEAU = 15
CORRIDOR_Y_LANETECH = 30

def _compute_corridor_raw_y(bus_entry, now_ts):
    """Compute raw continuous southward y-coordinate on Western Ave from ETA."""
    if bus_entry.get("past_origin"):
        dest_ep = bus_entry.get("dest_epoch")
        rem_sec = max(0.0, (dest_ep - now_ts)) if dest_ep else 135.0
        frac = 1.0 - min(1.0, rem_sec / 270.0)
        return (CORRIDOR_Y_BERTEAU + 1) + frac * (CORRIDOR_Y_LANETECH - 1 - (CORRIDOR_Y_BERTEAU + 1))
    orig_ep = bus_entry.get("origin_epoch")
    if orig_ep is not None:
        rem_min = max(0.0, (orig_ep - now_ts) / 60.0)
    else:
        s_val = bus_entry.get("sort_val", 10)
        rem_min = 0.0 if s_val <= 0 else float(s_val)
    frac = 1.0 - min(1.0, rem_min / 15.0)
    return CORRIDOR_Y_TOP + frac * (CORRIDOR_Y_BERTEAU - CORRIDOR_Y_TOP)

def _clamp_monotonic_corridor_y(bus_entry, raw_y, prev_max_y):
    """Ensure a southbound bus's Western Ave progress never moves backwards when ETA increases in traffic."""
    eff_y = raw_y if prev_max_y is None else max(raw_y, prev_max_y)
    cap_y = float(CORRIDOR_Y_LANETECH - 1) if bus_entry.get("past_origin") else float(CORRIDOR_Y_BERTEAU)
    return min(cap_y, eff_y)

def _reset_state_locked():
    """Clears cached and displayed prediction state. Must be called with state_lock held."""
    global predictions, corridor_buses, latest_trip_predictions, fetch_error, first_fetch_done, bus_cache
    predictions = []
    corridor_buses = []
    latest_trip_predictions = []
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
    """Backward-compatible wrapper parsing CTA BusTime JSON into [(uid, formatted_time, sort_val), ...]."""
    return [p.as_tuple() for p in parse_bustime_predictions(data)]

def _update_predictions_locked(parsed_buses, now_ts=None):
    """Updates bus_cache, classic top-2 predictions, and corridor_buses. Must hold state_lock."""
    global predictions, corridor_buses, latest_trip_predictions, fetch_error, first_fetch_done
    if now_ts is None:
        now_ts = time.time()

    rich_preds = []
    current_vids = set()
    for item in parsed_buses:
        if isinstance(item, BusPrediction):
            uid = item.uid
            formatted_time = item.formatted_time
            sort_val = item.sort_val
            past_origin = item.past_origin
            orig_ep = item.arrival_epoch
            if orig_ep is None and item.origin_seconds is not None:
                orig_ep = int(now_ts + item.origin_seconds)
            dest_ep = item.dest_arrival_epoch
            if dest_ep is None and item.dest_seconds is not None:
                dest_ep = int(now_ts + item.dest_seconds)
            # Fallback ~4.5 min Berteau -> Addison/Lane Tech travel time if feed omits downstream stop
            if dest_ep is None and orig_ep is not None:
                dest_ep = orig_ep + 270
            rich_preds.append(item)
        else:
            uid, formatted_time, sort_val = item
            past_origin = False
            orig_ep = int(now_ts + sort_val * 60) if sort_val < 99 else None
            dest_ep = (orig_ep + 270) if orig_ep is not None else None

        prev_entry = bus_cache.get(uid)
        prev_max_y = prev_entry.get("max_y") if prev_entry is not None else None
        entry = {
            "uid": uid,
            "text": formatted_time,
            "sort_val": sort_val,
            "past_origin": past_origin,
            "origin_epoch": orig_ep,
            "dest_epoch": dest_ep,
            "last_seen": now_ts,
        }
        entry["max_y"] = _clamp_monotonic_corridor_y(entry, _compute_corridor_raw_y(entry, now_ts), prev_max_y)
        bus_cache[uid] = entry
        current_vids.add(uid)

    latest_trip_predictions = rich_preds

    active_origin_buses = []
    active_corridor = []
    for uid, bus_data in list(bus_cache.items()):
        if uid in current_vids:
            if not bus_data["past_origin"]:
                active_origin_buses.append(bus_data)
            active_corridor.append(dict(bus_data))
        else:
            # Ghost bus mitigation: keep disappearing buses on the board for 45 seconds (3 polls)
            if now_ts - bus_data["last_seen"] < 45:
                if not bus_data["past_origin"]:
                    if bus_data["sort_val"] <= 2:
                        bus_data["text"] = "DUE"
                        bus_data["sort_val"] = 0
                    active_origin_buses.append(bus_data)
                active_corridor.append(dict(bus_data))
            else:
                del bus_cache[uid]

    # Classic display: top 2 upcoming buses at origin stop
    active_origin_buses.sort(key=lambda x: x["sort_val"])
    predictions = [b["text"] for b in active_origin_buses[:2]]

    # Corridor display: keep past-origin buses (cruising Berteau -> Lane Tech) plus top 3 upcoming buses
    past_buses = [b for b in active_corridor if b["past_origin"]]
    past_buses.sort(key=lambda b: b["dest_epoch"] or 0)
    upcoming_buses = [b for b in active_corridor if not b["past_origin"]]
    upcoming_buses.sort(key=lambda b: (b["sort_val"], b["origin_epoch"] or 0))
    corridor_buses = past_buses[:2] + upcoming_buses[:3]

    fetch_error = False
    first_fetch_done = True

def fetch_cta_data():
    global fetch_error, first_fetch_done
    while True:
        with state_lock:
            in_demo = demo_mode is not None
            provider = active_provider
            active = is_active_hours()
            if not active and not in_demo:
                _reset_state_locked()

        if in_demo or provider is None:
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
            parsed_buses = provider.fetch_predictions(
                ROUTE,
                STOP_ID,
                dest_stop_id=DEST_STOP_ID or None,
            )

            with state_lock:
                if demo_mode is not None or active_provider is not provider:
                    continue
                if not is_active_hours():
                    _reset_state_locked()
                    continue
                _update_predictions_locked(parsed_buses)
        except Exception as e:
            print(f"Error fetching CTA data ({provider.name}): {e}")
            with state_lock:
                if demo_mode is not None or active_provider is not provider:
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
                prov_name = "demo" if demo_mode is not None else (active_provider.name if active_provider else "none")
                view_name = display_mode
            body = json.dumps({
                "uptime_seconds": round(time.time() - start_time, 1),
                "active_hours": active,
                "provider": prov_name,
                "display_mode": view_name,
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

def _measure_bdf_text(bdf_font, text):
    """Return rendered pixel width (excluding trailing 1px inter-char gap) for BDF text."""
    if not text or bdf_font is None or not hasattr(bdf_font, "CharacterWidth"):
        return len(str(text)) * 4
    total = sum(bdf_font.CharacterWidth(ord(ch)) for ch in str(text))
    return max(0, total - 1)

def _format_12h_hm(dt_obj):
    """Format datetime as 12-hour H:MM without leading zero (e.g. '7:45', '12:05')."""
    h = dt_obj.hour % 12
    if h == 0:
        h = 12
    return str(h), f"{dt_obj.minute:02d}"

BERTEAU_BLUE = (30, 175, 255)
BERTEAU_BLUE_LEADER = (12, 70, 115)

def _get_corridor_colors(bus_entry):
    """Return (dot_color, eta_color, countdown_color, leader_color) framed around leaving for Berteau."""
    if bus_entry.get("past_origin"):
        # Already passed Berteau, cruising south to Lane Tech (same bright blue as Berteau stop)
        return (
            graphics.Color(*BERTEAU_BLUE),
            graphics.Color(*BERTEAU_BLUE),
            graphics.Color(0, 0, 0),
            graphics.Color(*BERTEAU_BLUE_LEADER),
        )

    pred_str = bus_entry.get("text", "")
    mins = 0 if pred_str == "DUE" else (int(pred_str[:-1]) if pred_str.endswith("m") and pred_str[:-1].isdigit() else 99)

    if 4 <= mins <= 7:
        # Ideal walk-out-the-door window (centered on 5-6 min) -> Bright Green
        return (
            graphics.Color(0, 255, 50),
            graphics.Color(0, 255, 50),
            graphics.Color(0, 255, 50),
            graphics.Color(0, 95, 25),
        )
    if 2 <= mins <= 3:
        # Tight / jog to stop -> Warm Orange/Amber
        return (
            graphics.Color(255, 135, 0),
            graphics.Color(255, 145, 0),
            graphics.Color(255, 135, 0),
            graphics.Color(100, 55, 0),
        )
    if mins <= 1:
        # At Berteau now / too late to leave house -> Red
        return (
            graphics.Color(255, 35, 35),
            graphics.Color(255, 50, 50),
            graphics.Color(255, 35, 35),
            graphics.Color(100, 15, 15),
        )

    # >= 8m away: Wait inside / heads-up -> Crisp White
    return (
        graphics.Color(225, 235, 255),
        graphics.Color(235, 240, 255),
        graphics.Color(180, 195, 225),
        graphics.Color(70, 75, 90),
    )

def _solve_non_overlapping_rows(ideal_ys, min_y=10, max_y=30, min_gap=7):
    """Place N sorted values as close as possible (least-squares) to ideal_ys with >= min_gap spacing."""
    n = len(ideal_ys)
    if n == 0:
        return []
    if n == 1:
        return [max(min_y, min(max_y, int(round(ideal_ys[0]))))]

    gap = min_gap if (n - 1) * min_gap <= (max_y - min_y) else max(2, (max_y - min_y) // (n - 1))

    # Transform z_i = y_i - i * gap so monotonic spacing y_{i+1} - y_i >= gap becomes z_{i+1} >= z_i.
    # Pool-Adjacent-Violators Algorithm (PAVA) finds the exact L2-optimal centered placement!
    blocks = []  # [sum_z, count]
    for i, y in enumerate(ideal_ys):
        blocks.append([float(y) - i * gap, 1])
        while len(blocks) >= 2 and (blocks[-2][0] / blocks[-2][1]) > (blocks[-1][0] / blocks[-1][1]):
            b_last = blocks.pop()
            blocks[-1][0] += b_last[0]
            blocks[-1][1] += b_last[1]

    ys = []
    idx = 0
    for sum_z, count in blocks:
        mean_z = sum_z / count
        for _ in range(count):
            ys.append(mean_z + idx * gap)
            idx += 1

    # Shift/clamp cleanly into [min_y, max_y] while preserving gap
    if ys[0] < min_y:
        ys[0] = float(min_y)
        for i in range(1, n):
            if ys[i] < ys[i - 1] + gap:
                ys[i] = ys[i - 1] + gap
    if ys[-1] > max_y:
        ys[-1] = float(max_y)
        for i in range(n - 2, -1, -1):
            if ys[i] > ys[i + 1] - gap:
                ys[i] = ys[i + 1] - gap

    return [int(round(y)) for y in ys]

def draw_corridor_tracker(canvas, now, corridor_list, has_error, fetch_done, include_past_eta=True):
    """Draws the Western Ave North->South corridor (top -> Berteau midpoint -> Lane Tech bottom)."""
    f_sm = small_font if small_font is not None else font
    now_ts = now.timestamp()

    # 1. Top-Right Clock (baseline y=5 -> lit rows y=0..4 in hzeller BDF coords); top-left stays open for Western Ave
    h_str, m_str = _format_12h_hm(now)
    c_clock = graphics.Color(255, 180, 0)
    c_colon = c_clock if now.second % 2 == 0 else graphics.Color(55, 38, 0)
    w_h = graphics.DrawText(canvas, f_sm, 0, -10, c_clock, h_str)  # Measure off-canvas
    w_col = graphics.DrawText(canvas, f_sm, 0, -10, c_colon, ":")
    w_m = _measure_bdf_text(f_sm, m_str)
    clock_x = 32 - (w_h + w_col + w_m)
    graphics.DrawText(canvas, f_sm, clock_x, 5, c_clock, h_str)
    graphics.DrawText(canvas, f_sm, clock_x + w_h, 5, c_colon, ":")
    graphics.DrawText(canvas, f_sm, clock_x + w_h + w_col, 5, c_clock, m_str)

    # 2. Full-Height Western Ave Vertical Corridor on leftmost column (x=0, y=0..30)
    # Top (y=0): ~15m north of Berteau | Midpoint (y=15): Berteau | Bottom (y=30..31): Lane Tech 2x2
    y_top = CORRIDOR_Y_TOP
    y_berteau = CORRIDOR_Y_BERTEAU
    y_lanetech = CORRIDOR_Y_LANETECH

    c_road = graphics.Color(45, 52, 68)
    graphics.DrawLine(canvas, 0, y_top, 0, y_lanetech, c_road)

    # Berteau midpoint cross-street tick (y=15, x=0..1) in bright blue
    c_berteau = graphics.Color(*BERTEAU_BLUE)
    graphics.DrawLine(canvas, 0, y_berteau, 1, y_berteau, c_berteau)

    # Lane Tech Myrtle Green & Old Gold 2x2 checkerboard at bottom (x=0..1, y=30..31)
    c_lt_green = graphics.Color(0, 155, 65)
    c_lt_gold = graphics.Color(235, 180, 15)

    def _draw_lanetech_square():
        canvas.SetPixel(0, y_lanetech, c_lt_green.red, c_lt_green.green, c_lt_green.blue)
        canvas.SetPixel(1, y_lanetech, c_lt_gold.red, c_lt_gold.green, c_lt_gold.blue)
        canvas.SetPixel(0, y_lanetech + 1, c_lt_gold.red, c_lt_gold.green, c_lt_gold.blue)
        canvas.SetPixel(1, y_lanetech + 1, c_lt_green.red, c_lt_green.green, c_lt_green.blue)

    _draw_lanetech_square()

    # 3. Diagnostic states if no buses
    if has_error:
        graphics.DrawText(canvas, f_sm, 10, 18, graphics.Color(255, 40, 40), "ERR")
        return
    if not fetch_done:
        graphics.DrawText(canvas, f_sm, 10, 18, graphics.Color(110, 115, 130), "LOAD")
        return
    if not corridor_list:
        graphics.DrawText(canvas, f_sm, 10, 18, graphics.Color(110, 115, 130), "NONE")
        return

    def _compute_y_dot(b):
        raw_y = _compute_corridor_raw_y(b, now_ts)
        max_y = b.get("max_y")
        if max_y is not None:
            return int(round(_clamp_monotonic_corridor_y(b, raw_y, max_y)))
        return int(round(raw_y))

    # 4a. When hiding times past Berteau, draw past-Berteau buses as single-pixel bright blue dots
    if not include_past_eta:
        past_only = [(_compute_y_dot(b), b) for b in corridor_list if b.get("past_origin")]
        past_only.sort(key=lambda item: item[0])
        past_dot_ys = _solve_non_overlapping_rows(
            [yd for yd, _ in past_only],
            min_y=y_berteau + 1,
            max_y=y_lanetech - 1,
            min_gap=2,
        )
        for y_dot, (_, b) in zip(past_dot_ys, past_only):
            c_dot, _, _, _ = _get_corridor_colors(b)
            canvas.SetPixel(0, y_dot, c_dot.red, c_dot.green, c_dot.blue)

        labeled_candidates = [b for b in corridor_list if not b.get("past_origin")][:3]
    else:
        past_part = [b for b in corridor_list if b.get("past_origin")][:1]
        up_part = [b for b in corridor_list if not b.get("past_origin")][: max(0, 3 - len(past_part))]
        labeled_candidates = past_part + up_part

    if not labeled_candidates:
        return

    # 4b. Position labeled buses North -> South (top -> bottom) so leader lines never cross.
    # Any bus north of top (raw_y == y_top) stays pinned at the top (y=0) instead of
    # being pushed south into the corridor segment.
    positioned = [(_compute_y_dot(b), b) for b in labeled_candidates]
    positioned.sort(key=lambda item: (item[0], -(item[1].get("sort_val", 0))))

    dot_max_y = (y_lanetech - 1) if include_past_eta else y_berteau
    pinned_top = [item for item in positioned if item[0] <= y_top]
    in_corridor = [item for item in positioned if item[0] > y_top]

    in_corridor_min_y = (y_top + 2) if pinned_top else (y_top + 1)
    in_corridor_ys = _solve_non_overlapping_rows(
        [y_dot for y_dot, _ in in_corridor],
        min_y=min(in_corridor_min_y, dot_max_y),
        max_y=dot_max_y,
        min_gap=2,
    )
    dot_ys = [y_top] * len(pinned_top) + in_corridor_ys

    # Solve centered non-overlapping baseline y positions for text rows (hzeller BDF: lit rows baseline-5 .. baseline-1)
    # min_y=11 keeps 1px dark margin (y=5) below clock (y=0..4); max_y=32 puts bottom row at y=27..31;
    # min_gap=6 keeps 1px dark row between bunched rows while spaced-out buses sit at their true y_dot positions.
    ideal_baselines = [dy + 3 for dy in dot_ys]
    label_baselines = _solve_non_overlapping_rows(ideal_baselines, min_y=11, max_y=32, min_gap=6)

    # Fixed tabular columns across x=0..31 (9px gutter x=1..9 between corridor x=0 and hour x=10):
    #   x=0     : Western Ave spine + 1px bus dots
    #   x=1..9  : H-V-H leader lines (plenty of room for unique, 2px-separated bend columns!)
    #   x=10..22: Lane Tech ETA (H:MM with even 3px digit boxes; 10-12's leading '1' at x=7..8)
    #   x=23..24: 2px dark column separator before countdown
    #   x=25..31: Berteau countdown in minutes right-aligned to x=31 (XX, X, or <1 — max 7px wide)
    ETA_X = 10
    row_strings = []
    for _, b in positioned:
        dest_ep = b.get("dest_epoch")
        if dest_ep:
            eta_h, eta_m = _format_12h_hm(datetime.fromtimestamp(dest_ep))
            eta_str = f"{eta_h}:{eta_m}"
        else:
            eta_str = "--:--"
        cd_str = "" if b.get("past_origin") else b.get("text", "")
        row_strings.append((eta_str, cd_str))

    # Assign globally optimal per-bus bend X coordinates so no two leaders share a vertical column
    # and H-V-H lines never cross or fuse.
    # For 1-digit hours (ETA at x=10), bends span {2..8} centered at 5 -> clean (7, 5, 3) staircase
    # leaving x=2 dark next to the Berteau tick and x=8..9 clear before the hour digit.
    # For 2-digit hours (leading '1' at x=7..8), bends span {2..5} (4 columns for up to 3 buses).
    label_mids = [yb - 3 for yb in label_baselines]
    n_buses = len(dot_ys)
    leader_colors = [_get_corridor_colors(b)[3] for _, b in positioned]
    color_keys = [(c.red, c.green, c.blue) for c in leader_colors]
    per_bus_cands = [
        (2, 3, 4, 5) if len(eta_str) >= 5 else (2, 3, 4, 5, 6, 7, 8)
        for eta_str, _ in row_strings
    ]
    ideal_bend_x = [4 if len(eta_str) >= 5 else 5 for eta_str, _ in row_strings]

    def _choose_bend_xs():
        if n_buses == 0:
            return []
        best = None
        best_score = -10**9

        def _search(idx, cur):
            nonlocal best, best_score
            if idx == n_buses:
                score = 0
                for i in range(n_buses):
                    score -= abs(cur[i] - ideal_bend_x[i])
                    lo_i, hi_i = min(dot_ys[i], label_mids[i]), max(dot_ys[i], label_mids[i])
                    for j in range(i + 1, n_buses):
                        if cur[i] == cur[j]:
                            return
                        lo_j, hi_j = min(dot_ys[j], label_mids[j]), max(dot_ys[j], label_mids[j])
                        # Enforce non-crossing ordering whenever vertical spans meet or overlap
                        if hi_i >= lo_j - 1:
                            if label_mids[i] >= dot_ys[j] and cur[i] <= cur[j]:
                                return
                            if dot_ys[i] >= label_mids[j] and cur[j] <= cur[i]:
                                return
                        gap_x = abs(cur[i] - cur[j])
                        same_color = color_keys[i] == color_keys[j]
                        if hi_i > lo_j:  # True parallel vertical overlap
                            score += (120 if same_color else 80) if gap_x >= 2 else 2
                        elif hi_i >= lo_j - 1:  # Endpoint or adjacent-row touch
                            score += (40 if same_color else 25) if gap_x >= 2 else 3
                        else:  # Disjoint vertical spans: still prefer >=2px separation
                            score += 18 if gap_x >= 2 else 1
                        # Gentle staircase preference (upper bus bends further right) for stability in motion
                        if cur[i] > cur[j]:
                            score += 4
                if score > best_score:
                    best_score = score
                    best = list(cur)
                return
            for x in per_bus_cands[idx]:
                if x in cur:
                    continue
                cur.append(x)
                _search(idx + 1, cur)
                cur.pop()

        _search(0, [])
        return best if best is not None else list(ideal_bend_x)

    bend_xs = _choose_bend_xs()

    # Draw 3-segment H-V-H leaders (horizontal out -> vertical -> horizontal connecting to the hour digit).
    # Draw larger x_bend first so when multiple buses north of top branch out from (0, y_top),
    # the nearer branch sits cleanly on the inner stem while the outer continuation remains visible.
    leader_order = sorted(
        range(n_buses),
        key=lambda idx: (-bend_xs[idx], idx),
    )
    for idx in leader_order:
        y_dot = dot_ys[idx]
        _, b = positioned[idx]
        y_mid = label_mids[idx]
        x_bend = bend_xs[idx]
        eta_str, _ = row_strings[idx]
        _, _, _, c_leader = _get_corridor_colors(b)
        if len(eta_str) >= 5:
            # 2-digit hour (10-12): leading '1' leftmost lit pixel at x=7 -> x_end = 6
            xb = min(5, x_bend)
            x_end = 6
        else:
            # 1-digit hour at x=10: '1' leftmost lit pixel at x=11 -> x_end = 10; '2'-'9' at x=10 -> x_end = 9
            xb = x_bend
            x_end = 10 if eta_str[0] == "1" else 9

        graphics.DrawLine(canvas, 1, y_dot, xb, y_dot, c_leader)
        if y_mid != y_dot:
            graphics.DrawLine(canvas, xb, y_dot, xb, y_mid, c_leader)
        graphics.DrawLine(canvas, xb, y_mid, x_end, y_mid, c_leader)

    # Re-assert Berteau midpoint & Lane Tech 2x2 square on top of dim leader lines
    graphics.DrawLine(canvas, 0, y_berteau, 1, y_berteau, c_berteau)
    _draw_lanetech_square()

    # Draw single-pixel bus markers on Western Ave (x=0) and fixed-column ETA / right-aligned countdown text
    for y_dot, (_, b), y_base, (eta_str, cd_str) in zip(dot_ys, positioned, label_baselines, row_strings):
        c_dot, c_eta, c_cd, _ = _get_corridor_colors(b)
        canvas.SetPixel(0, y_dot, c_dot.red, c_dot.green, c_dot.blue)

        # Lane Tech ETA: 1-digit hour at x=10 (colon locked at x=14); 2-digit hour starts at x=6 (lit at 7..8)
        eta_x = (ETA_X - 4) if len(eta_str) >= 5 else ETA_X
        graphics.DrawText(canvas, f_sm, eta_x, y_base, c_eta, eta_str)

        # Berteau countdown right-aligned to x=31 (tabular 3px digit boxes, no ' tick, or <1 for DUE)
        if cd_str:
            if cd_str == "DUE":
                # Tuck '<' 1px right (x=26..28) next to right-aligned '1' (lit x=30..31) so '<1'
                # sits cleanly separated from the ETA (3px dark gap at x=23..25) with crisp 1px kerning.
                graphics.DrawText(canvas, f_sm, 26, y_base, c_cd, "<")
                graphics.DrawText(canvas, f_sm, 29, y_base, c_cd, "1")
            else:
                disp_cd = cd_str[:-1] if cd_str.endswith("m") else cd_str
                w_cd = _measure_bdf_text(f_sm, disp_cd)
                graphics.DrawText(canvas, f_sm, 32 - w_cd, y_base, c_cd, disp_cd)

def draw_classic_tracker(canvas, now, preds, has_error, fetch_done):
    """Original large-font display with top 2 countdowns and 8-frame running stick figure."""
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

def _get_demo_now(hm):
    """Return a datetime pinned to morning commute (hour, minute) with live ticking seconds."""
    real_now = datetime.now()
    return real_now.replace(hour=hm[0], minute=hm[1], microsecond=0)

def draw_tracker(canvas):
    canvas.Clear()

    now = datetime.now()
    with state_lock:
        # If outside active hours (6:30 AM - 8:30 AM M-F, or manual wakeup),
        # reset any stale state and leave the canvas clear (black).
        if not is_active_hours(now_dt=now):
            if first_fetch_done or predictions or corridor_buses or fetch_error or bus_cache:
                _reset_state_locked()
            return

        preds = list(predictions)
        now_ts = now.timestamp()
        corridor_list = []
        for b in corridor_buses:
            snap = dict(b)
            if demo_mode is None:
                uid = snap.get("uid")
                cached = bus_cache.get(uid)
                prev_y = cached.get("max_y") if cached is not None else snap.get("max_y")
                eff_y = _clamp_monotonic_corridor_y(snap, _compute_corridor_raw_y(snap, now_ts), prev_y)
                if cached is not None:
                    cached["max_y"] = eff_y
                snap["max_y"] = eff_y
            corridor_list.append(snap)
        has_error = fetch_error
        fetch_done = first_fetch_done
        mode = display_mode
        past_eta = show_past_eta
        sim_hm = demo_clock_hm if demo_mode is not None else None

    display_now = _get_demo_now(sim_hm) if sim_hm is not None else now
    if mode == "corridor":
        draw_corridor_tracker(canvas, display_now, corridor_list, has_error, fetch_done, include_past_eta=past_eta)
    else:
        draw_classic_tracker(canvas, display_now, preds, has_error, fetch_done)

# Presets define (spec_list, label, (demo_hour, demo_minute)) so morning single-digit hours
# can be previewed at any time of day.
DEMO_PRESETS = {
    "1": ([(None, 130), (6, None), (13, None), (21, None)], "Preset 1: Leave Now (6') + En Route", (7, 34)),
    "2": ([(5, None), (7, None), (15, None)], "Preset 2: Bunched Buses (5' & 7')", (7, 34)),
    "3": ([(2, None), (6, None), (13, None)], "Preset 3: Hurry (2') & Ideal (6')", (6, 48)),
    "4": ([(0, None), (6, None), (14, None)], "Preset 4: <1' at Berteau + Next (6')", (7, 34)),
    "5": ([(10, None), (18, None)], "Preset 5: Wait Inside (10' & 18')", (8, 5)),
}

def _build_demo_entries(spec_list, now_ts=None):
    """Build both classic predictions and rich corridor_buses from demo preset specs."""
    if now_ts is None:
        now_ts = time.time()
    classic = []
    corridor = []
    for idx, (orig_min, past_rem_sec) in enumerate(spec_list):
        if orig_min is None:
            rem = float(past_rem_sec or 120)
            corridor.append({
                "uid": f"demo-past-{idx}",
                "text": "",
                "sort_val": -100,
                "past_origin": True,
                "origin_epoch": None,
                "dest_epoch": int(now_ts + rem),
                "last_seen": now_ts,
            })
        else:
            txt = "DUE" if orig_min <= 0 else f"{int(orig_min)}m"
            orig_ep = int(now_ts + orig_min * 60.0)
            dest_ep = orig_ep + 210  # ~3.5m ride from Berteau to Lane Tech
            classic.append(txt)
            corridor.append({
                "uid": f"demo-{idx}",
                "text": txt,
                "sort_val": int(orig_min),
                "past_origin": False,
                "origin_epoch": orig_ep,
                "dest_epoch": dest_ep,
                "last_seen": now_ts,
            })
    return classic[:2], corridor[:5]

def _update_emulator_subtitle(mode_label):
    if set_window_subtitle is not None:
        view_tag = "Corridor" if display_mode == "corridor" else "Classic"
        past_tag = "+PastETA" if (display_mode == "corridor" and show_past_eta) else ""
        set_window_subtitle(f"[{view_tag}{past_tag}] {mode_label}  [V View | B PastETA | 1-6 Presets | A Auto | L Live | P API | S Sleep | Q Quit]")

def _step_auto_demo():
    """Updates simulated buses smoothly cruising down Western Ave across Berteau to Lane Tech."""
    global fetch_error, first_fetch_done, demo_clock_hm
    with state_lock:
        if demo_mode != "auto" or not is_active_hours():
            return
        demo_clock_hm = (7, 34)
        sim_now_ts = _get_demo_now(demo_clock_hm).timestamp()
        # 20x accelerated time: 1 simulated minute passes every 3 real seconds.
        sim_min = (time.time() / 3.0) % 7.0
        specs = []
        for k in range(4):
            m_from_berteau = (k * 7.0) - sim_min
            if m_from_berteau >= 0.0:
                specs.append((m_from_berteau, None))
            elif m_from_berteau > -3.6:
                rem_to_lt_sec = (3.6 + m_from_berteau) * 60.0
                specs.append((None, rem_to_lt_sec))

        classic, corr = _build_demo_entries(specs, now_ts=sim_now_ts)
        predictions[:] = classic
        corridor_buses[:] = corr
        fetch_error = False
        first_fetch_done = True

def _handle_emulator_key(ch):
    """Keyboard handler for switching views, preview presets, and sleep state in the local window."""
    global always_active, last_wakeup_time, demo_mode, demo_clock_hm, demo_diag_idx, predictions, corridor_buses, fetch_error, first_fetch_done, active_provider, display_mode, show_past_eta
    key = ch.lower()

    if key == "v":
        with state_lock:
            display_mode = "classic" if display_mode == "corridor" else "corridor"
            cur_demo = demo_mode
        label = "Demo" if cur_demo else f"Live ({active_provider.name.upper() if active_provider else 'NONE'})"
        _update_emulator_subtitle(label)
        return

    if key == "b":
        with state_lock:
            show_past_eta = not show_past_eta
            cur_demo = demo_mode
        label = "Demo" if cur_demo else f"Live ({active_provider.name.upper() if active_provider else 'NONE'})"
        _update_emulator_subtitle(label)
        return

    if key in DEMO_PRESETS:
        spec_list, label, hm = DEMO_PRESETS[key]
        sim_now_ts = _get_demo_now(hm).timestamp()
        classic, corr = _build_demo_entries(spec_list, now_ts=sim_now_ts)
        with state_lock:
            always_active = True
            demo_mode = "preset"
            demo_clock_hm = hm
            predictions = classic
            corridor_buses = corr
            fetch_error = False
            first_fetch_done = True
        _update_emulator_subtitle(label)
    elif key == "6":
        with state_lock:
            always_active = True
            demo_mode = "preset"
            demo_clock_hm = (7, 34)
            state_kind = demo_diag_idx % 3
            demo_diag_idx += 1
            predictions = []
            corridor_buses = []
            if state_kind == 0:
                fetch_error = False
                first_fetch_done = True
                label = "Preset 6: NONE"
            elif state_kind == 1:
                fetch_error = False
                first_fetch_done = False
                label = "Preset 6: LOAD"
            else:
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
        if active_provider is not None and ROUTE and STOP_ID:
            with state_lock:
                always_active = True
                demo_mode = None
                demo_clock_hm = None
                _reset_state_locked()
                wakeup_event.set()
            _update_emulator_subtitle(f"Live ({active_provider.name.upper()}) Stop {STOP_ID}")
        else:
            print("Live mode unavailable: configure .env via ./setup.py first.")
    elif key == "p":
        if not (CTA_GTFS_API_KEY and CTA_API_KEY and ROUTE and STOP_ID):
            print("Both CTA_GTFS_API_KEY and CTA_API_KEY are needed in .env to hot-swap providers.")
            return
        with state_lock:
            next_name = "bustime" if (active_provider and active_provider.name == "gtfs") else "gtfs"
            active_provider = create_provider(next_name, CTA_GTFS_API_KEY, CTA_API_KEY)
            always_active = True
            demo_mode = None
            demo_clock_hm = None
            _reset_state_locked()
            wakeup_event.set()
        print(f"Switched live API provider to: {active_provider.name.upper()}")
        _update_emulator_subtitle(f"Live ({active_provider.name.upper()}) Stop {STOP_ID}")

def _run_api_comparison(interval_sec=0):
    """Queries both GTFS-Realtime and Legacy BusTime side-by-side to validate live parity."""
    if not ROUTE or not STOP_ID:
        print("Error: CTA_ROUTE and CTA_STOP_ID must be set in .env to compare APIs.")
        sys.exit(1)
    if not CTA_GTFS_API_KEY or not CTA_API_KEY:
        print("Error: Both CTA_GTFS_API_KEY and CTA_API_KEY must be set in .env to compare APIs.")
        sys.exit(1)

    gtfs_prov = GtfsRealtimeProvider(CTA_GTFS_API_KEY)
    bt_prov = BusTimeProvider(CTA_API_KEY)

    try:
        while True:
            try:
                gtfs_res = gtfs_prov.fetch_predictions(ROUTE, STOP_ID)
            except Exception as e:
                gtfs_res = e
            try:
                bt_res = bt_prov.fetch_predictions(ROUTE, STOP_ID)
            except Exception as e:
                bt_res = e

            print(format_provider_comparison(ROUTE, STOP_ID, gtfs_res, bt_res))
            if interval_sec <= 0:
                break
            print()
            time.sleep(interval_sec)
    except KeyboardInterrupt:
        pass

def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="CTA Bus Tracker for 32x32 RGB LED Matrix")
    parser.add_argument(
        "--provider",
        choices=("auto", "gtfs", "bustime"),
        default=CTA_API_PROVIDER.lower() if CTA_API_PROVIDER.lower() in ("auto", "gtfs", "bustime") else "auto",
        help="Transit API provider: 'gtfs' (TripUpdates.pb), 'bustime' (legacy v2), or 'auto' (default)",
    )
    parser.add_argument(
        "--compare-apis",
        action="store_true",
        help="Fetch live predictions from both GTFS-Realtime and Legacy BusTime side-by-side and exit",
    )
    parser.add_argument(
        "--compare-watch",
        type=int,
        default=0,
        metavar="SEC",
        help="With --compare-apis, repeat comparison every SEC seconds",
    )
    parser.add_argument(
        "--view",
        choices=("corridor", "classic"),
        default=display_mode,
        help="Display layout: 'corridor' (Western Ave Berteau->Lane Tech map) or 'classic' (runner)",
    )
    parser.add_argument(
        "--show-past-eta",
        dest="show_past_eta",
        action="store_true",
        default=show_past_eta,
        help="In corridor view, show Lane Tech ETA text after a bus passes Berteau (default)",
    )
    parser.add_argument(
        "--hide-past-eta",
        dest="show_past_eta",
        action="store_false",
        help="In corridor view, hide ETA text after a bus passes Berteau (show blue dot only)",
    )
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

def _resolve_small_font_path():
    candidates = [
        os.environ.get("CTA_SMALL_FONT_PATH", ""),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", "4x6.bdf"),
        "/home/jyy/rpi-rgb-led-matrix/fonts/4x6.bdf",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return candidates[1]

def main():
    global font, small_font, always_active, demo_mode, fetch_error, first_fetch_done, active_provider, display_mode, show_past_eta

    args = _parse_args()
    display_mode = args.view
    show_past_eta = args.show_past_eta

    if args.compare_apis:
        _run_api_comparison(interval_sec=args.compare_watch)
        return

    try:
        active_provider = create_provider(args.provider, CTA_GTFS_API_KEY, CTA_API_KEY)
    except ValueError as e:
        print(f"Error: {e}")
        sys.exit(1)

    has_credentials = bool(active_provider is not None and ROUTE and STOP_ID)

    if not EMULATOR_MODE and not has_credentials:
        print("Error: Missing API key (CTA_GTFS_API_KEY or CTA_API_KEY), CTA_ROUTE, or CTA_STOP_ID.")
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
            _update_emulator_subtitle(f"Live ({active_provider.name.upper()}) Stop {STOP_ID}")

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

    # Load perfectly crisp BDF pixel fonts BEFORE creating the matrix
    # (rgbmatrix drops root privileges upon matrix initialization)
    font = graphics.Font()
    font.LoadFont(_resolve_font_path())

    small_font = graphics.Font()
    small_font.LoadFont(_resolve_small_font_path())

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
            sim_now_ts = _get_demo_now((7, 34)).timestamp()
            classic, corr = _build_demo_entries([(None, 125), (6, None), (14, None)], now_ts=sim_now_ts)
            with state_lock:
                predictions[:] = classic
                corridor_buses[:] = corr
                fetch_error = False
                first_fetch_done = True
        elif demo_mode is None:
            for _ in range(120):
                with state_lock:
                    if first_fetch_done:
                        break
                time.sleep(0.05)
        draw_tracker(canvas)
        matrix.SwapOnVSync(canvas)
        matrix.save_screenshot(args.screenshot)
        matrix.Clear()
        print(f"Saved LED matrix preview screenshot to {args.screenshot}")
        return

    if EMULATOR_MODE:
        prov_tag = active_provider.name.upper() if active_provider else "NONE"
        mode_desc = "Demo mode" if demo_mode else f"CTA Stop {STOP_ID} (Route {ROUTE}, API: {prov_tag})"
        print(f"LED Matrix Emulator active ({width}x{height}, view={display_mode}) — {mode_desc}.")
        print("Window controls: [V] View | [B] Past-Berteau ETA | [1-5] Presets | [6] NONE/LOAD/ERR | [A] Auto | [L] Live | [P] API | [S] Sleep | [Q/Esc] Quit")
    else:
        print(f"Matrix active ({width}x{height}, view={display_mode}). Tracking CTA Stop {STOP_ID} via {active_provider.name.upper()} API. Press Ctrl+C to exit.")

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