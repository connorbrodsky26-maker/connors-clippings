"""Async WebSocket relay client matching PROTOCOL.md for Connor's Clippings."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
from typing import Any, Awaitable, Callable, Optional

import websockets
from websockets.exceptions import ConnectionClosed

logger = logging.getLogger(__name__)

# Close codes from PROTOCOL.md / relay/models.py
WS_CLOSE_UNAUTHORIZED = 4001
WS_CLOSE_TIMEOUT = 4002
WS_CLOSE_REPLACED = 4003
TERMINAL_CLOSE_CODES = frozenset({WS_CLOSE_UNAUTHORIZED, WS_CLOSE_REPLACED})

HEARTBEAT_INTERVAL_SEC = 15.0


def extract_close_code(exc: BaseException, ws: Any = None) -> Optional[int]:
    """Extract WebSocket close code across websockets v13-v17 and test mocks."""
    rcvd = getattr(exc, "rcvd", None)
    if rcvd is not None:
        code = getattr(rcvd, "code", None)
        if code is not None:
            return int(code)

    code = getattr(exc, "code", None)
    if code is not None:
        return int(code)

    if ws is not None:
        ws_code = getattr(ws, "close_code", None)
        if ws_code is not None:
            return int(ws_code)
    return None


def _extract_close_reason(exc: BaseException) -> str:
    rcvd = getattr(exc, "rcvd", None)
    if rcvd is not None:
        reason = getattr(rcvd, "reason", None)
        if reason:
            return str(reason)
    reason = getattr(exc, "reason", None)
    return str(reason) if reason else ""


class RelayClient:
    """Async WebSocket client with 15s heartbeats, exponential backoff, and 4001/4003 stop."""

    def __init__(
        self,
        ws_url: str,
        room_secret: str,
        player_name: str,
        initial_status: str = "not_ready",
        *,
        on_connected: Optional[Callable[[], Any]] = None,
        on_disconnected: Optional[Callable[[Optional[int], str], Any]] = None,
        on_fatal_disconnect: Optional[Callable[[int, str], Any]] = None,
        on_presence: Optional[Callable[[list[dict[str, Any]]], Any]] = None,
        on_clip_now: Optional[Callable[[dict[str, Any]], Any]] = None,
        on_cooldown: Optional[Callable[[float], Any]] = None,
        on_clip_uploaded_ack: Optional[Callable[[dict[str, Any]], Any]] = None,
        on_error: Optional[Callable[[str], Any]] = None,
        connect_fn: Optional[Callable[[str], Any]] = None,
        sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        heartbeat_interval_sec: float = HEARTBEAT_INTERVAL_SEC,
        initial_backoff_sec: float = 1.0,
        max_backoff_sec: float = 30.0,
    ) -> None:
        self.ws_url = ws_url
        self.room_secret = room_secret
        self.player_name = player_name
        self._status = initial_status

        self.on_connected = on_connected
        self.on_disconnected = on_disconnected
        self.on_fatal_disconnect = on_fatal_disconnect
        self.on_presence = on_presence
        self.on_clip_now = on_clip_now
        self.on_cooldown = on_cooldown
        self.on_clip_uploaded_ack = on_clip_uploaded_ack
        self.on_error = on_error

        self._connect_fn = connect_fn or websockets.connect
        self._sleep_fn = sleep_fn
        self.heartbeat_interval_sec = heartbeat_interval_sec
        self.initial_backoff_sec = initial_backoff_sec
        self.max_backoff_sec = max_backoff_sec

        self._ws: Any = None
        self._connected = False
        self._stop_requested = False
        self.stopped_by_terminal_code: Optional[int] = None
        self._pending_acks: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._send_lock = asyncio.Lock()

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def status(self) -> str:
        return self._status

    def stop(self) -> None:
        """Request shutdown and stop reconnecting."""
        self._stop_requested = True

    async def close_active_socket(self) -> None:
        self._stop_requested = True
        ws = self._ws
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

    async def _emit(self, cb: Optional[Callable[..., Any]], *args: Any) -> None:
        if cb is None:
            return
        try:
            res = cb(*args)
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            logger.exception("Error inside RelayClient callback")

    async def _send_json(self, payload: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            raise ConnectionError("Relay WebSocket is not connected")
        raw = json.dumps(payload)
        async with self._send_lock:
            await ws.send(raw)

    async def send_status_update(self, new_status: str) -> None:
        self._status = new_status
        if self._connected and self._ws is not None:
            with contextlib.suppress(Exception):
                await self._send_json({"type": "status_update", "status": new_status})

    async def send_trigger_clip(self) -> bool:
        if not self._connected or self._ws is None:
            return False
        try:
            await self._send_json({"type": "trigger_clip"})
            return True
        except Exception:
            logger.exception("Failed to send trigger_clip")
            return False

    async def send_clip_uploaded_and_wait_ack(
        self, payload: dict[str, Any], timeout: float = 15.0
    ) -> dict[str, Any]:
        """Send clip_uploaded and await matching clip_uploaded_ack from the relay."""
        clip_id = str(payload["clip_id"])
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_acks[clip_id] = fut
        try:
            await self._send_json(payload)
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending_acks.pop(clip_id, None)

    def _fail_pending_acks(self, reason: str) -> None:
        for fut in list(self._pending_acks.values()):
            if not fut.done():
                fut.set_exception(ConnectionError(reason))
        self._pending_acks.clear()

    async def _heartbeat_loop(self, ws: Any) -> None:
        while not self._stop_requested and self._ws is ws:
            await self._sleep_fn(self.heartbeat_interval_sec)
            if self._stop_requested or self._ws is not ws:
                break
            await self._send_json({"type": "heartbeat"})

    async def _handle_message(self, data: dict[str, Any]) -> None:
        msg_type = data.get("type")
        if msg_type == "presence_update":
            players = data.get("players", [])
            await self._emit(self.on_presence, players)
        elif msg_type == "heartbeat_ack":
            pass
        elif msg_type == "clip_now":
            await self._emit(self.on_clip_now, data)
        elif msg_type == "cooldown_active":
            retry = float(data.get("retry_after_sec", 0.0))
            await self._emit(self.on_cooldown, retry)
        elif msg_type == "clip_uploaded_ack":
            clip_id = str(data.get("clip_id", ""))
            fut = self._pending_acks.get(clip_id)
            if fut is not None and not fut.done():
                fut.set_result(data)
            await self._emit(self.on_clip_uploaded_ack, data)
        elif msg_type == "error":
            await self._emit(self.on_error, str(data.get("error", "Unknown relay error")))

    async def run(self) -> None:
        """Connect, authenticate, and stay connected until stopped or terminal close code."""
        backoff = self.initial_backoff_sec
        self.stopped_by_terminal_code = None

        while not self._stop_requested:
            if not self.ws_url or not self.room_secret or not self.player_name.strip():
                await self._sleep_fn(min(backoff, 2.0))
                continue

            ws = None
            hb_task: Optional[asyncio.Task[None]] = None
            close_code: Optional[int] = None
            close_reason = ""
            received_server_frame = False

            try:
                async with self._connect_fn(self.ws_url) as ws:
                    self._ws = ws
                    await self._send_json(
                        {
                            "type": "hello",
                            "secret": self.room_secret,
                            "player_name": self.player_name.strip(),
                            "status": self._status,
                        }
                    )
                    self._connected = True
                    hb_task = asyncio.create_task(self._heartbeat_loop(ws))
                    await self._emit(self.on_connected)

                    while not self._stop_requested:
                        raw = await ws.recv()
                        if isinstance(raw, bytes):
                            raw = raw.decode("utf-8")
                        data = json.loads(raw)
                        if isinstance(data, dict):
                            if not received_server_frame:
                                received_server_frame = True
                                backoff = self.initial_backoff_sec
                            await self._handle_message(data)

            except ConnectionClosed as exc:
                close_code = extract_close_code(exc, ws)
                close_reason = _extract_close_reason(exc)
            except asyncio.CancelledError:
                self._stop_requested = True
                raise
            except Exception as exc:
                close_code = extract_close_code(exc, ws)
                close_reason = str(exc)
            finally:
                self._connected = False
                self._ws = None
                if hb_task is not None:
                    hb_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await hb_task
                self._fail_pending_acks("Relay disconnected before clip_uploaded_ack")

            if self._stop_requested:
                break

            if close_code in TERMINAL_CLOSE_CODES:
                self.stopped_by_terminal_code = close_code
                self._stop_requested = True
                await self._emit(self.on_fatal_disconnect, close_code, close_reason)
                break

            await self._emit(self.on_disconnected, close_code, close_reason)
            await self._sleep_fn(backoff)
            backoff = min(backoff * 2.0, self.max_backoff_sec)


class RelayClientRunner:
    """Runs RelayClient on a dedicated daemon thread with thread-safe sync helpers."""

    def __init__(self) -> None:
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._client: Optional[RelayClient] = None
        self._task: Optional[asyncio.Task[None]] = None
        self._ready_event = threading.Event()
        self._lock = threading.Lock()

    @property
    def is_connected(self) -> bool:
        c = self._client
        return bool(c and c.is_connected)

    @property
    def terminal_close_code(self) -> Optional[int]:
        c = self._client
        return c.stopped_by_terminal_code if c else None

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._ready_event.clear()
                self._thread = threading.Thread(
                    target=self._run_loop, name="relay-ws-loop", daemon=True
                )
                self._thread.start()
        self._ready_event.wait(timeout=5.0)
        assert self._loop is not None
        return self._loop

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ready_event.set()
        try:
            loop.run_forever()
        finally:
            loop.close()

    def start(self, **client_kwargs: Any) -> None:
        loop = self._ensure_loop()
        self.stop_client()

        async def _spawn() -> None:
            self._client = RelayClient(**client_kwargs)
            self._task = asyncio.create_task(self._client.run())

        fut = asyncio.run_coroutine_threadsafe(_spawn(), loop)
        fut.result(timeout=5.0)

    def stop_client(self) -> None:
        if self._loop is None or self._loop.is_closed():
            return

        async def _stop() -> None:
            if self._client is not None:
                await self._client.close_active_socket()
            if self._task is not None and not self._task.done():
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._task
            self._task = None

        with contextlib.suppress(Exception):
            fut = asyncio.run_coroutine_threadsafe(_stop(), self._loop)
            fut.result(timeout=5.0)

    def shutdown(self) -> None:
        self.stop_client()
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def send_status_update(self, new_status: str) -> None:
        if self._loop is None or self._client is None:
            return
        asyncio.run_coroutine_threadsafe(
            self._client.send_status_update(new_status), self._loop
        )

    def send_trigger_clip(self) -> bool:
        if self._loop is None or self._client is None:
            return False
        fut = asyncio.run_coroutine_threadsafe(
            self._client.send_trigger_clip(), self._loop
        )
        try:
            return bool(fut.result(timeout=3.0))
        except Exception:
            return False

    def send_clip_uploaded_and_wait_ack_sync(
        self, payload: dict[str, Any], timeout: float = 15.0
    ) -> dict[str, Any]:
        if self._loop is None or self._client is None:
            raise ConnectionError("Relay client is not running")
        fut = asyncio.run_coroutine_threadsafe(
            self._client.send_clip_uploaded_and_wait_ack(payload, timeout=timeout),
            self._loop,
        )
        return fut.result(timeout=timeout + 2.0)
