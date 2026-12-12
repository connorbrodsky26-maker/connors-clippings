"""Automated pytest suite for the Connor's Clippings FastAPI + MockDiscordRelay."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

# Ensure relay/ is importable whether pytest is invoked from repo root or relay/.
RELAY_DIR = Path(__file__).resolve().parent
if str(RELAY_DIR) not in sys.path:
    sys.path.insert(0, str(RELAY_DIR))

from discord_bot import MockDiscordRelay  # noqa: E402
from main import create_app  # noqa: E402
from models import WS_CLOSE_REPLACED, WS_CLOSE_UNAUTHORIZED  # noqa: E402

TEST_SECRET = "super-secret-room-key"


class FakeClock:
    """Deterministic monotonic clock for cooldown, thread grouping, and watchdog tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


@pytest.fixture()
def fake_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture()
def mock_relay(fake_clock: FakeClock) -> MockDiscordRelay:
    return MockDiscordRelay(clock=fake_clock)


@pytest.fixture()
def client(fake_clock: FakeClock, mock_relay: MockDiscordRelay):
    app = create_app(
        room_secret=TEST_SECRET,
        discord_relay=mock_relay,
        clock=fake_clock,
        watchdog_poll_sec=0.05,
    )
    with TestClient(app) as test_client:
        yield test_client


def _hello(player_name: str, status: str = "ready", secret: str = TEST_SECRET) -> dict:
    return {
        "type": "hello",
        "secret": secret,
        "player_name": player_name,
        "status": status,
    }


def test_health_endpoint(client: TestClient) -> None:
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json() == {
        "status": "ok",
        "bot_ready": True,
        "connected_clients": 0,
    }


def test_reject_bad_secret_and_missing_player_name(client: TestClient) -> None:
    # Bad ROOM_SECRET -> close code 4001
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws") as ws:
            ws.send_json(_hello("Connor", secret="wrong-secret"))
            ws.receive_json()
    assert exc_info.value.code == WS_CLOSE_UNAUTHORIZED

    # Empty player_name -> close code 4001
    with pytest.raises(WebSocketDisconnect) as exc_info2:
        with client.websocket_connect("/ws") as ws:
            ws.send_json(_hello("   ", secret=TEST_SECRET))
            ws.receive_json()
    assert exc_info2.value.code == WS_CLOSE_UNAUTHORIZED


def test_two_clients_presence_update_and_replacement(client: TestClient) -> None:
    with client.websocket_connect("/ws") as ws1:
        ws1.send_json(_hello("Connor", status="ready"))
        msg1 = ws1.receive_json()
        assert msg1 == {
            "type": "presence_update",
            "players": [{"player_name": "Connor", "status": "ready"}],
        }

        with client.websocket_connect("/ws") as ws2:
            ws2.send_json(_hello("Alex", status="paused"))

            expected_both = {
                "type": "presence_update",
                "players": [
                    {"player_name": "Alex", "status": "paused"},
                    {"player_name": "Connor", "status": "ready"},
                ],
            }
            assert ws1.receive_json() == expected_both
            assert ws2.receive_json() == expected_both

            health = client.get("/health").json()
            assert health["connected_clients"] == 2

            # Status update broadcasts updated sorted presence
            ws2.send_json({"type": "status_update", "status": "ready"})
            expected_updated = {
                "type": "presence_update",
                "players": [
                    {"player_name": "Alex", "status": "ready"},
                    {"player_name": "Connor", "status": "ready"},
                ],
            }
            assert ws1.receive_json() == expected_updated
            assert ws2.receive_json() == expected_updated

        # ws2 exited cleanly -> ws1 sees only Connor
        assert ws1.receive_json() == {
            "type": "presence_update",
            "players": [{"player_name": "Connor", "status": "ready"}],
        }

        # Reconnecting with the same player_name replaces the stale socket with 4003
        with client.websocket_connect("/ws") as ws1_new:
            ws1_new.send_json(_hello("Connor", status="not_ready"))
            assert ws1_new.receive_json() == {
                "type": "presence_update",
                "players": [{"player_name": "Connor", "status": "not_ready"}],
            }
            with pytest.raises(WebSocketDisconnect) as replaced_exc:
                ws1.receive_json()
            assert replaced_exc.value.code == WS_CLOSE_REPLACED


def test_trigger_clip_ready_only_and_cooldown(
    client: TestClient, fake_clock: FakeClock
) -> None:
    with (
        client.websocket_connect("/ws") as ws_connor,
        client.websocket_connect("/ws") as ws_alex,
        client.websocket_connect("/ws") as ws_sam,
    ):
        ws_connor.send_json(_hello("Connor", status="ready"))
        ws_connor.receive_json()  # presence

        ws_alex.send_json(_hello("Alex", status="ready"))
        ws_connor.receive_json()
        ws_alex.receive_json()

        ws_sam.send_json(_hello("Sam", status="paused"))
        ws_connor.receive_json()
        ws_alex.receive_json()
        ws_sam.receive_json()

        # Connor triggers clip -> Connor & Alex get clip_now; Sam (paused) does not.
        ws_connor.send_json({"type": "trigger_clip"})
        clip_connor = ws_connor.receive_json()
        clip_alex = ws_alex.receive_json()
        assert clip_connor["type"] == "clip_now"
        assert clip_connor == clip_alex
        assert clip_connor["triggered_by"] == "Connor"
        assert clip_connor["clip_id"].startswith("clip_")

        # Advance 1.5s (< 4s cooldown) -> Alex triggers and gets cooldown_active ONLY
        fake_clock.advance(1.5)
        ws_alex.send_json({"type": "trigger_clip"})
        cooldown_msg = ws_alex.receive_json()
        assert cooldown_msg["type"] == "cooldown_active"
        assert cooldown_msg["retry_after_sec"] == pytest.approx(2.5, abs=0.01)

        # Verify Sam (paused) never received clip_now by sending heartbeat and expecting heartbeat_ack first
        ws_sam.send_json({"type": "heartbeat"})
        assert ws_sam.receive_json() == {"type": "heartbeat_ack"}

        # Advance 3.0s (total 4.5s > 4s cooldown) -> trigger succeeds
        fake_clock.advance(3.0)
        ws_alex.send_json({"type": "trigger_clip"})
        clip2_connor = ws_connor.receive_json()
        clip2_alex = ws_alex.receive_json()
        assert clip2_connor["type"] == "clip_now"
        assert clip2_connor == clip2_alex
        assert clip2_connor["triggered_by"] == "Alex"
        assert clip2_connor["clip_id"] != clip_connor["clip_id"]


def test_thread_grouping_35s_window(
    client: TestClient, fake_clock: FakeClock, mock_relay: MockDiscordRelay
) -> None:
    with client.websocket_connect("/ws") as ws:
        ws.send_json(_hello("Connor", status="ready"))
        ws.receive_json()  # presence_update

        # Trigger 1 at t=1000
        ws.send_json({"type": "trigger_clip"})
        clip1 = ws.receive_json()["clip_id"]

        # Trigger 2 at t=1005 (5s later -> past 4s cooldown, within 35s thread group)
        fake_clock.advance(5.0)
        ws.send_json({"type": "trigger_clip"})
        clip2 = ws.receive_json()["clip_id"]

        assert mock_relay.clip_to_thread[clip1] == mock_relay.clip_to_thread[clip2]
        assert len(mock_relay.threads) == 1

        # Trigger 3 at t=1036 (36s after thread creation -> outside 35s window)
        fake_clock.advance(31.0)
        ws.send_json({"type": "trigger_clip"})
        clip3 = ws.receive_json()["clip_id"]

        assert mock_relay.clip_to_thread[clip3] != mock_relay.clip_to_thread[clip1]
        assert len(mock_relay.threads) == 2


def test_clip_uploaded_and_fetch_thread_api(
    client: TestClient, mock_relay: MockDiscordRelay
) -> None:
    with (
        client.websocket_connect("/ws") as ws_connor,
        client.websocket_connect("/ws") as ws_alex,
    ):
        ws_connor.send_json(_hello("Connor", status="ready"))
        ws_connor.receive_json()

        ws_alex.send_json(_hello("Alex", status="ready"))
        ws_connor.receive_json()
        ws_alex.receive_json()

        ws_connor.send_json({"type": "trigger_clip"})
        clip_msg = ws_connor.receive_json()
        assert ws_alex.receive_json() == clip_msg
        clip_id = clip_msg["clip_id"]

        ws_connor.send_json(
            {
                "type": "clip_uploaded",
                "clip_id": clip_id,
                "player_name": "Connor",
                "drive_file_id": "drive_id_connor",
                "drive_url": "https://drive.google.com/file/d/drive_id_connor/view",
                "obs_saved_utc": "2026-12-11T19:55:04.250Z",
                "duration_sec": 60.0,
                "resolution": "1920x1080",
                "audio_tracks": ["Game", "Discord", "Mic"],
            }
        )
        ack1 = ws_connor.receive_json()
        assert ack1["type"] == "clip_uploaded_ack"
        assert ack1["clip_id"] == clip_id
        thread_id = ack1["thread_id"]

        ws_alex.send_json(
            {
                "type": "clip_uploaded",
                "clip_id": clip_id,
                "player_name": "Alex",
                "drive_file_id": "drive_id_alex",
                "drive_url": "https://drive.google.com/file/d/drive_id_alex/view",
                "obs_saved_utc": "2026-12-11T19:55:04.510Z",
                "duration_sec": 45.0,
                "resolution": "2560x1440",
                "audio_tracks": ["Game", "Mic"],
            }
        )
        ack2 = ws_alex.receive_json()
        assert ack2 == {
            "type": "clip_uploaded_ack",
            "clip_id": clip_id,
            "thread_id": thread_id,
        }

    # Missing or bad X-Room-Secret -> 401
    assert client.get(f"/api/thread/{thread_id}").status_code == 401
    assert (
        client.get(
            f"/api/thread/{thread_id}", headers={"X-Room-Secret": "wrong"}
        ).status_code
        == 401
    )

    # Unknown thread -> 404
    assert (
        client.get(
            "/api/thread/does-not-exist", headers={"X-Room-Secret": TEST_SECRET}
        ).status_code
        == 404
    )

    # Valid fetch -> returns both clips cleanly parsed from Discord messages
    resp = client.get(
        f"/api/thread/{thread_id}", headers={"X-Room-Secret": TEST_SECRET}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["thread_id"] == thread_id
    assert len(body["clips"]) == 2

    by_player = {c["player_name"]: c for c in body["clips"]}
    assert by_player["Connor"]["drive_file_id"] == "drive_id_connor"
    assert by_player["Connor"]["triggered_by"] == "Connor"
    assert by_player["Connor"]["triggered_at_utc"] == clip_msg["triggered_at_utc"]
    assert by_player["Connor"]["audio_tracks"] == ["Game", "Discord", "Mic"]

    assert by_player["Alex"]["drive_file_id"] == "drive_id_alex"
    assert by_player["Alex"]["duration_sec"] == 45.0
    assert by_player["Alex"]["resolution"] == "2560x1440"


def test_heartbeat_ack_and_watchdog_timeout(
    client: TestClient, fake_clock: FakeClock
) -> None:
    with (
        client.websocket_connect("/ws") as ws_active,
        client.websocket_connect("/ws") as ws_silent,
    ):
        ws_active.send_json(_hello("Connor", status="ready"))
        ws_active.receive_json()

        ws_silent.send_json(_hello("Alex", status="ready"))
        ws_active.receive_json()
        ws_silent.receive_json()

        # Advance 15s -> Connor sends heartbeat, Alex stays silent
        fake_clock.advance(15.0)
        ws_active.send_json({"type": "heartbeat"})
        assert ws_active.receive_json() == {"type": "heartbeat_ack"}

        # Advance another 11s -> Alex silent for 26s (>25s), Connor silent for 11s
        fake_clock.advance(11.0)

        # Wait briefly for watchdog_poll_sec (0.05s) to kick Alex and broadcast presence
        presence_after_timeout = ws_active.receive_json()
        assert presence_after_timeout == {
            "type": "presence_update",
            "players": [{"player_name": "Connor", "status": "ready"}],
        }
        assert client.get("/health").json()["connected_clients"] == 1
