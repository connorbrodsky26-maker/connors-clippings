"""Safe, non-destructive 1-Click OBS Studio auto-configurator for Connor's Clippings."""

from __future__ import annotations

import configparser
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable, Optional

from config import reset_user_config
from obs_manager import OBSManager, SCENE_NAME

logger = logging.getLogger(__name__)

OBS_DOWNLOAD_URL = "https://obsproject.com/download"

KNOWN_ENCODERS = frozenset(
    {
        "obs_nvenc_h264_tex",
        "jim_nvenc",
        "ffmpeg_nvenc",
        "h264_texture_amf",
        "amd_amf_h264",
        "obs_qsv11_v2",
        "obs_qsv11",
        "obs_x264",
    }
)


def default_obs_appdata() -> Path:
    """Return %APPDATA%/obs-studio on Windows (or ~/.config/obs-studio fallback)."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "obs-studio"
    return Path.home() / ".config" / "obs-studio"


def default_clips_dir() -> Path:
    """Return ~/Videos/ConnorsClippings."""
    return Path.home() / "Videos" / "ConnorsClippings"


def connors_profile_exists(obs_appdata: Optional[Path] = None) -> bool:
    """Return True if the isolated ConnorsClippings OBS profile already exists."""
    root = obs_appdata or default_obs_appdata()
    return (root / "basic" / "profiles" / SCENE_NAME / "basic.ini").is_file()


def find_obs_executable() -> Optional[Path]:
    """Locate obs64.exe via standard paths, Windows Registry, and PATH."""
    candidates: list[Path] = [
        Path(r"C:\Program Files\obs-studio\bin\64bit\obs64.exe"),
        Path(r"C:\Program Files (x86)\obs-studio\bin\64bit\obs64.exe"),
    ]
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_key)
        if base:
            candidates.append(Path(base) / "obs-studio" / "bin" / "64bit" / "obs64.exe")

    if sys.platform == "win32":
        try:
            import winreg

            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(
                        winreg.HKEY_LOCAL_MACHINE,
                        r"SOFTWARE\OBS Studio",
                        0,
                        winreg.KEY_READ | view,
                    ) as key:
                        install_dir, _ = winreg.QueryValueEx(key, "")
                        if install_dir:
                            candidates.append(
                                Path(str(install_dir)) / "bin" / "64bit" / "obs64.exe"
                            )
                except OSError:
                    continue
        except ImportError:
            pass

    for path in candidates:
        if path.is_file():
            return path

    for exe_name in ("obs64.exe", "obs64"):
        which_path = shutil.which(exe_name)
        if which_path:
            resolved = Path(which_path)
            if resolved.is_file():
                return resolved

    return None


def install_obs_via_winget(
    *,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    popen_fn: Callable[..., Any] = subprocess.Popen,
    open_url_fn: Callable[[str], Any] = webbrowser.open,
) -> dict[str, Any]:
    """Install OBS Studio via winget in a visible console, or fall back to browser download."""
    winget = which_fn("winget")
    if winget:
        creation_flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        popen_fn(
            [
                winget,
                "install",
                "--id",
                "OBSProject.OBSStudio",
                "-e",
                "--source",
                "winget",
            ],
            creationflags=creation_flags,
        )
        return {
            "ok": True,
            "method": "winget",
            "message": "Launched winget installer in a console window. Click Re-Check once it finishes.",
        }

    open_url_fn(OBS_DOWNLOAD_URL)
    return {
        "ok": True,
        "method": "browser",
        "message": "winget not found — opened obsproject.com/download in your browser.",
    }


def _query_windows_gpu_names() -> list[str]:
    if sys.platform != "win32":
        return []
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-CimInstance Win32_VideoController).Name",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=flags,
        )
        if res.returncode == 0 and res.stdout:
            return [line.strip() for line in res.stdout.splitlines() if line.strip()]
    except Exception:
        pass
    return []


def _inspect_existing_profile_encoder(obs_appdata: Optional[Path]) -> Optional[str]:
    if obs_appdata is None:
        return None
    profiles_dir = obs_appdata / "basic" / "profiles"
    if not profiles_dir.is_dir():
        return None
    for ini_path in sorted(profiles_dir.glob("*/basic.ini")):
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform = str  # type: ignore[assignment]
        try:
            parser.read(ini_path, encoding="utf-8-sig")
        except (OSError, configparser.Error):
            continue
        for section, key in (("AdvOut", "RecEncoder"), ("SimpleOut", "RecEncoder")):
            val = parser.get(section, key, fallback="").strip()
            if val in KNOWN_ENCODERS:
                return val
    return None


def detect_obs_encoder(
    obs_appdata: Optional[Path] = None,
    *,
    gpu_query_fn: Optional[Callable[[], list[str]]] = None,
) -> str:
    """Detect GPU vendor and map to OBS 31-33 compatible H.264 encoder."""
    query = gpu_query_fn or _query_windows_gpu_names
    gpus = [name.lower() for name in query() if name]

    if any("nvidia" in g or "geforce" in g or "rtx" in g or "gtx" in g for g in gpus):
        return "obs_nvenc_h264_tex"
    if any("amd" in g or "radeon" in g for g in gpus):
        return "h264_texture_amf"
    if any("intel" in g or "arc" in g or "uhd" in g or "iris" in g for g in gpus):
        return "obs_qsv11_v2"

    existing = _inspect_existing_profile_encoder(obs_appdata)
    if existing:
        return existing

    return "obs_x264"


def configure_websocket_json(obs_appdata: Path) -> dict[str, Any]:
    """Safely configure obs-websocket/config.json with .bak backup and non-destructive merge."""
    ws_dir = obs_appdata / "plugin_config" / "obs-websocket"
    ws_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = ws_dir / "config.json"

    existing: dict[str, Any] = {}
    if cfg_path.is_file():
        bak_path = ws_dir / "config.json.bak"
        shutil.copy2(cfg_path, bak_path)
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            existing = {}

    if existing.get("server_enabled") is True:
        port = int(existing.get("server_port") or 4455)
        auth_required = bool(existing.get("auth_required", False))
        password = str(existing.get("server_password") or "") if auth_required else ""
        return {
            "config_path": str(cfg_path),
            "preserved": True,
            "server_enabled": True,
            "server_port": port,
            "auth_required": auth_required,
            "server_password": password,
        }

    updated = dict(existing)
    updated["server_enabled"] = True
    updated["server_port"] = 4455
    updated["auth_required"] = False
    cfg_path.write_text(json.dumps(updated, indent=4), encoding="utf-8")

    return {
        "config_path": str(cfg_path),
        "preserved": False,
        "server_enabled": True,
        "server_port": 4455,
        "auth_required": False,
        "server_password": "",
    }


def write_connors_profile(
    obs_appdata: Path,
    encoder: str,
    clips_dir: Path,
) -> Path:
    """Write ONLY profiles/ConnorsClippings/basic.ini without touching other profiles."""
    profile_dir = obs_appdata / "basic" / "profiles" / SCENE_NAME
    profile_dir.mkdir(parents=True, exist_ok=True)
    clips_dir.mkdir(parents=True, exist_ok=True)

    ini_path = profile_dir / "basic.ini"
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment]

    parser["General"] = {"Name": SCENE_NAME}
    parser["Output"] = {"Mode": "Advanced"}
    parser["AdvOut"] = {
        "RecType": "Standard",
        "RecFormat2": "fragmented_mp4",
        "RecTracks": "3",
        "RecRB": "true",
        "RecRBTime": "30",
        "RecRBSize": "512",
        "RecEncoder": encoder,
        "RecFilePath": clips_dir.as_posix(),
    }
    parser["Video"] = {
        "FPSCommon": "60",
        "FPSType": "0",
    }
    parser["Audio"] = {
        "ChannelSetup": "Stereo",
        "SampleRate": "48000",
    }

    with ini_path.open("w", encoding="utf-8") as fh:
        parser.write(fh, space_around_delimiters=False)
    return ini_path


def is_obs_running(
    *,
    run_fn: Callable[..., Any] = subprocess.run,
) -> bool:
    """Return True if obs64.exe is currently running on Windows."""
    if sys.platform != "win32":
        return False
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = run_fn(
            ["tasklist", "/FI", "IMAGENAME eq obs64.exe", "/NH"],
            capture_output=True,
            text=True,
            timeout=3,
            creationflags=flags,
        )
        return "obs64.exe" in (res.stdout or "").lower()
    except Exception:
        return False


def gracefully_close_obs(
    obs_manager: Optional[OBSManager] = None,
    *,
    is_running_fn: Callable[[], bool] = is_obs_running,
    run_fn: Callable[..., Any] = subprocess.run,
    sleep_fn: Callable[[float], Any] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    timeout_sec: float = 8.0,
) -> tuple[bool, Optional[str]]:
    """Gracefully close obs64.exe (NO /F) unless actively streaming/recording."""
    if not is_running_fn():
        return True, None

    if obs_manager is not None:
        active, mode = obs_manager.is_streaming_or_recording()
        if active:
            return (
                False,
                f"OBS is currently {mode or 'recording/streaming'}. "
                "Please stop it first before running 1-Click Auto-Setup.",
            )

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    run_fn(
        ["taskkill", "/IM", "obs64.exe"],
        capture_output=True,
        text=True,
        timeout=5,
        creationflags=flags,
    )

    deadline = clock_fn() + timeout_sec
    while clock_fn() < deadline:
        if not is_running_fn():
            return True, None
        sleep_fn(0.4)

    if not is_running_fn():
        return True, None

    return (
        False,
        "OBS did not close cleanly within 8 seconds. Please close OBS manually and retry.",
    )


def launch_obs(
    obs_exe: Path,
    *,
    minimized: bool = False,
    popen_fn: Callable[..., Any] = subprocess.Popen,
) -> Any:
    """Launch OBS into the isolated ConnorsClippings profile & scene collection."""
    exe_path = Path(obs_exe)
    cmd = [
        str(exe_path),
        "--profile",
        SCENE_NAME,
        "--collection",
        SCENE_NAME,
        "--startreplaybuffer",
    ]
    if minimized:
        cmd.append("--minimize-to-tray")

    return popen_fn(cmd, cwd=str(exe_path.parent))


def run_one_click_setup(
    obs_manager: OBSManager,
    *,
    capture_mode: str = "game_capture",
    mic_rnnoise: bool = True,
    progress_callback: Optional[Callable[[str, str, str], None]] = None,
    obs_appdata: Optional[Path] = None,
    clips_dir: Optional[Path] = None,
    find_obs_fn: Callable[[], Optional[Path]] = find_obs_executable,
    is_running_fn: Callable[[], bool] = is_obs_running,
    close_obs_fn: Optional[Callable[..., tuple[bool, Optional[str]]]] = None,
    launch_obs_fn: Callable[..., Any] = launch_obs,
    detect_encoder_fn: Optional[Callable[[Optional[Path]], str]] = None,
    sleep_fn: Callable[[float], Any] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    ws_wait_timeout_sec: float = 15.0,
    on_ws_synced: Optional[Callable[[int, str], None]] = None,
) -> dict[str, Any]:
    """Execute the full safe 8-step 1-Click OBS Auto-Setup flow."""

    def emit(step_id: str, status: str, detail: str) -> None:
        if progress_callback is not None:
            progress_callback(step_id, status, detail)

    resolved_appdata = obs_appdata or default_obs_appdata()
    resolved_clips_dir = clips_dir or default_clips_dir()

    # Step 1: Check OBS installation
    emit("install", "running", "Locating OBS Studio (obs64.exe)...")
    obs_exe = find_obs_fn()
    if obs_exe is None:
        emit("install", "error", "OBS Studio was not found on this PC.")
        return {
            "ok": False,
            "error": "OBS Studio is not installed. Click '1-Click Install OBS' first.",
        }
    emit("install", "done", f"Found OBS: {obs_exe}")

    # Step 2: Gracefully close OBS if running (abort safely if recording/streaming)
    emit("close_obs", "running", "Checking if OBS is running...")
    closer = close_obs_fn or (
        lambda mgr: gracefully_close_obs(
            mgr,
            is_running_fn=is_running_fn,
            sleep_fn=sleep_fn,
            clock_fn=clock_fn,
        )
    )
    closed_ok, close_err = closer(obs_manager)
    if not closed_ok:
        emit("close_obs", "error", close_err or "Could not close OBS safely.")
        return {"ok": False, "error": close_err or "Could not close OBS safely."}
    obs_manager.disconnect()
    emit("close_obs", "done", "OBS ready for safe profile setup.")

    # Step 3: Configure obs-websocket/config.json & isolated ConnorsClippings profile
    emit("write_files", "running", "Writing isolated ConnorsClippings profile & WebSocket config...")
    ws_info = configure_websocket_json(resolved_appdata)
    if on_ws_synced is not None:
        on_ws_synced(int(ws_info["server_port"]), str(ws_info["server_password"]))
    obs_manager.update_connection(
        obs_manager.host,
        int(ws_info["server_port"]),
        str(ws_info["server_password"]),
    )

    encoder = (detect_encoder_fn or detect_obs_encoder)(resolved_appdata)
    profile_path = write_connors_profile(resolved_appdata, encoder, resolved_clips_dir)
    ws_note = (
        f"preserved port {ws_info['server_port']}"
        if ws_info["preserved"]
        else f"enabled port {ws_info['server_port']}"
    )
    emit("write_files", "done", f"Profile ready ({encoder}, WebSocket {ws_note}).")

    # Step 4: Launch OBS into isolated ConnorsClippings profile & collection
    emit("launch_obs", "running", "Launching OBS into ConnorsClippings profile...")
    launch_obs_fn(obs_exe, minimized=False)
    emit("launch_obs", "done", "OBS launched.")

    # Step 5: Poll up to 15s for OBS WebSocket to come online
    emit("wait_ws", "running", "Waiting for OBS WebSocket to come online...")
    deadline = clock_fn() + ws_wait_timeout_sec
    connected = False
    while clock_fn() <= deadline:
        health = obs_manager.poll_health()
        if health.connected:
            connected = True
            break
        sleep_fn(0.5)

    if not connected:
        emit("wait_ws", "error", "Timed out waiting for OBS WebSocket.")
        return {
            "ok": False,
            "error": "OBS launched, but WebSocket did not respond within 15 seconds.",
        }
    emit("wait_ws", "done", f"Connected to OBS WebSocket on port {obs_manager.port}.")

    # Step 6: Create/switch isolated ConnorsClippings collection, scene & sources
    emit("scene", "running", "Configuring ConnorsClippings collection, scene & Track 1/2 sources...")
    scene_res = obs_manager.auto_configure_scene(
        capture_mode=capture_mode,
        mic_rnnoise=mic_rnnoise,
        mute_globals=False,
    )
    emit("scene", "done", "ConnorsClippings scene & Track 1/2 sources ready.")

    # Step 7: Prevent Double Audio & Discord Bleed via GetSpecialInputs
    emit("global_audio", "running", "Muting OBS global audio devices to prevent Discord bleed...")
    muted_inputs = obs_manager.disable_global_special_inputs()
    if muted_inputs:
        emit("global_audio", "done", f"Muted global inputs: {', '.join(muted_inputs)}.")
    else:
        emit("global_audio", "done", "No active global audio devices found.")

    # Step 8: Verify / start Replay Buffer
    emit("replay_buffer", "running", "Verifying Replay Buffer is active...")
    rb_ok, rb_err = obs_manager.start_replay_buffer_detailed()
    final_health = obs_manager.poll_health()
    if rb_ok and final_health.replay_buffer_active:
        emit("replay_buffer", "done", "Replay Buffer active (30s Fragmented MP4).")
    else:
        emit(
            "replay_buffer",
            "error",
            rb_err or "Replay Buffer did not start automatically.",
        )

    return {
        "ok": True,
        "encoder": encoder,
        "profile_path": str(profile_path),
        "ws_info": ws_info,
        "muted_global_inputs": muted_inputs,
        "replay_buffer_active": final_health.replay_buffer_active,
        "replay_buffer_hint": scene_res.get("replay_buffer_hint") if not rb_ok else None,
    }


def _pick_fallback_profile(obs_appdata: Path) -> Optional[str]:
    profiles_dir = obs_appdata / "basic" / "profiles"
    if not profiles_dir.is_dir():
        return None
    if (profiles_dir / "Untitled").is_dir():
        return "Untitled"
    for entry in sorted(profiles_dir.iterdir()):
        if entry.is_dir() and entry.name.lower() != SCENE_NAME.lower():
            return entry.name
    return None


def _pick_fallback_collection(obs_appdata: Path) -> Optional[str]:
    scenes_dir = obs_appdata / "basic" / "scenes"
    if not scenes_dir.is_dir():
        return None
    if (scenes_dir / "Untitled.json").is_file():
        return "Untitled"
    for entry in sorted(scenes_dir.glob("*.json")):
        if entry.stem.lower() != SCENE_NAME.lower():
            return entry.stem
    return None


def _clear_obs_ini_connors_refs(
    ini_path: Path,
    fallback_profile: Optional[str],
    fallback_collection: Optional[str],
) -> bool:
    """Remove or revert ConnorsClippings references in OBS user.ini / global.ini [Basic]."""
    if not ini_path.is_file():
        return False

    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment]
    try:
        parser.read(ini_path, encoding="utf-8-sig")
    except (OSError, configparser.Error):
        return False

    if not parser.has_section("Basic"):
        return False

    changed = False
    profile_keys = ("Profile", "ProfileDir")
    collection_keys = ("SceneCollection", "SceneCollectionFile")

    for key in profile_keys:
        if parser.has_option("Basic", key):
            val = parser.get("Basic", key).strip()
            if val.lower() == SCENE_NAME.lower():
                if fallback_profile:
                    parser.set("Basic", key, fallback_profile)
                else:
                    parser.remove_option("Basic", key)
                changed = True

    for key in collection_keys:
        if parser.has_option("Basic", key):
            val = parser.get("Basic", key).strip()
            if val.lower() == SCENE_NAME.lower():
                if fallback_collection:
                    parser.set("Basic", key, fallback_collection)
                else:
                    parser.remove_option("Basic", key)
                changed = True

    if changed:
        with ini_path.open("w", encoding="utf-8") as fh:
            parser.write(fh, space_around_delimiters=False)
    return changed


def reset_setup(
    obs_appdata: Optional[Path] = None,
    config_path: Optional[Path] = None,
    disable_websocket: bool = False,
    obs_manager: Optional[OBSManager] = None,
    *,
    defaults_path: Optional[Path] = None,
    is_running_fn: Callable[[], bool] = is_obs_running,
    close_obs_fn: Optional[Callable[..., tuple[bool, Optional[str]]]] = None,
    sleep_fn: Callable[[float], Any] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Safely reset Connor's Clippings OBS profile/scene/config without harming personal OBS setup."""
    resolved_appdata = obs_appdata or default_obs_appdata()

    # 1. Active stream/record guard
    if is_running_fn() and obs_manager is not None:
        active, _mode = obs_manager.is_streaming_or_recording()
        if active:
            return {
                "ok": False,
                "error": "Stop recording or streaming in OBS before resetting setup.",
            }

    # 2. Graceful OBS close if running
    if is_running_fn():
        closer = close_obs_fn or (
            lambda mgr: gracefully_close_obs(
                mgr,
                is_running_fn=is_running_fn,
                sleep_fn=sleep_fn,
                clock_fn=clock_fn,
                timeout_sec=8.0,
            )
        )
        closed_ok, close_err = closer(obs_manager)
        if not closed_ok:
            return {
                "ok": False,
                "error": close_err or "Could not close OBS cleanly before reset.",
            }

    if obs_manager is not None:
        obs_manager.disconnect()

    # 3. Surgical OBS cleanup (ONLY ConnorsClippings profile & scene files)
    connors_profile_dir = resolved_appdata / "basic" / "profiles" / SCENE_NAME
    if connors_profile_dir.exists():
        shutil.rmtree(connors_profile_dir, ignore_errors=True)

    scenes_dir = resolved_appdata / "basic" / "scenes"
    for suffix in (".json", ".json.bak"):
        scene_file = scenes_dir / f"{SCENE_NAME}{suffix}"
        if scene_file.is_file():
            scene_file.unlink(missing_ok=True)

    fallback_profile = _pick_fallback_profile(resolved_appdata)
    fallback_collection = _pick_fallback_collection(resolved_appdata)
    for ini_name in ("user.ini", "global.ini"):
        _clear_obs_ini_connors_refs(
            resolved_appdata / ini_name,
            fallback_profile=fallback_profile,
            fallback_collection=fallback_collection,
        )

    # 4. WebSocket config handling
    ws_dir = resolved_appdata / "plugin_config" / "obs-websocket"
    ws_cfg_path = ws_dir / "config.json"
    ws_bak_path = ws_dir / "config.json.bak"

    if disable_websocket:
        ws_dir.mkdir(parents=True, exist_ok=True)
        existing_ws: dict[str, Any] = {}
        if ws_cfg_path.is_file():
            if not ws_bak_path.is_file():
                shutil.copy2(ws_cfg_path, ws_bak_path)
            try:
                loaded = json.loads(ws_cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    existing_ws = loaded
            except (OSError, json.JSONDecodeError):
                existing_ws = {}
        existing_ws["server_enabled"] = False
        ws_cfg_path.write_text(json.dumps(existing_ws, indent=4), encoding="utf-8")
    elif ws_bak_path.is_file():
        shutil.copy2(ws_bak_path, ws_cfg_path)
        ws_bak_path.unlink(missing_ok=True)

    # 5. App config reset
    clean_cfg = reset_user_config(
        defaults_path=defaults_path,
        user_config_path=config_path,
    )
    return {
        "ok": True,
        "config": clean_cfg,
    }
