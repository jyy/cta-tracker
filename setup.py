#!/usr/bin/env python3
import csv
import io
import json
import os
import struct
import sys
import urllib.error
import urllib.parse
import urllib.request
import zlib

BUSTIME_URL_BASE = "http://www.ctabustracker.com/bustime/api/v2"
GTFS_ALERTS_URL = "https://transitdata.transitchicago.com/GtfsRealtime/ServiceAlerts.pb"
GTFS_SCHEDULE_ZIP_URL = "https://www.transitchicago.com/downloads/sch_data/google_transit.zip"


def _http_get_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": "cta-tracker/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _validate_gtfs_key(gtfs_key):
    url = f"{GTFS_ALERTS_URL}?key={urllib.parse.quote(gtfs_key)}"
    req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip", "User-Agent": "cta-tracker/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Unexpected HTTP status {resp.status}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"CTA GTFS API key rejected (HTTP {e.code})") from e


def _validate_bustime_key(bt_key):
    res = _http_get_json(f"{BUSTIME_URL_BASE}/gettime?key={urllib.parse.quote(bt_key)}&format=json", timeout=8)
    if "error" in res.get("bustime-response", {}):
        raise RuntimeError(res["bustime-response"]["error"][0]["msg"])


def _fetch_gtfs_zip_files(filenames):
    """Fetch specific CSV files from CTA's static google_transit.zip using HTTP Range requests."""
    head_req = urllib.request.Request(GTFS_SCHEDULE_ZIP_URL, method="HEAD", headers={"User-Agent": "cta-tracker/1.0"})
    with urllib.request.urlopen(head_req, timeout=15) as r:
        total_size = int(r.headers["Content-Length"])

    def fetch_range(start, end):
        req = urllib.request.Request(
            GTFS_SCHEDULE_ZIP_URL,
            headers={"Range": f"bytes={start}-{end}", "User-Agent": "cta-tracker/1.0"},
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read()

    tail = fetch_range(max(0, total_size - 65536), total_size - 1)
    eocd_pos = tail.rfind(b"PK\x05\x06")
    if eocd_pos < 0:
        raise RuntimeError("Could not locate ZIP central directory in GTFS schedule archive")

    _, _, _, _, total_entries, cd_size, cd_offset, _ = struct.unpack("<4sHHHHIIH", tail[eocd_pos : eocd_pos + 22])
    cd = fetch_range(cd_offset, cd_offset + cd_size - 1)

    pos = 0
    entries = {}
    for _ in range(total_entries):
        (
            _, _, _, _, comp_method, _, _, _, comp_size, _, fn_len, ex_len, cm_len, _, _, _, lfh_off
        ) = struct.unpack("<4sHHHHHHIIIHHHHHII", cd[pos : pos + 46])
        fname = cd[pos + 46 : pos + 46 + fn_len].decode("utf-8")
        entries[fname] = (comp_method, comp_size, lfh_off)
        pos += 46 + fn_len + ex_len + cm_len

    extracted = {}
    for target in filenames:
        if target not in entries:
            raise RuntimeError(f"{target} not found in CTA GTFS schedule archive")
        comp_method, comp_size, lfh_off = entries[target]
        chunk = fetch_range(lfh_off, lfh_off + 30 + 256 + comp_size)
        _, _, _, _, _, _, _, _, _, fnl, exl = struct.unpack("<4sHHHHHIIIHH", chunk[:30])
        comp_data = chunk[30 + fnl + exl : 30 + fnl + exl + comp_size]
        raw = zlib.decompressobj(-zlib.MAX_WBITS).decompress(comp_data) if comp_method == 8 else comp_data
        extracted[target] = raw.decode("utf-8-sig", errors="replace")
    return extracted


def _select_stop_via_bustime(api_key, route):
    print(f"Fetching directions for route {route}...")
    res = _http_get_json(
        f"{BUSTIME_URL_BASE}/getdirections?key={urllib.parse.quote(api_key)}&rt={urllib.parse.quote(route)}&format=json"
    )
    if "error" in res.get("bustime-response", {}):
        print(f"Error: {res['bustime-response']['error'][0]['msg']}")
        sys.exit(1)

    directions = [d["dir"] for d in res["bustime-response"]["directions"]]
    print("\nAvailable directions:")
    for i, d in enumerate(directions):
        print(f"  {i + 1}) {d}")

    dir_idx = int(input("Select direction (number): ").strip()) - 1
    selected_dir = directions[dir_idx]

    print(f"\nFetching stops for {route} {selected_dir}...")
    res = _http_get_json(
        f"{BUSTIME_URL_BASE}/getstops?key={urllib.parse.quote(api_key)}"
        f"&rt={urllib.parse.quote(route)}&dir={urllib.parse.quote(selected_dir)}&format=json"
    )
    stops = res["bustime-response"].get("stops", [])
    return [{"stpid": s["stpid"], "stpnm": s["stpnm"]} for s in stops]


def _select_stop_via_gtfs(route):
    print("Downloading CTA GTFS route & stop index (~255 KB)...")
    files = _fetch_gtfs_zip_files(["routes.txt", "stops.txt"])

    routes = {
        row["route_id"].strip().upper(): row
        for row in csv.DictReader(io.StringIO(files["routes.txt"]))
    }
    if route.upper() not in routes:
        print(f"Error: Route '{route}' not found in CTA GTFS schedule.")
        sys.exit(1)

    r_info = routes[route.upper()]
    print(f"Found route {r_info['route_id']}: {r_info.get('route_long_name', '')}")

    directions = ["Northbound", "Southbound", "Eastbound", "Westbound", "Any / Rail"]
    print("\nSelect stop direction filter:")
    for i, d in enumerate(directions):
        print(f"  {i + 1}) {d}")
    dir_idx = int(input("Select direction (number): ").strip()) - 1
    dir_filter = "" if dir_idx == 4 else directions[dir_idx].lower()

    stops = []
    for row in csv.DictReader(io.StringIO(files["stops.txt"])):
        desc = (row.get("stop_desc") or "").lower()
        if dir_filter and dir_filter not in desc:
            continue
        label = row["stop_name"]
        if row.get("stop_desc"):
            label = f"{row['stop_name']} ({row['stop_desc']})"
        stops.append({"stpid": row["stop_id"].strip(), "stpnm": label})
    return stops


def _load_existing_env(env_path):
    existing = {}
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                if "=" in line and not line.strip().startswith("#"):
                    k, v = line.strip().split("=", 1)
                    existing[k.strip()] = v.strip()
    return existing


def main():
    print("=== CTA LED Matrix Setup ===")
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    existing = _load_existing_env(env_path)

    default_gtfs = existing.get("CTA_GTFS_API_KEY", "")
    default_bt = existing.get("CTA_API_KEY", "")

    gtfs_prompt = "Enter your CTA GTFS Realtime API Key"
    if default_gtfs:
        gtfs_prompt += " [press Enter to keep existing]"
    gtfs_key = input(f"{gtfs_prompt}: ").strip() or default_gtfs

    bt_prompt = "Enter your Legacy CTA Bus Tracker API Key (optional)"
    if default_bt:
        bt_prompt += " [press Enter to keep existing]"
    bt_key = input(f"{bt_prompt}: ").strip() or default_bt

    if not gtfs_key and not bt_key:
        print("At least one API key (CTA_GTFS_API_KEY or CTA_API_KEY) is required.")
        sys.exit(1)

    if gtfs_key:
        try:
            print("Validating CTA GTFS Realtime API Key...")
            _validate_gtfs_key(gtfs_key)
        except Exception as e:
            print(f"Error validating CTA_GTFS_API_KEY: {e}")
            sys.exit(1)

    if bt_key:
        try:
            print("Validating Legacy CTA Bus Tracker API Key...")
            _validate_bustime_key(bt_key)
        except Exception as e:
            print(f"Error validating CTA_API_KEY: {e}")
            sys.exit(1)

    default_route = existing.get("CTA_ROUTE", "")
    rt_prompt = f"Enter the bus route number (e.g., 49){f' [{default_route}]' if default_route else ''}: "
    route = input(rt_prompt).strip() or default_route
    if not route:
        print("Route is required.")
        sys.exit(1)

    try:
        if bt_key:
            stops = _select_stop_via_bustime(bt_key, route)
        else:
            stops = _select_stop_via_gtfs(route)
    except Exception as e:
        print(f"Failed to fetch stops: {e}")
        sys.exit(1)

    search_term = input("\nEnter a cross street or stop name to search (e.g., Berteau): ").strip().lower()
    matches = [s for s in stops if search_term in s["stpnm"].lower()]

    if not matches:
        print("No stops found matching that term. Please try again.")
        sys.exit(1)

    if len(matches) == 1:
        selected_stop = matches[0]
        print(f"Found match: {selected_stop['stpnm']} (ID: {selected_stop['stpid']})")
    else:
        print("\nMultiple matches found:")
        for i, s in enumerate(matches):
            print(f"  {i + 1}) {s['stpnm']} (ID: {s['stpid']})")
        stop_idx = int(input("Select your stop (number): ").strip()) - 1
        selected_stop = matches[stop_idx]

    existing["CTA_ROUTE"] = route
    existing["CTA_STOP_ID"] = selected_stop["stpid"]
    if gtfs_key:
        existing["CTA_GTFS_API_KEY"] = gtfs_key
    if bt_key:
        existing["CTA_API_KEY"] = bt_key

    ordered_keys = ["CTA_GTFS_API_KEY", "CTA_API_KEY", "CTA_API_PROVIDER", "CTA_ROUTE", "CTA_STOP_ID"]
    lines = []
    for k in ordered_keys:
        if k in existing and existing[k]:
            lines.append(f"{k}={existing[k]}")
    for k, v in existing.items():
        if k not in ordered_keys and v:
            lines.append(f"{k}={v}")

    print(f"\nWriting configuration to {env_path}...")
    with open(env_path, "w") as f:
        f.write("\n".join(lines) + "\n")

    print("\nSetup complete! You can now run the tracker.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nSetup cancelled.")
        sys.exit(1)
