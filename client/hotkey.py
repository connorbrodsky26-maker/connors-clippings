"""Windows native RegisterHotKey manager (no global keyboard hooks)."""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from ctypes import wintypes
from typing import Callable, Optional

logger = logging.getLogger(__name__)

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
WM_APP_SYNC = 0x8001

MOD_NOREPEAT = 0x4000

VK_CODES: dict[str, int] = {f"F{i}": 0x6F + i for i in range(1, 13)}


def parse_hotkey_vk(key_name: str) -> int:
    """Map 'F1'..'F12' to a Win32 Virtual-Key code, defaulting to VK_F9 (0x78)."""
    normalized = (key_name or "F9").strip().upper()
    return VK_CODES.get(normalized, VK_CODES["F9"])


class HotkeyManager:
    """Manages a Windows RegisterHotKey loop on a dedicated daemon thread."""

    HOTKEY_ID = 1

    def __init__(
        self,
        on_trigger: Callable[[], None],
        hotkey: str = "F9",
        enabled: bool = True,
    ) -> None:
        self._on_trigger = on_trigger
        self._hotkey = hotkey
        self._enabled = enabled
        self._registered = False

        self._thread: Optional[threading.Thread] = None
        self._thread_id: Optional[int] = None
        self._ready = threading.Event()
        self._stop_requested = False
        self._lock = threading.Lock()

    @property
    def is_enabled(self) -> bool:
        return self._enabled

    @property
    def is_registered(self) -> bool:
        return self._registered

    def start(self) -> None:
        if sys.platform != "win32":
            logger.info("HotkeyManager skipped on non-Windows platform.")
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_requested = False
            self._ready.clear()
            self._thread = threading.Thread(
                target=self._message_loop, name="win32-hotkey-loop", daemon=True
            )
            self._thread.start()
        self._ready.wait(timeout=3.0)

    def stop(self) -> None:
        with self._lock:
            self._stop_requested = True
            tid = self._thread_id
        if sys.platform == "win32" and tid is not None:
            ctypes.windll.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None
        self._thread_id = None
        self._registered = False

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._enabled = bool(enabled)
            tid = self._thread_id
        if sys.platform == "win32" and tid is not None:
            ctypes.windll.user32.PostThreadMessageW(tid, WM_APP_SYNC, 0, 0)

    def set_hotkey(self, key_name: str) -> None:
        with self._lock:
            self._hotkey = (key_name or "F9").strip().upper()
            tid = self._thread_id
        if sys.platform == "win32" and tid is not None:
            ctypes.windll.user32.PostThreadMessageW(tid, WM_APP_SYNC, 0, 0)

    def _apply_registration(self, user32: ctypes.WinDLL) -> None:
        if self._registered:
            user32.UnregisterHotKey(None, self.HOTKEY_ID)
            self._registered = False

        if self._enabled and not self._stop_requested:
            vk = parse_hotkey_vk(self._hotkey)
            ok = bool(user32.RegisterHotKey(None, self.HOTKEY_ID, MOD_NOREPEAT, vk))
            if ok:
                self._registered = True
                logger.info("Registered global hotkey %s (VK=0x%X).", self._hotkey, vk)
            else:
                logger.warning(
                    "RegisterHotKey failed for %s (already bound by another app?).",
                    self._hotkey,
                )

    def _message_loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        # Force message queue creation before signaling _ready
        msg = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self._thread_id = int(kernel32.GetCurrentThreadId())
        self._apply_registration(user32)
        self._ready.set()

        try:
            while not self._stop_requested:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == WM_APP_SYNC:
                    self._apply_registration(user32)
                elif msg.message == WM_HOTKEY and msg.wParam == self.HOTKEY_ID:
                    if self._enabled:
                        threading.Thread(
                            target=self._dispatch_trigger,
                            name="hotkey-trigger",
                            daemon=True,
                        ).start()
        finally:
            if self._registered:
                user32.UnregisterHotKey(None, self.HOTKEY_ID)
                self._registered = False

    def _dispatch_trigger(self) -> None:
        try:
            self._on_trigger()
        except Exception:
            logger.exception("Unhandled error inside hotkey callback.")
