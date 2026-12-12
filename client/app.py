"""Entry point, pywebview JS-Python bridge, tray integration, and ClientController."""

from __future__ import annotations

import json
import logging
import secrets
import shutil
import threading
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from config import AppConfig, load_config, resource_path, save_config
from hotkey import HotkeyManager
from obs_autoconfig import (
    connors_profile_exists,
    find_obs_executable,
    install_obs_via_winget,
    is_obs_running,
    launch_obs,
    reset_setup as run_obs_reset_setup,
    run_one_click_setup,
)
from obs_manager import OBSHealth, OBSManager
from relay_client import RelayClientRunner, WS_CLOSE_REPLACED, WS_CLOSE_UNAUTHORIZED
from uploader import ClipUploadOutcome, request_upload_session, upload_and_ack_clip, upload_file_resumable
from window_watcher import WindowWatcher, format_obs_window_target

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 2.0


def _build_tray_image() -> Any:
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (15, 20, 28, 255))
    draw = ImageDraw.Draw(img)
    draw.ellipse((6, 6, 58, 58), fill=(22, 29, 41, 255), outline=(34, 211, 238, 255), width=4)
    draw.ellipse((24, 24, 40, 40), fill=(239, 68, 68, 255))
    return img


class ClientController:
    """Coordinates OBS, WindowWatcher, HotkeyManager, RelayClientRunner, and uploads."""

    def __init__(
        self,
        config: AppConfig,
        *,
        obs_manager: Optional[OBSManager] = None,
        window_watcher: Optional[WindowWatcher] = None,
        hotkey_manager: Optional[HotkeyManager] = None,
        relay_runner: Optional[RelayClientRunner] = None,
        user_config_path: Optional[Path] = None,
        ui_callback: Optional[Callable[[str, Any], None]] = None,
        upload_fn: Callable[..., ClipUploadOutcome] = upload_and_ack_clip,
    ) -> None:
        self.config = config
        self.user_config_path = user_config_path
        self._ui_callback = ui_callback
        self._upload_fn = upload_fn

        self.obs = obs_manager or OBSManager(
            host=config.obs_host,
            port=config.obs_port,
            password=config.obs_password,
            scene_name=config.obs_scene_name,
        )
        self.watcher = window_watcher or WindowWatcher(
            extra_game_exes=config.extra_game_exes
        )
        self.hotkey = hotkey_manager or HotkeyManager(
            on_trigger=self.on_hotkey_pressed,
            hotkey=config.hotkey,
            enabled=False,
        )
        self.relay = relay_runner or RelayClientRunner()

        self.armed: bool = True
        self.obs_health: OBSHealth = OBSHealth()
        self.relay_connected: bool = False
        self.friends: list[dict[str, Any]] = []
        self.locked_game: Optional[str] = None
        self.last_status: str = "not_ready"

        self._lock = threading.RLock()
        self._clip_inflight = threading.Lock()
        self._setup_inflight = threading.Lock()
        self._stop_event = threading.Event()
        self._poll_thread: Optional[threading.Thread] = None

    def set_ui_callback(self, callback: Callable[[str, Any], None]) -> None:
        self._ui_callback = callback

    def _emit_ui(self, event: str, payload: Any) -> None:
        cb = self._ui_callback
        if cb is not None:
            try:
                cb(event, payload)
            except Exception:
                logger.exception("UI callback failed for event %s", event)

    def _toast(self, message: str, level: str = "info") -> None:
        self._emit_ui("toast", {"message": message, "level": level})

    def _chime(self, kind: str = "trigger") -> None:
        if self.config.chime_enabled:
            self._emit_ui("chime", kind)

    @property
    def all_checks_pass(self) -> bool:
        return bool(
            self.obs_health.connected
            and self.obs_health.replay_buffer_active
            and self.relay_connected
            and self.obs_health.audio_tracks_ready
        )

    @property
    def current_state(self) -> str:
        """Return 'paused' | 'ready' | 'not_ready'."""
        if not self.armed:
            return "paused"
        return "ready" if self.all_checks_pass else "not_ready"

    def build_checks(self) -> list[dict[str, Any]]:
        obs_ok = self.obs_health.connected
        rb_ok = obs_ok and self.obs_health.replay_buffer_active
        relay_ok = self.relay_connected
        tracks_ok = obs_ok and self.obs_health.audio_tracks_ready

        if rb_ok:
            rb_hint = ""
        elif obs_ok and not self.obs_health.replay_buffer_available:
            rb_hint = "Enable Replay Buffer in OBS (Step 3)"
        elif obs_ok:
            rb_hint = "Replay Buffer stopped — click Fix to start"
        else:
            rb_hint = "Enable & start OBS Replay Buffer (30s)"

        return [
            {
                "id": "obs",
                "label": "OBS Studio Connected",
                "ok": obs_ok,
                "hint": "" if obs_ok else f"Enable OBS WebSocket on port {self.config.obs_port}",
                "fix_step": 2,
                "fix_target": "wizard",
            },
            {
                "id": "replay_buffer",
                "label": "Replay Buffer Active",
                "ok": rb_ok,
                "hint": rb_hint,
                "fix_step": 3,
                "fix_target": "wizard",
            },
            {
                "id": "relay",
                "label": "Discord Relay Online",
                "ok": relay_ok,
                "hint": "" if relay_ok else "Check Player Name, Relay URL & Room Secret",
                "fix_step": 0,
                "fix_target": "settings",
            },
            {
                "id": "audio_tracks",
                "label": "2 Audio Tracks Ready",
                "ok": tracks_ok,
                "hint": "" if tracks_ok else "Run 1-Click Auto-Configure OBS Scene",
                "fix_step": 4,
                "fix_target": "wizard",
            },
        ]

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "armed": self.armed,
                "state": self.current_state,
                "relay_connected": self.relay_connected,
                "locked_game": self.locked_game,
                "friends": list(self.friends),
                "obs": {
                    "connected": self.obs_health.connected,
                    "replay_buffer_active": self.obs_health.replay_buffer_active,
                    "replay_buffer_available": self.obs_health.replay_buffer_available,
                    "scene_exists": self.obs_health.scene_exists,
                    "audio_tracks_ready": self.obs_health.audio_tracks_ready,
                    "resolution": self.obs_health.resolution,
                    "error": self.obs_health.error,
                },
                "obs_setup": {
                    "installed": find_obs_executable() is not None,
                    "profile_exists": connors_profile_exists(),
                    "winget_available": shutil.which("winget") is not None,
                },
                "checks": self.build_checks(),
                "config": self.config.to_dict(),
            }

    def _sync_derived_state(self) -> None:
        with self._lock:
            new_state = self.current_state
            self.hotkey.set_enabled(new_state == "ready")
            if new_state != self.last_status:
                self.last_status = new_state
                self.relay.send_status_update(new_state)
        self._emit_ui("state", self.get_snapshot())

    def start(self) -> None:
        self._stop_event.clear()
        self.hotkey.set_hotkey(self.config.hotkey)
        self.hotkey.set_enabled(False)
        self.hotkey.start()
        self._start_relay()
        if self.config.auto_launch_obs:
            threading.Thread(
                target=self._maybe_auto_launch_obs,
                name="obs-auto-launch",
                daemon=True,
            ).start()
        self._poll_thread = threading.Thread(
            target=self._poll_loop, name="client-health-poller", daemon=True
        )
        self._poll_thread.start()

    def _maybe_auto_launch_obs(self) -> None:
        try:
            if not is_obs_running() and connors_profile_exists():
                obs_exe = find_obs_executable()
                if obs_exe is not None:
                    launch_obs(obs_exe, minimized=True)
                    logger.info("Auto-launched OBS in background using ConnorsClippings profile.")
        except Exception as exc:
            logger.warning("Auto-launch OBS failed: %s", exc)

    def stop(self) -> None:
        self._stop_event.set()
        self.hotkey.stop()
        self.relay.shutdown()
        self.obs.disconnect()
        if self._poll_thread is not None and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=3.0)

    def _start_relay(self) -> None:
        self.relay.start(
            ws_url=self.config.relay_ws_url,
            room_secret=self.config.room_secret,
            player_name=self.config.player_name,
            initial_status=self.current_state,
            on_connected=self._on_relay_connected,
            on_disconnected=self._on_relay_disconnected,
            on_fatal_disconnect=self._on_relay_fatal,
            on_presence=self._on_presence_update,
            on_clip_now=self._on_clip_now,
            on_cooldown=self._on_cooldown,
            on_error=lambda msg: self._toast(f"Relay error: {msg}", "error"),
        )

    def _on_relay_connected(self) -> None:
        with self._lock:
            self.relay_connected = True
        self._sync_derived_state()

    def _on_relay_disconnected(self, code: Optional[int], reason: str) -> None:
        with self._lock:
            self.relay_connected = False
        self._sync_derived_state()

    def _on_relay_fatal(self, code: int, reason: str) -> None:
        with self._lock:
            self.relay_connected = False
        if code == WS_CLOSE_UNAUTHORIZED:
            self._toast("Room Secret or Player Name rejected (4001). Open Settings.", "error")
        elif code == WS_CLOSE_REPLACED:
            self._toast("Disconnected: same Player Name signed in elsewhere (4003).", "error")
        self._sync_derived_state()

    def _on_presence_update(self, players: list[dict[str, Any]]) -> None:
        with self._lock:
            self.friends = list(players)
        self._emit_ui("state", self.get_snapshot())

    def _on_cooldown(self, retry_after_sec: float) -> None:
        self._toast(f"Cooldown active ({retry_after_sec:.1f}s)", "info")

    def set_armed(self, armed: bool) -> dict[str, Any]:
        """Toggle ARMED vs OFF (Paused). Never stops or alters OBS Replay Buffer."""
        with self._lock:
            self.armed = bool(armed)
        self._sync_derived_state()
        return self.get_snapshot()

    def toggle_armed(self) -> dict[str, Any]:
        return self.set_armed(not self.armed)

    def toggle_chime(self) -> dict[str, Any]:
        with self._lock:
            self.config.chime_enabled = not self.config.chime_enabled
            save_config(self.config, self.user_config_path)
        snap = self.get_snapshot()
        self._emit_ui("state", snap)
        return snap

    def update_obs_password(self, password: str) -> dict[str, Any]:
        with self._lock:
            self.config.obs_password = password
            save_config(self.config, self.user_config_path)
            self.obs.update_connection(
                self.config.obs_host, self.config.obs_port, self.config.obs_password
            )
            self.obs_health = self.obs.poll_health()
        self._sync_derived_state()
        return self.get_snapshot()

    def save_settings(self, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            prev_relay = (
                self.config.relay_ws_url,
                self.config.room_secret,
                self.config.player_name,
            )
            self.config.player_name = str(data.get("player_name", self.config.player_name)).strip()
            self.config.obs_port = int(data.get("obs_port", self.config.obs_port) or 4455)
            self.config.obs_password = str(data.get("obs_password", self.config.obs_password))
            self.config.relay_ws_url = str(data.get("relay_ws_url", self.config.relay_ws_url)).strip()
            self.config.apps_script_url = str(
                data.get("apps_script_url", self.config.apps_script_url)
            ).strip()
            self.config.room_secret = str(data.get("room_secret", self.config.room_secret))
            self.config.upload_secret = str(data.get("upload_secret", self.config.upload_secret))
            capture_mode = str(data.get("capture_mode", self.config.capture_mode))
            if capture_mode in {"game_capture", "window_capture"}:
                self.config.capture_mode = capture_mode
            self.config.auto_lock_game = bool(
                data.get("auto_lock_game", self.config.auto_lock_game)
            )
            self.config.extra_game_exes = str(
                data.get("extra_game_exes", self.config.extra_game_exes)
            ).strip()
            self.watcher.set_extra_game_exes(self.config.extra_game_exes)
            self.config.auto_launch_obs = bool(
                data.get("auto_launch_obs", self.config.auto_launch_obs)
            )
            self.config.mic_rnnoise = bool(data.get("mic_rnnoise", self.config.mic_rnnoise))
            self.config.keep_local_copy = bool(
                data.get("keep_local_copy", self.config.keep_local_copy)
            )
            self.config.minimize_to_tray = bool(
                data.get("minimize_to_tray", self.config.minimize_to_tray)
            )
            save_config(self.config, self.user_config_path)

            self.obs.update_connection(
                self.config.obs_host, self.config.obs_port, self.config.obs_password
            )
            new_relay = (
                self.config.relay_ws_url,
                self.config.room_secret,
                self.config.player_name,
            )

        if new_relay != prev_relay or not self.relay.is_connected:
            self._start_relay()

        self.poll_once()
        return self.get_snapshot()

    def start_replay_buffer(self) -> dict[str, Any]:
        if hasattr(self.obs, "start_replay_buffer_detailed"):
            ok, err = self.obs.start_replay_buffer_detailed()
        else:
            ok = self.obs.start_replay_buffer()
            err = None if ok else "Could not start Replay Buffer"
        self.poll_once()
        return {"ok": ok, "error": err, "snapshot": self.get_snapshot()}

    def auto_configure_obs(
        self, capture_mode: str, mic_rnnoise: bool
    ) -> dict[str, Any]:
        with self._lock:
            self.config.capture_mode = (
                capture_mode if capture_mode in {"game_capture", "window_capture"} else "game_capture"
            )
            self.config.mic_rnnoise = bool(mic_rnnoise)
            save_config(self.config, self.user_config_path)
        try:
            result = self.obs.auto_configure_scene(
                capture_mode=self.config.capture_mode,
                mic_rnnoise=self.config.mic_rnnoise,
            )
            self.poll_once()
            return {
                "ok": True,
                "replay_buffer_started": bool(result.get("replay_buffer_started", False)),
                "replay_buffer_hint": result.get("replay_buffer_hint"),
                "snapshot": self.get_snapshot(),
            }
        except Exception as exc:
            self.poll_once()
            return {"ok": False, "error": str(exc), "snapshot": self.get_snapshot()}

    def install_obs(self) -> dict[str, Any]:
        return install_obs_via_winget()

    def run_one_click_obs_setup(
        self,
        capture_mode: str = "game_capture",
        mic_rnnoise: bool = True,
        enable_auto_launch: bool = True,
    ) -> dict[str, Any]:
        if not self._setup_inflight.acquire(blocking=False):
            return {"ok": False, "error": "1-Click OBS Auto-Setup is already running."}

        with self._lock:
            self.config.capture_mode = (
                capture_mode if capture_mode in {"game_capture", "window_capture"} else "game_capture"
            )
            self.config.mic_rnnoise = bool(mic_rnnoise)
            self.config.auto_launch_obs = bool(enable_auto_launch)
            save_config(self.config, self.user_config_path)

        def _worker() -> None:
            try:
                def on_progress(step_id: str, status: str, detail: str) -> None:
                    self._emit_ui(
                        "setup_progress",
                        {"step_id": step_id, "status": status, "detail": detail},
                    )

                def on_ws_synced(port: int, password: str) -> None:
                    with self._lock:
                        self.config.obs_port = port
                        self.config.obs_password = password
                        save_config(self.config, self.user_config_path)

                res = run_one_click_setup(
                    self.obs,
                    capture_mode=self.config.capture_mode,
                    mic_rnnoise=self.config.mic_rnnoise,
                    progress_callback=on_progress,
                    on_ws_synced=on_ws_synced,
                )
                self.poll_once()
                self._emit_ui("setup_complete", res)
                if res.get("ok"):
                    self._toast("OBS 1-Click Auto-Setup complete!", "success")
                else:
                    self._toast(str(res.get("error") or "OBS Auto-Setup failed"), "error")
            except Exception as exc:
                logger.exception("Unhandled error in 1-Click OBS Auto-Setup")
                self._emit_ui("setup_complete", {"ok": False, "error": str(exc)})
                self._toast(f"OBS Auto-Setup failed: {exc}", "error")
            finally:
                self._setup_inflight.release()

        threading.Thread(target=_worker, name="obs-one-click-setup", daemon=True).start()
        return {"ok": True, "started": True}

    def reset_setup(
        self,
        disable_websocket: bool = False,
        *,
        obs_appdata: Optional[Path] = None,
        defaults_path: Optional[Path] = None,
        is_running_fn: Optional[Callable[[], bool]] = None,
    ) -> dict[str, Any]:
        """Reset Connor's Clippings setup without touching personal OBS profiles/scenes."""
        kwargs: dict[str, Any] = {
            "obs_appdata": obs_appdata,
            "config_path": self.user_config_path,
            "disable_websocket": bool(disable_websocket),
            "obs_manager": self.obs,
            "defaults_path": defaults_path,
        }
        if is_running_fn is not None:
            kwargs["is_running_fn"] = is_running_fn

        res = run_obs_reset_setup(**kwargs)
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error") or "Reset failed."}

        with self._lock:
            self.config = res["config"]
            self.armed = False
            self.obs_health = OBSHealth()
            self.locked_game = None
            self.watcher.locked_target = None
            self.watcher.reset_candidate()
            self.watcher.set_extra_game_exes(self.config.extra_game_exes)
            self.obs.update_connection(
                self.config.obs_host,
                self.config.obs_port,
                self.config.obs_password,
                self.config.obs_scene_name,
            )
            self.obs.disconnect()

        self._start_relay()
        self._sync_derived_state()
        return {"ok": True, "snapshot": self.get_snapshot()}

    def poll_once(self) -> None:
        health = self.obs.poll_health()
        with self._lock:
            self.obs_health = health

        if health.connected and self.config.auto_lock_game:
            locked = self.watcher.poll_once()
            if locked is not None:
                target = format_obs_window_target(locked)
                try:
                    self.obs.update_game_target(target)
                    logger.info("Auto-locked OBS capture onto %s", locked.exe_name)
                except Exception as exc:
                    logger.warning("Failed to update OBS game target: %s", exc)
            with self._lock:
                self.locked_game = (
                    self.watcher.locked_target.exe_name
                    if self.watcher.locked_target is not None
                    else None
                )

        self._sync_derived_state()

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.poll_once()
            except Exception:
                logger.exception("Error inside 2s poll loop")
            self._stop_event.wait(POLL_INTERVAL_SECONDS)

    def on_hotkey_pressed(self) -> None:
        if self.current_state != "ready":
            return
        if self.relay.send_trigger_clip():
            self._chime("trigger")

    def _on_clip_now(self, frame: dict[str, Any]) -> None:
        # Power Toggle Safety: ignore incoming clip_now while paused
        if not self.armed or self.current_state != "ready":
            logger.info("Ignoring clip_now while client state is %s.", self.current_state)
            return
        clip_id = str(frame.get("clip_id") or "")
        if not clip_id:
            return
        threading.Thread(
            target=self._capture_and_upload,
            args=(clip_id, True),
            name=f"clip-{clip_id}",
            daemon=True,
        ).start()

    def trigger_test_clip(self) -> dict[str, Any]:
        """Solo test clip from Settings (saves OBS replay and uploads if configured)."""
        if not self.obs_health.connected or not self.obs_health.replay_buffer_active:
            return {
                "ok": False,
                "error": "OBS must be connected with Replay Buffer active for a Test Clip.",
            }
        clip_id = f"clip_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(2)}"
        threading.Thread(
            target=self._capture_and_upload,
            args=(clip_id, self.relay_connected),
            name=f"test-{clip_id}",
            daemon=True,
        ).start()
        return {"ok": True, "clip_id": clip_id}

    def _capture_and_upload(self, clip_id: str, notify_relay: bool) -> None:
        if not self._clip_inflight.acquire(blocking=False):
            self._toast("A clip save/upload is already in progress", "info")
            return
        try:
            self._chime("trigger")
            saved = self.obs.save_replay_buffer_and_wait(
                timeout_sec=10.0,
                fallback_duration_sec=float(self.config.buffer_seconds),
            )
            if notify_relay:
                outcome = self._upload_fn(
                    file_path=saved.path,
                    clip_id=clip_id,
                    player_name=self.config.player_name or "Player",
                    obs_saved_utc=saved.obs_saved_utc,
                    duration_sec=saved.duration_sec,
                    resolution=saved.resolution,
                    audio_tracks=saved.audio_tracks,
                    apps_script_url=self.config.apps_script_url,
                    upload_secret=self.config.effective_upload_secret,
                    keep_local_copy=self.config.keep_local_copy,
                    send_clip_uploaded_fn=self.relay.send_clip_uploaded_and_wait_ack_sync,
                )
                if outcome.success:
                    self._chime("uploaded")
                    self._toast("Clip uploaded & posted to Discord!", "success")
                else:
                    self._toast(
                        f"Upload failed (local MP4 kept): {outcome.error}",
                        "error",
                    )
            else:
                # Solo test without active relay: test Drive upload if configured
                if (
                    self.config.apps_script_url
                    and "YOUR_DEPLOYMENT_ID" not in self.config.apps_script_url
                    and self.config.effective_upload_secret
                ):
                    upload_url = request_upload_session(
                        apps_script_url=self.config.apps_script_url,
                        secret=self.config.effective_upload_secret,
                        filename=f"{clip_id}_test.mp4",
                        mime_type="video/mp4",
                        file_size=saved.path.stat().st_size,
                    )
                    res = upload_file_resumable(saved.path, upload_url)
                    self._chime("uploaded")
                    self._toast(f"Solo Test Clip uploaded to Drive ({res.drive_file_id})", "success")
                else:
                    self._chime("uploaded")
                    self._toast(f"Solo Test Clip saved locally: {saved.path.name}", "success")
        except Exception as exc:
            logger.exception("Clip capture/upload failed")
            self._toast(f"Clip failed: {exc}", "error")
        finally:
            self._clip_inflight.release()


class PyWebViewAPI:
    """JavaScript-callable bridge exposed to the Edge WebView2 UI."""

    def __init__(self, controller: ClientController) -> None:
        self._controller = controller
        self._window: Any = None
        self._quit_cb: Optional[Callable[[], None]] = None

    def attach(self, window: Any, quit_cb: Callable[[], None]) -> None:
        self._window = window
        self._quit_cb = quit_cb

    def get_state(self) -> dict[str, Any]:
        return self._controller.get_snapshot()

    def toggle_armed(self) -> dict[str, Any]:
        return self._controller.toggle_armed()

    def toggle_chime(self) -> dict[str, Any]:
        return self._controller.toggle_chime()

    def update_obs_password(self, password: str) -> dict[str, Any]:
        return self._controller.update_obs_password(password)

    def start_replay_buffer(self) -> dict[str, Any]:
        return self._controller.start_replay_buffer()

    def auto_configure_obs(self, capture_mode: str, mic_rnnoise: bool) -> dict[str, Any]:
        return self._controller.auto_configure_obs(capture_mode, mic_rnnoise)

    def install_obs(self) -> dict[str, Any]:
        return self._controller.install_obs()

    def run_one_click_obs_setup(
        self, capture_mode: str, mic_rnnoise: bool, enable_auto_launch: bool
    ) -> dict[str, Any]:
        return self._controller.run_one_click_obs_setup(
            capture_mode=capture_mode,
            mic_rnnoise=mic_rnnoise,
            enable_auto_launch=enable_auto_launch,
        )

    def reset_setup(self, disable_websocket: bool = False) -> dict[str, Any]:
        return self._controller.reset_setup(disable_websocket=bool(disable_websocket))

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._controller.save_settings(payload)

    def trigger_test_clip(self) -> dict[str, Any]:
        return self._controller.trigger_test_clip()

    def open_obs_download(self) -> None:
        webbrowser.open("https://obsproject.com/download")

    def minimize_window(self) -> None:
        if self._window is not None:
            self._window.minimize()

    def close_window(self) -> None:
        if self._controller.config.minimize_to_tray and self._window is not None:
            self._window.hide()
        elif self._quit_cb is not None:
            self._quit_cb()
        elif self._window is not None:
            self._window.destroy()


def main() -> None:
    import pystray
    import webview

    cfg = load_config()
    controller = ClientController(cfg)
    api = PyWebViewAPI(controller)
    window_ref: dict[str, Any] = {"window": None, "tray": None, "exiting": False}

    def push_to_ui(event: str, payload: Any) -> None:
        win = window_ref["window"]
        if win is None or window_ref["exiting"]:
            return
        try:
            encoded = json.dumps(payload)
            if event == "state":
                win.evaluate_js(f"window.__ccUpdateState && window.__ccUpdateState({encoded})")
            elif event == "toast":
                msg = json.dumps(payload["message"])
                lvl = json.dumps(payload["level"])
                win.evaluate_js(f"window.__ccToast && window.__ccToast({msg}, {lvl})")
            elif event == "chime":
                win.evaluate_js(f"window.__ccChime && window.__ccChime({encoded})")
            elif event == "setup_progress":
                win.evaluate_js(f"window.__ccSetupProgress && window.__ccSetupProgress({encoded})")
            elif event == "setup_complete":
                win.evaluate_js(f"window.__ccSetupComplete && window.__ccSetupComplete({encoded})")
        except Exception:
            pass

    controller.set_ui_callback(push_to_ui)

    def show_window(_icon: Any = None, _item: Any = None) -> None:
        win = window_ref["window"]
        if win is not None:
            win.show()
            win.restore()

    def toggle_armed_from_tray(_icon: Any = None, _item: Any = None) -> None:
        controller.toggle_armed()

    def quit_app(_icon: Any = None, _item: Any = None) -> None:
        window_ref["exiting"] = True
        controller.stop()
        if window_ref["tray"] is not None:
            try:
                window_ref["tray"].stop()
            except Exception:
                pass
        if window_ref["window"] is not None:
            try:
                window_ref["window"].destroy()
            except Exception:
                pass

    tray = pystray.Icon(
        "ConnorsClippings",
        _build_tray_image(),
        "Connor's Clippings",
        menu=pystray.Menu(
            pystray.MenuItem("Show", show_window, default=True),
            pystray.MenuItem("Toggle Armed", toggle_armed_from_tray),
            pystray.MenuItem("Quit", quit_app),
        ),
    )
    window_ref["tray"] = tray

    ui_index = resource_path("ui/index.html")
    window = webview.create_window(
        "Connor's Clippings",
        url=ui_index.as_uri(),
        width=420,
        height=680,
        min_size=(390, 620),
        frameless=True,
        easy_drag=False,
        background_color="#0f141c",
        js_api=api,
    )
    window_ref["window"] = window
    api.attach(window, quit_app)

    def on_closing() -> bool:
        if window_ref["exiting"]:
            return True
        if controller.config.minimize_to_tray:
            window.hide()
            return False
        quit_app()
        return True

    window.events.closing += on_closing

    def on_started() -> None:
        controller.start()
        tray.run_detached()

    webview.start(on_started, gui="edgechromium")


if __name__ == "__main__":
    main()
