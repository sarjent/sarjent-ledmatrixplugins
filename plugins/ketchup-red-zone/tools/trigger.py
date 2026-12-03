"""
Manual red zone trigger for the Ketchup device. No live game needed.

Sends the same commands the plugin sends on each event, so you can test the Pi-to-device
path and the matrix banner without waiting for the Steelers.

Examples:
    python tools/trigger.py enter --device 192.168.1.153      # pour (lights and servo)
    python tools/trigger.py exit  --device 192.168.1.153      # reset (lights off, back to rest)
    python tools/trigger.py enter --dry-run                   # print the URL only
    python tools/trigger.py status --device 192.168.1.153     # read /status
"""

import argparse
import json
import sys
import urllib.error
import urllib.request

COMMANDS = {
    "enter": "/pour",   # redzone_enter
    "exit": "/reset",   # redzone_exit
    "end": "/reset",    # game_end
}


def post(url: str) -> int:
    req = urllib.request.Request(url, data=b"", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            print(resp.read().decode() or "(empty body)")
            return resp.status
    except urllib.error.HTTPError as e:
        print(f"HTTP {e.code}: {e.read().decode()}")
        return e.code
    except Exception as e:
        print(f"Request failed: {e}")
        return 1


def get(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            print(json.dumps(json.loads(resp.read()), indent=2))
            return resp.status
    except Exception as e:
        print(f"Request failed: {e}")
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["enter", "exit", "end", "status"])
    parser.add_argument("--device", default="ketchup-device.local", help="device host or IP (default: ketchup-device.local)")
    parser.add_argument("--port", type=int, default=80)
    parser.add_argument("--dry-run", action="store_true", help="print the URL and send nothing")
    args = parser.parse_args()

    base = f"http://{args.device}:{args.port}"
    if args.action == "status":
        url = f"{base}/status"
        if args.dry_run:
            print(f"GET {url}")
            return 0
        return 0 if get(url) == 200 else 1

    url = base + COMMANDS[args.action]
    if args.dry_run:
        print(f"POST {url}")
        return 0
    print(f"POST {url}")
    return 0 if post(url) == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
