"""Apps Script session broker + 256 KiB-aligned Google Drive resumable chunked uploader."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

logger = logging.getLogger(__name__)

DRIVE_CHUNK_GRANULARITY = 256 * 1024  # 262,144 bytes required by Google Drive v3
DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB = 16 * 256 KiB

_RANGE_END_RE = re.compile(r"bytes=\d+-(\d+)")


class UploadError(Exception):
    """Raised when Apps Script session initiation or Google Drive upload fails."""


class AckError(Exception):
    """Raised when relay acknowledgment fails or is invalid."""


@dataclass
class UploadResult:
    drive_file_id: str
    drive_url: str
    bytes_uploaded: int


@dataclass
class ClipUploadOutcome:
    success: bool
    drive_file_id: Optional[str]
    drive_url: Optional[str]
    thread_id: Optional[str]
    deleted_local_file: bool
    error: Optional[str] = None


def parse_range_header(range_header: Optional[str]) -> Optional[int]:
    """Parse 'bytes=0-4194303' -> 4194303 (last acknowledged byte offset)."""
    if not range_header:
        return None
    match = _RANGE_END_RE.search(range_header)
    if not match:
        return None
    return int(match.group(1))


def request_upload_session(
    apps_script_url: str,
    secret: str,
    filename: str,
    mime_type: str,
    file_size: int,
    *,
    client: Optional[httpx.Client] = None,
    timeout_sec: float = 30.0,
) -> str:
    """POST to Apps Script Web App (following 302 redirects) to obtain a Drive uploadUrl."""
    if not apps_script_url or "YOUR_DEPLOYMENT_ID" in apps_script_url:
        raise UploadError("Apps Script URL is not configured.")
    if not secret:
        raise UploadError("Upload secret is missing.")
    if file_size <= 0:
        raise UploadError("Clip file is empty.")

    payload = {
        "secret": secret,
        "filename": filename,
        "mimeType": mime_type,
        "fileSize": file_size,
    }

    owns_client = client is None
    http = client or httpx.Client(timeout=timeout_sec, follow_redirects=True)
    try:
        res = http.post(apps_script_url, json=payload, follow_redirects=True)
    except httpx.HTTPError as exc:
        raise UploadError(f"Failed to contact Apps Script uploader: {exc}") from exc
    finally:
        if owns_client:
            http.close()

    if res.status_code < 200 or res.status_code >= 300:
        raise UploadError(
            f"Apps Script returned HTTP {res.status_code}: {res.text[:200]}"
        )

    try:
        data = res.json()
    except ValueError as exc:
        raise UploadError("Apps Script returned non-JSON response.") from exc

    if not isinstance(data, dict) or not data.get("ok"):
        err = data.get("error", "unknown_error") if isinstance(data, dict) else "invalid_response"
        raise UploadError(f"Apps Script rejected upload request: {err}")

    upload_url = str(data.get("uploadUrl") or "").strip()
    if not upload_url:
        raise UploadError("Apps Script response missing uploadUrl.")
    return upload_url


def _query_drive_offset(
    http: httpx.Client, upload_url: str, file_size: int
) -> Optional[int]:
    """Query Google Drive for the current committed byte offset after a transient error."""
    res = http.put(
        upload_url,
        content=b"",
        headers={
            "Content-Length": "0",
            "Content-Range": f"bytes */{file_size}",
        },
    )
    if res.status_code == 308:
        last = parse_range_header(res.headers.get("Range") or res.headers.get("range"))
        return 0 if last is None else last + 1
    if res.status_code in (200, 201):
        return file_size
    return None


def upload_file_resumable(
    file_path: Path,
    upload_url: str,
    *,
    mime_type: str = "video/mp4",
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    max_retries: int = 3,
    client: Optional[httpx.Client] = None,
    sleep_fn: Callable[[float], Any] = time.sleep,
    on_progress: Optional[Callable[[int, int], Any]] = None,
    timeout_sec: float = 120.0,
) -> UploadResult:
    """Stream a file to Google Drive via 256 KiB-aligned resumable PUT chunks."""
    if chunk_size <= 0 or chunk_size % DRIVE_CHUNK_GRANULARITY != 0:
        raise ValueError(
            f"chunk_size must be a positive multiple of {DRIVE_CHUNK_GRANULARITY} bytes (256 KiB)."
        )

    path = Path(file_path)
    if not path.is_file():
        raise UploadError(f"Clip file does not exist: {path}")

    file_size = path.stat().st_size
    if file_size <= 0:
        raise UploadError(f"Clip file is empty: {path}")

    owns_client = client is None
    http = client or httpx.Client(timeout=timeout_sec)

    try:
        offset = 0
        retries = 0
        with path.open("rb") as fh:
            while offset < file_size:
                fh.seek(offset)
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                end = offset + len(chunk) - 1
                headers = {
                    "Content-Type": mime_type,
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end}/{file_size}",
                }

                try:
                    res = http.put(upload_url, content=chunk, headers=headers)
                except httpx.HTTPError as exc:
                    retries += 1
                    if retries > max_retries:
                        raise UploadError(
                            f"Network error uploading chunk at byte {offset}: {exc}"
                        ) from exc
                    sleep_fn(float(2 ** (retries - 1)))
                    with_offset = None
                    try:
                        with_offset = _query_drive_offset(http, upload_url, file_size)
                    except httpx.HTTPError:
                        with_offset = None
                    if with_offset is not None:
                        offset = with_offset
                    continue

                if res.status_code == 308:
                    retries = 0
                    acked_end = parse_range_header(
                        res.headers.get("Range") or res.headers.get("range")
                    )
                    offset = (acked_end + 1) if acked_end is not None else (end + 1)
                    if on_progress is not None:
                        on_progress(min(offset, file_size), file_size)
                    continue

                if res.status_code in (200, 201):
                    try:
                        body = res.json()
                    except ValueError as exc:
                        raise UploadError(
                            "Google Drive returned 200/201 with invalid JSON."
                        ) from exc
                    file_id = str(body.get("id") or "").strip() if isinstance(body, dict) else ""
                    if not file_id:
                        raise UploadError(
                            "Google Drive upload succeeded but response had no file 'id'."
                        )
                    if on_progress is not None:
                        on_progress(file_size, file_size)
                    return UploadResult(
                        drive_file_id=file_id,
                        drive_url=f"https://drive.google.com/file/d/{file_id}/view",
                        bytes_uploaded=file_size,
                    )

                if res.status_code >= 500:
                    retries += 1
                    if retries > max_retries:
                        raise UploadError(
                            f"Google Drive returned HTTP {res.status_code} after retries."
                        )
                    sleep_fn(float(2 ** (retries - 1)))
                    try:
                        queried = _query_drive_offset(http, upload_url, file_size)
                    except httpx.HTTPError:
                        queried = None
                    if queried is not None:
                        offset = queried
                    continue

                raise UploadError(
                    f"Google Drive rejected chunk (HTTP {res.status_code}): {res.text[:200]}"
                )

        raise UploadError("Upload loop exited without receiving final Drive file ID.")
    finally:
        if owns_client:
            http.close()


def upload_and_ack_clip(
    *,
    file_path: Path,
    clip_id: str,
    player_name: str,
    obs_saved_utc: str,
    duration_sec: float,
    resolution: str,
    audio_tracks: list[Any],
    apps_script_url: str,
    upload_secret: str,
    keep_local_copy: bool,
    send_clip_uploaded_fn: Callable[[dict[str, Any]], dict[str, Any]],
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    client: Optional[httpx.Client] = None,
    sleep_fn: Callable[[float], Any] = time.sleep,
) -> ClipUploadOutcome:
    """Upload clip to Google Drive, notify relay, await ack, and safely auto-delete local MP4."""
    path = Path(file_path)
    if not path.is_file():
        return ClipUploadOutcome(
            success=False,
            drive_file_id=None,
            drive_url=None,
            thread_id=None,
            deleted_local_file=False,
            error=f"Saved replay file not found: {path}",
        )

    file_size = path.stat().st_size
    safe_player = re.sub(r"[^A-Za-z0-9_-]+", "_", player_name.strip()) or "player"
    remote_filename = f"{clip_id}_{safe_player}.mp4"

    try:
        upload_url = request_upload_session(
            apps_script_url=apps_script_url,
            secret=upload_secret,
            filename=remote_filename,
            mime_type="video/mp4",
            file_size=file_size,
            client=client,
        )
        result = upload_file_resumable(
            path,
            upload_url,
            mime_type="video/mp4",
            chunk_size=chunk_size,
            client=client,
            sleep_fn=sleep_fn,
        )
    except UploadError as exc:
        logger.error("Clip upload failed (local file preserved at %s): %s", path, exc)
        return ClipUploadOutcome(
            success=False,
            drive_file_id=None,
            drive_url=None,
            thread_id=None,
            deleted_local_file=False,
            error=str(exc),
        )

    payload = {
        "type": "clip_uploaded",
        "clip_id": clip_id,
        "player_name": player_name,
        "drive_file_id": result.drive_file_id,
        "drive_url": result.drive_url,
        "obs_saved_utc": obs_saved_utc,
        "duration_sec": float(duration_sec),
        "resolution": resolution,
        "audio_tracks": audio_tracks,
    }

    try:
        ack = send_clip_uploaded_fn(payload)
        if (
            not isinstance(ack, dict)
            or ack.get("type") != "clip_uploaded_ack"
            or ack.get("clip_id") != clip_id
            or not ack.get("thread_id")
        ):
            raise AckError(f"Invalid clip_uploaded_ack: {ack!r}")
    except Exception as exc:
        logger.error("Relay ack failed (local file preserved at %s): %s", path, exc)
        return ClipUploadOutcome(
            success=False,
            drive_file_id=result.drive_file_id,
            drive_url=result.drive_url,
            thread_id=None,
            deleted_local_file=False,
            error=f"Relay ack failed (local clip kept): {exc}",
        )

    thread_id = str(ack["thread_id"])
    deleted = False
    if not keep_local_copy:
        try:
            path.unlink()
            deleted = True
        except OSError as exc:
            logger.warning("Could not delete local clip %s: %s", path, exc)

    return ClipUploadOutcome(
        success=True,
        drive_file_id=result.drive_file_id,
        drive_url=result.drive_url,
        thread_id=thread_id,
        deleted_local_file=deleted,
        error=None,
    )
