"""FastAPI + WebSocket relay server running alongside the Discord bot."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect, status
from pydantic import ValidationError

from discord_bot import (
    BaseDiscordRelay,
    DiscordRelayError,
    DiscordRelayNotReadyError,
    LiveDiscordRelay,
    MockDiscordRelay,
    ThreadNotFoundError,
)
from models import (
    CLIP_COOLDOWN_SECONDS,
    ClipMetadata,
    ClipNowMessage,
    ClipUploadedAckMessage,
    ClipUploadedMessage,
    CooldownActiveMessage,
    HEARTBEAT_TIMEOUT_SECONDS,
    HealthResponse,
    HeartbeatAckMessage,
    HelloMessage,
    PlayerStatus,
    PresenceEntry,
    PresenceUpdateMessage,
    StatusUpdateMessage,
    ThreadClipsResponse,
    WATCHDOG_POLL_SECONDS,
    WS_CLOSE_REPLACED,
    WS_CLOSE_TIMEOUT,
    WS_CLOSE_UNAUTHORIZED,
    utc_now_iso,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


@dataclass
class ConnectedClient:
    player_name: str
    status: PlayerStatus
    last_seen_utc: str
    last_seen_mono: float
    ws: WebSocket


class RelayAppState:
    """In-memory coordination state for connected desktop clients and clip triggers."""

    def __init__(
        self,
        room_secret: str,
        discord_relay: BaseDiscordRelay,
        clock: Callable[[], float] = time.monotonic,
        cooldown_sec: float = CLIP_COOLDOWN_SECONDS,
        heartbeat_timeout_sec: float = HEARTBEAT_TIMEOUT_SECONDS,
        watchdog_poll_sec: float = WATCHDOG_POLL_SECONDS,
    ) -> None:
        self.room_secret = room_secret
        self.discord_relay = discord_relay
        self.clock = clock
        self.cooldown_sec = cooldown_sec
        self.heartbeat_timeout_sec = heartbeat_timeout_sec
        self.watchdog_poll_sec = watchdog_poll_sec
        self.clients: dict[str, ConnectedClient] = {}
        self.last_trigger_mono: Optional[float] = None
        self.trigger_lock = asyncio.Lock()

    def verify_secret(self, candidate: Optional[str]) -> bool:
        """Constant-time check against configured ROOM_SECRET."""
        if not self.room_secret or candidate is None:
            return False
        return hmac.compare_digest(candidate, self.room_secret)

    def presence_payload(self) -> dict[str, Any]:
        entries = [
            PresenceEntry(player_name=client.player_name, status=client.status)
            for client in sorted(
                self.clients.values(),
                key=lambda c: (c.player_name.casefold(), c.player_name),
            )
        ]
        return PresenceUpdateMessage(players=entries).model_dump()

    async def broadcast(
        self,
        payload: dict[str, Any],
        predicate: Optional[Callable[[ConnectedClient], bool]] = None,
    ) -> None:
        targets = [
            client
            for client in list(self.clients.values())
            if predicate is None or predicate(client)
        ]
        for client in targets:
            with contextlib.suppress(Exception):
                await client.ws.send_json(payload)

    async def broadcast_presence(self) -> None:
        await self.broadcast(self.presence_payload())

    async def remove_stale_clients(self) -> list[str]:
        """Disconnect and remove clients that have been silent longer than heartbeat_timeout_sec."""
        now = self.clock()
        stale: list[ConnectedClient] = [
            client
            for client in list(self.clients.values())
            if (now - client.last_seen_mono) > self.heartbeat_timeout_sec
        ]
        if not stale:
            return []

        removed: list[str] = []
        for client in stale:
            if self.clients.get(client.player_name) is client:
                del self.clients[client.player_name]
                removed.append(client.player_name)
                logger.info(
                    "Watchdog disconnecting silent client %r (silent %.1fs).",
                    client.player_name,
                    now - client.last_seen_mono,
                )
                with contextlib.suppress(Exception):
                    await client.ws.close(code=WS_CLOSE_TIMEOUT, reason="Heartbeat timeout")

        if removed:
            await self.broadcast_presence()
        return removed


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _build_default_discord_relay(clock: Callable[[], float]) -> BaseDiscordRelay:
    if _parse_bool_env("MOCK_DISCORD", default=False):
        return MockDiscordRelay(clock=clock)

    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    channel_raw = os.getenv("DISCORD_CHANNEL_ID", "0").strip()
    try:
        channel_id = int(channel_raw) if channel_raw else 0
    except ValueError:
        logger.warning("Invalid DISCORD_CHANNEL_ID=%r; defaulting to 0.", channel_raw)
        channel_id = 0
    return LiveDiscordRelay(token=token, channel_id=channel_id, clock=clock)


def create_app(
    *,
    room_secret: Optional[str] = None,
    discord_relay: Optional[BaseDiscordRelay] = None,
    clock: Callable[[], float] = time.monotonic,
    cooldown_sec: float = CLIP_COOLDOWN_SECONDS,
    heartbeat_timeout_sec: float = HEARTBEAT_TIMEOUT_SECONDS,
    watchdog_poll_sec: float = WATCHDOG_POLL_SECONDS,
) -> FastAPI:
    """Create and configure the FastAPI relay application."""
    resolved_secret = os.getenv("ROOM_SECRET", "") if room_secret is None else room_secret
    resolved_relay = discord_relay or _build_default_discord_relay(clock)

    state = RelayAppState(
        room_secret=resolved_secret,
        discord_relay=resolved_relay,
        clock=clock,
        cooldown_sec=cooldown_sec,
        heartbeat_timeout_sec=heartbeat_timeout_sec,
        watchdog_poll_sec=watchdog_poll_sec,
    )

    async def _watchdog_loop() -> None:
        while True:
            await asyncio.sleep(state.watchdog_poll_sec)
            try:
                await state.remove_stale_clients()
            except Exception:
                logger.exception("Error inside heartbeat watchdog loop.")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await state.discord_relay.start()
        watchdog_task = asyncio.create_task(_watchdog_loop(), name="ws-heartbeat-watchdog")
        try:
            yield
        finally:
            watchdog_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog_task
            await state.discord_relay.stop()

    app = FastAPI(title="Connor's Clippings Relay", version="1.0.0", lifespan=lifespan)
    app.state.relay = state

    @app.get("/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            bot_ready=state.discord_relay.is_ready,
            connected_clients=len(state.clients),
        )

    @app.get("/api/thread/{thread_id}", response_model=ThreadClipsResponse)
    async def get_thread_clips(
        thread_id: str,
        x_room_secret: Optional[str] = Header(default=None, alias="X-Room-Secret"),
    ) -> ThreadClipsResponse:
        if not state.verify_secret(x_room_secret):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or missing X-Room-Secret",
            )
        try:
            clips = await state.discord_relay.fetch_thread_clips(thread_id)
        except ThreadNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except DiscordRelayNotReadyError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
            ) from exc
        except DiscordRelayError as exc:
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

        return ThreadClipsResponse(thread_id=thread_id, clips=clips)

    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket) -> None:
        await ws.accept()

        # First frame must be a valid hello message.
        try:
            raw_hello = await asyncio.wait_for(ws.receive_json(), timeout=10.0)
            hello = HelloMessage.model_validate(raw_hello)
        except (asyncio.TimeoutError, WebSocketDisconnect, ValidationError, ValueError):
            with contextlib.suppress(Exception):
                await ws.close(code=WS_CLOSE_UNAUTHORIZED, reason="Invalid hello frame")
            return

        player_name = hello.player_name.strip()
        if not player_name or not state.verify_secret(hello.secret):
            with contextlib.suppress(Exception):
                await ws.close(code=WS_CLOSE_UNAUTHORIZED, reason="Unauthorized")
            return

        now_mono = state.clock()
        client = ConnectedClient(
            player_name=player_name,
            status=hello.status,
            last_seen_utc=utc_now_iso(),
            last_seen_mono=now_mono,
            ws=ws,
        )

        # Replace any existing connection for this player before closing the old socket.
        previous = state.clients.get(player_name)
        state.clients[player_name] = client
        if previous is not None and previous.ws is not ws:
            with contextlib.suppress(Exception):
                await previous.ws.close(code=WS_CLOSE_REPLACED, reason="Replaced by new connection")

        await state.broadcast_presence()

        try:
            while True:
                data = await ws.receive_json()
                if not isinstance(data, dict):
                    await ws.send_json({"type": "error", "error": "Frame must be a JSON object"})
                    continue

                msg_type = data.get("type")
                client.last_seen_mono = state.clock()
                client.last_seen_utc = utc_now_iso()

                if msg_type == "heartbeat":
                    await ws.send_json(HeartbeatAckMessage().model_dump())

                elif msg_type == "status_update":
                    try:
                        parsed = StatusUpdateMessage.model_validate(data)
                    except ValidationError as exc:
                        await ws.send_json({"type": "error", "error": str(exc)})
                        continue
                    client.status = parsed.status
                    await state.broadcast_presence()

                elif msg_type == "trigger_clip":
                    async with state.trigger_lock:
                        now = state.clock()
                        if state.last_trigger_mono is not None:
                            elapsed = now - state.last_trigger_mono
                            if elapsed < state.cooldown_sec:
                                remaining = round(state.cooldown_sec - elapsed, 3)
                                await ws.send_json(
                                    CooldownActiveMessage(retry_after_sec=remaining).model_dump()
                                )
                                continue

                        state.last_trigger_mono = now
                        now_dt = datetime.now(timezone.utc)
                        clip_id = f"clip_{now_dt.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(2)}"
                        triggered_at_utc = utc_now_iso(now_dt)

                        clip_now = ClipNowMessage(
                            clip_id=clip_id,
                            triggered_by=player_name,
                            triggered_at_utc=triggered_at_utc,
                        ).model_dump()

                        await state.broadcast(
                            clip_now,
                            predicate=lambda c: c.status == "ready",
                        )

                        try:
                            await state.discord_relay.get_or_create_thread(
                                clip_id=clip_id,
                                triggered_by=player_name,
                                triggered_at_utc=triggered_at_utc,
                            )
                        except DiscordRelayError as exc:
                            logger.exception("Failed to prepare Discord thread for %s", clip_id)
                            await ws.send_json({"type": "error", "error": str(exc)})

                elif msg_type == "clip_uploaded":
                    try:
                        uploaded = ClipUploadedMessage.model_validate(data)
                    except ValidationError as exc:
                        await ws.send_json({"type": "error", "error": str(exc)})
                        continue

                    trigger_meta = state.discord_relay.clip_info.get(uploaded.clip_id, {})
                    metadata = ClipMetadata(
                        clip_id=uploaded.clip_id,
                        player_name=uploaded.player_name,
                        triggered_by=trigger_meta.get("triggered_by"),
                        triggered_at_utc=trigger_meta.get("triggered_at_utc"),
                        drive_file_id=uploaded.drive_file_id,
                        drive_url=uploaded.drive_url,
                        obs_saved_utc=uploaded.obs_saved_utc,
                        duration_sec=uploaded.duration_sec,
                        resolution=uploaded.resolution,
                        audio_tracks=uploaded.audio_tracks,
                        uploaded_at_utc=utc_now_iso(),
                    )
                    try:
                        thread_id = await state.discord_relay.post_clip(metadata)
                    except DiscordRelayError as exc:
                        logger.exception("Failed to post clip %s to Discord", uploaded.clip_id)
                        await ws.send_json({"type": "error", "error": str(exc)})
                        continue

                    await ws.send_json(
                        ClipUploadedAckMessage(
                            clip_id=uploaded.clip_id,
                            thread_id=thread_id,
                        ).model_dump()
                    )

                else:
                    await ws.send_json(
                        {"type": "error", "error": f"Unknown message type: {msg_type!r}"}
                    )

        except WebSocketDisconnect:
            pass
        except Exception:
            logger.exception("Unexpected error in WebSocket loop for %r", player_name)
        finally:
            if state.clients.get(player_name) is client:
                del state.clients[player_name]
                await state.broadcast_presence()

    return app


app = create_app()
