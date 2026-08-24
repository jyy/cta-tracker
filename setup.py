#!/usr/bin/env python3
import requests
import sys
import os

API_URL_BASE = "http://www.ctabustracker.com/bustime/api/v2"

def main():
    print("=== CTA LED Matrix Setup ===")
    
    # 1. API Key
    api_key = input("Enter your CTA Bus Tracker API Key: ").strip()
    if not api_key:
        print("API Key is required.")
        sys.exit(1)
        
    # Verify API key quickly
    try:
        res = requests.get(f"{API_URL_BASE}/gettime?key={api_key}&format=json", timeout=5).json()
        if "error" in res.get("bustime-response", {}):
            print(f"Error validating API Key: {res['bustime-response']['error'][0]['msg']}")
            sys.exit(1)
    except Exception as e:
        print(f"Failed to connect to CTA API: {e}")
        sys.exit(1)
        
    # 2. Route
    route = input("Enter the bus route number (e.g., 49): ").strip()
    
    # Fetch Directions
    print(f"Fetching directions for route {route}...")
    try:
        res = requests.get(f"{API_URL_BASE}/getdirections?key={api_key}&rt={route}&format=json").json()
        if "error" in res.get("bustime-response", {}):
             print(f"Error: {res['bustime-response']['error'][0]['msg']}")
             sys.exit(1)
             
        directions = [d['dir'] for d in res['bustime-response']['directions']]
    except Exception as e:
        print(f"Failed to fetch directions: {e}")
        sys.exit(1)
        
    print("\nAvailable directions:")
    for i, d in enumerate(directions):
        print(f"  {i+1}) {d}")
        
    dir_idx = int(input("Select direction (number): ").strip()) - 1
    selected_dir = directions[dir_idx]
    
    # 3. Stop
    print(f"\nFetching stops for {route} {selected_dir}...")
    try:
        res = requests.get(f"{API_URL_BASE}/getstops?key={api_key}&rt={route}&dir={selected_dir}&format=json").json()
        stops = res['bustime-response'].get('stops', [])
    except Exception as e:
        print(f"Failed to fetch stops: {e}")
        sys.exit(1)
        
    search_term = input("\nEnter a cross street or stop name to search (e.g., Berteau): ").strip().lower()
    
    matches = [s for s in stops if search_term in s['stpnm'].lower()]
    
    if not matches:
        print("No stops found matching that term. Please try again.")
        sys.exit(1)
        
    if len(matches) == 1:
        selected_stop = matches[0]
        print(f"Found match: {selected_stop['stpnm']} (ID: {selected_stop['stpid']})")
    else:
        print("\nMultiple matches found:")
        for i, s in enumerate(matches):
            print(f"  {i+1}) {s['stpnm']} (ID: {s['stpid']})")
        stop_idx = int(input("Select your stop (number): ").strip()) - 1
        selected_stop = matches[stop_idx]
        
    # 4. Save to .env
    env_path = os.path.join(os.path.dirname(__file__), '.env')
    print(f"\nWriting configuration to {env_path}...")
    with open(env_path, "w") as f:
        f.write(f"CTA_API_KEY={api_key}\n")
        f.write(f"CTA_ROUTE={route}\n")
        f.write(f"CTA_STOP_ID={selected_stop['stpid']}\n")
        
    print("\nSetup complete! You can now run the tracker.")

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nSetup cancelled.")
        sys.exit(1)