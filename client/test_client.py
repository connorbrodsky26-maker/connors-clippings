"""Automated pytest suite for Connor's Clippings Stage 2 desktop client."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest
from obsws_python.error import OBSSDKRequestError
from websockets.exceptions import ConnectionClosed
from websockets.frames import Close

CLIENT_DIR = Path(__file__).resolve().parent
if str(CLIENT_DIR) not in sys.path:
    sys.path.insert(0, str(CLIENT_DIR))

from app import ClientController  # noqa: E402
from config import AppConfig, load_config, save_config  # noqa: E402
from obs_autoconfig import (  # noqa: E402
    configure_websocket_json,
    detect_obs_encoder,
    launch_obs,
    reset_setup,
    run_one_click_setup,
    write_connors_profile,
)
from obs_manager import OBSHealth, OBSManager  # noqa: E402
from relay_client import (  # noqa: E402
    RelayClient,
    WS_CLOSE_REPLACED,
    WS_CLOSE_UNAUTHORIZED,
)
from uploader import (  # noqa: E402
    DRIVE_CHUNK_GRANULARITY,
    upload_and_ack_clip,
    upload_file_resumable,
)
from window_watcher import (  # noqa: E402
    ForegroundWindowInfo,
    WindowWatcher,
    format_obs_window_target,
)


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


# ---------------------------------------------------------------------------
# 1. State Machine & Paused Safety
# ---------------------------------------------------------------------------


class DummyHotkey:
    def __init__(self) -> None:
        self.enabled_history: list[bool] = []
        self.enabled = False

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def set_hotkey(self, key: str) -> None:
        pass

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        self.enabled_history.append(enabled)


class DummyRelayRunner:
    def __init__(self) -> None:
        self.statuses: list[str] = []
        self.is_connected = True

    def start(self, **kwargs: Any) -> None:
        pass

    def shutdown(self) -> None:
        pass

    def send_status_update(self, status: str) -> None:
        self.statuses.append(status)

    def send_trigger_clip(self) -> bool:
        return True

    def send_clip_uploaded_and_wait_ack_sync(
        self, payload: dict[str, Any], timeout: float = 15.0
    ) -> dict[str, Any]:
        return {
            "type": "clip_uploaded_ack",
            "clip_id": payload["clip_id"],
            "thread_id": "mock-thread-1",
        }


class DummyOBSManager:
    def __init__(self) -> None:
        self.health = OBSHealth(
            connected=True,
            replay_buffer_active=True,
            scene_exists=True,
            audio_tracks_ready=True,
            resolution="1920x1080",
        )
        self.stop_replay_buffer_calls = 0
        self.save_calls = 0
        self.mutations: list[str] = []

    def poll_health(self) -> OBSHealth:
        return self.health

    def disconnect(self) -> None:
        pass

    def update_connection(
        self, host: str, port: int, password: str, scene_name: Optional[str] = None
    ) -> None:
        pass

    def stop_replay_buffer(self) -> None:
        self.stop_replay_buffer_calls += 1

    def update_game_target(self, target: str) -> None:
        self.mutations.append(f"target:{target}")

    def save_replay_buffer_and_wait(self, **kwargs: Any) -> Any:
        self.save_calls += 1
        raise AssertionError("save_replay_buffer_and_wait should not run while paused")


def test_state_machine_and_paused_safety(tmp_path: Path) -> None:
    obs = DummyOBSManager()
    hk = DummyHotkey()
    relay = DummyRelayRunner()
    cfg = AppConfig(player_name="Connor", room_secret="secret", auto_lock_game=False)

    ctrl = ClientController(
        cfg,
        obs_manager=obs,  # type: ignore[arg-type]
        hotkey_manager=hk,  # type: ignore[arg-type]
        relay_runner=relay,  # type: ignore[arg-type]
        user_config_path=tmp_path / "config.json",
    )

    # Initial poll: OBS ok, but relay not yet marked connected -> not_ready
    ctrl.poll_once()
    assert ctrl.current_state == "not_ready"
    assert hk.enabled is False

    # Relay connects with all OBS checks green -> ready
    ctrl._on_relay_connected()
    assert ctrl.current_state == "ready"
    assert hk.enabled is True
    assert relay.statuses[-1] == "ready"

    # Toggle OFF (Paused): disables hotkey, sends "paused", never touches OBS
    snap = ctrl.set_armed(False)
    assert snap["state"] == "paused"
    assert ctrl.current_state == "paused"
    assert hk.enabled is False
    assert relay.statuses[-1] == "paused"
    assert obs.stop_replay_buffer_calls == 0
    assert obs.mutations == []

    # Incoming clip_now while paused MUST be ignored
    ctrl._on_clip_now({"type": "clip_now", "clip_id": "clip_123"})
    assert obs.save_calls == 0

    # If Replay Buffer stops while Armed -> drops to not_ready
    obs.health.replay_buffer_active = False
    ctrl.set_armed(True)
    assert ctrl.current_state == "not_ready"
    assert hk.enabled is False
    assert relay.statuses[-1] == "not_ready"


def test_obs_manager_auto_configure_and_replay_event(tmp_path: Path) -> None:
    calls: list[tuple[str, Any]] = []
    registered_cb: dict[str, Any] = {}

    @dataclass
    class FakeResp:
        output_active: bool = True
        scenes: Any = None
        inputs: Any = None
        filters: Any = None
        output_width: int = 1920
        output_height: int = 1080
        input_audio_tracks: Any = None

    class FakeReqClient:
        def __init__(self, **kw: Any) -> None:
            self.scenes: list[dict[str, str]] = []
            self.inputs: list[dict[str, str]] = []
            self.tracks: dict[str, dict[str, bool]] = {}
            self.filters: dict[str, list[dict[str, str]]] = {}

        def get_scene_list(self) -> FakeResp:
            return FakeResp(scenes=list(self.scenes))

        def create_scene(self, name: str) -> None:
            calls.append(("create_scene", name))
            self.scenes.append({"sceneName": name})

        def get_input_list(self) -> FakeResp:
            return FakeResp(inputs=list(self.inputs))

        def create_input(self, **kw: Any) -> None:
            calls.append(("create_input", kw["inputName"], kw["inputKind"]))
            self.inputs.append({"inputName": kw["inputName"], "inputKind": kw["inputKind"]})

        def set_input_settings(self, **kw: Any) -> None:
            calls.append(("set_input_settings", kw["name"], kw["settings"]))

        def set_input_audio_tracks(self, name: str, track: dict[str, bool]) -> None:
            calls.append(("set_input_audio_tracks", name, track))
            self.tracks[name] = track

        def get_input_audio_tracks(self, name: str) -> FakeResp:
            return FakeResp(input_audio_tracks=self.tracks[name])

        def get_source_filter_list(self, name: str) -> FakeResp:
            return FakeResp(filters=self.filters.get(name, []))

        def create_source_filter(self, **kw: Any) -> None:
            calls.append(("create_source_filter", kw["source_name"], kw["filter_kind"]))
            self.filters.setdefault(kw["source_name"], []).append(
                {"filterName": kw["filter_name"]}
            )

        def set_current_program_scene(self, name: str) -> None:
            calls.append(("set_current_program_scene", name))

        def get_replay_buffer_status(self) -> FakeResp:
            return FakeResp(output_active=True)

        def get_video_settings(self) -> FakeResp:
            return FakeResp()

        def save_replay_buffer(self) -> None:
            cb = registered_cb["fn"]

            @dataclass
            class EvData:
                saved_replay_path: str

            dummy_mp4 = tmp_path / "replay.mp4"
            dummy_mp4.write_bytes(b"ftypmp42")
            cb(EvData(saved_replay_path=str(dummy_mp4)))

        def disconnect(self) -> None:
            pass

    class FakeCallback:
        def register(self, fn: Any) -> None:
            registered_cb["fn"] = fn

    class FakeEventClient:
        def __init__(self, **kw: Any) -> None:
            self.callback = FakeCallback()

        def disconnect(self) -> None:
            pass

    mgr = OBSManager(
        req_client_factory=lambda **kw: FakeReqClient(**kw),
        event_client_factory=lambda **kw: FakeEventClient(**kw),
    )

    res = mgr.auto_configure_scene(capture_mode="game_capture", mic_rnnoise=True)
    assert res["ok"] is True
    assert res["replay_buffer_started"] is True

    health = mgr.poll_health()
    assert health.connected is True
    assert health.replay_buffer_active is True
    assert health.replay_buffer_available is True
    assert health.scene_exists is True
    assert health.audio_tracks_ready is True

    saved = mgr.save_replay_buffer_and_wait(timeout_sec=2.0, fallback_duration_sec=30.0)
    assert saved.path == tmp_path / "replay.mp4"
    assert saved.duration_sec == 30.0
    assert saved.obs_saved_utc.endswith("Z")


def test_obs_code_604_keeps_connection_alive() -> None:
    counts = {"req_created": 0, "event_created": 0, "disconnect": 0}

    @dataclass
    class FakeResp:
        scenes: Any = None
        inputs: Any = None
        filters: Any = None
        output_width: int = 1920
        output_height: int = 1080
        input_audio_tracks: Any = None

    class FakeReq604:
        def __init__(self, **kw: Any) -> None:
            counts["req_created"] += 1
            self.scenes: list[dict[str, str]] = []
            self.inputs: list[dict[str, str]] = []
            self.tracks: dict[str, dict[str, bool]] = {}

        def get_scene_list(self) -> FakeResp:
            return FakeResp(scenes=list(self.scenes))

        def create_scene(self, name: str) -> None:
            self.scenes.append({"sceneName": name})

        def get_input_list(self) -> FakeResp:
            return FakeResp(inputs=list(self.inputs))

        def create_input(self, **kw: Any) -> None:
            self.inputs.append({"inputName": kw["inputName"], "inputKind": kw["inputKind"]})

        def set_input_settings(self, **kw: Any) -> None:
            pass

        def set_input_audio_tracks(self, name: str, track: dict[str, bool]) -> None:
            self.tracks[name] = track

        def get_input_audio_tracks(self, name: str) -> FakeResp:
            return FakeResp(input_audio_tracks=self.tracks[name])

        def get_source_filter_list(self, name: str) -> FakeResp:
            return FakeResp(filters=[])

        def create_source_filter(self, **kw: Any) -> None:
            pass

        def set_current_program_scene(self, name: str) -> None:
            pass

        def get_video_settings(self) -> FakeResp:
            return FakeResp()

        def get_replay_buffer_status(self) -> FakeResp:
            raise OBSSDKRequestError(
                "GetReplayBufferStatus", 604, "Replay buffer is not available"
            )

        def disconnect(self) -> None:
            counts["disconnect"] += 1

    class FakeCallback:
        def register(self, fn: Any) -> None:
            pass

    class FakeEventClient:
        def __init__(self, **kw: Any) -> None:
            counts["event_created"] += 1
            self.callback = FakeCallback()

        def disconnect(self) -> None:
            counts["disconnect"] += 1

    mgr = OBSManager(
        req_client_factory=lambda **kw: FakeReq604(**kw),
        event_client_factory=lambda **kw: FakeEventClient(**kw),
        tcp_probe_fn=lambda _h, _p, _t: True,
    )

    # Multiple poll_health calls returning 604 must keep connected=True without reconnecting
    h1 = mgr.poll_health()
    h2 = mgr.poll_health()
    assert h1.connected is True
    assert h1.replay_buffer_active is False
    assert h1.replay_buffer_available is False
    assert h2.connected is True
    assert counts["req_created"] == 1
    assert counts["event_created"] == 1
    assert counts["disconnect"] == 0

    # start_replay_buffer_detailed returns friendly Step 3 hint without disconnecting
    started, err = mgr.start_replay_buffer_detailed()
    assert started is False
    assert err is not None and "Step 3" in err
    assert counts["disconnect"] == 0

    # auto_configure_scene succeeds and returns Step 3 hint for code 604
    cfg_res = mgr.auto_configure_scene(capture_mode="game_capture", mic_rnnoise=False)
    assert cfg_res["ok"] is True
    assert cfg_res["replay_buffer_started"] is False
    assert cfg_res["replay_buffer_hint"] is not None
    assert "Step 3" in cfg_res["replay_buffer_hint"]

    # Fast TCP probe returning False skips ReqClient entirely
    closed_mgr = OBSManager(
        req_client_factory=lambda **kw: (_ for _ in ()).throw(
            AssertionError("ReqClient should not be created when TCP probe is False")
        ),
        tcp_probe_fn=lambda _h, _p, _t: False,
    )
    closed_health = closed_mgr.poll_health()
    assert closed_health.connected is False


# ---------------------------------------------------------------------------
# 2. Process Blacklist & Hang / Stability Filter
# ---------------------------------------------------------------------------


def test_window_watcher_blacklist_and_hang_stability() -> None:
    clock = FakeClock()
    current: dict[str, Optional[ForegroundWindowInfo]] = {"win": None}
    watcher = WindowWatcher(
        inspect_fn=lambda: current["win"],
        clock=clock,
        stability_seconds=2.0,
        is_pid_alive_fn=lambda _pid: True,
    )

    # Blacklisted processes (case-insensitive) must always be ignored (even inside a folder)
    for bad_exe in ("r2modman.exe", "conhost.exe", "steamwebhelper.exe", "Discord.exe"):
        current["win"] = ForegroundWindowInfo(
            hwnd=10,
            title="Launcher",
            window_class="Win",
            exe_name=bad_exe,
            is_hung=False,
            exe_path=rf"C:\Program Files (x86)\Steam\steamapps\common\ModTool\{bad_exe}",
            pid=101,
        )
        assert watcher.is_blacklisted(bad_exe) is True
        assert watcher.poll_once() is None
        clock.advance(5.0)
        assert watcher.poll_once() is None

    # Arbitrary desktop apps outside game library folders must be ignored
    for desktop_exe, desktop_path in (
        ("SearchHost.exe", r"C:\Windows\SystemApps\MicrosoftWindows.Client.CBS\SearchHost.exe"),
        ("Gemini.exe", r"C:\Users\conno\AppData\Local\Programs\Gemini\Gemini.exe"),
        ("Antigravity.exe", r"C:\Users\conno\AppData\Local\Programs\Antigravity\Antigravity.exe"),
    ):
        current["win"] = ForegroundWindowInfo(
            hwnd=20,
            title="Desktop App",
            window_class="Chrome_WidgetWin_1",
            exe_name=desktop_exe,
            is_hung=False,
            exe_path=desktop_path,
            pid=202,
        )
        assert watcher.poll_once() is None
        clock.advance(5.0)
        assert watcher.poll_once() is None

    # Lethal Company while hung (heavy modpack load) must be ignored
    steam_lethal_path = r"C:\Program Files (x86)\Steam\steamapps\common\Lethal Company\Lethal Company.exe"
    current["win"] = ForegroundWindowInfo(
        hwnd=99,
        title="Lethal Company",
        window_class="UnityWndClass",
        exe_name="Lethal Company.exe",
        is_hung=True,
        exe_path=steam_lethal_path,
        pid=990,
    )
    assert watcher.poll_once() is None
    clock.advance(5.0)
    assert watcher.poll_once() is None

    # Responsive Lethal Company under \steamapps\common\: requires 2s stability before locking
    current["win"] = ForegroundWindowInfo(
        hwnd=99,
        title="Lethal Company",
        window_class="UnityWndClass",
        exe_name="Lethal Company.exe",
        is_hung=False,
        exe_path=steam_lethal_path,
        pid=990,
    )
    assert watcher.poll_once() is None  # t=0 candidate started
    clock.advance(1.5)
    assert watcher.poll_once() is None  # only 1.5s elapsed
    clock.advance(0.6)
    locked = watcher.poll_once()  # 2.1s elapsed -> locked!
    assert locked is not None
    assert locked.exe_name == "Lethal Company.exe"
    assert (
        format_obs_window_target(locked)
        == "Lethal Company:UnityWndClass:Lethal Company.exe"
    )

    # Subsequent poll on the same locked window returns None (no redundant OBS updates)
    assert watcher.poll_once() is None


def test_window_watcher_sticky_lock_and_extra_game_exes() -> None:
    clock = FakeClock()
    alive_pids: set[int] = {4242, 5555}
    current: dict[str, Optional[ForegroundWindowInfo]] = {
        "win": ForegroundWindowInfo(
            hwnd=100,
            title="Lethal Company",
            window_class="UnityWndClass",
            exe_name="Lethal Company.exe",
            is_hung=False,
            exe_path=r"D:\SteamLibrary\steamapps\common\Lethal Company\Lethal Company.exe",
            pid=4242,
        )
    }

    watcher = WindowWatcher(
        inspect_fn=lambda: current["win"],
        clock=clock,
        stability_seconds=2.0,
        extra_game_exes="MyIndieGame.exe, OtherGame.exe",
        is_pid_alive_fn=lambda pid: pid in alive_pids,
    )

    # Lock onto Steam game
    assert watcher.poll_once() is None
    clock.advance(2.5)
    locked = watcher.poll_once()
    assert locked is not None
    assert locked.pid == 4242

    # Alt-tab to Discord, SearchHost, Gemini -> sticky lock MUST stay on Lethal Company
    for alt_exe, alt_path in (
        ("Discord.exe", r"C:\Users\conno\AppData\Local\Discord\Discord.exe"),
        ("SearchHost.exe", r"C:\Windows\SystemApps\SearchHost.exe"),
        ("Gemini.exe", r"C:\Users\conno\AppData\Local\Gemini\Gemini.exe"),
    ):
        current["win"] = ForegroundWindowInfo(
            hwnd=300,
            title="Alt-Tabbed App",
            window_class="Chrome_WidgetWin_1",
            exe_name=alt_exe,
            is_hung=False,
            exe_path=alt_path,
            pid=9001,
        )
        assert watcher.poll_once() is None
        clock.advance(5.0)
        assert watcher.poll_once() is None
        assert watcher.locked_target is not None
        assert watcher.locked_target.exe_name == "Lethal Company.exe"
        assert watcher.locked_target.pid == 4242

    # Once game PID 4242 exits, sticky lock clears cleanly
    alive_pids.discard(4242)
    assert watcher.poll_once() is None
    assert watcher.locked_target is None

    # Custom non-library game listed in extra_game_exes is accepted
    current["win"] = ForegroundWindowInfo(
        hwnd=500,
        title="My Indie Game",
        window_class="SDL_app",
        exe_name="MyIndieGame.exe",
        is_hung=False,
        exe_path=r"D:\CustomGames\MyIndieGame.exe",
        pid=5555,
    )
    assert watcher.poll_once() is None
    clock.advance(2.1)
    custom_locked = watcher.poll_once()
    assert custom_locked is not None
    assert custom_locked.exe_name == "MyIndieGame.exe"


def test_auto_configure_scene_creates_and_switches_collection() -> None:
    def _run_case(initial_collections: list[str], initial_current: str) -> tuple[list[tuple[str, Any]], list[float]]:
        call_order: list[tuple[str, Any]] = []
        sleeps: list[float] = []

        @dataclass
        class FakeResp:
            output_active: bool = True
            scenes: Any = None
            inputs: Any = None
            filters: Any = None
            output_width: int = 1920
            output_height: int = 1080
            input_audio_tracks: Any = None
            current_scene_collection_name: str = ""
            scene_collections: Any = None
            desktop1: Optional[str] = "Desktop Audio"
            mic1: Optional[str] = "Mic/Aux"

        class CollectionReqClient:
            def __init__(self, **kw: Any) -> None:
                self.collections = list(initial_collections)
                self.current_collection = initial_current
                self.scenes_by_col: dict[str, list[dict[str, str]]] = {
                    col: [] for col in self.collections
                }
                self.inputs: list[dict[str, str]] = []

            def get_scene_collection_list(self) -> FakeResp:
                call_order.append(("get_scene_collection_list", self.current_collection))
                return FakeResp(
                    current_scene_collection_name=self.current_collection,
                    scene_collections=list(self.collections),
                )

            def create_scene_collection(self, name: str) -> None:
                call_order.append(("create_scene_collection", name))
                self.collections.append(name)
                self.current_collection = name
                self.scenes_by_col[name] = []

            def set_current_scene_collection(self, name: str) -> None:
                call_order.append(("set_current_scene_collection", name))
                self.current_collection = name

            def get_scene_list(self) -> FakeResp:
                return FakeResp(scenes=self.scenes_by_col.get(self.current_collection, []))

            def create_scene(self, name: str) -> None:
                call_order.append(("create_scene", (self.current_collection, name)))
                self.scenes_by_col.setdefault(self.current_collection, []).append(
                    {"sceneName": name}
                )

            def get_input_list(self) -> FakeResp:
                return FakeResp(inputs=list(self.inputs))

            def create_input(self, **kw: Any) -> None:
                call_order.append(("create_input", (self.current_collection, kw["inputName"])))
                self.inputs.append({"inputName": kw["inputName"], "inputKind": kw["inputKind"]})

            def set_input_settings(self, **kw: Any) -> None:
                pass

            def set_input_audio_tracks(self, name: str, track: dict[str, bool]) -> None:
                call_order.append(("set_input_audio_tracks", name, track))

            def get_source_filter_list(self, name: str) -> FakeResp:
                return FakeResp(filters=[])

            def create_source_filter(self, **kw: Any) -> None:
                pass

            def set_current_program_scene(self, name: str) -> None:
                call_order.append(("set_current_program_scene", name))

            def get_special_inputs(self) -> FakeResp:
                return FakeResp()

            def set_input_mute(self, name: str, muted: bool) -> None:
                call_order.append(("set_input_mute", name, muted))

            def get_replay_buffer_status(self) -> FakeResp:
                return FakeResp(output_active=True)

            def disconnect(self) -> None:
                pass

        mgr = OBSManager(
            req_client_factory=lambda **kw: CollectionReqClient(**kw),
            event_client_factory=lambda **kw: type(
                "Ev", (), {"callback": type("Cb", (), {"register": lambda *a: None})(), "disconnect": lambda *a: None}
            )(),
            tcp_probe_fn=lambda _h, _p, _t: True,
            sleep_fn=lambda s: sleeps.append(s),
        )
        res = mgr.auto_configure_scene(capture_mode="game_capture", mic_rnnoise=False)
        assert res["ok"] is True
        return call_order, sleeps

    # Case A: ConnorsClippings collection does not exist yet -> created BEFORE scene & sources
    calls_a, sleeps_a = _run_case(["Untitled"], "Untitled")
    assert sleeps_a == [1.0]
    names_a = [c[0] for c in calls_a]
    assert "create_scene_collection" in names_a
    assert "set_current_scene_collection" not in names_a
    assert names_a.index("create_scene_collection") < names_a.index("create_scene")
    assert names_a.index("create_scene_collection") < names_a.index("create_input")
    assert ("create_scene", ("ConnorsClippings", "ConnorsClippings")) in calls_a
    assert ("create_input", ("ConnorsClippings", "CC_GameCapture")) in calls_a
    assert ("set_input_mute", "Desktop Audio", True) in calls_a
    assert ("set_input_mute", "Mic/Aux", True) in calls_a

    # Case B: ConnorsClippings collection already exists while Untitled is active -> switches first
    calls_b, sleeps_b = _run_case(["Untitled", "ConnorsClippings"], "Untitled")
    assert sleeps_b == [1.0]
    names_b = [c[0] for c in calls_b]
    assert "create_scene_collection" not in names_b
    assert ("set_current_scene_collection", "ConnorsClippings") in calls_b
    assert names_b.index("set_current_scene_collection") < names_b.index("create_scene")


# ---------------------------------------------------------------------------
# 3. RelayClient Close Codes (4001 / 4003) & Backoff
# ---------------------------------------------------------------------------


class _FakeWS:
    def __init__(self, script: list[Any], sent: list[dict[str, Any]]) -> None:
        self._script = list(script)
        self._sent = sent
        self.close_code: Optional[int] = None

    async def __aenter__(self) -> "_FakeWS":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    async def send(self, raw: str) -> None:
        self._sent.append(json.loads(raw))

    async def recv(self) -> str:
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return json.dumps(item)

    async def close(self) -> None:
        pass


@pytest.mark.parametrize(
    "terminal_code", [WS_CLOSE_UNAUTHORIZED, WS_CLOSE_REPLACED]
)
def test_relay_client_stops_on_4001_and_4003(terminal_code: int) -> None:
    async def _run() -> None:
        attempts = 0
        sent: list[dict[str, Any]] = []
        fatal_codes: list[int] = []
        sleeps: list[float] = []

        def fake_connect(_url: str) -> _FakeWS:
            nonlocal attempts
            attempts += 1
            exc = ConnectionClosed(Close(terminal_code, "terminal"), None)
            return _FakeWS([exc], sent)

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        client = RelayClient(
            ws_url="ws://localhost:8000/ws",
            room_secret="bad-or-dup",
            player_name="Connor",
            initial_status="ready",
            on_fatal_disconnect=lambda code, _reason: fatal_codes.append(code),
            connect_fn=fake_connect,
            sleep_fn=fake_sleep,
            heartbeat_interval_sec=60.0,
        )
        await client.run()

        assert attempts == 1  # MUST NOT reconnect
        assert fatal_codes == [terminal_code]
        assert client.stopped_by_terminal_code == terminal_code
        assert sleeps == []
        assert sent[0] == {
            "type": "hello",
            "secret": "bad-or-dup",
            "player_name": "Connor",
            "status": "ready",
        }

    asyncio.run(_run())


def test_relay_client_reconnects_on_transient_disconnect() -> None:
    async def _run() -> None:
        attempts = 0
        sleeps: list[float] = []
        sent: list[dict[str, Any]] = []

        def fake_connect(_url: str) -> _FakeWS:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return _FakeWS([ConnectionClosed(Close(1006, "network drop"), None)], sent)
            return _FakeWS(
                [
                    {"type": "presence_update", "players": []},
                    ConnectionClosed(Close(WS_CLOSE_REPLACED, "done"), None),
                ],
                sent,
            )

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        client = RelayClient(
            ws_url="ws://localhost:8000/ws",
            room_secret="secret",
            player_name="Connor",
            connect_fn=fake_connect,
            sleep_fn=fake_sleep,
            initial_backoff_sec=1.0,
            heartbeat_interval_sec=60.0,
        )
        await client.run()

        assert attempts == 2
        assert sleeps == [1.0]
        assert client.stopped_by_terminal_code == WS_CLOSE_REPLACED

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Resumable Upload Chunk Alignment & Safe Auto-Delete
# ---------------------------------------------------------------------------


def test_uploader_chunk_alignment_and_retry(tmp_path: Path) -> None:
    # 600 KiB file uploaded in 256 KiB chunks -> 3 chunks (256 KiB, 256 KiB, 88 KiB)
    payload_bytes = b"A" * (DRIVE_CHUNK_GRANULARITY * 2 + 88 * 1024)
    clip_file = tmp_path / "clip.mp4"
    clip_file.write_bytes(payload_bytes)

    # Reject non-256 KiB aligned chunk sizes
    with pytest.raises(ValueError):
        upload_file_resumable(clip_file, "https://upload.example/resumable", chunk_size=100_000)

    seen_ranges: list[str] = []
    put_attempt = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal put_attempt
        put_attempt += 1
        cr = request.headers["Content-Range"]
        seen_ranges.append(cr)
        if cr.startswith("bytes 0-"):
            return httpx.Response(308, headers={"Range": f"bytes=0-{DRIVE_CHUNK_GRANULARITY - 1}"})
        if cr.startswith(f"bytes {DRIVE_CHUNK_GRANULARITY}-") and put_attempt == 2:
            # Simulate transient 503 on second chunk -> triggers offset query + retry
            return httpx.Response(503)
        if cr.startswith("bytes */"):
            return httpx.Response(308, headers={"Range": f"bytes=0-{DRIVE_CHUNK_GRANULARITY - 1}"})
        if cr.startswith(f"bytes {DRIVE_CHUNK_GRANULARITY}-"):
            return httpx.Response(
                308, headers={"Range": f"bytes=0-{DRIVE_CHUNK_GRANULARITY * 2 - 1}"}
            )
        return httpx.Response(200, json={"id": "drive_file_123"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res = upload_file_resumable(
            clip_file,
            "https://upload.example/resumable",
            chunk_size=DRIVE_CHUNK_GRANULARITY,
            client=client,
            sleep_fn=lambda _s: None,
        )

    assert res.drive_file_id == "drive_file_123"
    assert res.drive_url == "https://drive.google.com/file/d/drive_file_123/view"
    total = len(payload_bytes)
    assert seen_ranges[0] == f"bytes 0-{DRIVE_CHUNK_GRANULARITY - 1}/{total}"
    assert seen_ranges[-1] == f"bytes {DRIVE_CHUNK_GRANULARITY * 2}-{total - 1}/{total}"


def test_safe_auto_delete_rules(tmp_path: Path) -> None:
    def _mock_drive_transport(drive_ok: bool) -> httpx.Client:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                return httpx.Response(200, json={"ok": True, "uploadUrl": "https://drive.test/up"})
            if not drive_ok:
                return httpx.Response(403, text="Forbidden")
            return httpx.Response(200, json={"id": "drv_ok_99"})

        return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)

    # Case A: Drive upload fails -> local file MUST be preserved
    f_drive_fail = tmp_path / "fail_drive.mp4"
    f_drive_fail.write_bytes(b"video-data")
    with _mock_drive_transport(drive_ok=False) as http_client:
        out_a = upload_and_ack_clip(
            file_path=f_drive_fail,
            clip_id="clip_1",
            player_name="Connor",
            obs_saved_utc="2026-12-11T20:00:00.000Z",
            duration_sec=30.0,
            resolution="1920x1080",
            audio_tracks=["Game", "Mic"],
            apps_script_url="https://script.google.com/macros/s/abc/exec",
            upload_secret="sec",
            keep_local_copy=False,
            send_clip_uploaded_fn=lambda _p: {"type": "clip_uploaded_ack"},
            client=http_client,
        )
    assert out_a.success is False
    assert out_a.deleted_local_file is False
    assert f_drive_fail.exists() is True

    # Case B: Drive succeeds, but relay ack fails -> local file MUST be preserved
    f_ack_fail = tmp_path / "fail_ack.mp4"
    f_ack_fail.write_bytes(b"video-data")
    with _mock_drive_transport(drive_ok=True) as http_client:
        out_b = upload_and_ack_clip(
            file_path=f_ack_fail,
            clip_id="clip_2",
            player_name="Connor",
            obs_saved_utc="2026-12-11T20:00:00.000Z",
            duration_sec=30.0,
            resolution="1920x1080",
            audio_tracks=["Game", "Mic"],
            apps_script_url="https://script.google.com/macros/s/abc/exec",
            upload_secret="sec",
            keep_local_copy=False,
            send_clip_uploaded_fn=lambda _p: (_ for _ in ()).throw(TimeoutError("no ack")),
            client=http_client,
        )
    assert out_b.success is False
    assert out_b.deleted_local_file is False
    assert f_ack_fail.exists() is True

    # Case C: Both succeed, keep_local_copy=True -> local file preserved
    f_keep = tmp_path / "keep_local.mp4"
    f_keep.write_bytes(b"video-data")
    with _mock_drive_transport(drive_ok=True) as http_client:
        out_c = upload_and_ack_clip(
            file_path=f_keep,
            clip_id="clip_3",
            player_name="Connor",
            obs_saved_utc="2026-12-11T20:00:00.000Z",
            duration_sec=30.0,
            resolution="1920x1080",
            audio_tracks=["Game", "Mic"],
            apps_script_url="https://script.google.com/macros/s/abc/exec",
            upload_secret="sec",
            keep_local_copy=True,
            send_clip_uploaded_fn=lambda p: {
                "type": "clip_uploaded_ack",
                "clip_id": p["clip_id"],
                "thread_id": "thr-1",
            },
            client=http_client,
        )
    assert out_c.success is True
    assert out_c.deleted_local_file is False
    assert f_keep.exists() is True

    # Case D: Both succeed and keep_local_copy=False -> local file deleted
    f_del = tmp_path / "auto_delete.mp4"
    f_del.write_bytes(b"video-data")
    with _mock_drive_transport(drive_ok=True) as http_client:
        out_d = upload_and_ack_clip(
            file_path=f_del,
            clip_id="clip_4",
            player_name="Connor",
            obs_saved_utc="2026-12-11T20:00:00.000Z",
            duration_sec=30.0,
            resolution="1920x1080",
            audio_tracks=["Game", "Mic"],
            apps_script_url="https://script.google.com/macros/s/abc/exec",
            upload_secret="sec",
            keep_local_copy=False,
            send_clip_uploaded_fn=lambda p: {
                "type": "clip_uploaded_ack",
                "clip_id": p["clip_id"],
                "thread_id": "thr-1",
            },
            client=http_client,
        )
    assert out_d.success is True
    assert out_d.deleted_local_file is True
    assert out_d.thread_id == "thr-1"
    assert f_del.exists() is False


# ---------------------------------------------------------------------------
# 5. Config Merging (Pre-baked defaults.json + User Overrides)
# ---------------------------------------------------------------------------


def test_config_defaults_and_user_override(tmp_path: Path) -> None:
    defaults_file = tmp_path / "defaults.json"
    user_file = tmp_path / "user_config.json"

    defaults_file.write_text(
        json.dumps(
            {
                "relay_ws_url": "wss://baked-relay.onrender.com/ws",
                "apps_script_url": "https://script.google.com/macros/s/baked/exec",
                "room_secret": "baked-secret",
                "obs_port": 4455,
            }
        ),
        encoding="utf-8",
    )
    # User sets player_name and leaves room_secret blank -> baked secret must remain
    user_file.write_text(
        json.dumps({"player_name": "Alex", "room_secret": "", "keep_local_copy": True}),
        encoding="utf-8",
    )

    cfg = load_config(defaults_path=defaults_file, user_config_path=user_file)
    assert cfg.player_name == "Alex"
    assert cfg.relay_ws_url == "wss://baked-relay.onrender.com/ws"
    assert cfg.room_secret == "baked-secret"
    assert cfg.effective_upload_secret == "baked-secret"
    assert cfg.keep_local_copy is True

    cfg.chime_enabled = False
    save_config(cfg, user_config_path=user_file)
    reloaded = load_config(defaults_path=defaults_file, user_config_path=user_file)
    assert reloaded.chime_enabled is False


# ---------------------------------------------------------------------------
# 6. 1-Click OBS Auto-Setup (Non-Destructive, Isolated, Mocked)
# ---------------------------------------------------------------------------


def test_configure_websocket_json_backup_and_preserve(tmp_path: Path) -> None:
    obs_appdata = tmp_path / "obs-studio"
    ws_dir = obs_appdata / "plugin_config" / "obs-websocket"
    ws_dir.mkdir(parents=True)
    ws_cfg = ws_dir / "config.json"

    # Case A: Existing enabled Stream Deck WebSocket config must be backed up and preserved
    original = {
        "server_enabled": True,
        "server_port": 4466,
        "auth_required": True,
        "server_password": "stream-deck-password",
        "alerts_enabled": True,
    }
    ws_cfg.write_text(json.dumps(original), encoding="utf-8")

    res_a = configure_websocket_json(obs_appdata)
    assert res_a["preserved"] is True
    assert res_a["server_port"] == 4466
    assert res_a["auth_required"] is True
    assert res_a["server_password"] == "stream-deck-password"
    assert (ws_dir / "config.json.bak").is_file()
    assert json.loads((ws_dir / "config.json.bak").read_text(encoding="utf-8")) == original
    assert json.loads(ws_cfg.read_text(encoding="utf-8")) == original

    # Case B: Unconfigured / disabled WebSocket gets backed up and enabled on 4455 (auth off)
    disabled_original = {"server_enabled": False, "first_load": False}
    ws_cfg.write_text(json.dumps(disabled_original), encoding="utf-8")
    res_b = configure_websocket_json(obs_appdata)
    assert res_b["preserved"] is False
    assert res_b["server_port"] == 4455
    assert res_b["auth_required"] is False
    updated = json.loads(ws_cfg.read_text(encoding="utf-8"))
    assert updated["server_enabled"] is True
    assert updated["server_port"] == 4455
    assert updated["auth_required"] is False
    assert updated["first_load"] is False


def test_write_connors_profile_isolated_and_encoder_detection(tmp_path: Path) -> None:
    obs_appdata = tmp_path / "obs-studio"
    untitled_dir = obs_appdata / "basic" / "profiles" / "Untitled"
    untitled_dir.mkdir(parents=True)
    untitled_ini = untitled_dir / "basic.ini"
    untitled_content = "[General]\nName=Untitled\n[Output]\nMode=Simple\n"
    untitled_ini.write_text(untitled_content, encoding="utf-8")

    # Encoder detection mapping
    assert detect_obs_encoder(gpu_query_fn=lambda: ["NVIDIA GeForce RTX 4070"]) == "obs_nvenc_h264_tex"
    assert detect_obs_encoder(gpu_query_fn=lambda: ["AMD Radeon RX 7800 XT"]) == "h264_texture_amf"
    assert detect_obs_encoder(gpu_query_fn=lambda: ["Intel(R) Arc(TM) A770"]) == "obs_qsv11_v2"
    assert detect_obs_encoder(gpu_query_fn=lambda: []) == "obs_x264"

    clips_dir = tmp_path / "Videos" / "ConnorsClippings"
    encoder = detect_obs_encoder(
        obs_appdata, gpu_query_fn=lambda: ["NVIDIA GeForce RTX 3080"]
    )
    ini_path = write_connors_profile(obs_appdata, encoder, clips_dir)

    assert ini_path == obs_appdata / "basic" / "profiles" / "ConnorsClippings" / "basic.ini"
    text = ini_path.read_text(encoding="utf-8")
    assert "Name=ConnorsClippings" in text
    assert "Mode=Advanced" in text
    assert "RecType=Standard" in text
    assert "RecFormat2=fragmented_mp4" in text
    assert "RecTracks=3" in text
    assert "RecRB=true" in text
    assert "RecRBTime=30" in text
    assert "RecRBSize=512" in text
    assert "RecEncoder=obs_nvenc_h264_tex" in text
    assert "FPSCommon=60" in text
    assert "ChannelSetup=Stereo" in text
    assert "SampleRate=48000" in text

    # Existing personal profile MUST remain untouched
    assert untitled_ini.read_text(encoding="utf-8") == untitled_content


def test_launch_obs_cwd_and_args(tmp_path: Path) -> None:
    obs_bin = tmp_path / "obs-studio" / "bin" / "64bit" / "obs64.exe"
    obs_bin.parent.mkdir(parents=True)
    obs_bin.write_bytes(b"")

    captured: list[tuple[list[str], str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> str:
        captured.append((cmd, kwargs["cwd"]))
        return "proc"

    launch_obs(obs_bin, minimized=False, popen_fn=fake_popen)
    launch_obs(obs_bin, minimized=True, popen_fn=fake_popen)

    cmd1, cwd1 = captured[0]
    assert cwd1 == str(obs_bin.parent)
    assert cmd1 == [
        str(obs_bin),
        "--profile",
        "ConnorsClippings",
        "--collection",
        "ConnorsClippings",
        "--startreplaybuffer",
    ]

    cmd2, cwd2 = captured[1]
    assert cwd2 == str(obs_bin.parent)
    assert "--minimize-to-tray" in cmd2


def test_run_one_click_setup_abort_and_special_inputs(tmp_path: Path) -> None:
    obs_appdata = tmp_path / "obs-studio"
    clips_dir = tmp_path / "Videos" / "ConnorsClippings"
    obs_bin = tmp_path / "obs64.exe"
    obs_bin.write_bytes(b"")

    # 1. Safe abort if OBS is actively recording or streaming
    class RecordingReqClient:
        def get_stream_status(self) -> Any:
            return type("Resp", (), {"output_active": False})()

        def get_record_status(self) -> Any:
            return type("Resp", (), {"output_active": True})()

        def disconnect(self) -> None:
            pass

    rec_mgr = OBSManager(
        req_client_factory=lambda **kw: RecordingReqClient(),
        event_client_factory=lambda **kw: type(
            "Ev", (), {"callback": type("Cb", (), {"register": lambda *a: None})(), "disconnect": lambda *a: None}
        )(),
        tcp_probe_fn=lambda _h, _p, _t: True,
    )
    killed: list[Any] = []
    from obs_autoconfig import gracefully_close_obs

    abort_res = run_one_click_setup(
        rec_mgr,
        obs_appdata=obs_appdata,
        clips_dir=clips_dir,
        find_obs_fn=lambda: obs_bin,
        close_obs_fn=lambda mgr: gracefully_close_obs(
            mgr,
            is_running_fn=lambda: True,
            run_fn=lambda cmd, **kw: killed.append(cmd),
        ),
        launch_obs_fn=lambda *a, **kw: (_ for _ in ()).throw(
            AssertionError("OBS should not be launched after safe abort")
        ),
    )
    assert abort_res["ok"] is False
    assert "recording" in abort_res["error"].lower()
    assert killed == []
    assert not (obs_appdata / "basic" / "profiles" / "ConnorsClippings" / "basic.ini").exists()

    # 2. Full success path: creates profile, configures scene, mutes & disables GetSpecialInputs
    muted_calls: list[tuple[str, bool]] = []
    track_calls: list[tuple[str, dict[str, bool]]] = []

    @dataclass
    class FakeResp:
        output_active: bool = True
        scenes: Any = None
        inputs: Any = None
        filters: Any = None
        output_width: int = 1920
        output_height: int = 1080
        input_audio_tracks: Any = None
        desktop1: Optional[str] = "Desktop Audio"
        desktop2: Optional[str] = ""
        mic1: Optional[str] = "Mic/Aux"
        mic2: Optional[str] = None
        mic3: Optional[str] = None
        mic4: Optional[str] = None

    class IdleReqClient:
        def __init__(self, **kw: Any) -> None:
            self.scenes: list[dict[str, str]] = []
            self.inputs: list[dict[str, str]] = []
            self.tracks: dict[str, dict[str, bool]] = {}

        def get_scene_list(self) -> FakeResp:
            return FakeResp(scenes=list(self.scenes))

        def create_scene(self, name: str) -> None:
            self.scenes.append({"sceneName": name})

        def get_input_list(self) -> FakeResp:
            return FakeResp(inputs=list(self.inputs))

        def create_input(self, **kw: Any) -> None:
            self.inputs.append({"inputName": kw["inputName"], "inputKind": kw["inputKind"]})

        def set_input_settings(self, **kw: Any) -> None:
            pass

        def set_input_audio_tracks(self, name: str, track: dict[str, bool]) -> None:
            track_calls.append((name, track))
            self.tracks[name] = track

        def get_input_audio_tracks(self, name: str) -> FakeResp:
            return FakeResp(input_audio_tracks=self.tracks[name])

        def get_source_filter_list(self, name: str) -> FakeResp:
            return FakeResp(filters=[])

        def create_source_filter(self, **kw: Any) -> None:
            pass

        def set_current_program_scene(self, name: str) -> None:
            pass

        def get_video_settings(self) -> FakeResp:
            return FakeResp()

        def get_replay_buffer_status(self) -> FakeResp:
            return FakeResp(output_active=True)

        def get_special_inputs(self) -> FakeResp:
            return FakeResp()

        def set_input_mute(self, name: str, muted: bool) -> None:
            muted_calls.append((name, muted))

        def disconnect(self) -> None:
            pass

    mgr = OBSManager(
        req_client_factory=lambda **kw: IdleReqClient(**kw),
        event_client_factory=lambda **kw: type(
            "Ev", (), {"callback": type("Cb", (), {"register": lambda *a: None})(), "disconnect": lambda *a: None}
        )(),
        tcp_probe_fn=lambda _h, _p, _t: True,
    )

    events: list[tuple[str, str]] = []
    ok_res = run_one_click_setup(
        mgr,
        obs_appdata=obs_appdata,
        clips_dir=clips_dir,
        find_obs_fn=lambda: obs_bin,
        is_running_fn=lambda: False,
        launch_obs_fn=lambda *a, **kw: "launched",
        detect_encoder_fn=lambda _p: "obs_nvenc_h264_tex",
        progress_callback=lambda step_id, status, _d: events.append((step_id, status)),
        sleep_fn=lambda _s: None,
    )

    assert ok_res["ok"] is True
    assert ok_res["replay_buffer_active"] is True
    assert ok_res["muted_global_inputs"] == ["Desktop Audio", "Mic/Aux"]
    assert ("Desktop Audio", True) in muted_calls
    assert ("Mic/Aux", True) in muted_calls

    all_off = {"1": False, "2": False, "3": False, "4": False, "5": False, "6": False}
    assert ("Desktop Audio", all_off) in track_calls
    assert ("Mic/Aux", all_off) in track_calls
    assert ("replay_buffer", "done") in events


# ---------------------------------------------------------------------------
# 7. Safe Reset Setup (Mocked, tmp_path only)
# ---------------------------------------------------------------------------


def test_reset_setup_aborts_when_obs_recording_or_streaming(tmp_path: Path) -> None:
    obs_appdata = tmp_path / "obs-studio"
    connors_prof = obs_appdata / "basic" / "profiles" / "ConnorsClippings"
    connors_prof.mkdir(parents=True)
    (connors_prof / "basic.ini").write_text("[General]\nName=ConnorsClippings\n", encoding="utf-8")

    user_cfg = tmp_path / "ConnorsClippings" / "config.json"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text(json.dumps({"player_name": "Connor"}), encoding="utf-8")

    class ActiveRecordReq:
        def get_stream_status(self) -> Any:
            return type("Resp", (), {"output_active": True})()

        def get_record_status(self) -> Any:
            return type("Resp", (), {"output_active": False})()

        def disconnect(self) -> None:
            pass

    mgr = OBSManager(
        req_client_factory=lambda **kw: ActiveRecordReq(),
        event_client_factory=lambda **kw: type(
            "Ev", (), {"callback": type("Cb", (), {"register": lambda *a: None})(), "disconnect": lambda *a: None}
        )(),
        tcp_probe_fn=lambda _h, _p, _t: True,
    )

    res = reset_setup(
        obs_appdata=obs_appdata,
        config_path=user_cfg,
        obs_manager=mgr,
        is_running_fn=lambda: True,
    )
    assert res["ok"] is False
    assert res["error"] == "Stop recording or streaming in OBS before resetting setup."
    assert (connors_prof / "basic.ini").is_file()
    assert user_cfg.is_file()


def test_reset_setup_surgical_cleanup_ini_ws_restore_and_config(tmp_path: Path) -> None:
    obs_appdata = tmp_path / "obs-studio"

    # Personal Untitled profile & scene (MUST stay completely intact)
    untitled_prof = obs_appdata / "basic" / "profiles" / "Untitled"
    untitled_prof.mkdir(parents=True)
    untitled_ini = untitled_prof / "basic.ini"
    untitled_ini_text = "[General]\nName=Untitled\n"
    untitled_ini.write_text(untitled_ini_text, encoding="utf-8")

    scenes_dir = obs_appdata / "basic" / "scenes"
    scenes_dir.mkdir(parents=True)
    untitled_scene = scenes_dir / "Untitled.json"
    untitled_scene_text = '{"name": "Untitled"}'
    untitled_scene.write_text(untitled_scene_text, encoding="utf-8")

    # ConnorsClippings profile & scene files (MUST be deleted)
    connors_prof = obs_appdata / "basic" / "profiles" / "ConnorsClippings"
    connors_prof.mkdir(parents=True)
    (connors_prof / "basic.ini").write_text("[General]\nName=ConnorsClippings\n", encoding="utf-8")
    (scenes_dir / "ConnorsClippings.json").write_text('{"name": "ConnorsClippings"}', encoding="utf-8")
    (scenes_dir / "ConnorsClippings.json.bak").write_text('{"name": "ConnorsClippings"}', encoding="utf-8")

    # user.ini (OBS 31-33) and global.ini (older OBS) referencing ConnorsClippings
    user_ini = obs_appdata / "user.ini"
    user_ini.write_text(
        "[Basic]\nProfile=ConnorsClippings\nProfileDir=ConnorsClippings\n"
        "SceneCollection=ConnorsClippings\nSceneCollectionFile=ConnorsClippings\n",
        encoding="utf-8",
    )
    global_ini = obs_appdata / "global.ini"
    global_ini.write_text(
        "[Basic]\nProfile=ConnorsClippings\nSceneCollection=ConnorsClippings\n",
        encoding="utf-8",
    )

    # WebSocket config + .bak created by 1-click setup
    ws_dir = obs_appdata / "plugin_config" / "obs-websocket"
    ws_dir.mkdir(parents=True)
    ws_cfg = ws_dir / "config.json"
    ws_bak = ws_dir / "config.json.bak"
    original_ws = {"server_enabled": False, "server_port": 4455, "first_load": False}
    ws_bak.write_text(json.dumps(original_ws), encoding="utf-8")
    ws_cfg.write_text(json.dumps({"server_enabled": True, "server_port": 4455}), encoding="utf-8")

    # App defaults.json and user config.json
    defaults_file = tmp_path / "defaults.json"
    defaults_file.write_text(
        json.dumps({"relay_ws_url": "wss://baked.example/ws", "room_secret": "baked-sec"}),
        encoding="utf-8",
    )
    user_cfg = tmp_path / "ConnorsClippings" / "config.json"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text(
        json.dumps({"player_name": "Connor", "auto_launch_obs": True, "obs_port": 4499}),
        encoding="utf-8",
    )

    res = reset_setup(
        obs_appdata=obs_appdata,
        config_path=user_cfg,
        disable_websocket=False,
        defaults_path=defaults_file,
        is_running_fn=lambda: False,
    )
    assert res["ok"] is True

    # ConnorsClippings deleted, personal Untitled untouched
    assert not connors_prof.exists()
    assert not (scenes_dir / "ConnorsClippings.json").exists()
    assert not (scenes_dir / "ConnorsClippings.json.bak").exists()
    assert untitled_ini.read_text(encoding="utf-8") == untitled_ini_text
    assert untitled_scene.read_text(encoding="utf-8") == untitled_scene_text

    # user.ini and global.ini reverted from ConnorsClippings to Untitled
    user_ini_after = user_ini.read_text(encoding="utf-8")
    global_ini_after = global_ini.read_text(encoding="utf-8")
    assert "ConnorsClippings" not in user_ini_after
    assert "Profile=Untitled" in user_ini_after
    assert "SceneCollection=Untitled" in user_ini_after
    assert "ConnorsClippings" not in global_ini_after
    assert "Profile=Untitled" in global_ini_after

    # WebSocket restored from .bak and .bak removed
    assert not ws_bak.exists()
    assert json.loads(ws_cfg.read_text(encoding="utf-8")) == original_ws

    # User config.json deleted and clean defaults.json reloaded
    assert not user_cfg.exists()
    reloaded = res["config"]
    assert reloaded.player_name == ""
    assert reloaded.relay_ws_url == "wss://baked.example/ws"
    assert reloaded.room_secret == "baked-sec"
    assert reloaded.auto_launch_obs is False


def test_reset_setup_disable_websocket_and_controller_wiring(tmp_path: Path) -> None:
    obs_appdata = tmp_path / "obs-studio"
    ws_dir = obs_appdata / "plugin_config" / "obs-websocket"
    ws_dir.mkdir(parents=True)
    ws_cfg = ws_dir / "config.json"
    ws_cfg.write_text(
        json.dumps({"server_enabled": True, "server_port": 4455, "alerts_enabled": False}),
        encoding="utf-8",
    )

    defaults_file = tmp_path / "defaults.json"
    defaults_file.write_text(json.dumps({"player_name": ""}), encoding="utf-8")
    user_cfg = tmp_path / "ConnorsClippings" / "config.json"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text(json.dumps({"player_name": "Connor"}), encoding="utf-8")

    obs = DummyOBSManager()
    hk = DummyHotkey()
    relay = DummyRelayRunner()
    ctrl = ClientController(
        AppConfig(player_name="Connor", room_secret="sec"),
        obs_manager=obs,  # type: ignore[arg-type]
        hotkey_manager=hk,  # type: ignore[arg-type]
        relay_runner=relay,  # type: ignore[arg-type]
        user_config_path=user_cfg,
    )
    ctrl.armed = True
    ctrl.locked_game = "Lethal Company.exe"

    out = ctrl.reset_setup(
        disable_websocket=True,
        obs_appdata=obs_appdata,
        defaults_path=defaults_file,
        is_running_fn=lambda: False,
    )
    assert out["ok"] is True
    assert ctrl.armed is False
    assert ctrl.current_state == "paused"
    assert ctrl.locked_game is None
    assert ctrl.config.player_name == ""
    assert out["snapshot"]["state"] == "paused"

    ws_after = json.loads(ws_cfg.read_text(encoding="utf-8"))
    assert ws_after["server_enabled"] is False
    assert ws_after["server_port"] == 4455
    assert ws_after["alerts_enabled"] is False
    assert (ws_dir / "config.json.bak").is_file()
