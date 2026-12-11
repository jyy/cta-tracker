#!/usr/bin/env python3
import argparse
import base64
from collections import deque
import math
import re
import socket
import struct
import time
import json
import sys
import os
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

try:
    import pwd
    import grp
except ImportError:
    pwd = None
    grp = None

from cta_providers import (
    BENIGN_CTA_ERRORS,
    BusPrediction,
    BusTimeProvider,
    GtfsRealtimeProvider,
    create_provider,
    format_provider_comparison,
    parse_bustime_predictions,
)
from web_ui import WEB_UI_HTML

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
DEFAULT_BRIGHTNESS = max(5, min(100, int(os.environ.get("CTA_BRIGHTNESS", "45"))))
DEFAULT_AMOLED_BRIGHTNESS = max(5, min(100, int(os.environ.get("CTA_AMOLED_BRIGHTNESS", "65"))))
DEFAULT_TEXT_BRIGHTNESS = max(30, min(100, int(os.environ.get("CTA_TEXT_BRIGHTNESS", "75"))))
DEFAULT_LEADER_BRIGHTNESS = max(10, min(100, int(os.environ.get("CTA_LEADER_BRIGHTNESS", "35"))))
DEFAULT_CORRIDOR_BRIGHTNESS = max(0, min(100, int(os.environ.get("CTA_CORRIDOR_BRIGHTNESS", "25"))))
CORRIDOR_ROAD_BASE = (169, 195, 255)  # Cool slate road color (matches original ~(45,52,68) at 25%)
DEFAULT_BUS_DOT_EFFECT = "solid"
VALID_EFFECTS = ("solid", "pulse", "flash")
VALID_DOT_EFFECTS = VALID_EFFECTS
VALID_LEADER_EFFECTS = ("solid", "pulse", "flash", "chase_right", "chase_left")
VALID_BUS_DOT_EFFECTS = VALID_EFFECTS
EFFECT_ZONES = ("wait", "leave", "hurry", "now", "past")
DEFAULT_DOT_EFFECTS = {z: "solid" for z in EFFECT_ZONES}
DEFAULT_LEADER_EFFECTS = {z: "solid" for z in EFFECT_ZONES}
DEFAULT_COLORS = {
    "clock": "#ffb400",
    "berteau": "#1eafff",
    "past_leader": "#1eafff",
    "leader_wait": "#e1ebff",
    "leader_leave": "#00ff32",
    "leader_hurry": "#ff8700",
    "leader_now": "#ff2323",
}
_LEGACY_DIM_COLOR_DEFAULTS = {
    "past_leader": "#0c4673",
    "leader_wait": "#464b5a",
    "leader_leave": "#005f19",
    "leader_hurry": "#643700",
    "leader_now": "#640f0f",
}
DEFAULT_THRESHOLDS = {
    "now_max": 1,     # <= 1m -> Now (Red)
    "hurry_max": 3,   # 2..3m -> Hurry (Orange)
    "leave_max": 7,   # 4..7m -> Leave (Green); >= 8m -> Wait (White)
}
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

def _hex_to_rgb(hex_str, fallback=(255, 255, 255)):
    if isinstance(hex_str, str) and _HEX_COLOR_RE.match(hex_str.strip()):
        h = hex_str.strip()[1:]
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    return fallback

def _normalize_colors(raw_colors, migrate_legacy=False):
    out = dict(DEFAULT_COLORS)
    if isinstance(raw_colors, dict):
        for k in DEFAULT_COLORS:
            val = raw_colors.get(k)
            if isinstance(val, str) and _HEX_COLOR_RE.match(val.strip()):
                norm = val.strip().lower()
                if migrate_legacy and _LEGACY_DIM_COLOR_DEFAULTS.get(k) == norm:
                    out[k] = DEFAULT_COLORS[k]
                else:
                    out[k] = norm
    return out

def _normalize_thresholds(raw, base=None):
    """Validate and enforce strictly increasing non-overlapping minute boundaries (0 <= now < hurry < leave <= 30)."""
    cur = dict(base if base is not None else DEFAULT_THRESHOLDS)
    if isinstance(raw, dict):
        for k in ("now_max", "hurry_max", "leave_max"):
            if k in raw and raw[k] is not None:
                try:
                    cur[k] = int(raw[k])
                except (TypeError, ValueError):
                    pass
    n = max(0, min(28, int(cur["now_max"])))
    h = max(n + 1, min(29, int(cur["hurry_max"])))
    l = max(h + 1, min(30, int(cur["leave_max"])))
    return {"now_max": n, "hurry_max": h, "leave_max": l}

def _normalize_zone_effects(raw, base=None, valid=VALID_DOT_EFFECTS):
    """Validate per-zone effect map ('wait', 'leave', 'hurry', 'now', 'past')."""
    out = dict(base if base is not None else DEFAULT_DOT_EFFECTS)
    if isinstance(raw, dict):
        for z in EFFECT_ZONES:
            val = raw.get(z)
            if isinstance(val, str) and val.strip().lower() in valid:
                out[z] = val.strip().lower()
    return out

# Global state for predictions (guarded by state_lock)
state_lock = threading.Lock()
predictions = []
corridor_buses = []
latest_trip_predictions = []
fetch_error = False
first_fetch_done = False
consecutive_fetch_errors = 0
last_poll_summary = ""
log_lock = threading.Lock()
recent_logs = deque(maxlen=60)
last_wakeup_time = 0
force_sleep = False
wakeup_event = threading.Event()
start_time = time.time()
bus_cache = {}
font = None
small_font = None
active_provider = None
display_mode = DISPLAY_MODE_DEFAULT if DISPLAY_MODE_DEFAULT in ("corridor", "classic") else "corridor"
show_past_eta = os.environ.get("CTA_SHOW_PAST_ETA", "1").lower() not in ("0", "false", "no")
use_gps = os.environ.get("CTA_USE_GPS", "0").lower() in ("1", "true", "yes")
panel_brightness = DEFAULT_BRIGHTNESS
amoled_brightness = DEFAULT_AMOLED_BRIGHTNESS
text_brightness = DEFAULT_TEXT_BRIGHTNESS
leader_brightness = DEFAULT_LEADER_BRIGHTNESS
corridor_brightness = DEFAULT_CORRIDOR_BRIGHTNESS
bus_dot_effect = DEFAULT_BUS_DOT_EFFECT
dot_effects = dict(DEFAULT_DOT_EFFECTS)
leader_effects = dict(DEFAULT_LEADER_EFFECTS)
color_config = dict(DEFAULT_COLORS)
threshold_config = dict(DEFAULT_THRESHOLDS)
saved_config = {}
config_file_exists = False

# Emulator / preview state (also controllable via Web UI on Pi hardware)
always_active = False
demo_mode = None  # None = live API, "auto" = countdown demo, "preset" = manual state
demo_clock_hm = None  # Optional (hour, minute) override for morning-commute demo previews
demo_diag_idx = 0
demo_active_preset = None
demo_diag_state = None
demo_label = ""

# Matrix Rotation: 0, 90, 180, or 270 (Counter-clockwise is 270)
MATRIX_ROTATION = 270

# Western Ave corridor vertical landmarks on x=0 (y=0..30)
CORRIDOR_Y_TOP = 0
CORRIDOR_Y_BERTEAU = 15
CORRIDOR_Y_LANETECH = 30

# Verified Western Ave southbound latitudes for optional GPS corridor positioning
# Symmetrical 6-block segments (~0.75 mi each): 4800 N -> 4200 N -> 3600 N
CORRIDOR_TOP_LAT = 41.968570       # Western & Lawrence (4800 N, y=0)
CORRIDOR_BERTEAU_LAT = 41.957808   # Western & Berteau, stop 8189 (4200 N, y=15)
CORRIDOR_LANETECH_LAT = 41.946802  # Western & Addison / Lane Tech (3600 N, y=30)

def _resolve_runtime_user():
    """Return (username, groupname, uid, gid, home_dir) for config persistence & Pi privilege drop."""
    if pwd is None:
        return (None, None, None, None, os.path.expanduser("~"))

    target_user = os.environ.get("CTA_USER") or os.environ.get("SUDO_USER")
    pw = None
    if target_user:
        try:
            pw = pwd.getpwnam(target_user)
        except KeyError:
            pw = None

    # Under systemd running as root (no SUDO_USER), infer the real owner from the repo directory
    if pw is None and hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            st = os.stat(os.path.dirname(os.path.abspath(__file__)))
            if st.st_uid != 0:
                pw = pwd.getpwuid(st.st_uid)
        except OSError:
            pw = None

    if pw is None:
        try:
            pw = pwd.getpwuid(os.getuid())
        except Exception:
            return (None, None, None, None, os.path.expanduser("~"))

    groupname = None
    if grp is not None:
        try:
            groupname = grp.getgrgid(pw.pw_gid).gr_name
        except KeyError:
            groupname = None
    return (pw.pw_name, groupname, pw.pw_uid, pw.pw_gid, pw.pw_dir)

def get_config_path():
    """Return path to persisted JSON config (~/.config/cta-tracker/cta-tracker.json)."""
    override = os.environ.get("CTA_CONFIG_PATH")
    if override:
        return os.path.expanduser(override)
    _, _, _, _, home_dir = _resolve_runtime_user()
    return os.path.join(home_dir, ".config", "cta-tracker", "cta-tracker.json")

def _normalize_config(raw, migrate_legacy=False):
    """Validate and clamp a loaded config dict into safe persisted fields."""
    cfg = {}
    if not isinstance(raw, dict):
        return cfg
    if "brightness" in raw:
        try:
            cfg["brightness"] = max(5, min(100, int(raw["brightness"])))
        except (TypeError, ValueError):
            pass
    if "amoled_brightness" in raw:
        try:
            cfg["amoled_brightness"] = max(5, min(100, int(raw["amoled_brightness"])))
        except (TypeError, ValueError):
            pass
    if "text_brightness" in raw:
        try:
            cfg["text_brightness"] = max(30, min(100, int(raw["text_brightness"])))
        except (TypeError, ValueError):
            pass
    if "leader_brightness" in raw:
        try:
            cfg["leader_brightness"] = max(10, min(100, int(raw["leader_brightness"])))
        except (TypeError, ValueError):
            pass
    if "corridor_brightness" in raw:
        try:
            cfg["corridor_brightness"] = max(0, min(100, int(raw["corridor_brightness"])))
        except (TypeError, ValueError):
            pass
    if raw.get("display_mode") in ("corridor", "classic"):
        cfg["display_mode"] = raw["display_mode"]
    if isinstance(raw.get("show_past_eta"), bool):
        cfg["show_past_eta"] = raw["show_past_eta"]
    if isinstance(raw.get("use_gps"), bool):
        cfg["use_gps"] = raw["use_gps"]
    if isinstance(raw.get("dot_effects"), dict):
        cfg["dot_effects"] = _normalize_zone_effects(raw["dot_effects"], valid=VALID_DOT_EFFECTS)
    elif raw.get("bus_dot_effect") in VALID_DOT_EFFECTS:
        # Backward compatibility with legacy single global bus_dot_effect
        cfg["dot_effects"] = {z: raw["bus_dot_effect"] for z in EFFECT_ZONES}
    if isinstance(raw.get("leader_effects"), dict):
        cfg["leader_effects"] = _normalize_zone_effects(raw["leader_effects"], valid=VALID_LEADER_EFFECTS)
    if isinstance(raw.get("colors"), dict):
        cfg["colors"] = _normalize_colors(raw["colors"], migrate_legacy=migrate_legacy)
    if isinstance(raw.get("thresholds"), dict):
        cfg["thresholds"] = _normalize_thresholds(raw["thresholds"])
    if raw.get("provider") in ("auto", "gtfs", "bustime"):
        cfg["provider"] = raw["provider"]
    return cfg

def load_user_config():
    """Load persisted JSON config from disk if present. Returns (config_dict, exists)."""
    global saved_config, config_file_exists
    path = get_config_path()
    if not os.path.exists(path):
        saved_config = {}
        config_file_exists = False
        return {}, False
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        norm = _normalize_config(data, migrate_legacy=True)
        saved_config = dict(norm)
        config_file_exists = True
        return norm, True
    except Exception as e:
        print(f"Warning: could not read config {path}: {e}")
        saved_config = {}
        config_file_exists = False
        return {}, False

def save_user_config(cfg_dict):
    """Atomically write settings JSON to ~/.config/cta-tracker/cta-tracker.json."""
    global saved_config, config_file_exists
    path = get_config_path()
    norm = _normalize_config(cfg_dict)
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(norm, f, indent=2)
        f.write("\n")
    os.replace(tmp_path, path)
    saved_config = dict(norm)
    config_file_exists = True
    return path, norm

def _compute_corridor_raw_y(bus_entry, now_ts, use_gps_pos=None):
    """Compute raw continuous southward y-coordinate on Western Ave from live GPS (when enabled) or ETA."""
    if use_gps_pos is None:
        use_gps_pos = use_gps
    if use_gps_pos and not bus_entry.get("past_origin") and bus_entry.get("gps_state") == "pre_trip":
        # Bus is still northbound or on layover at the turnaround — pin to top of corridor (y=0)
        return float(CORRIDOR_Y_TOP)
    lat = bus_entry.get("lat") if use_gps_pos else None
    if lat is not None:
        lat = float(lat)
        if bus_entry.get("past_origin"):
            frac = (CORRIDOR_BERTEAU_LAT - lat) / (CORRIDOR_BERTEAU_LAT - CORRIDOR_LANETECH_LAT)
            frac = max(0.0, min(1.0, frac))
            return (CORRIDOR_Y_BERTEAU + 1) + frac * (CORRIDOR_Y_LANETECH - 1 - (CORRIDOR_Y_BERTEAU + 1))
        # Guard: if CTA says bus is >2m away from Berteau but GPS reads >1 block south of Berteau,
        # it is not yet on the southbound approach (e.g. turning around); fall back to ETA.
        if not (lat < (CORRIDOR_BERTEAU_LAT - 0.0012) and bus_entry.get("sort_val", 0) > 2):
            frac = (CORRIDOR_TOP_LAT - lat) / (CORRIDOR_TOP_LAT - CORRIDOR_BERTEAU_LAT)
            frac = max(0.0, min(1.0, frac))
            return CORRIDOR_Y_TOP + frac * (CORRIDOR_Y_BERTEAU - CORRIDOR_Y_TOP)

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
    global predictions, corridor_buses, latest_trip_predictions, fetch_error, first_fetch_done, consecutive_fetch_errors, last_poll_summary, bus_cache
    predictions = []
    corridor_buses = []
    latest_trip_predictions = []
    fetch_error = False
    first_fetch_done = False
    consecutive_fetch_errors = 0
    last_poll_summary = ""
    bus_cache = {}

def log_event(level, msg):
    """Record a timestamped event to both stdout/journalctl and the Web UI ring buffer."""
    ts = datetime.now().strftime("%H:%M:%S")
    lvl = str(level).upper()
    entry = {"ts": ts, "level": lvl, "msg": str(msg)}
    with log_lock:
        recent_logs.append(entry)
    print(f"[{ts}] [{lvl}] {msg}", flush=True)

def get_recent_logs():
    with log_lock:
        return list(recent_logs)

def is_active_hours(now_dt=None, now_ts=None):
    """Returns True if within scheduled hours or if manually woken up recently."""
    if force_sleep:
        return False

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
            lat = item.lat
            lon = item.lon
            gps_ts = item.gps_timestamp
            gps_state = item.gps_state
            trip_id = item.trip_id
            rich_preds.append(item)
        else:
            uid, formatted_time, sort_val = item
            past_origin = False
            orig_ep = int(now_ts + sort_val * 60) if sort_val < 99 else None
            dest_ep = (orig_ep + 270) if orig_ep is not None else None
            lat = None
            lon = None
            gps_ts = None
            gps_state = ""
            trip_id = ""

        prev_entry = bus_cache.get(uid)
        prev_max_y = prev_entry.get("max_y") if prev_entry is not None else None
        # Carry forward last known GPS fix only if still on the same trip and not pre_trip
        if lat is None and gps_state != "pre_trip" and prev_entry is not None and use_gps and prev_entry.get("trip_id") == trip_id:
            lat = prev_entry.get("lat")
            lon = prev_entry.get("lon")
            gps_ts = prev_entry.get("gps_ts")
            if lat is not None:
                gps_state = "active"
        entry = {
            "uid": uid,
            "trip_id": trip_id,
            "text": formatted_time,
            "sort_val": sort_val,
            "past_origin": past_origin,
            "origin_epoch": orig_ep,
            "dest_epoch": dest_ep,
            "lat": lat,
            "lon": lon,
            "gps_ts": gps_ts,
            "gps_state": gps_state,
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

    # Corridor display: keep all past-origin buses (cruising Berteau -> Lane Tech) plus top 3 upcoming buses
    past_buses = [b for b in active_corridor if b["past_origin"]]
    past_buses.sort(key=lambda b: b["dest_epoch"] or 0)
    upcoming_buses = [b for b in active_corridor if not b["past_origin"]]
    upcoming_buses.sort(key=lambda b: (b["sort_val"], b["origin_epoch"] or 0))
    corridor_buses = past_buses + upcoming_buses[:3]

    fetch_error = False
    first_fetch_done = True

def fetch_cta_data():
    global fetch_error, first_fetch_done, consecutive_fetch_errors, last_poll_summary
    while True:
        with state_lock:
            in_demo = demo_mode is not None
            provider = active_provider
            active = is_active_hours()
            want_gps = use_gps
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
            t_req = time.time()
            parsed_buses = provider.fetch_predictions(
                ROUTE,
                STOP_ID,
                dest_stop_id=DEST_STOP_ID or None,
                include_gps=want_gps,
            )
            dt_ms = int((time.time() - t_req) * 1000)

            with state_lock:
                if demo_mode is not None or active_provider is not provider:
                    continue
                if not is_active_hours():
                    _reset_state_locked()
                    continue
                was_err = consecutive_fetch_errors > 0 or fetch_error
                consecutive_fetch_errors = 0
                _update_predictions_locked(parsed_buses)
                _notify_mirror_streams()
                parts = []
                gps_n = 0
                pre_n = 0
                for b in corridor_buses:
                    if b.get("lat") is not None:
                        gps_n += 1
                    elif b.get("gps_state") == "pre_trip":
                        pre_n += 1
                    tag = "past" if b.get("past_origin") else (b.get("text") or "?")
                    parts.append(f"{b.get('uid', '?')}:{tag}")
                gps_detail = ""
                if want_gps:
                    gps_detail = f", {gps_n} GPS" + (f", {pre_n} pre-trip" if pre_n else "")
                summary = f"{provider.name.upper()} ({len(corridor_buses)} buses{gps_detail}): " + (", ".join(parts) if parts else "none")
                should_log = was_err or summary != last_poll_summary
                last_poll_summary = summary
            if should_log:
                prefix = "Recovered — " if was_err else ""
                log_event("INFO", f"{prefix}{summary} [{dt_ms}ms]")
        except Exception as e:
            err_msg = f"{provider.name.upper()} fetch failed ({type(e).__name__}): {e}"
            with state_lock:
                if demo_mode is not None or active_provider is not provider:
                    continue
                if not is_active_hours():
                    _reset_state_locked()
                    continue
                consecutive_fetch_errors += 1
                is_auth = "API key rejected" in str(e)
                # Keep displaying cached predictions through 1-2 transient blips before flashing ERR
                if is_auth or (not first_fetch_done) or consecutive_fetch_errors >= 3:
                    fetch_error = True
                    first_fetch_done = True
                    lvl = "ERR"
                else:
                    lvl = "WARN"
                err_count = consecutive_fetch_errors
            suffix = "" if lvl == "ERR" else f" (transient #{err_count}/3, holding cache)"
            log_event(lvl, f"{err_msg}{suffix}")

        wakeup_event.wait(15) # Poll every 15 seconds

# --- HTTP Server for Homebridge & Web Control UI ---
def _available_providers():
    avail = []
    if CTA_GTFS_API_KEY:
        avail.append("gtfs")
    if CTA_API_KEY:
        avail.append("bustime")
    return avail

def _current_persisted_dict_locked():
    return {
        "brightness": int(panel_brightness),
        "amoled_brightness": int(amoled_brightness),
        "text_brightness": int(text_brightness),
        "leader_brightness": int(leader_brightness),
        "corridor_brightness": int(corridor_brightness),
        "display_mode": display_mode,
        "show_past_eta": bool(show_past_eta),
        "use_gps": bool(use_gps),
        "dot_effects": dict(dot_effects),
        "leader_effects": dict(leader_effects),
        "colors": dict(color_config),
        "thresholds": dict(threshold_config),
        "provider": active_provider.name if active_provider else "auto",
    }

def _build_state_payload_locked():
    now_dt = datetime.now()
    active = is_active_hours(now_dt=now_dt)
    sim_hm = demo_clock_hm if demo_mode is not None else None
    disp_now = _get_demo_now(sim_hm) if sim_hm is not None else now_dt
    ch, cm = _format_12h_hm(disp_now)

    buses_out = []
    for b in corridor_buses:
        dest_eta = ""
        if b.get("dest_epoch"):
            eh, em = _format_12h_hm(datetime.fromtimestamp(b["dest_epoch"]))
            dest_eta = f"{eh}:{em}"
        buses_out.append({
            "uid": b.get("uid", ""),
            "text": b.get("text", ""),
            "sort_val": b.get("sort_val", 99),
            "past_origin": bool(b.get("past_origin")),
            "dest_eta": dest_eta,
            "has_gps": b.get("lat") is not None,
            "gps_state": b.get("gps_state", ""),
        })

    wakeup_rem = max(0, int(round(600 - (time.time() - last_wakeup_time)))) if last_wakeup_time > 0 else 0

    return {
        "uptime_seconds": round(time.time() - start_time, 1),
        "active_hours": active,
        "force_sleep": force_sleep,
        "wakeup_remaining_seconds": wakeup_rem,
        "route": ROUTE or "49",
        "stop_id": STOP_ID or "8189",
        "dest_stop_id": DEST_STOP_ID or "8195",
        "provider": active_provider.name if active_provider else "none",
        "available_providers": _available_providers(),
        "display_mode": display_mode,
        "show_past_eta": bool(show_past_eta),
        "use_gps": bool(use_gps),
        "dot_effects": dict(dot_effects),
        "leader_effects": dict(leader_effects),
        "default_effects": dict(DEFAULT_DOT_EFFECTS),
        "colors": dict(color_config),
        "default_colors": dict(DEFAULT_COLORS),
        "thresholds": dict(threshold_config),
        "default_thresholds": dict(DEFAULT_THRESHOLDS),
        "brightness": int(panel_brightness),
        "amoled_brightness": int(amoled_brightness),
        "text_brightness": int(text_brightness),
        "leader_brightness": int(leader_brightness),
        "corridor_brightness": int(corridor_brightness),
        "demo_mode": demo_mode,
        "active_preset": demo_active_preset,
        "diag_state": demo_diag_state,
        "demo_label": demo_label,
        "display_clock": f"{ch}:{cm}",
        "fetch_error": fetch_error,
        "first_fetch_done": first_fetch_done,
        "buses": buses_out,
        "config_path": get_config_path(),
        "config_exists": config_file_exists,
        "saved_config": dict(saved_config),
        "logs": get_recent_logs(),
    }

def _apply_settings_locked(data):
    """Apply live settings updates under state_lock. Returns optional subtitle update string."""
    global panel_brightness, amoled_brightness, text_brightness, leader_brightness, corridor_brightness, display_mode, show_past_eta, use_gps, bus_dot_effect, dot_effects, leader_effects, color_config, threshold_config, active_provider
    global demo_mode, demo_clock_hm, demo_active_preset, demo_diag_state, demo_label, force_sleep, last_wakeup_time

    if "brightness" in data and data["brightness"] is not None:
        panel_brightness = max(5, min(100, int(data["brightness"])))
    if "amoled_brightness" in data and data["amoled_brightness"] is not None:
        amoled_brightness = max(5, min(100, int(data["amoled_brightness"])))
    if "text_brightness" in data and data["text_brightness"] is not None:
        text_brightness = max(30, min(100, int(data["text_brightness"])))
    if "leader_brightness" in data and data["leader_brightness"] is not None:
        leader_brightness = max(10, min(100, int(data["leader_brightness"])))
    if "corridor_brightness" in data and data["corridor_brightness"] is not None:
        corridor_brightness = max(0, min(100, int(data["corridor_brightness"])))
    if data.get("display_mode") in ("corridor", "classic"):
        display_mode = data["display_mode"]
    if "show_past_eta" in data and isinstance(data["show_past_eta"], bool):
        show_past_eta = data["show_past_eta"]
    if data.get("bus_dot_effect") in VALID_EFFECTS:
        bus_dot_effect = data["bus_dot_effect"]
        dot_effects = {z: bus_dot_effect for z in EFFECT_ZONES}
    if isinstance(data.get("dot_effects"), dict):
        dot_effects = _normalize_zone_effects(data["dot_effects"], base=dot_effects, valid=VALID_DOT_EFFECTS)
    if isinstance(data.get("leader_effects"), dict):
        leader_effects = _normalize_zone_effects(data["leader_effects"], base=leader_effects, valid=VALID_LEADER_EFFECTS)
    if data.get("reset_effects"):
        dot_effects = dict(DEFAULT_DOT_EFFECTS)
        leader_effects = dict(DEFAULT_LEADER_EFFECTS)
    if isinstance(data.get("colors"), dict):
        merged = dict(color_config)
        for k, v in data["colors"].items():
            if k in DEFAULT_COLORS and isinstance(v, str) and _HEX_COLOR_RE.match(v.strip()):
                merged[k] = v.strip().lower()
        color_config = merged
    if data.get("reset_colors"):
        color_config = dict(DEFAULT_COLORS)
    if isinstance(data.get("thresholds"), dict):
        threshold_config = _normalize_thresholds(data["thresholds"], base=threshold_config)
    if data.get("reset_thresholds"):
        threshold_config = dict(DEFAULT_THRESHOLDS)
    if "use_gps" in data and isinstance(data["use_gps"], bool):
        if use_gps != data["use_gps"]:
            use_gps = data["use_gps"]
            # Clear previous mode's high-water mark so dots immediately reflect GPS vs ETA
            for cached in bus_cache.values():
                cached.pop("max_y", None)
            for cb in corridor_buses:
                cb.pop("max_y", None)
            if demo_mode is None:
                wakeup_event.set()
            log_event("INFO", f"Bus position mode set to {'GPS' if use_gps else 'ETA'}")
    if data.get("provider") in ("gtfs", "bustime"):
        req_prov = data["provider"]
        if req_prov not in _available_providers():
            raise ValueError(f"Provider '{req_prov}' API key is not configured in .env")
        if active_provider is None or active_provider.name != req_prov:
            active_provider = create_provider(req_prov, CTA_GTFS_API_KEY, CTA_API_KEY)
            if demo_mode is None:
                _reset_state_locked()
                wakeup_event.set()
            log_event("INFO", f"Switched CTA API provider to {active_provider.name.upper()}")

    if demo_mode:
        return demo_label or "Demo"
    return f"Live ({active_provider.name.upper() if active_provider else 'NONE'}) Stop {STOP_ID or '8189'}"

def _apply_action_locked(action, payload=None):
    """Apply mode/demo/power actions under state_lock. Returns (subtitle_label, step_auto_bool)."""
    global always_active, last_wakeup_time, force_sleep, demo_mode, demo_clock_hm
    global demo_diag_idx, demo_active_preset, demo_diag_state, demo_label
    global predictions, corridor_buses, fetch_error, first_fetch_done

    payload = payload or {}

    if action == "preset":
        key = str(payload.get("preset", ""))
        if key not in DEMO_PRESETS:
            raise ValueError(f"Unknown preset: {key}")
        spec_list, label, hm = DEMO_PRESETS[key]
        sim_now_ts = _get_demo_now(hm).timestamp()
        classic, corr = _build_demo_entries(spec_list, now_ts=sim_now_ts)
        force_sleep = False
        last_wakeup_time = time.time()
        if EMULATOR_MODE:
            always_active = True
        demo_mode = "preset"
        demo_clock_hm = hm
        demo_active_preset = key
        demo_diag_state = None
        demo_label = label
        predictions = classic
        corridor_buses = corr
        fetch_error = False
        first_fetch_done = True
        return label, False

    if action in ("diag", "diag_cycle"):
        states = ("NONE", "LOAD", "ERR")
        if action == "diag_cycle":
            st_name = states[demo_diag_idx % 3]
            demo_diag_idx += 1
        else:
            st_name = str(payload.get("state", "NONE")).upper()
            if st_name not in states:
                raise ValueError(f"Unknown diagnostic state: {st_name}")
        force_sleep = False
        last_wakeup_time = time.time()
        if EMULATOR_MODE:
            always_active = True
        demo_mode = "preset"
        demo_clock_hm = (7, 34)
        demo_active_preset = None
        demo_diag_state = st_name
        predictions = []
        corridor_buses = []
        if st_name == "NONE":
            fetch_error = False
            first_fetch_done = True
        elif st_name == "LOAD":
            fetch_error = False
            first_fetch_done = False
        else:
            fetch_error = True
            first_fetch_done = True
        demo_label = f"Diag: {st_name}"
        return demo_label, False

    if action == "auto":
        force_sleep = False
        last_wakeup_time = time.time()
        if EMULATOR_MODE:
            always_active = True
        demo_mode = "auto"
        demo_active_preset = None
        demo_diag_state = None
        demo_label = "Auto Demo"
        return "Demo: Auto Countdown", True

    if action == "live":
        if active_provider is None or not (ROUTE and STOP_ID):
            raise ValueError("Live mode unavailable: configure .env via ./setup.py first.")
        force_sleep = False
        last_wakeup_time = time.time()
        if EMULATOR_MODE:
            always_active = True
        demo_mode = None
        demo_clock_hm = None
        demo_active_preset = None
        demo_diag_state = None
        demo_label = ""
        _reset_state_locked()
        wakeup_event.set()
        return f"Live ({active_provider.name.upper()}) Stop {STOP_ID}", False

    if action == "wake":
        force_sleep = False
        last_wakeup_time = time.time()
        if EMULATOR_MODE:
            always_active = True
        if demo_mode is None and not (active_provider is not None and ROUTE and STOP_ID):
            demo_mode = "auto"
            demo_label = "Auto Demo"
            return "Demo: Auto Countdown", True
        wakeup_event.set()
        return (demo_label or "Awake"), (demo_mode == "auto")

    if action == "sleep":
        force_sleep = True
        always_active = False
        last_wakeup_time = 0
        demo_mode = None
        demo_clock_hm = None
        demo_active_preset = None
        demo_diag_state = None
        demo_label = ""
        _reset_state_locked()
        return "Sleeping (Blank / curl :8080/wakeup)", False

    if action == "toggle_sleep":
        return _apply_action_locked("sleep" if is_active_hours() else "wake")

    raise ValueError(f"Unknown action: {action}")

class WakeupHandler(BaseHTTPRequestHandler):
    def _send_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        if length > 65536:
            raise ValueError("Request body too large")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        global last_wakeup_time, force_sleep
        path = self.path.split("?", 1)[0]

        if path in ("/", "/index.html"):
            body = WEB_UI_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/wakeup":
            with state_lock:
                # If the board is already awake, ignore the ping completely
                # so we don't extend the timer or reset the display.
                if is_active_hours():
                    already_active = True
                else:
                    already_active = False
                    force_sleep = False
                    # Clear old state so we show LOAD rather than stale predictions
                    _reset_state_locked()
                    last_wakeup_time = time.time()
                    wakeup_event.set()

            if already_active:
                self.send_response(200)
                self.end_headers()
                return

            self.send_response(200)
            self.send_header("Content-type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Woke up for 10 minutes")
            _notify_mirror_streams()
            log_event("INFO", "Woke up for 10 minutes via /wakeup")
            return

        if path == "/status":
            with state_lock:
                active = is_active_hours()
                prov_name = "demo" if demo_mode is not None else (active_provider.name if active_provider else "none")
                view_name = display_mode
                bright = int(panel_brightness)
                a_bright = int(amoled_brightness)
                t_bright = int(text_brightness)
                l_bright = int(leader_brightness)
                c_bright = int(corridor_brightness)
                past_eta = bool(show_past_eta)
                gps_on = bool(use_gps)
            self._send_json(200, {
                "uptime_seconds": round(time.time() - start_time, 1),
                "active_hours": active,
                "provider": prov_name,
                "display_mode": view_name,
                "brightness": bright,
                "amoled_brightness": a_bright,
                "text_brightness": t_bright,
                "leader_brightness": l_bright,
                "corridor_brightness": c_bright,
                "show_past_eta": past_eta,
                "use_gps": gps_on,
            })
            return

        if path == "/api/state":
            with state_lock:
                payload = _build_state_payload_locked()
            self._send_json(200, payload)
            return

        if path == "/api/frame":
            try:
                frame = _render_web_frame()
                self._send_json(200, frame)
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        if path == "/api/frame.bin":
            try:
                packet = _pack_binary_frame(*_render_mirror_frame_raw())
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(packet)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(packet)
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        if path == "/api/stream.bin":
            if not _stream_slots.acquire(blocking=False):
                self._send_json(503, {"error": "Too many active mirror streams"})
                return
            try:
                try:
                    self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                qs = parse_qs(urlparse(self.path).query)
                max_fps = 20.0
                if "fps" in qs:
                    try:
                        max_fps = max(1.0, min(25.0, float(qs["fps"][0])))
                    except (TypeError, ValueError):
                        pass

                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True

                while True:
                    t0 = time.monotonic()
                    with _stream_cond:
                        gen_before = _stream_gen
                    active, has_anim, a_bright, p_bright, raw = _render_mirror_frame_raw()
                    packet = _pack_binary_frame(active, has_anim, a_bright, p_bright, raw)
                    self.wfile.write(packet)
                    self.wfile.flush()

                    # Auto-pace: 20 FPS when animated, 2 FPS when solid, 1 FPS heartbeat when sleeping
                    if not active:
                        target_dt = 1.0
                    elif has_anim:
                        target_dt = 1.0 / max_fps
                    else:
                        target_dt = max(0.5, 1.0 / max_fps)

                    rem = target_dt - (time.monotonic() - t0)
                    if rem > 0:
                        with _stream_cond:
                            if _stream_gen == gen_before:
                                _stream_cond.wait(timeout=rem)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                _stream_slots.release()
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        try:
            data = self._read_json_body()
        except Exception as e:
            self._send_json(400, {"error": f"Invalid JSON: {e}"})
            return

        if path == "/api/settings":
            try:
                with state_lock:
                    sub_label = _apply_settings_locked(data)
                    payload = _build_state_payload_locked()
                _notify_mirror_streams()
                _update_emulator_subtitle(sub_label)
                self._send_json(200, payload)
            except Exception as e:
                self._send_json(400, {"error": str(e)})
            return

        if path == "/api/action":
            try:
                action = str(data.get("action", "")).strip()
                with state_lock:
                    sub_label, need_auto_step = _apply_action_locked(action, data)
                if need_auto_step:
                    _step_auto_demo()
                with state_lock:
                    payload = _build_state_payload_locked()
                _notify_mirror_streams()
                _update_emulator_subtitle(sub_label)
                self._send_json(200, payload)
            except Exception as e:
                self._send_json(400, {"error": str(e)})
            return

        if path == "/api/save":
            try:
                with state_lock:
                    cfg_to_save = _current_persisted_dict_locked()
                    saved_path, _ = save_user_config(cfg_to_save)
                    payload = _build_state_payload_locked()
                log_event("INFO", f"Saved config to {saved_path}")
                with state_lock:
                    payload["logs"] = get_recent_logs()
                self._send_json(200, payload)
            except Exception as e:
                log_event("ERR", f"Config save failed: {e}")
                self._send_json(500, {"error": f"Could not save config: {e}"})
            return

        if path == "/api/clear_logs":
            with log_lock:
                recent_logs.clear()
            with state_lock:
                payload = _build_state_payload_locked()
            self._send_json(200, payload)
            return

        if path == "/api/reload_config":
            try:
                with state_lock:
                    cfg, exists = load_user_config()
                    if exists and cfg:
                        # Avoid failing if saved provider key isn't present
                        apply_cfg = dict(cfg)
                        if apply_cfg.get("provider") not in _available_providers():
                            apply_cfg.pop("provider", None)
                        sub_label = _apply_settings_locked(apply_cfg)
                    else:
                        sub_label = demo_label or "Live"
                    payload = _build_state_payload_locked()
                _notify_mirror_streams()
                _update_emulator_subtitle(sub_label)
                self._send_json(200, payload)
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        self._send_json(404, {"error": "Not found"})

    def do_HEAD(self):
        # Some HTTP switches (and health checks) send HEAD instead of GET.
        path = self.path.split("?", 1)[0]
        if path in ("/", "/wakeup", "/status", "/api/state", "/api/frame", "/api/frame.bin", "/api/stream.bin"):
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

def get_pred_color(pred_str, gfx=None):
    g = gfx if gfx is not None else graphics
    if pred_str == "DUE":
        return g.Color(255, 0, 0), g.Color(125, 0, 0), g.Color(160, 0, 0)
    
    val_str = pred_str.replace("m", "")
    if val_str.isdigit():
        val = int(val_str)
        if val <= 10:
            return g.Color(255, 0, 0), g.Color(125, 0, 0), g.Color(160, 0, 0)
        elif val <= 15:
            return g.Color(0, 255, 0), g.Color(0, 125, 0), g.Color(0, 160, 0)
            
    return g.Color(255, 255, 255), g.Color(125, 125, 125), g.Color(160, 160, 160)

def draw_stick_figure_large(canvas, cx, y, frame_idx, color_bright, color_dim_leg, color_dim_arm, gfx=None):
    g = gfx if gfx is not None else graphics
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
    g.DrawLine(canvas, cx, sy, cx+rhx, y+rhy, color_dim_arm) # R Arm
    g.DrawLine(canvas, cx, y-7, cx+rfx, y+rfy, color_dim_leg) # R Leg
    g.DrawLine(canvas, cx+rfx, y+rfy, cx+rtx, y+rty, color_dim_leg) # R Foot
    
    # 2. Head & Body (Foreground - Bright)
    g.DrawLine(canvas, cx-1, hy-2, cx+1, hy-2, color_bright)
    g.DrawLine(canvas, cx-1, hy-1, cx+1, hy-1, color_bright)
    g.DrawLine(canvas, cx-1, hy,   cx+1, hy,   color_bright)
    g.DrawLine(canvas, cx, hy+1, cx, y-7, color_bright) # Spine
    
    # 3. Foreground Limbs (Left Arm & Leg - Bright)
    g.DrawLine(canvas, cx, sy, cx+lhx, y+lhy, color_bright) # L Arm
    g.DrawLine(canvas, cx, y-7, cx+lfx, y+lfy, color_bright) # L Leg
    g.DrawLine(canvas, cx+lfx, y+lfy, cx+ltx, y+lty, color_bright) # L Foot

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

def _scale_color(r, g, b, pct, gfx=None):
    """Scale an RGB color by percentage (0..100%) relative to total panel brightness."""
    g_mod = gfx if gfx is not None else graphics
    s = max(0.0, min(1.0, float(pct) / 100.0))
    return g_mod.Color(int(round(r * s)), int(round(g * s)), int(round(b * s)))

def _effect_scale(effect, now_ts, off_floor=0.12):
    """Return brightness multiplier (0..1) for solid, smooth pulse, or crisp flash."""
    if effect == "pulse":
        lo = 0.25 if off_floor > 0 else 0.20
        return lo + (1.0 - lo) * (0.5 + 0.5 * math.sin(now_ts * (2.0 * math.pi / 1.5)))
    if effect == "flash":
        return 1.0 if (now_ts % 1.0) < 0.6 else off_floor
    return 1.0

def _build_leader_pixels(x_start, y_dot, xb, y_mid, x_end):
    """Return ordered (x, y) pixel path along an H-V-H leader from bus dot (left) to ETA (right)."""
    pts = []
    if xb >= x_start:
        for x in range(x_start, xb + 1):
            pts.append((x, y_dot))
    if y_mid != y_dot:
        step = 1 if y_mid > y_dot else -1
        for y in range(y_dot + step, y_mid + step, step):
            pts.append((xb, y))
    if x_end > xb:
        for x in range(xb + 1, x_end + 1):
            pts.append((x, y_mid))
    return pts

def _chase_pixel_scale(idx, now_ts, direction="right", period=5.0, speed=5.5, base=0.30):
    """Return smooth chasing brightness multiplier in [base, 1.0] for pixel idx along a lead line."""
    pos = (now_ts * speed) % period
    d = ((pos - idx) % period) if direction == "right" else ((pos + idx) % period)
    if d <= 1.6:
        return base + (1.0 - base) * (1.0 - d / 1.6)
    if d >= period - 0.6:
        t = (d - (period - 0.6)) / 0.6
        return base + (1.0 - base) * t
    return base

def _get_bus_zone(bus_entry, thresholds=None):
    """Return urgency zone key ('past', 'now', 'hurry', 'leave', or 'wait') for a bus entry."""
    if bus_entry.get("past_origin"):
        return "past"
    thr = thresholds if thresholds is not None else threshold_config
    now_max = int(thr.get("now_max", DEFAULT_THRESHOLDS["now_max"]))
    hurry_max = int(thr.get("hurry_max", DEFAULT_THRESHOLDS["hurry_max"]))
    leave_max = int(thr.get("leave_max", DEFAULT_THRESHOLDS["leave_max"]))
    pred_str = bus_entry.get("text", "")
    mins = 0 if pred_str == "DUE" else (int(pred_str[:-1]) if pred_str.endswith("m") and pred_str[:-1].isdigit() else 99)
    if mins <= now_max:
        return "now"
    if mins <= hurry_max:
        return "hurry"
    if mins <= leave_max:
        return "leave"
    return "wait"

def _get_corridor_colors(bus_entry, text_pct=100, leader_pct=None, gfx=None, colors=None, thresholds=None):
    """Return (dot_color, eta_color, countdown_color, leader_color) from each zone's configured color.

    All elements scale with hardware panel brightness:
    - Bus dot: 100% of chosen color (modulated by per-zone dot effect)
    - Lane Tech ETA & Minutes to Berteau: text_pct% of chosen color
    - Lead line: leader_pct% of chosen color (modulated by per-zone leader effect)
    """
    g = gfx if gfx is not None else graphics
    cfg = colors if colors is not None else color_config
    ldr_pct = leader_brightness if leader_pct is None else leader_pct
    zone = _get_bus_zone(bus_entry, thresholds=thresholds)

    if zone == "past":
        # Already passed Berteau, cruising south to Lane Tech
        base_rgb = _hex_to_rgb(cfg.get("past_leader"), BERTEAU_BLUE)
        return (
            g.Color(*base_rgb),
            _scale_color(*base_rgb, text_pct, gfx=g),
            g.Color(0, 0, 0),
            _scale_color(*base_rgb, ldr_pct, gfx=g),
        )

    zone_defaults = {
        "now": ("leader_now", (255, 35, 35)),
        "hurry": ("leader_hurry", (255, 135, 0)),
        "leave": ("leader_leave", (0, 255, 50)),
        "wait": ("leader_wait", (225, 235, 255)),
    }
    col_key, fallback_rgb = zone_defaults[zone]
    base_rgb = _hex_to_rgb(cfg.get(col_key), fallback_rgb)
    c_text = _scale_color(*base_rgb, text_pct, gfx=g)
    return (
        g.Color(*base_rgb),
        c_text,
        c_text,
        _scale_color(*base_rgb, ldr_pct, gfx=g),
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

def draw_corridor_tracker(
    canvas,
    now,
    corridor_list,
    has_error,
    fetch_done,
    include_past_eta=True,
    text_pct=None,
    leader_pct=None,
    corridor_pct=None,
    use_gps_pos=None,
    gfx=None,
    f_sm_arg=None,
    colors=None,
    thresholds=None,
    dot_effect=None,
    dot_eff_map=None,
    leader_eff_map=None,
    anim_ts=None,
):
    """Draws the Western Ave North->South corridor (top -> Berteau midpoint -> Lane Tech bottom)."""
    g = gfx if gfx is not None else graphics
    f_sm = f_sm_arg if f_sm_arg is not None else (small_font if small_font is not None else font)
    now_ts = now.timestamp()
    if text_pct is None:
        text_pct = text_brightness
    if leader_pct is None:
        leader_pct = leader_brightness
    if corridor_pct is None:
        corridor_pct = corridor_brightness
    if use_gps_pos is None:
        use_gps_pos = use_gps
    cfg_colors = colors if colors is not None else color_config
    cfg_thr = thresholds if thresholds is not None else threshold_config
    if dot_eff_map is not None:
        cfg_dot_eff = dot_eff_map
    elif dot_effect is not None:
        cfg_dot_eff = {z: dot_effect for z in EFFECT_ZONES}
    else:
        cfg_dot_eff = dot_effects
    cfg_lead_eff = leader_eff_map if leader_eff_map is not None else leader_effects
    anim_now = time.time() if anim_ts is None else anim_ts

    # 1. Top-Right Clock (baseline y=5 -> lit rows y=0..4 in hzeller BDF coords); top-left stays open for Western Ave
    h_str, m_str = _format_12h_hm(now)
    clk_rgb = _hex_to_rgb(cfg_colors.get("clock"), (255, 180, 0))
    c_clock = _scale_color(*clk_rgb, text_pct, gfx=g)
    c_colon = c_clock if now.second % 2 == 0 else _scale_color(
        int(round(clk_rgb[0] * 0.22)),
        int(round(clk_rgb[1] * 0.22)),
        int(round(clk_rgb[2] * 0.22)),
        text_pct,
        gfx=g,
    )
    w_h = g.DrawText(canvas, f_sm, 0, -10, c_clock, h_str)  # Measure off-canvas
    w_col = g.DrawText(canvas, f_sm, 0, -10, c_colon, ":")
    w_m = _measure_bdf_text(f_sm, m_str)
    clock_x = 32 - (w_h + w_col + w_m)
    g.DrawText(canvas, f_sm, clock_x, 5, c_clock, h_str)
    g.DrawText(canvas, f_sm, clock_x + w_h, 5, c_colon, ":")
    g.DrawText(canvas, f_sm, clock_x + w_h + w_col, 5, c_clock, m_str)

    # 2. Full-Height Western Ave Vertical Corridor on leftmost column (x=0, y=0..30)
    # Top (y=0): ~15m north of Berteau | Midpoint (y=15): Berteau | Bottom (y=30..31): Lane Tech 2x2
    y_top = CORRIDOR_Y_TOP
    y_berteau = CORRIDOR_Y_BERTEAU
    y_lanetech = CORRIDOR_Y_LANETECH

    c_road = _scale_color(*CORRIDOR_ROAD_BASE, corridor_pct, gfx=g)
    if corridor_pct > 0:
        g.DrawLine(canvas, 0, y_top, 0, y_lanetech, c_road)

    # Berteau midpoint 2x2 stop square (x=0..1, y=14..15) — exact 14/2/14/2 symmetry with Lane Tech (y=30..31)
    c_berteau = g.Color(*_hex_to_rgb(cfg_colors.get("berteau"), BERTEAU_BLUE))
    berteau_rows = (y_berteau - 1, y_berteau)

    def _draw_berteau_square():
        for by in berteau_rows:
            g.DrawLine(canvas, 0, by, 1, by, c_berteau)

    _draw_berteau_square()

    # Lane Tech Myrtle Green & Old Gold 2x2 checkerboard at bottom (x=0..1, y=30..31)
    c_lt_green = g.Color(0, 155, 65)
    c_lt_gold = g.Color(235, 180, 15)

    def _draw_lanetech_square():
        canvas.SetPixel(0, y_lanetech, c_lt_green.red, c_lt_green.green, c_lt_green.blue)
        canvas.SetPixel(1, y_lanetech, c_lt_gold.red, c_lt_gold.green, c_lt_gold.blue)
        canvas.SetPixel(0, y_lanetech + 1, c_lt_gold.red, c_lt_gold.green, c_lt_gold.blue)
        canvas.SetPixel(1, y_lanetech + 1, c_lt_green.red, c_lt_green.green, c_lt_green.blue)

    _draw_lanetech_square()

    # 3. Diagnostic states if no buses
    if has_error:
        g.DrawText(canvas, f_sm, 10, 18, _scale_color(255, 40, 40, text_pct, gfx=g), "ERR")
        return
    if not fetch_done:
        g.DrawText(canvas, f_sm, 10, 18, _scale_color(110, 115, 130, text_pct, gfx=g), "LOAD")
        return
    if not corridor_list:
        g.DrawText(canvas, f_sm, 10, 18, _scale_color(110, 115, 130, text_pct, gfx=g), "NONE")
        return

    def _compute_y_dot(b):
        raw_y = _compute_corridor_raw_y(b, now_ts, use_gps_pos=use_gps_pos)
        max_y = b.get("max_y")
        if max_y is not None:
            return int(round(_clamp_monotonic_corridor_y(b, raw_y, max_y)))
        return int(round(raw_y))

    # 4a. Separate approaching-Berteau buses (up to 3 labeled) and past-Berteau buses (all shown as dots;
    # when include_past_eta is True, the one closest to Lane Tech gets a bottom-edge pinned ETA + lead line).
    def _eta_decreasing_key(b):
        past = 1 if b.get("past_origin") else 0
        dest_ep = b.get("dest_epoch")
        orig_ep = b.get("origin_epoch")
        if dest_ep is not None:
            eta_val = dest_ep
        elif orig_ep is not None:
            eta_val = orig_ep + 270
        else:
            eta_val = now_ts + b.get("sort_val", 99) * 60 + 270
        return (past, -eta_val, -(b.get("sort_val", 0)))

    def _compute_ordered_dots(bus_list, seg_min, seg_max):
        """Order buses North->South by decreasing ETA and compute GPS-anchored monotonic y_dot positions."""
        if not bus_list:
            return [], []
        ordered = sorted(bus_list, key=_eta_decreasing_key)
        has_gps_flags = [
            bool(use_gps_pos and (b.get("lat") is not None or b.get("gps_state") == "pre_trip"))
            for b in ordered
        ]
        raw_dots = [_compute_y_dot(b) for b in ordered]

        # Step 1: Ensure GPS-bearing buses themselves never invert along decreasing ETA order
        gps_indices = [i for i, has_g in enumerate(has_gps_flags) if has_g]
        for k in range(len(gps_indices) - 2, -1, -1):
            i_prev, i_next = gps_indices[k], gps_indices[k + 1]
            if raw_dots[i_prev] > raw_dots[i_next]:
                raw_dots[i_prev] = raw_dots[i_next]

        # Step 2: Clamp missing-GPS (ETA-fallback) buses cleanly between neighboring GPS buses
        if gps_indices:
            for i in range(len(ordered)):
                if has_gps_flags[i]:
                    continue
                left_gps = max((gi for gi in gps_indices if gi < i), default=None)
                right_gps = min((gi for gi in gps_indices if gi > i), default=None)
                lo = min(seg_max, raw_dots[left_gps] + 2) if left_gps is not None else seg_min
                hi = max(seg_min, raw_dots[right_gps] - 2) if right_gps is not None else seg_max
                lo = max(seg_min, lo)
                hi = min(seg_max, hi)
                if lo <= hi:
                    raw_dots[i] = max(lo, min(hi, raw_dots[i]))
                else:
                    l_y = raw_dots[left_gps] if left_gps is not None else seg_min
                    r_y = raw_dots[right_gps] if right_gps is not None else seg_max
                    raw_dots[i] = max(seg_min, min(seg_max, int(round((l_y + r_y) / 2.0))))

        # Step 3: Final strict monotonicity guarantee along decreasing ETA order
        for i in range(len(raw_dots) - 2, -1, -1):
            if raw_dots[i] > raw_dots[i + 1]:
                raw_dots[i] = raw_dots[i + 1]

        return ordered, raw_dots

    past_candidates = [b for b in corridor_list if b.get("past_origin")]
    up_candidates = [b for b in corridor_list if not b.get("past_origin")][:3]

    # Position ALL past-Berteau buses south of Berteau (y=16..29); last entry is closest to Lane Tech
    past_ordered, past_raw = _compute_ordered_dots(past_candidates, y_berteau + 1, y_lanetech - 1)
    past_dot_ys = _solve_non_overlapping_rows(
        past_raw,
        min_y=y_berteau + 1,
        max_y=y_lanetech - 1,
        min_gap=2,
    ) if past_ordered else []

    if include_past_eta and past_ordered:
        past_labeled = (past_dot_ys[-1], past_ordered[-1])
        past_dot_only = list(zip(past_dot_ys[:-1], past_ordered[:-1]))
    else:
        past_labeled = None
        past_dot_only = list(zip(past_dot_ys, past_ordered))

    # Position up to 3 approaching-Berteau buses (y=0..15)
    up_ordered, up_raw = _compute_ordered_dots(up_candidates, y_top, y_berteau)
    up_pinned_n = sum(1 for yd in up_raw if yd <= y_top)
    up_in_corridor = [yd for yd in up_raw if yd > y_top]
    up_in_min_y = (y_top + 2) if up_pinned_n else (y_top + 1)
    up_in_ys = _solve_non_overlapping_rows(
        up_in_corridor,
        min_y=min(up_in_min_y, y_berteau),
        max_y=y_berteau,
        min_gap=2,
    ) if up_in_corridor else []
    up_dot_ys = [y_top] * up_pinned_n + up_in_ys

    # Draw unlabeled past-Berteau bus dots on Western Ave (x=0)
    def _draw_past_only_dots():
        p_scale = _effect_scale(cfg_dot_eff.get("past", "solid"), anim_now, off_floor=0.12)
        for y_dot, b in past_dot_only:
            c_dot, _, _, _ = _get_corridor_colors(b, gfx=g, colors=cfg_colors, thresholds=cfg_thr)
            canvas.SetPixel(
                0,
                y_dot,
                int(round(c_dot.red * p_scale)),
                int(round(c_dot.green * p_scale)),
                int(round(c_dot.blue * p_scale)),
            )

    positioned = list(zip(up_dot_ys, up_ordered))
    dot_ys = list(up_dot_ys)
    # Solve centered non-overlapping baseline y positions for approaching bus text rows
    # (hzeller BDF: lit rows baseline-5 .. baseline-1). When a past-Berteau ETA is pinned at the bottom
    # edge (y_base=32 -> lit y=27..31), cap approaching baselines at 26 (lit <=25) for a 1px dark gap at y=26.
    up_max_baseline = 26 if past_labeled is not None else 32
    label_baselines = _solve_non_overlapping_rows(
        [dy + 3 for dy in up_dot_ys],
        min_y=11,
        max_y=up_max_baseline,
        min_gap=6,
    ) if up_dot_ys else []

    if past_labeled is not None:
        positioned.append(past_labeled)
        dot_ys.append(past_labeled[0])
        label_baselines.append(32)

    if not positioned:
        _draw_past_only_dots()
        return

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
    # and H-V-H lines never cross or fuse, keeping a 1px dark buffer before the hour digit's bounding box.
    # For 1-digit hours (ETA at x=10, x_end=8 or 9 for '1'), bends span {2..7} -> clean (7, 5, 3) staircase.
    # For 2-digit hours (leading '1' at x=7..8, x_end=5 with x=6 dark), bends span {2..5} (4 cols for <=3 buses).
    label_mids = [yb - 3 for yb in label_baselines]
    n_buses = len(dot_ys)
    leader_colors = [_get_corridor_colors(b, text_pct=text_pct, leader_pct=leader_pct, gfx=g, colors=cfg_colors, thresholds=cfg_thr)[3] for _, b in positioned]
    color_keys = [(c.red, c.green, c.blue) for c in leader_colors]
    per_bus_cands = [
        (2, 3, 4, 5) if len(eta_str) >= 5 else (2, 3, 4, 5, 6, 7)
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
        _, _, _, c_leader = _get_corridor_colors(b, text_pct=text_pct, leader_pct=leader_pct, gfx=g, colors=cfg_colors, thresholds=cfg_thr)
        zone = _get_bus_zone(b, thresholds=cfg_thr)
        lead_eff = cfg_lead_eff.get(zone, "solid")
        if len(eta_str) >= 5:
            # 2-digit hour (10-12): leading '1' leftmost lit pixel at x=7 -> 1px dark buffer at x=6, x_end = 5
            xb = min(5, x_bend)
            x_end = 5
        else:
            # 1-digit hour at x=10: '1' lit at x=11 -> x_end = 9 (x=10 dark); '2'-'9' lit at x=10 -> x_end = 8 (x=9 dark)
            xb = x_bend
            x_end = 9 if eta_str[0] == "1" else 8

        x_start = 2 if y_dot in berteau_rows else 1
        if lead_eff in ("chase_right", "chase_left"):
            direction = "right" if lead_eff == "chase_right" else "left"
            pts = _build_leader_pixels(x_start, y_dot, xb, y_mid, x_end)
            for p_idx, (px, py) in enumerate(pts):
                s = _chase_pixel_scale(p_idx, anim_now, direction=direction)
                canvas.SetPixel(
                    px,
                    py,
                    int(round(c_leader.red * s)),
                    int(round(c_leader.green * s)),
                    int(round(c_leader.blue * s)),
                )
        else:
            lead_scale = _effect_scale(lead_eff, anim_now, off_floor=0.0)
            if lead_scale > 0.0:
                c_ldr_anim = g.Color(
                    int(round(c_leader.red * lead_scale)),
                    int(round(c_leader.green * lead_scale)),
                    int(round(c_leader.blue * lead_scale)),
                )
                g.DrawLine(canvas, x_start, y_dot, xb, y_dot, c_ldr_anim)
                if y_mid != y_dot:
                    g.DrawLine(canvas, xb, y_dot, xb, y_mid, c_ldr_anim)
                if x_end > xb:
                    g.DrawLine(canvas, xb, y_mid, x_end, y_mid, c_ldr_anim)

    # Re-assert Berteau 2x2 square & Lane Tech 2x2 square on top of dim leader lines,
    # then draw any unlabeled past-Berteau bus dots cleanly on Western Ave (x=0).
    _draw_berteau_square()
    _draw_lanetech_square()
    _draw_past_only_dots()

    # Draw single-pixel bus markers on Western Ave (x=0, or x=2 when sharing either Berteau stop row)
    # and fixed-column ETA / right-aligned countdown text
    for y_dot, (_, b), y_base, (eta_str, cd_str) in zip(dot_ys, positioned, label_baselines, row_strings):
        c_dot, c_eta, c_cd, _ = _get_corridor_colors(b, text_pct=text_pct, leader_pct=leader_pct, gfx=g, colors=cfg_colors, thresholds=cfg_thr)
        zone = _get_bus_zone(b, thresholds=cfg_thr)
        d_scale = _effect_scale(cfg_dot_eff.get(zone, "solid"), anim_now, off_floor=0.12)
        dot_x = 2 if y_dot in berteau_rows else 0
        canvas.SetPixel(
            dot_x,
            y_dot,
            int(round(c_dot.red * d_scale)),
            int(round(c_dot.green * d_scale)),
            int(round(c_dot.blue * d_scale)),
        )

        # Lane Tech ETA: 1-digit hour at x=10 (colon locked at x=14); 2-digit hour starts at x=6 (lit at 7..8)
        eta_x = (ETA_X - 4) if len(eta_str) >= 5 else ETA_X
        g.DrawText(canvas, f_sm, eta_x, y_base, c_eta, eta_str)

        # Berteau countdown right-aligned to x=31 (tabular 3px digit boxes, no ' tick, or <1 for DUE)
        if cd_str:
            if cd_str == "DUE":
                # Tight 3px '<' at x=27..28 with 1px dark gap (x=29) before right-aligned '1' (lit x=30..31)
                g.DrawText(canvas, f_sm, 27, y_base, c_cd, "<")
                g.DrawText(canvas, f_sm, 29, y_base, c_cd, "1")
            else:
                disp_cd = cd_str[:-1] if cd_str.endswith("m") else cd_str
                w_cd = _measure_bdf_text(f_sm, disp_cd)
                g.DrawText(canvas, f_sm, 32 - w_cd, y_base, c_cd, disp_cd)

def draw_classic_tracker(canvas, now, preds, has_error, fetch_done, gfx=None, f_lg=None, colors=None):
    """Original large-font display with top 2 countdowns and 8-frame running stick figure."""
    g = gfx if gfx is not None else graphics
    f_main = f_lg if f_lg is not None else font
    cfg_colors = colors if colors is not None else color_config
    # Draw current time at the top (baseline y=9)
    hh_str = now.strftime("%H")
    mm_str = now.strftime("%M")
    c_time = g.Color(*_hex_to_rgb(cfg_colors.get("clock"), (255, 180, 0)))
    
    # Draw hours
    w_hh = g.DrawText(canvas, f_main, 1, 9, c_time, hh_str)
    
    # Blinking colon: switch color to black every other second
    c_colon = c_time if now.second % 2 == 0 else g.Color(0, 0, 0)
    
    # Shift the colon 1 pixel to the left so it sits closer to the hours
    colon_x = 1 + w_hh - 1
    w_col = g.DrawText(canvas, f_main, colon_x, 8, c_colon, ":")
    
    # Shift the minutes 1 pixel to the left so they sit closer to the colon
    min_x = colon_x + w_col - 1
    g.DrawText(canvas, f_main, min_x, 9, c_time, mm_str)
    
    # Draw predictions below the time (baseline y=19, y=29)
    if has_error:
        c_err = g.Color(255, 0, 0)
        g.DrawText(canvas, f_main, 1, 19, c_err, "ERR")
    elif not fetch_done:
        c_load = g.Color(100, 100, 100)
        g.DrawText(canvas, f_main, 1, 19, c_load, "LOAD")
    elif not preds:
        c_none = g.Color(100, 100, 100)
        g.DrawText(canvas, f_main, 1, 19, c_none, "NONE")
    else:
        # First prediction
        c1_bright, c1_dim_leg, c1_dim_arm = get_pred_color(preds[0], gfx=g)
        g.DrawText(canvas, f_main, 1, 19, c1_bright, preds[0])
        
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
            
            draw_stick_figure_large(canvas, 27, 29, frame_idx, c1_bright, c1_dim_leg, c1_dim_arm, gfx=g)

        # Second prediction (if exists)
        if len(preds) > 1:
            c2_bright, _, _ = get_pred_color(preds[1], gfx=g)
            g.DrawText(canvas, f_main, 1, 29, c2_bright, preds[1])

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
        gps_on = use_gps
        corridor_list = []
        for b in corridor_buses:
            snap = dict(b)
            if demo_mode is None:
                uid = snap.get("uid")
                cached = bus_cache.get(uid)
                prev_y = cached.get("max_y") if cached is not None else snap.get("max_y")
                eff_y = _clamp_monotonic_corridor_y(snap, _compute_corridor_raw_y(snap, now_ts, use_gps_pos=gps_on), prev_y)
                if cached is not None:
                    cached["max_y"] = eff_y
                snap["max_y"] = eff_y
            corridor_list.append(snap)
        has_error = fetch_error
        fetch_done = first_fetch_done
        mode = display_mode
        past_eta = show_past_eta
        txt_pct = text_brightness
        ldr_pct = leader_brightness
        corr_pct = corridor_brightness
        colors_snap = dict(color_config)
        thr_snap = dict(threshold_config)
        dot_eff_snap = dict(dot_effects)
        lead_eff_snap = dict(leader_effects)
        sim_hm = demo_clock_hm if demo_mode is not None else None

    display_now = _get_demo_now(sim_hm) if sim_hm is not None else now
    if mode == "corridor":
        draw_corridor_tracker(
            canvas,
            display_now,
            corridor_list,
            has_error,
            fetch_done,
            include_past_eta=past_eta,
            text_pct=txt_pct,
            leader_pct=ldr_pct,
            corridor_pct=corr_pct,
            use_gps_pos=gps_on,
            colors=colors_snap,
            thresholds=thr_snap,
            dot_eff_map=dot_eff_snap,
            leader_eff_map=lead_eff_snap,
        )
    else:
        draw_classic_tracker(canvas, display_now, preds, has_error, fetch_done, colors=colors_snap)

_mirror_lock = threading.Lock()
_mirror_ctx = None  # Lazy (FrameCanvas, graphics, font_lg, font_sm) for Web UI & ESP32 mirror
_stream_slots = threading.BoundedSemaphore(4)
_stream_cond = threading.Condition()
_stream_gen = 0

def _notify_mirror_streams():
    """Wake any sleeping /api/stream.bin clients immediately on settings/state change."""
    global _stream_gen
    with _stream_cond:
        _stream_gen += 1
        _stream_cond.notify_all()

def _get_mirror_ctx():
    global _mirror_ctx
    if _mirror_ctx is not None:
        return _mirror_ctx
    from led_emulator import FrameCanvas as _MirrorCanvas, graphics as _mirror_gfx
    f_lg = _mirror_gfx.Font()
    f_lg.LoadFont(_resolve_font_path())
    f_sm = _mirror_gfx.Font()
    f_sm.LoadFont(_resolve_small_font_path())
    _mirror_ctx = (_MirrorCanvas(32, 32), _mirror_gfx, f_lg, f_sm)
    return _mirror_ctx

def _pack_binary_frame(active, has_anim, amoled_bright, panel_bright, raw_bytes):
    """Pack an 8-byte header + optional 3072-byte RGB888 payload for ESP32 /api/frame.bin & /api/stream.bin.

    Header layout (big-endian):
      [0..1] 'CT' magic (0x43, 0x54)
      [2]    version (1)
      [3]    flags: bit0 = active_hours, bit1 = has_animation
      [4]    amoled_brightness (5..100)
      [5]    panel_brightness  (5..100)
      [6..7] uint16 payload_len (0 when sleeping, 3072 = 32*32*3 RGB888 when awake)
    """
    flags = (0x01 if active else 0) | (0x02 if has_anim else 0)
    payload = raw_bytes if active else b""
    hdr = struct.pack(
        ">2sBBBBH",
        b"CT",
        1,
        flags,
        max(5, min(100, int(amoled_bright))),
        max(5, min(100, int(panel_bright))),
        len(payload),
    )
    return hdr + payload

def _render_mirror_frame_raw():
    """Render current 32x32 frame into raw RGB888 bytes and metadata for Web UI & ESP32 mirror."""
    now = datetime.now()
    with state_lock:
        active = is_active_hours(now_dt=now)
        p_bright = int(panel_brightness)
        a_bright = int(amoled_brightness)
        preds = list(predictions)
        now_ts = now.timestamp()
        gps_on = use_gps
        corridor_list = []
        if active:
            for b in corridor_buses:
                snap = dict(b)
                if demo_mode is None:
                    uid = snap.get("uid")
                    cached = bus_cache.get(uid)
                    prev_y = cached.get("max_y") if cached is not None else snap.get("max_y")
                    snap["max_y"] = _clamp_monotonic_corridor_y(
                        snap, _compute_corridor_raw_y(snap, now_ts, use_gps_pos=gps_on), prev_y
                    )
                corridor_list.append(snap)
        has_error = fetch_error
        fetch_done = first_fetch_done
        mode = display_mode
        past_eta = show_past_eta
        txt_pct = text_brightness
        ldr_pct = leader_brightness
        corr_pct = corridor_brightness
        colors_snap = dict(color_config)
        thr_snap = dict(threshold_config)
        dot_eff_snap = dict(dot_effects)
        lead_eff_snap = dict(leader_effects)
        sim_hm = demo_clock_hm if demo_mode is not None else None

    has_anim = active and mode == "corridor" and (
        any(v != "solid" for v in dot_eff_snap.values())
        or any(v != "solid" for v in lead_eff_snap.values())
    )
    if not active:
        return False, False, a_bright, p_bright, b""

    with _mirror_lock:
        m_canvas, m_gfx, m_lg, m_sm = _get_mirror_ctx()
        m_canvas.Clear()
        display_now = _get_demo_now(sim_hm) if sim_hm is not None else now
        if mode == "corridor":
            draw_corridor_tracker(
                m_canvas,
                display_now,
                corridor_list,
                has_error,
                fetch_done,
                include_past_eta=past_eta,
                text_pct=txt_pct,
                leader_pct=ldr_pct,
                corridor_pct=corr_pct,
                use_gps_pos=gps_on,
                gfx=m_gfx,
                f_sm_arg=m_sm,
                colors=colors_snap,
                thresholds=thr_snap,
                dot_eff_map=dot_eff_snap,
                leader_eff_map=lead_eff_snap,
            )
        else:
            draw_classic_tracker(
                m_canvas,
                display_now,
                preds,
                has_error,
                fetch_done,
                gfx=m_gfx,
                f_lg=m_lg,
                colors=colors_snap,
            )

        raw = bytearray(32 * 32 * 3)
        idx = 0
        for r, g, b in m_canvas._pixels:
            raw[idx] = r
            raw[idx + 1] = g
            raw[idx + 2] = b
            idx += 3

    return True, has_anim, a_bright, p_bright, bytes(raw)

def _render_web_frame():
    """Render current 32x32 LED matrix frame on demand into base64 RGB for the Web UI."""
    active, _, a_bright, p_bright, raw = _render_mirror_frame_raw()
    if not active:
        raw = bytes(32 * 32 * 3)
    return {
        "w": 32,
        "h": 32,
        "brightness": p_bright,
        "amoled_brightness": a_bright,
        "active_hours": active,
        "rgb_b64": base64.b64encode(raw).decode("ascii"),
    }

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
        gps_tag = "+GPS" if (display_mode == "corridor" and use_gps) else ""
        set_window_subtitle(f"[{view_tag}{past_tag}{gps_tag}] {mode_label}  [V View | B PastETA | G GPS | 1-6 Presets | A Auto | L Live | P API | S Sleep | Q Quit]")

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
    """Keyboard handler for switching views, preview presets, brightness, and sleep in the local window."""
    key = ch.lower()

    try:
        if key == "v":
            with state_lock:
                next_view = "classic" if display_mode == "corridor" else "corridor"
                label = _apply_settings_locked({"display_mode": next_view})
            _update_emulator_subtitle(label)
            return

        if key == "b":
            with state_lock:
                label = _apply_settings_locked({"show_past_eta": not show_past_eta})
            _update_emulator_subtitle(label)
            return

        if key == "g":
            with state_lock:
                label = _apply_settings_locked({"use_gps": not use_gps})
            _update_emulator_subtitle(label)
            return

        if key in ("-", "_"):
            with state_lock:
                label = _apply_settings_locked({"brightness": panel_brightness - 5})
                cur_b = panel_brightness
            _update_emulator_subtitle(f"{label} ({cur_b}%)")
            return

        if key in ("=", "+"):
            with state_lock:
                label = _apply_settings_locked({"brightness": panel_brightness + 5})
                cur_b = panel_brightness
            _update_emulator_subtitle(f"{label} ({cur_b}%)")
            return

        if key in DEMO_PRESETS:
            with state_lock:
                label, _ = _apply_action_locked("preset", {"preset": key})
            _update_emulator_subtitle(label)
        elif key == "6":
            with state_lock:
                label, _ = _apply_action_locked("diag_cycle")
            _update_emulator_subtitle(label)
        elif key == "a":
            with state_lock:
                label, need_step = _apply_action_locked("auto")
            if need_step:
                _step_auto_demo()
            _update_emulator_subtitle(label)
        elif key == "s":
            with state_lock:
                label, need_step = _apply_action_locked("toggle_sleep")
            if need_step:
                _step_auto_demo()
            _update_emulator_subtitle(label)
        elif key == "l":
            with state_lock:
                label, _ = _apply_action_locked("live")
            _update_emulator_subtitle(label)
        elif key == "p":
            if not (CTA_GTFS_API_KEY and CTA_API_KEY and ROUTE and STOP_ID):
                print("Both CTA_GTFS_API_KEY and CTA_API_KEY are needed in .env to hot-swap providers.")
                return
            with state_lock:
                next_name = "bustime" if (active_provider and active_provider.name == "gtfs") else "gtfs"
                _apply_settings_locked({"provider": next_name})
                label, _ = _apply_action_locked("live")
            _update_emulator_subtitle(label)
    except ValueError as e:
        print(e)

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
        default=None,
        help="Transit API provider: 'gtfs' (TripUpdates.pb), 'bustime' (legacy v2), or 'auto'",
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
        default=None,
        help="Display layout: 'corridor' (Western Ave Berteau->Lane Tech map) or 'classic' (runner)",
    )
    parser.add_argument(
        "--brightness",
        type=int,
        default=None,
        help="LED matrix panel PWM brightness 5-100 (default: 45 or saved config)",
    )
    parser.add_argument(
        "--amoled-brightness",
        type=int,
        default=None,
        help="ESP32 AMOLED mirror brightness 5-100 (default: 65 or saved config)",
    )
    parser.add_argument(
        "--text-brightness",
        type=int,
        default=None,
        help="Corridor 3x5 text brightness 30-100 relative to panel brightness (default: 75 or saved config)",
    )
    parser.add_argument(
        "--leader-brightness",
        type=int,
        default=None,
        help="Corridor lead line brightness 10-100 relative to panel brightness (default: 35 or saved config)",
    )
    parser.add_argument(
        "--corridor-brightness",
        type=int,
        default=None,
        help="Western Ave corridor spine brightness 0-100 relative to panel brightness (default: 25 or saved config)",
    )
    parser.add_argument(
        "--show-past-eta",
        dest="show_past_eta",
        action="store_true",
        default=None,
        help="In corridor view, show Lane Tech ETA text after a bus passes Berteau (default)",
    )
    parser.add_argument(
        "--hide-past-eta",
        dest="show_past_eta",
        action="store_false",
        help="In corridor view, hide ETA text after a bus passes Berteau (show blue dot only)",
    )
    parser.add_argument(
        "--use-gps",
        dest="use_gps",
        action="store_true",
        default=None,
        help="Scale Western Ave bus positions from live vehicle GPS coordinates (Lawrence -> Berteau -> Addison)",
    )
    parser.add_argument(
        "--no-gps",
        dest="use_gps",
        action="store_false",
        help="Scale Western Ave bus positions from arrival ETA instead of GPS",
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
    global font, small_font, always_active, demo_mode, demo_label, fetch_error, first_fetch_done
    global active_provider, display_mode, show_past_eta, use_gps, bus_dot_effect, dot_effects, leader_effects, color_config, threshold_config, panel_brightness, amoled_brightness, text_brightness, leader_brightness, corridor_brightness

    args = _parse_args()

    # Load saved user settings (~/.config/cta-tracker/cta-tracker.json) before applying explicit CLI flags
    user_cfg, cfg_exists = load_user_config()
    if cfg_exists:
        if "brightness" in user_cfg:
            panel_brightness = user_cfg["brightness"]
        if "amoled_brightness" in user_cfg:
            amoled_brightness = user_cfg["amoled_brightness"]
        if "text_brightness" in user_cfg:
            text_brightness = user_cfg["text_brightness"]
        if "leader_brightness" in user_cfg:
            leader_brightness = user_cfg["leader_brightness"]
        if "corridor_brightness" in user_cfg:
            corridor_brightness = user_cfg["corridor_brightness"]
        if "display_mode" in user_cfg:
            display_mode = user_cfg["display_mode"]
        if "show_past_eta" in user_cfg:
            show_past_eta = user_cfg["show_past_eta"]
        if "use_gps" in user_cfg:
            use_gps = user_cfg["use_gps"]
        if "dot_effects" in user_cfg:
            dot_effects = dict(user_cfg["dot_effects"])
        elif "bus_dot_effect" in user_cfg:
            dot_effects = {z: user_cfg["bus_dot_effect"] for z in EFFECT_ZONES}
        if "leader_effects" in user_cfg:
            leader_effects = dict(user_cfg["leader_effects"])
        if "colors" in user_cfg:
            color_config = dict(user_cfg["colors"])
        if "thresholds" in user_cfg:
            threshold_config = dict(user_cfg["thresholds"])

    if args.view is not None:
        display_mode = args.view
    if args.show_past_eta is not None:
        show_past_eta = args.show_past_eta
    if args.use_gps is not None:
        use_gps = args.use_gps
    if args.brightness is not None:
        panel_brightness = max(5, min(100, args.brightness))
    if args.amoled_brightness is not None:
        amoled_brightness = max(5, min(100, args.amoled_brightness))
    if args.text_brightness is not None:
        text_brightness = max(30, min(100, args.text_brightness))
    if args.leader_brightness is not None:
        leader_brightness = max(10, min(100, args.leader_brightness))
    if args.corridor_brightness is not None:
        corridor_brightness = max(0, min(100, args.corridor_brightness))

    if args.compare_apis:
        _run_api_comparison(interval_sec=args.compare_watch)
        return

    env_prov = CTA_API_PROVIDER.lower() if CTA_API_PROVIDER.lower() in ("auto", "gtfs", "bustime") else "auto"
    saved_prov = user_cfg.get("provider") if cfg_exists else None
    if saved_prov in ("gtfs", "bustime") and saved_prov not in _available_providers():
        saved_prov = None
    selected_provider = args.provider or saved_prov or env_prov

    try:
        active_provider = create_provider(selected_provider, CTA_GTFS_API_KEY, CTA_API_KEY)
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
            demo_label = "Auto Demo"
            _step_auto_demo()
            _update_emulator_subtitle("Demo: Auto Countdown")
            if not has_credentials and not args.demo:
                print("No .env credentials found — starting emulator in Demo mode.")
        else:
            _update_emulator_subtitle(f"Live ({active_provider.name.upper()}) Stop {STOP_ID}")

    # --- Matrix Hardware / Emulator Configuration ---
    options = RGBMatrixOptions()
    options.rows = 32
    options.cols = 32
    options.chain_length = 1
    options.parallel = 1
    options.hardware_mapping = 'adafruit-hat'
    options.gpio_slowdown = 4
    options.brightness = panel_brightness

    # On Pi hardware running as root, drop privileges to the real Pi user (not 'daemon')
    # so the web UI can persist settings to ~/.config/cta-tracker/cta-tracker.json.
    manual_drop_ugid = None
    if not EMULATOR_MODE and hasattr(os, "geteuid") and os.geteuid() == 0:
        target_user, target_group, target_uid, target_gid, _ = _resolve_runtime_user()
        if target_user and target_uid and target_uid != 0:
            if hasattr(options, "drop_priv_user") and hasattr(options, "drop_priv_group"):
                options.drop_priv_user = target_user
                if target_group:
                    options.drop_priv_group = target_group
            elif hasattr(options, "drop_privileges"):
                options.drop_privileges = False
                manual_drop_ugid = (target_uid, target_gid)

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

    if manual_drop_ugid is not None:
        uid, gid = manual_drop_ugid
        try:
            if gid is not None:
                os.setgid(gid)
            os.setuid(uid)
        except OSError as e:
            print(f"Warning: could not drop privileges to uid={uid}: {e}")

    # Start background threads AFTER matrix init / privilege drop so HTTP server runs unprivileged
    if not (args.screenshot and demo_mode is not None):
        http_thread = threading.Thread(target=run_http_server, daemon=True)
        http_thread.start()

        poll_thread = threading.Thread(target=fetch_cta_data, daemon=True)
        poll_thread.start()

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

    http_port = int(os.environ.get("HTTP_PORT", 8080))
    prov_tag = active_provider.name.upper() if active_provider else "NONE"
    log_event(
        "INFO",
        f"Started ({'emulator' if EMULATOR_MODE else 'hardware'}, view={display_mode}, "
        f"pos={'GPS' if use_gps else 'ETA'}, provider={prov_tag}, bright={panel_brightness}%/{text_brightness}%)",
    )
    if EMULATOR_MODE:
        mode_desc = "Demo mode" if demo_mode else f"CTA Stop {STOP_ID} (Route {ROUTE}, API: {prov_tag})"
        print(f"LED Matrix Emulator active ({width}x{height}, view={display_mode}, brightness={panel_brightness}%, text={text_brightness}%) — {mode_desc}.")
        print(f"Web Control UI: http://localhost:{http_port}/  (config: {get_config_path()})")
        print("Window controls: [V] View | [B] Past-Berteau ETA | [G] GPS | [-/+] Brightness | [1-5] Presets | [6] Diag | [A] Auto | [L] Live | [P] API | [S] Sleep | [Q/Esc] Quit")
    else:
        print(f"Matrix active ({width}x{height}, view={display_mode}, brightness={panel_brightness}%, text={text_brightness}%). Tracking CTA Stop {STOP_ID} via {prov_tag} API.")
        print(f"Web Control UI: http://0.0.0.0:{http_port}/  (config: {get_config_path()})")

    try:
        while True:
            with state_lock:
                target_bright = panel_brightness
                in_auto = (demo_mode == "auto")
            if matrix.brightness != target_bright:
                matrix.brightness = target_bright
            if in_auto:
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