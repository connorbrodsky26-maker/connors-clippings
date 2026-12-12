"""Windows foreground Steam/game-library auto-detector with sticky PID lock & hang check."""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable, Iterable, Optional, Union

logger = logging.getLogger(__name__)

# Case-insensitive blacklist of desktop/launcher/mod-manager/browser processes
PROCESS_BLACKLIST: frozenset[str] = frozenset(
    {
        "explorer.exe",
        "discord.exe",
        "steam.exe",
        "steamwebhelper.exe",
        "gameoverlayui.exe",
        "obs64.exe",
        "r2modman.exe",
        "thunderstore mod manager.exe",
        "gale.exe",
        "conhost.exe",
        "cmd.exe",
        "windowsterminal.exe",
        "powershell.exe",
        "chrome.exe",
        "msedge.exe",
        "firefox.exe",
        "connorsclippings.exe",
        "python.exe",
    }
)

# Known PC game library path segments (case-insensitive, backslash-normalized)
GAME_LIBRARY_PATH_MARKERS: tuple[str, ...] = (
    "\\steamapps\\common\\",
    "\\epic games\\",
    "\\xboxgames\\",
    "\\riot games\\",
    "\\gog galaxy\\games\\",
    "\\ea games\\",
    "\\ubisoft\\",
)


@dataclass(frozen=True)
class ForegroundWindowInfo:
    hwnd: int
    title: str
    window_class: str
    exe_name: str
    is_hung: bool = False
    exe_path: str = ""
    pid: int = 0


def parse_extra_game_exes(raw: Union[str, Iterable[str], None]) -> frozenset[str]:
    """Parse comma-separated executable names into a normalized lowercase frozenset."""
    if raw is None:
        return frozenset()
    if isinstance(raw, str):
        items = raw.split(",")
    else:
        items = list(raw)
    return frozenset(
        part.strip().lower() for part in items if isinstance(part, str) and part.strip()
    )


def _escape_obs_window_part(value: str) -> str:
    """Escape '#' and ':' per OBS Studio's window-capture string format."""
    return value.replace("#", "#22").replace(":", "#3A")


def format_obs_window_target(info: ForegroundWindowInfo) -> str:
    """Format '<title>:<class>:<exe>' string used by OBS game_capture / wasapi_process_output_capture."""
    return (
        f"{_escape_obs_window_part(info.title)}:"
        f"{_escape_obs_window_part(info.window_class)}:"
        f"{_escape_obs_window_part(info.exe_name)}"
    )


def is_process_alive(pid: int) -> bool:
    """Return True if a Windows process with the given PID is still running."""
    if sys.platform != "win32" or pid <= 0:
        return False

    kernel32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False

    try:
        exit_code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return int(exit_code.value) == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def get_foreground_window_info() -> Optional[ForegroundWindowInfo]:
    """Inspect the active Windows foreground window via ctypes Win32 APIs."""
    if sys.platform != "win32":
        return None

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None

    is_hung = bool(user32.IsHungAppWindow(hwnd))

    title_buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, title_buf, len(title_buf))
    title = title_buf.value

    class_buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, class_buf, len(class_buf))
    window_class = class_buf.value

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return None

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not handle:
        return None

    try:
        exe_buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(exe_buf))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, exe_buf, ctypes.byref(size)):
            return None
        exe_path = exe_buf.value
        exe_name = os.path.basename(exe_path)
    finally:
        kernel32.CloseHandle(handle)

    if not exe_name:
        return None

    return ForegroundWindowInfo(
        hwnd=int(hwnd),
        title=title,
        window_class=window_class,
        exe_name=exe_name,
        is_hung=is_hung,
        exe_path=exe_path,
        pid=int(pid.value),
    )


class WindowWatcher:
    """Detects responsive games from known game libraries (or extra_game_exes) with sticky PID lock."""

    def __init__(
        self,
        *,
        inspect_fn: Callable[[], Optional[ForegroundWindowInfo]] = get_foreground_window_info,
        clock: Callable[[], float] = time.monotonic,
        stability_seconds: float = 2.0,
        blacklist: frozenset[str] = PROCESS_BLACKLIST,
        extra_game_exes: Union[str, Iterable[str], None] = None,
        is_pid_alive_fn: Callable[[int], bool] = is_process_alive,
    ) -> None:
        self._inspect_fn = inspect_fn
        self._clock = clock
        self.stability_seconds = stability_seconds
        self.blacklist = frozenset(name.lower() for name in blacklist)
        self.extra_game_exes: frozenset[str] = parse_extra_game_exes(extra_game_exes)
        self._is_pid_alive_fn = is_pid_alive_fn

        self._candidate_key: Optional[tuple[int, str]] = None
        self._candidate_since: Optional[float] = None
        self.locked_target: Optional[ForegroundWindowInfo] = None

    def set_extra_game_exes(self, raw: Union[str, Iterable[str], None]) -> None:
        self.extra_game_exes = parse_extra_game_exes(raw)

    def is_blacklisted(self, exe_name: str) -> bool:
        return exe_name.strip().lower() in self.blacklist

    def is_valid_game(self, info: ForegroundWindowInfo) -> bool:
        """Accept only non-blacklisted EXEs inside game libraries or extra_game_exes."""
        exe_lower = info.exe_name.strip().lower()
        if not exe_lower or self.is_blacklisted(exe_lower):
            return False

        if exe_lower in self.extra_game_exes:
            return True

        normalized_path = info.exe_path.replace("/", "\\").lower()
        return any(marker in normalized_path for marker in GAME_LIBRARY_PATH_MARKERS)

    def reset_candidate(self) -> None:
        self._candidate_key = None
        self._candidate_since = None

    def poll_once(self) -> Optional[ForegroundWindowInfo]:
        """Return a newly locked ForegroundWindowInfo once non-hung & stable; keep sticky lock across alt-tabs."""
        # Clear sticky lock only when the locked game PID actually exits
        if (
            self.locked_target is not None
            and self.locked_target.pid > 0
            and not self._is_pid_alive_fn(self.locked_target.pid)
        ):
            self.locked_target = None
            self.reset_candidate()

        info = self._inspect_fn()
        if info is None or not info.exe_name.strip():
            self.reset_candidate()
            return None

        if info.is_hung:
            # Avoid hooking mid-freeze during heavy modpack loads (e.g. Lethal Company)
            self.reset_candidate()
            return None

        if not self.is_valid_game(info):
            # Ignore desktop/browser/launcher windows WITHOUT clearing existing sticky game lock
            self.reset_candidate()
            return None

        now = self._clock()
        key = (info.hwnd, info.exe_name.strip().lower())

        if self._candidate_key != key:
            self._candidate_key = key
            self._candidate_since = now
            return None

        assert self._candidate_since is not None
        if (now - self._candidate_since) < self.stability_seconds:
            return None

        # Already locked onto this exact game window
        if (
            self.locked_target is not None
            and self.locked_target.hwnd == info.hwnd
            and self.locked_target.exe_name.lower() == info.exe_name.lower()
            and self.locked_target.title == info.title
            and self.locked_target.pid == info.pid
        ):
            return None

        self.locked_target = info
        return info
