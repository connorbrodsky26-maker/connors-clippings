"""Discord relay abstraction (live discord.py client + in-memory mock) for Connor's Clippings."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

import discord
from pydantic import ValidationError

from models import ClipMetadata, THREAD_GROUP_WINDOW_SECONDS

logger = logging.getLogger(__name__)

_JSON_BLOCK_RE = re.compile(r"```json\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


class DiscordRelayError(Exception):
    """Base error for Discord relay failures."""


class DiscordRelayNotReadyError(DiscordRelayError):
    """Raised when the Discord bot has not finished connecting yet."""


class ThreadNotFoundError(DiscordRelayError):
    """Raised when a requested Discord thread ID does not exist or is inaccessible."""


def _extract_hms_utc(triggered_at_utc: str) -> str:
    """Extract HH:MM:SS in UTC from an ISO-8601 timestamp."""
    try:
        normalized = triggered_at_utc.strip()
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.strftime("%H:%M:%S")
    except ValueError:
        return datetime.now(timezone.utc).strftime("%H:%M:%S")


def build_thread_name(triggered_at_utc: str, triggered_by: str) -> str:
    """Build a Discord thread title <= 100 chars: '🎬 Clip — HH:MM:SS UTC | Triggered by <player>'."""
    hms = _extract_hms_utc(triggered_at_utc)
    player = (triggered_by or "Unknown").strip() or "Unknown"
    name = f"🎬 Clip — {hms} UTC | Triggered by {player}"
    if len(name) > 100:
        name = name[:97] + "..."
    return name


def format_clip_message(metadata: ClipMetadata) -> str:
    """Format a human-readable Discord thread post with an embedded JSON metadata block."""
    tracks_summary = (
        ", ".join(
            t if isinstance(t, str) else str(t.get("name") or t.get("label") or t.get("index") or t)
            for t in metadata.audio_tracks
        )
        if metadata.audio_tracks
        else "default"
    )
    lines = [
        f"**{metadata.player_name}** uploaded POV for `{metadata.clip_id}`",
        f"• **Drive Link:** {metadata.drive_url}",
        f"• **Duration:** {metadata.duration_sec:.2f}s | **Resolution:** {metadata.resolution} | **Audio:** {tracks_summary}",
        f"• **OBS Saved (UTC):** `{metadata.obs_saved_utc}`",
        "```json",
        metadata.model_dump_json(indent=2),
        "```",
    ]
    return "\n".join(lines)


def parse_clip_metadata_from_message(content: str) -> list[ClipMetadata]:
    """Extract and validate all ClipMetadata JSON blocks embedded in a Discord message."""
    results: list[ClipMetadata] = []
    if not content:
        return results
    for match in _JSON_BLOCK_RE.finditer(content):
        raw_json = match.group(1).strip()
        try:
            data = json.loads(raw_json)
            results.append(ClipMetadata.model_validate(data))
        except (json.JSONDecodeError, ValidationError):
            # Ignore non-clip JSON blocks or casual chat snippets.
            continue
    return results


class BaseDiscordRelay(ABC):
    """Shared 35-second thread grouping and clip metadata tracking."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        thread_group_window_sec: float = THREAD_GROUP_WINDOW_SECONDS,
    ) -> None:
        self._clock = clock
        self._thread_group_window_sec = thread_group_window_sec
        self._last_thread_id: Optional[str] = None
        self._last_thread_created_mono: Optional[float] = None
        self.clip_to_thread: dict[str, str] = {}
        self.clip_info: dict[str, dict[str, str]] = {}
        self._thread_lock = asyncio.Lock()

    @property
    @abstractmethod
    def is_ready(self) -> bool:
        """Whether the Discord relay is ready to create threads and post messages."""

    @abstractmethod
    async def start(self) -> None:
        """Start the Discord relay."""

    @abstractmethod
    async def stop(self) -> None:
        """Stop the Discord relay."""

    @abstractmethod
    async def _create_thread(
        self,
        thread_name: str,
        clip_id: str,
        triggered_by: str,
        triggered_at_utc: str,
    ) -> str:
        """Create a new thread in the configured Discord channel and return its thread_id."""

    @abstractmethod
    async def _send_to_thread(self, thread_id: str, content: str) -> None:
        """Post a message into an existing Discord thread."""

    @abstractmethod
    async def fetch_thread_clips(self, thread_id: str) -> list[ClipMetadata]:
        """Fetch and parse all ClipMetadata blocks from a Discord thread."""

    async def get_or_create_thread(
        self,
        clip_id: str,
        triggered_by: str,
        triggered_at_utc: str,
    ) -> tuple[str, bool]:
        """Return (thread_id, created_new) applying the 35-second grouping window."""
        async with self._thread_lock:
            now = self._clock()
            if (
                self._last_thread_id is not None
                and self._last_thread_created_mono is not None
                and (now - self._last_thread_created_mono) <= self._thread_group_window_sec
            ):
                thread_id = self._last_thread_id
                created_new = False
            else:
                thread_name = build_thread_name(triggered_at_utc, triggered_by)
                thread_id = await self._create_thread(
                    thread_name=thread_name,
                    clip_id=clip_id,
                    triggered_by=triggered_by,
                    triggered_at_utc=triggered_at_utc,
                )
                self._last_thread_id = thread_id
                # Anchor the 35-second grouping window to initial thread creation.
                self._last_thread_created_mono = self._clock()
                created_new = True

            self.clip_to_thread[clip_id] = thread_id
            self.clip_info[clip_id] = {
                "triggered_by": triggered_by,
                "triggered_at_utc": triggered_at_utc,
                "thread_id": thread_id,
            }
            return thread_id, created_new

    async def post_clip(self, metadata: ClipMetadata) -> str:
        """Post a player's uploaded clip metadata into its mapped Discord thread."""
        thread_id = self.clip_to_thread.get(metadata.clip_id)
        if not thread_id:
            thread_id, _ = await self.get_or_create_thread(
                clip_id=metadata.clip_id,
                triggered_by=metadata.triggered_by or metadata.player_name,
                triggered_at_utc=metadata.triggered_at_utc or metadata.obs_saved_utc,
            )
        content = format_clip_message(metadata)
        await self._send_to_thread(thread_id, content)
        return thread_id


@dataclass
class MockThread:
    thread_id: str
    name: str
    messages: list[str] = field(default_factory=list)


class MockDiscordRelay(BaseDiscordRelay):
    """In-memory Discord relay used when MOCK_DISCORD=true for local dev and pytest."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        thread_group_window_sec: float = THREAD_GROUP_WINDOW_SECONDS,
    ) -> None:
        super().__init__(clock=clock, thread_group_window_sec=thread_group_window_sec)
        self._ready = False
        self._counter = 0
        self.threads: dict[str, MockThread] = {}

    @property
    def is_ready(self) -> bool:
        return self._ready

    async def start(self) -> None:
        self._ready = True
        logger.info("MockDiscordRelay started (MOCK_DISCORD=true).")

    async def stop(self) -> None:
        self._ready = False
        logger.info("MockDiscordRelay stopped.")

    async def _create_thread(
        self,
        thread_name: str,
        clip_id: str,
        triggered_by: str,
        triggered_at_utc: str,
    ) -> str:
        self._counter += 1
        thread_id = f"mock-thread-{self._counter}"
        starter = (
            f"🎬 Clip triggered by **{triggered_by}** at `{triggered_at_utc}` "
            f"(clip `{clip_id}`)"
        )
        self.threads[thread_id] = MockThread(
            thread_id=thread_id,
            name=thread_name,
            messages=[starter],
        )
        logger.info("MockDiscordRelay created thread %s: %s", thread_id, thread_name)
        return thread_id

    async def _send_to_thread(self, thread_id: str, content: str) -> None:
        thread = self.threads.get(thread_id)
        if thread is None:
            raise ThreadNotFoundError(f"Mock thread {thread_id!r} not found.")
        thread.messages.append(content)
        logger.info("MockDiscordRelay posted message to %s", thread_id)

    async def fetch_thread_clips(self, thread_id: str) -> list[ClipMetadata]:
        if not self._ready:
            raise DiscordRelayNotReadyError("MockDiscordRelay is not ready.")
        thread = self.threads.get(thread_id)
        if thread is None:
            raise ThreadNotFoundError(f"Thread {thread_id!r} not found.")
        clips: list[ClipMetadata] = []
        for message in thread.messages:
            clips.extend(parse_clip_metadata_from_message(message))
        return clips


class LiveDiscordRelay(BaseDiscordRelay):
    """Live discord.py-backed relay running alongside FastAPI in one asyncio loop."""

    def __init__(
        self,
        token: str,
        channel_id: int,
        clock: Callable[[], float] = time.monotonic,
        thread_group_window_sec: float = THREAD_GROUP_WINDOW_SECONDS,
    ) -> None:
        super().__init__(clock=clock, thread_group_window_sec=thread_group_window_sec)
        self._token = token
        self._channel_id = channel_id

        intents = discord.Intents.default()
        intents.message_content = True
        self._client = discord.Client(intents=intents)
        self._bot_task: Optional[asyncio.Task[None]] = None

        @self._client.event
        async def on_ready() -> None:
            logger.info("Discord bot logged in as %s", self._client.user)

    @property
    def is_ready(self) -> bool:
        return self._client.is_ready() and not self._client.is_closed()

    async def start(self) -> None:
        if not self._token:
            logger.warning("DISCORD_BOT_TOKEN is empty; live Discord bot will not start.")
            return
        if not self._channel_id:
            logger.warning("DISCORD_CHANNEL_ID is empty or invalid; thread creation will fail.")
        if self._bot_task is None or self._bot_task.done():
            self._bot_task = asyncio.create_task(self._run_client(), name="discord-bot")

    async def _run_client(self) -> None:
        try:
            await self._client.start(self._token)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Discord client exited unexpectedly.")

    async def stop(self) -> None:
        if not self._client.is_closed():
            await self._client.close()
        if self._bot_task is not None:
            self._bot_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._bot_task
            self._bot_task = None

    def _require_ready(self) -> None:
        if not self.is_ready:
            raise DiscordRelayNotReadyError("Discord bot is not ready yet.")

    async def _get_text_channel(self) -> discord.TextChannel:
        self._require_ready()
        channel = self._client.get_channel(self._channel_id)
        if channel is None:
            try:
                channel = await self._client.fetch_channel(self._channel_id)
            except discord.DiscordException as exc:
                raise DiscordRelayError(
                    f"Failed to fetch DISCORD_CHANNEL_ID={self._channel_id}: {exc}"
                ) from exc
        if not isinstance(channel, discord.TextChannel):
            raise DiscordRelayError(
                f"Configured channel {self._channel_id} is not a Discord TextChannel."
            )
        return channel

    async def _get_thread(self, thread_id: str) -> discord.Thread:
        self._require_ready()
        try:
            numeric_id = int(thread_id)
        except ValueError as exc:
            raise ThreadNotFoundError(f"Invalid thread_id {thread_id!r}.") from exc

        channel = self._client.get_channel(numeric_id)
        if channel is None:
            try:
                channel = await self._client.fetch_channel(numeric_id)
            except discord.NotFound as exc:
                raise ThreadNotFoundError(f"Thread {thread_id!r} not found.") from exc
            except discord.Forbidden as exc:
                raise ThreadNotFoundError(f"Thread {thread_id!r} is inaccessible.") from exc
            except discord.DiscordException as exc:
                raise DiscordRelayError(f"Failed to fetch thread {thread_id!r}: {exc}") from exc

        if not isinstance(channel, discord.Thread):
            raise ThreadNotFoundError(f"Channel {thread_id!r} is not a thread.")
        return channel

    async def _create_thread(
        self,
        thread_name: str,
        clip_id: str,
        triggered_by: str,
        triggered_at_utc: str,
    ) -> str:
        channel = await self._get_text_channel()
        try:
            starter_msg = await channel.send(
                f"🎬 Clip triggered by **{triggered_by}** at `{triggered_at_utc}` "
                f"(clip `{clip_id}`)"
            )
            thread = await starter_msg.create_thread(name=thread_name)
        except discord.DiscordException as exc:
            raise DiscordRelayError(f"Failed to create Discord thread: {exc}") from exc
        return str(thread.id)

    async def _send_to_thread(self, thread_id: str, content: str) -> None:
        thread = await self._get_thread(thread_id)
        try:
            await thread.send(content)
        except discord.DiscordException as exc:
            raise DiscordRelayError(f"Failed to send message to thread {thread_id}: {exc}") from exc

    async def fetch_thread_clips(self, thread_id: str) -> list[ClipMetadata]:
        thread = await self._get_thread(thread_id)
        clips: list[ClipMetadata] = []
        try:
            async for msg in thread.history(limit=200, oldest_first=True):
                clips.extend(parse_clip_metadata_from_message(msg.content))
        except discord.NotFound as exc:
            raise ThreadNotFoundError(f"Thread {thread_id!r} not found.") from exc
        except discord.DiscordException as exc:
            raise DiscordRelayError(f"Failed to read thread {thread_id!r}: {exc}") from exc
        return clips
