"""Build script for packaging ConnorsClippings.exe via PyInstaller."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

CLIENT_DIR = Path(__file__).resolve().parent
DEFAULTS_PATH = CLIENT_DIR / "defaults.json"
SPEC_PATH = CLIENT_DIR / "connors_clippings.spec"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build single-file ConnorsClippings.exe (optionally baking defaults.json)."
    )
    parser.add_argument("--relay-url", help="Pre-bake relay_ws_url into defaults.json")
    parser.add_argument("--apps-script-url", help="Pre-bake apps_script_url into defaults.json")
    parser.add_argument("--room-secret", help="Pre-bake room_secret into defaults.json")
    parser.add_argument("--upload-secret", help="Pre-bake upload_secret into defaults.json")
    args = parser.parse_args()

    original_text = DEFAULTS_PATH.read_text(encoding="utf-8")
    data = json.loads(original_text)
    modified = False

    if args.relay_url is not None:
        data["relay_ws_url"] = args.relay_url.strip()
        modified = True
    if args.apps_script_url is not None:
        data["apps_script_url"] = args.apps_script_url.strip()
        modified = True
    if args.room_secret is not None:
        data["room_secret"] = args.room_secret
        modified = True
    if args.upload_secret is not None:
        data["upload_secret"] = args.upload_secret
        modified = True

    if modified:
        DEFAULTS_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        print(f"Updated {DEFAULTS_PATH} with pre-baked build defaults.")

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        str(SPEC_PATH),
    ]
    print("Running:", " ".join(cmd))
    res = subprocess.run(cmd, cwd=str(CLIENT_DIR))
    if res.returncode == 0:
        print(f"Build complete: {CLIENT_DIR / 'dist' / 'ConnorsClippings.exe'}")
    return res.returncode


if __name__ == "__main__":
    raise SystemExit(main())
