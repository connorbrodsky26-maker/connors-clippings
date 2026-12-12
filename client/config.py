"""Configuration loader and persistence for Connor's Clippings desktop client."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Optional

PREBAKED_NON_EMPTY_KEYS = frozenset(
    {"relay_ws_url", "apps_script_url", "room_secret", "upload_secret"}
)


def resource_path(relative: str) -> Path:
    """Resolve a bundled resource path in dev mode or PyInstaller one-file mode."""
    base = getattr(sys, "_MEIPASS", None)
    root = Path(base) if base else Path(__file__).resolve().parent
    return root / relative


def default_user_config_path() -> Path:
    """Return %APPDATA%/ConnorsClippings/config.json on Windows (or home fallback)."""
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home()
    return base / "ConnorsClippings" / "config.json"


@dataclass
class AppConfig:
    relay_ws_url: str = "wss://your-relay.onrender.com/ws"
    apps_script_url: str = "https://script.google.com/macros/s/YOUR_DEPLOYMENT_ID/exec"
    room_secret: str = ""
    upload_secret: str = ""
    player_name: str = ""
    obs_host: str = "127.0.0.1"
    obs_port: int = 4455
    obs_password: str = ""
    obs_scene_name: str = "ConnorsClippings"
    capture_mode: str = "game_capture"
    mic_rnnoise: bool = True
    auto_lock_game: bool = True
    extra_game_exes: str = ""
    auto_launch_obs: bool = False
    keep_local_copy: bool = False
    chime_enabled: bool = True
    minimize_to_tray: bool = True
    hotkey: str = "F9"
    buffer_seconds: int = 30

    @property
    def effective_upload_secret(self) -> str:
        """Use explicit upload_secret if set, otherwise fall back to room_secret."""
        return self.upload_secret or self.room_secret

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _coerce_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        lowered = val.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    if isinstance(val, (int, float)):
        return bool(val)
    return default


def _coerce_int(val: Any, default: int) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _coerce_config(raw: dict[str, Any]) -> AppConfig:
    defaults = AppConfig()
    valid_capture = {"game_capture", "window_capture"}
    capture_mode = str(raw.get("capture_mode", defaults.capture_mode)).strip()
    if capture_mode not in valid_capture:
        capture_mode = defaults.capture_mode

    hotkey = str(raw.get("hotkey", defaults.hotkey)).strip().upper() or defaults.hotkey
    obs_port = _coerce_int(raw.get("obs_port"), defaults.obs_port)
    if obs_port <= 0 or obs_port > 65535:
        obs_port = defaults.obs_port

    buffer_seconds = _coerce_int(raw.get("buffer_seconds"), defaults.buffer_seconds)
    if buffer_seconds <= 0:
        buffer_seconds = defaults.buffer_seconds

    return AppConfig(
        relay_ws_url=str(raw.get("relay_ws_url", defaults.relay_ws_url)).strip(),
        apps_script_url=str(raw.get("apps_script_url", defaults.apps_script_url)).strip(),
        room_secret=str(raw.get("room_secret", defaults.room_secret)),
        upload_secret=str(raw.get("upload_secret", defaults.upload_secret)),
        player_name=str(raw.get("player_name", defaults.player_name)).strip(),
        obs_host=str(raw.get("obs_host", defaults.obs_host)).strip() or defaults.obs_host,
        obs_port=obs_port,
        obs_password=str(raw.get("obs_password", defaults.obs_password)),
        obs_scene_name=str(raw.get("obs_scene_name", defaults.obs_scene_name)).strip()
        or defaults.obs_scene_name,
        capture_mode=capture_mode,
        mic_rnnoise=_coerce_bool(raw.get("mic_rnnoise"), defaults.mic_rnnoise),
        auto_lock_game=_coerce_bool(raw.get("auto_lock_game"), defaults.auto_lock_game),
        extra_game_exes=str(raw.get("extra_game_exes", defaults.extra_game_exes)).strip(),
        auto_launch_obs=_coerce_bool(raw.get("auto_launch_obs"), defaults.auto_launch_obs),
        keep_local_copy=_coerce_bool(raw.get("keep_local_copy"), defaults.keep_local_copy),
        chime_enabled=_coerce_bool(raw.get("chime_enabled"), defaults.chime_enabled),
        minimize_to_tray=_coerce_bool(raw.get("minimize_to_tray"), defaults.minimize_to_tray),
        hotkey=hotkey,
        buffer_seconds=buffer_seconds,
    )


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_config(
    defaults_path: Optional[Path] = None,
    user_config_path: Optional[Path] = None,
) -> AppConfig:
    """Load baked-in defaults.json and merge with user overrides."""
    d_path = defaults_path or resource_path("defaults.json")
    u_path = user_config_path or default_user_config_path()

    merged: dict[str, Any] = asdict(AppConfig())
    baked = _read_json_dict(d_path)
    valid_keys = {f.name for f in fields(AppConfig)}

    for key, val in baked.items():
        if key in valid_keys and val is not None:
            merged[key] = val

    user = _read_json_dict(u_path)
    for key, val in user.items():
        if key not in valid_keys or val is None:
            continue
        # Preserve baked-in infrastructure values if user override has an empty string
        if key in PREBAKED_NON_EMPTY_KEYS and isinstance(val, str) and not val.strip():
            continue
        merged[key] = val

    return _coerce_config(merged)


def save_config(
    cfg: AppConfig,
    user_config_path: Optional[Path] = None,
) -> Path:
    """Persist user overrides to %APPDATA%/ConnorsClippings/config.json."""
    u_path = user_config_path or default_user_config_path()
    u_path.parent.mkdir(parents=True, exist_ok=True)
    u_path.write_text(json.dumps(cfg.to_dict(), indent=2), encoding="utf-8")
    return u_path


def reset_user_config(
    defaults_path: Optional[Path] = None,
    user_config_path: Optional[Path] = None,
) -> AppConfig:
    """Delete user config.json (if present) and reload clean values from defaults.json."""
    u_path = user_config_path or default_user_config_path()
    try:
        u_path.unlink(missing_ok=True)
    except OSError:
        pass
    return load_config(defaults_path=defaults_path, user_config_path=u_path)
