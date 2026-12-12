"""Shared protocol constants and Pydantic v2 models for Connor's Clippings relay."""

from datetime import datetime, timezone
from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, Field

# WebSocket close codes
WS_CLOSE_UNAUTHORIZED = 4001
WS_CLOSE_TIMEOUT = 4002
WS_CLOSE_REPLACED = 4003

# Timing & grouping constants
CLIP_COOLDOWN_SECONDS = 4.0
THREAD_GROUP_WINDOW_SECONDS = 35.0
HEARTBEAT_INTERVAL_SECONDS = 15.0
HEARTBEAT_TIMEOUT_SECONDS = 25.0
WATCHDOG_POLL_SECONDS = 5.0

PlayerStatus = Literal["ready", "not_ready", "paused"]


def utc_now_iso(now: Optional[datetime] = None) -> str:
    """Return an ISO-8601 UTC timestamp with millisecond precision ending in 'Z'."""
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Client -> Server WebSocket frames
# ---------------------------------------------------------------------------


class HelloMessage(BaseModel):
    type: Literal["hello"]
    secret: str
    player_name: str
    status: PlayerStatus


class HeartbeatMessage(BaseModel):
    type: Literal["heartbeat"]


class StatusUpdateMessage(BaseModel):
    type: Literal["status_update"]
    status: PlayerStatus


class TriggerClipMessage(BaseModel):
    type: Literal["trigger_clip"]


class ClipUploadedMessage(BaseModel):
    type: Literal["clip_uploaded"]
    clip_id: str
    player_name: str
    drive_file_id: str
    drive_url: str
    obs_saved_utc: str
    duration_sec: float
    resolution: str
    audio_tracks: list[Union[str, dict[str, Any]]] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Server -> Client WebSocket frames
# ---------------------------------------------------------------------------


class PresenceEntry(BaseModel):
    player_name: str
    status: PlayerStatus


class PresenceUpdateMessage(BaseModel):
    type: Literal["presence_update"] = "presence_update"
    players: list[PresenceEntry]


class HeartbeatAckMessage(BaseModel):
    type: Literal["heartbeat_ack"] = "heartbeat_ack"


class CooldownActiveMessage(BaseModel):
    type: Literal["cooldown_active"] = "cooldown_active"
    retry_after_sec: float


class ClipNowMessage(BaseModel):
    type: Literal["clip_now"] = "clip_now"
    clip_id: str
    triggered_by: str
    triggered_at_utc: str


class ClipUploadedAckMessage(BaseModel):
    type: Literal["clip_uploaded_ack"] = "clip_uploaded_ack"
    clip_id: str
    thread_id: str


# ---------------------------------------------------------------------------
# Persistent Discord JSON metadata & HTTP response schemas
# ---------------------------------------------------------------------------


class ClipMetadata(BaseModel):
    schema_version: int = 1
    clip_id: str
    player_name: str
    triggered_by: Optional[str] = None
    triggered_at_utc: Optional[str] = None
    drive_file_id: str
    drive_url: str
    obs_saved_utc: str
    duration_sec: float
    resolution: str
    audio_tracks: list[Union[str, dict[str, Any]]] = Field(default_factory=list)
    uploaded_at_utc: str


class ThreadClipsResponse(BaseModel):
    thread_id: str
    clips: list[ClipMetadata]


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    bot_ready: bool
    connected_clients: int
