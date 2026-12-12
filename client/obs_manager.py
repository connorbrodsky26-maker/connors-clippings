"""OBS Studio WebSocket v5 manager, health poller, scene auto-configurator, and replay saver."""

from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import obsws_python as obs
from obsws_python.error import OBSSDKRequestError

# Silence routine obsws_python traceback spam when OBS is closed or features are disabled
logging.getLogger("obsws_python").setLevel(logging.CRITICAL)

logger = logging.getLogger(__name__)

SCENE_NAME = "ConnorsClippings"
GAME_CAPTURE_SOURCE = "CC_GameCapture"
GAME_AUDIO_SOURCE = "CC_GameAudio"
MIC_AUDIO_SOURCE = "CC_MicAudio"
RNNOISE_FILTER_NAME = "CC_RNNoise"


def utc_now_iso(now: Optional[datetime] = None) -> str:
    """Return an ISO-8601 UTC timestamp with millisecond precision ending in 'Z'."""
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def probe_mp4_duration_sec(file_path: Path) -> Optional[float]:
    """Read exact MP4 duration from ISO BMFF moov/mvhd atom without needing ffprobe."""
    path = Path(file_path)
    if not path.is_file():
        return None
    try:
        file_size = path.stat().st_size
        with path.open("rb") as fh:
            return _scan_boxes_for_mvhd(fh, 0, file_size)
    except OSError:
        return None


def _read_box_header(fh: Any, end_limit: int) -> Optional[tuple[str, int, int]]:
    start = fh.tell()
    if start + 8 > end_limit:
        return None
    header = fh.read(8)
    if len(header) < 8:
        return None
    size32, box_type_bytes = struct.unpack(">I4s", header)
    box_type = box_type_bytes.decode("latin-1", errors="replace")
    header_size = 8
    size = size32
    if size32 == 1:
        ext = fh.read(8)
        if len(ext) < 8:
            return None
        size = struct.unpack(">Q", ext)[0]
        header_size = 16
    elif size32 == 0:
        size = end_limit - start
    if size < header_size or start + size > end_limit:
        return None
    return box_type, start + header_size, start + size


def _scan_boxes_for_mvhd(fh: Any, start: int, end_limit: int) -> Optional[float]:
    fh.seek(start)
    while fh.tell() < end_limit:
        box = _read_box_header(fh, end_limit)
        if box is None:
            break
        box_type, payload_start, box_end = box
        if box_type == "moov":
            found = _scan_boxes_for_mvhd(fh, payload_start, box_end)
            if found is not None:
                return found
        elif box_type == "mvhd":
            fh.seek(payload_start)
            ver_flags = fh.read(4)
            if len(ver_flags) < 4:
                return None
            version = ver_flags[0]
            if version == 0:
                rest = fh.read(16)
                if len(rest) < 16:
                    return None
                _, _, timescale, duration = struct.unpack(">IIII", rest)
            elif version == 1:
                rest = fh.read(28)
                if len(rest) < 28:
                    return None
                _, _, timescale, duration = struct.unpack(">QQIQ", rest)
            else:
                return None
            if timescale > 0:
                return round(float(duration) / float(timescale), 3)
            return None
        fh.seek(box_end)
    return None


@dataclass
class OBSHealth:
    connected: bool = False
    replay_buffer_active: bool = False
    replay_buffer_available: bool = False
    scene_exists: bool = False
    audio_tracks_ready: bool = False
    resolution: str = "1920x1080"
    error: Optional[str] = None


def _tcp_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    """Fast non-noisy TCP check so closed OBS never triggers obsws_python tracebacks."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@dataclass
class SavedReplayResult:
    path: Path
    obs_saved_utc: str
    duration_sec: float
    resolution: str
    audio_tracks: list[str] = field(default_factory=lambda: ["Game", "Mic"])


def _tracks_match_single(tracks: dict[str, Any], expected_track: str) -> bool:
    if not isinstance(tracks, dict):
        return False
    for idx in ("1", "2", "3", "4", "5", "6"):
        active = bool(tracks.get(idx, False))
        if idx == expected_track and not active:
            return False
        if idx != expected_track and active:
            return False
    return True


def _track_mask(active_track: str) -> dict[str, bool]:
    return {str(i): (str(i) == active_track) for i in range(1, 7)}


class OBSManager:
    """Manages OBS WebSocket v5 requests, health polling, scene setup, and replay saving."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 4455,
        password: str = "",
        scene_name: str = SCENE_NAME,
        *,
        req_client_factory: Optional[Callable[..., Any]] = None,
        event_client_factory: Optional[Callable[..., Any]] = None,
        tcp_probe_fn: Optional[Callable[[str, int, float], bool]] = None,
        sleep_fn: Callable[[float], Any] = time.sleep,
    ) -> None:
        self.host = host
        self.port = port
        self.password = password
        self.scene_name = scene_name or SCENE_NAME

        self._req_factory = req_client_factory or (lambda **kw: obs.ReqClient(**kw))
        self._event_factory = event_client_factory or (lambda **kw: obs.EventClient(**kw))
        self._sleep = sleep_fn
        if tcp_probe_fn is not None:
            self._tcp_probe: Optional[Callable[[str, int, float], bool]] = tcp_probe_fn
        elif req_client_factory is None:
            self._tcp_probe = _tcp_port_open
        else:
            self._tcp_probe = None

        self._req: Any = None
        self._events: Any = None
        self._lock = threading.RLock()

        self._save_event = threading.Event()
        self._last_saved_path: Optional[str] = None
        self._last_saved_utc: Optional[str] = None
        self._last_resolution: str = "1920x1080"

    def update_connection(
        self, host: str, port: int, password: str, scene_name: Optional[str] = None
    ) -> None:
        with self._lock:
            changed = (
                host != self.host
                or port != self.port
                or password != self.password
            )
            self.host = host
            self.port = port
            self.password = password
            if scene_name:
                self.scene_name = scene_name
            if changed:
                self.disconnect()

    def disconnect(self) -> None:
        with self._lock:
            if self._events is not None:
                try:
                    self._events.disconnect()
                except Exception:
                    pass
                self._events = None
            if self._req is not None:
                try:
                    self._req.disconnect()
                except Exception:
                    pass
                self._req = None

    def _on_replay_buffer_saved(self, data: Any) -> None:
        path = getattr(data, "saved_replay_path", None) or getattr(
            data, "savedReplayPath", None
        )
        self._last_saved_path = str(path) if path else None
        self._last_saved_utc = utc_now_iso()
        self._save_event.set()

    def _ensure_connected(self) -> Any:
        with self._lock:
            if self._req is None:
                if self._tcp_probe is not None and not self._tcp_probe(
                    self.host, self.port, 0.25
                ):
                    raise ConnectionRefusedError(
                        f"OBS WebSocket port {self.port} is not listening"
                    )
                kwargs: dict[str, Any] = {
                    "host": self.host,
                    "port": self.port,
                    "timeout": 3,
                }
                if self.password:
                    kwargs["password"] = self.password
                self._req = self._req_factory(**kwargs)

            if self._events is None:
                ev_kwargs: dict[str, Any] = {
                    "host": self.host,
                    "port": self.port,
                    "timeout": 3,
                    "subs": obs.Subs.LOW_VOLUME,
                }
                if self.password:
                    ev_kwargs["password"] = self.password
                try:
                    self._events = self._event_factory(**ev_kwargs)
                    on_replay_buffer_saved = self._on_replay_buffer_saved
                    self._events.callback.register(on_replay_buffer_saved)
                except Exception as exc:
                    logger.warning("Could not attach OBS EventClient: %s", exc)
                    self._events = None

            return self._req

    def poll_health(self) -> OBSHealth:
        """Query OBS connection separately from feature checks (Replay Buffer, Scene, Audio)."""
        # 1. Connection & scene-list check
        try:
            req = self._ensure_connected()
            scene_list = req.get_scene_list()
        except Exception as exc:
            self.disconnect()
            return OBSHealth(connected=False, error=str(exc))

        scenes = getattr(scene_list, "scenes", []) or []
        scene_names = {
            s.get("sceneName") if isinstance(s, dict) else getattr(s, "sceneName", None)
            for s in scenes
        }
        scene_exists = self.scene_name in scene_names

        # 2. Replay Buffer check (code 604 means Replay Buffer disabled in OBS, NOT disconnected)
        replay_active = False
        replay_available = False
        try:
            rb = req.get_replay_buffer_status()
            replay_available = True
            replay_active = bool(getattr(rb, "output_active", False))
        except OBSSDKRequestError as exc:
            replay_available = False
            replay_active = False
            if exc.code != 604:
                logger.debug("GetReplayBufferStatus request error %s: %s", exc.code, exc)
        except Exception as exc:
            self.disconnect()
            return OBSHealth(connected=False, error=str(exc))

        # 3. Video settings check
        resolution = self._last_resolution
        try:
            video = req.get_video_settings()
            w = int(getattr(video, "output_width", 0) or 0)
            h = int(getattr(video, "output_height", 0) or 0)
            if w > 0 and h > 0:
                resolution = f"{w}x{h}"
                self._last_resolution = resolution
        except OBSSDKRequestError:
            pass
        except Exception:
            pass

        # 4. 2 Audio Tracks check on CC_GameAudio (Track 1) and CC_MicAudio (Track 2)
        audio_ready = False
        try:
            game_tracks = getattr(
                req.get_input_audio_tracks(GAME_AUDIO_SOURCE),
                "input_audio_tracks",
                {},
            )
            mic_tracks = getattr(
                req.get_input_audio_tracks(MIC_AUDIO_SOURCE),
                "input_audio_tracks",
                {},
            )
            audio_ready = _tracks_match_single(game_tracks, "1") and _tracks_match_single(
                mic_tracks, "2"
            )
        except OBSSDKRequestError:
            audio_ready = False
        except Exception:
            audio_ready = False

        return OBSHealth(
            connected=True,
            replay_buffer_active=replay_active,
            replay_buffer_available=replay_available,
            scene_exists=scene_exists,
            audio_tracks_ready=audio_ready,
            resolution=resolution,
            error=None,
        )

    def start_replay_buffer_detailed(self) -> tuple[bool, Optional[str]]:
        """Start OBS Replay Buffer, returning (ok, error_hint) without closing on code 604."""
        try:
            req = self._ensure_connected()
            rb = req.get_replay_buffer_status()
            if not getattr(rb, "output_active", False):
                req.start_replay_buffer()
            return True, None
        except OBSSDKRequestError as exc:
            if exc.code == 604:
                return (
                    False,
                    "Replay Buffer is not enabled in OBS yet. Complete Step 3 in the Setup Wizard first.",
                )
            return False, str(exc)
        except Exception as exc:
            logger.warning("Failed to start OBS Replay Buffer: %s", exc)
            return False, str(exc)

    def start_replay_buffer(self) -> bool:
        """Start OBS Replay Buffer (never used to stop it on Pause)."""
        ok, _ = self.start_replay_buffer_detailed()
        return ok

    def _upsert_input(
        self,
        req: Any,
        input_name: str,
        desired_kind: str,
        settings: dict[str, Any],
    ) -> None:
        existing_inputs = getattr(req.get_input_list(), "inputs", []) or []
        found = None
        for item in existing_inputs:
            name = item.get("inputName") if isinstance(item, dict) else getattr(item, "inputName", None)
            if name == input_name:
                found = item
                break

        if found is not None:
            found_kind = (
                found.get("inputKind")
                if isinstance(found, dict)
                else getattr(found, "inputKind", None)
            )
            if found_kind and found_kind != desired_kind:
                req.remove_input(input_name)
                found = None

        if found is None:
            req.create_input(
                sceneName=self.scene_name,
                inputName=input_name,
                inputKind=desired_kind,
                inputSettings=settings,
                sceneItemEnabled=True,
            )
        else:
            req.set_input_settings(name=input_name, settings=settings, overlay=True)

    def ensure_scene_collection(
        self,
        collection_name: Optional[str] = None,
        settle_sec: float = 1.0,
    ) -> bool:
        """Create or switch to an isolated OBS Scene Collection before creating scenes/sources."""
        req = self._ensure_connected()
        if not hasattr(req, "get_scene_collection_list"):
            return False

        target = (collection_name or self.scene_name).strip() or SCENE_NAME
        resp = req.get_scene_collection_list()
        current = getattr(resp, "current_scene_collection_name", None) or getattr(
            resp, "currentSceneCollectionName", None
        )
        collections = (
            getattr(resp, "scene_collections", None)
            or getattr(resp, "sceneCollections", None)
            or []
        )

        if target not in collections:
            req.create_scene_collection(target)
            self._sleep(settle_sec)
            return True

        if current != target:
            req.set_current_scene_collection(target)
            self._sleep(settle_sec)
            return True

        return False

    def auto_configure_scene(
        self,
        capture_mode: str = "game_capture",
        mic_rnnoise: bool = True,
        *,
        mute_globals: bool = True,
    ) -> dict[str, Any]:
        """1-click setup of isolated ConnorsClippings collection, scene, sources, and Track 1/2 audio."""
        req = self._ensure_connected()

        # Switch to or create the isolated ConnorsClippings scene collection first
        self.ensure_scene_collection(self.scene_name)

        scene_list = req.get_scene_list()
        scenes = getattr(scene_list, "scenes", []) or []
        scene_names = {
            s.get("sceneName") if isinstance(s, dict) else getattr(s, "sceneName", None)
            for s in scenes
        }
        if self.scene_name not in scene_names:
            req.create_scene(self.scene_name)

        # 1. Video capture source
        if capture_mode == "window_capture":
            self._upsert_input(
                req,
                GAME_CAPTURE_SOURCE,
                "window_capture",
                {"method": 2, "cursor": True},  # 2 = Windows 10/11 Graphics Capture (WGC)
            )
        else:
            self._upsert_input(
                req,
                GAME_CAPTURE_SOURCE,
                "game_capture",
                {"capture_mode": "window", "capture_cursor": True},
            )

        # 2. Game audio source -> strictly Track 1
        self._upsert_input(
            req,
            GAME_AUDIO_SOURCE,
            "wasapi_process_output_capture",
            {},
        )
        req.set_input_audio_tracks(name=GAME_AUDIO_SOURCE, track=_track_mask("1"))

        # 3. Mic audio source -> strictly Track 2 (+ optional RNNoise filter)
        self._upsert_input(
            req,
            MIC_AUDIO_SOURCE,
            "wasapi_input_capture",
            {"device_id": "default"},
        )
        req.set_input_audio_tracks(name=MIC_AUDIO_SOURCE, track=_track_mask("2"))

        filters = getattr(req.get_source_filter_list(MIC_AUDIO_SOURCE), "filters", []) or []
        has_rnnoise = any(
            (f.get("filterName") if isinstance(f, dict) else getattr(f, "filterName", None))
            == RNNOISE_FILTER_NAME
            for f in filters
        )
        if mic_rnnoise:
            if not has_rnnoise:
                req.create_source_filter(
                    source_name=MIC_AUDIO_SOURCE,
                    filter_name=RNNOISE_FILTER_NAME,
                    filter_kind="noise_suppress_filter_v2",
                    filter_settings={"method": "rnnoise"},
                )
            else:
                req.set_source_filter_enabled(
                    source_name=MIC_AUDIO_SOURCE,
                    filter_name=RNNOISE_FILTER_NAME,
                    enabled=True,
                )
        elif has_rnnoise:
            req.set_source_filter_enabled(
                source_name=MIC_AUDIO_SOURCE,
                filter_name=RNNOISE_FILTER_NAME,
                enabled=False,
            )

        req.set_current_program_scene(self.scene_name)

        muted_globals: list[str] = []
        if mute_globals and hasattr(req, "get_special_inputs"):
            try:
                muted_globals = self.disable_global_special_inputs()
            except Exception as exc:
                logger.warning("Could not mute global special inputs: %s", exc)

        # Automatically start Replay Buffer if enabled in OBS (code 604 -> friendly Step 3 hint)
        replay_buffer_started = False
        replay_buffer_hint: Optional[str] = None
        try:
            rb = req.get_replay_buffer_status()
            if not getattr(rb, "output_active", False):
                req.start_replay_buffer()
            replay_buffer_started = True
        except OBSSDKRequestError as exc:
            if exc.code == 604:
                replay_buffer_hint = (
                    "Scene configured! Complete Step 3 in OBS to enable the Replay Buffer "
                    "(Settings -> Output -> Replay Buffer)."
                )
            else:
                replay_buffer_hint = f"Scene configured, but could not start Replay Buffer: {exc}"
        except Exception as exc:
            replay_buffer_hint = f"Scene configured, but Replay Buffer check failed: {exc}"

        return {
            "ok": True,
            "scene": self.scene_name,
            "capture_mode": capture_mode,
            "mic_rnnoise": mic_rnnoise,
            "muted_global_inputs": muted_globals,
            "replay_buffer_started": replay_buffer_started,
            "replay_buffer_hint": replay_buffer_hint,
        }

    def is_streaming_or_recording(self) -> tuple[bool, Optional[str]]:
        """Return (True, 'streaming'|'recording') if OBS is actively outputting; safe if closed."""
        try:
            req = self._ensure_connected()
        except Exception:
            return False, None

        try:
            stream = req.get_stream_status()
            if bool(getattr(stream, "output_active", False)):
                return True, "streaming"
        except Exception:
            pass

        try:
            rec = req.get_record_status()
            if bool(getattr(rec, "output_active", False)):
                return True, "recording"
        except Exception:
            pass

        return False, None

    def disable_global_special_inputs(self) -> list[str]:
        """Mute and disable all 6 tracks on any OBS global special inputs (desktop1/2, mic1-4)."""
        req = self._ensure_connected()
        special = req.get_special_inputs()
        keys = ("desktop1", "desktop2", "mic1", "mic2", "mic3", "mic4")
        disabled: list[str] = []
        off_tracks = {str(i): False for i in range(1, 7)}

        for key in keys:
            val = (
                special.get(key)
                if isinstance(special, dict)
                else getattr(special, key, None)
            )
            if isinstance(val, str) and val.strip():
                input_name = val.strip()
                if input_name in disabled:
                    continue
                try:
                    req.set_input_mute(name=input_name, muted=True)
                    req.set_input_audio_tracks(name=input_name, track=off_tracks)
                    disabled.append(input_name)
                except Exception as exc:
                    logger.warning(
                        "Failed to disable global special input %r: %s", input_name, exc
                    )
        return disabled

    def update_game_target(self, obs_window_target: str) -> None:
        """Point CC_GameCapture and CC_GameAudio at the detected responsive Steam game."""
        req = self._ensure_connected()
        req.set_input_settings(
            name=GAME_CAPTURE_SOURCE,
            settings={"window": obs_window_target},
            overlay=True,
        )
        req.set_input_settings(
            name=GAME_AUDIO_SOURCE,
            settings={"window": obs_window_target},
            overlay=True,
        )

    def save_replay_buffer_and_wait(
        self,
        *,
        timeout_sec: float = 10.0,
        fallback_duration_sec: float = 30.0,
    ) -> SavedReplayResult:
        """Trigger SaveReplayBuffer and wait up to 10s for ReplayBufferSaved."""
        req = self._ensure_connected()
        self._save_event.clear()
        self._last_saved_path = None
        self._last_saved_utc = None

        req.save_replay_buffer()

        if not self._save_event.wait(timeout=timeout_sec):
            raise TimeoutError(
                f"OBS did not emit ReplayBufferSaved within {timeout_sec:.1f}s."
            )

        saved_path = self._last_saved_path
        if not saved_path:
            # Fallback lookup in case event arrived without path
            last = req.get_last_replay_buffer_replay()
            saved_path = getattr(last, "saved_replay_path", None) or getattr(
                last, "savedReplayPath", None
            )

        if not saved_path:
            raise RuntimeError("OBS ReplayBufferSaved event did not include savedReplayPath.")

        path = Path(saved_path)
        duration = probe_mp4_duration_sec(path) or float(fallback_duration_sec)
        obs_saved_utc = self._last_saved_utc or utc_now_iso()

        return SavedReplayResult(
            path=path,
            obs_saved_utc=obs_saved_utc,
            duration_sec=duration,
            resolution=self._last_resolution,
            audio_tracks=["Game", "Mic"],
        )
