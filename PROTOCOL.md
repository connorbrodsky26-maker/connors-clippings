# Connor's Clippings — Protocol Specification (Stages 1, 2, and 3)

This document is the single source of truth for the wire protocol, upload flow, Discord persistence format, and multi-POV synchronization metadata shared across:
- **Stage 1:** Google Apps Script Drive Uploader (`/apps_script`) & Render Cloud Relay + Discord Bot (`/relay`)
- **Stage 2:** Windows Desktop Client (`/client`)
- **Stage 3:** Multi-POV Switcher Editor (`/editor`)

---

## 1. Authentication & Secrets

| Secret | Stored Where | Sent By | Purpose |
| :--- | :--- | :--- | :--- |
| `ROOM_SECRET` | Render Relay env | Desktop Client (`hello.secret`) & POV Editor (`X-Room-Secret` header) | Authorizes WebSocket room access and `GET /api/thread/{thread_id}`. |
| `UPLOAD_SECRET` | Apps Script Properties | Desktop Client (`POST` JSON `secret`) | Authorizes requesting a Google Drive resumable upload session URL. |
| `DISCORD_BOT_TOKEN` | Render Relay env | Render Relay only | Authenticates the `discord.py` bot. **Never** distributed to clients or the editor. |

---

## 2. Cloud Relay WebSocket Protocol (`WS /ws`)

All frames are UTF-8 JSON objects containing a `"type"` discriminator. Timestamps are ISO-8601 UTC strings with millisecond precision ending in `Z` (e.g., `"2026-12-11T19:55:00.123Z"`).

### 2.1 Connection & Handshake

1. Client connects to `wss://<relay-host>/ws` (or `ws://localhost:8000/ws` locally).
2. Client **must** send a `hello` frame within **10 seconds** as its first frame:

```json
{
  "type": "hello",
  "secret": "<ROOM_SECRET>",
  "player_name": "Connor",
  "status": "ready"
}
```

- `status`: `"ready"` | `"not_ready"` | `"paused"`
- Validation failure (`secret != ROOM_SECRET`, empty/missing `player_name`, invalid `status`, or malformed JSON) causes the server to close the socket with code **`4001`** (`Unauthorized` / `Invalid hello frame`).
- If `player_name` is already connected, the server replaces the entry in memory and closes the older socket with code **`4003`** (`Replaced by new connection`).
- On success, the server broadcasts `presence_update` to all connected clients.

### 2.2 Close Codes

| Code | Meaning |
| :--- | :--- |
| `4001` | Unauthorized (`ROOM_SECRET` mismatch, missing `player_name`, or invalid `hello` frame) |
| `4002` | Heartbeat timeout (silent for `> 25.0s`) |
| `4003` | Replaced by a newer connection with the same `player_name` |

### 2.3 Client → Server Frames

#### `heartbeat`
Sent every **15 seconds** by the client. The server updates `last_seen_utc` and replies with `heartbeat_ack`. A background watchdog checks every **5 seconds** and disconnects any client silent for **`> 25 seconds`** (close code `4002`), then broadcasts `presence_update`.

```json
{
  "type": "heartbeat"
}
```

#### `status_update`
Updates the sender's readiness state and broadcasts `presence_update` to all clients.

```json
{
  "type": "status_update",
  "status": "paused"
}
```

#### `trigger_clip`
Requests a synchronized group clip across all currently `"ready"` clients.

```json
{
  "type": "trigger_clip"
}
```

- **Global Cooldown:** **4.0 seconds** across the entire room. If triggered within 4.0 seconds of the previous accepted trigger, the server rejects the request and sends `cooldown_active` **only** to the sender.
- **Clip ID Format:** `clip_YYYYMMDD_HHMMSS_<4hex>` (e.g., `clip_20261211_195500_a1b2`).
- **35-Second Thread Grouping:** If the relay created a Discord thread in `DISCORD_CHANNEL_ID` within the last **35.0 seconds** (measured from that thread's creation time), this `clip_id` is mapped to that existing thread. Otherwise, a new Discord thread is created with title:
  `🎬 Clip — HH:MM:SS UTC | Triggered by <player_name>`

#### `clip_uploaded`
Sent by a desktop client after finishing OBS replay buffer save + Google Drive chunked upload.

```json
{
  "type": "clip_uploaded",
  "clip_id": "clip_20261211_195500_a1b2",
  "player_name": "Connor",
  "drive_file_id": "1AbCdEfGhIjKlMnOpQrStUvWxYz",
  "drive_url": "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/view",
  "obs_saved_utc": "2026-12-11T19:55:04.250Z",
  "duration_sec": 60.0,
  "resolution": "1920x1080",
  "audio_tracks": ["Game", "Discord", "Mic"]
}
```

- `audio_tracks` elements may be strings (track names) or objects (e.g. `{"index": 1, "name": "Game"}`).
- The server formats a Discord message containing the player's Drive link and a fenced ```` ```json ```` `ClipMetadata` block, posts it to the mapped Discord thread, and replies to the sender with `clip_uploaded_ack`.

### 2.4 Server → Client Frames

#### `presence_update`
Broadcast to all connected clients whenever someone joins, leaves, times out, or updates status. `players` is sorted case-insensitively by `player_name`.

```json
{
  "type": "presence_update",
  "players": [
    { "player_name": "Alex", "status": "paused" },
    { "player_name": "Connor", "status": "ready" }
  ]
}
```

#### `heartbeat_ack`
Sent only to the sender of `heartbeat`.

```json
{
  "type": "heartbeat_ack"
}
```

#### `cooldown_active`
Sent only to the sender of `trigger_clip` when the 4-second global cooldown is active.

```json
{
  "type": "cooldown_active",
  "retry_after_sec": 2.415
}
```

#### `clip_now`
Broadcast **only** to connected clients whose `status` is `"ready"`.

```json
{
  "type": "clip_now",
  "clip_id": "clip_20261211_195500_a1b2",
  "triggered_by": "Connor",
  "triggered_at_utc": "2026-12-11T19:55:00.123Z"
}
```

#### `clip_uploaded_ack`
Sent only to the sender of `clip_uploaded` once posted to Discord.

```json
{
  "type": "clip_uploaded_ack",
  "clip_id": "clip_20261211_195500_a1b2",
  "thread_id": "1316543210987654321"
}
```

#### `error`
Sent only to the offending client on malformed/unknown frames without dropping the socket.

```json
{
  "type": "error",
  "error": "Unknown message type: 'foo'"
}
```

---

## 3. Google Apps Script & Drive Resumable Chunked Upload

To avoid Apps Script's 50 MB POST body limit and avoid requiring Google OAuth login on friends' PCs, uploads happen in two phases:

### 3.1 Step 1 — Request Resumable Session URL (`POST` to Apps Script)

Client sends an HTTPS `POST` (with HTTP redirects followed, as Apps Script responds via `302`) to the deployed Web App URL (`https://script.google.com/macros/s/<DEPLOYMENT_ID>/exec`):

**Request JSON:**
```json
{
  "secret": "<UPLOAD_SECRET>",
  "filename": "clip_20261211_195500_a1b2_Connor.mp4",
  "mimeType": "video/mp4",
  "fileSize": 84213760
}
```

**Success Response (`200 OK`):**
```json
{
  "ok": true,
  "uploadUrl": "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=..."
}
```

**Error Response (`200 OK` with `ok: false`):**
- `{ "ok": false, "error": "unauthorized" }`
- `{ "ok": false, "error": "invalid_json" }`
- `{ "ok": false, "error": "invalid_parameters" }`
- `{ "ok": false, "error": "missing_folder_id" }`
- `{ "ok": false, "error": "drive_init_failed", "status": 403, "details": "..." }`
- `{ "ok": false, "error": "missing_upload_url" }`

### 3.2 Step 2 — Chunked `PUT` Directly to Google Drive

The client streams the MP4 file directly to `uploadUrl` using Google Drive API v3 resumable `PUT` requests:

1. **Chunk Size Rule:** Every intermediate chunk **must** be an exact multiple of **256 KiB** (`262,144` bytes).
   - Recommended chunk size: **8 MiB** (`8,388,608` bytes = `32 * 262,144`).
   - Only the **final chunk** (containing the last byte `fileSize - 1`) may be smaller than 256 KiB.
2. **Headers per Chunk:**
   - `Content-Type`: `video/mp4` (matching `mimeType`)
   - `Content-Length`: `<chunk_length>`
   - `Content-Range`: `bytes <start_byte>-<end_byte>/<total_file_size>`
     - Example (8 MiB first chunk of an 84,213,760-byte file): `bytes 0-8388607/84213760`
3. **Handling Responses:**
   - **`308 Resume Incomplete`:** Chunk accepted. Inspect the `Range` response header (e.g., `bytes=0-8388607`) and continue from `last_acked_byte + 1`.
   - **`200 OK` or `201 Created`:** Final chunk accepted. The JSON response body contains Google Drive file metadata, including `"id"`.
     - `drive_file_id = response_json["id"]`
     - `drive_url = f"https://drive.google.com/file/d/{drive_file_id}/view"`
   - **Transient `5xx` / Network Error:** Query current upload offset by sending `PUT uploadUrl` with `Content-Length: 0` and `Content-Range: bytes */<total_file_size>`, read `Range` from the `308` response, and resume with exponential backoff.

---

## 4. Discord Persistence Format

For each `clip_uploaded` event, the relay posts a message in the mapped Discord thread containing a human-readable summary plus a machine-readable fenced JSON block:

````markdown
**Connor** uploaded POV for `clip_20261211_195500_a1b2`
• **Drive Link:** https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/view
• **Duration:** 60.00s | **Resolution:** 1920x1080 | **Audio:** Game, Discord, Mic
• **OBS Saved (UTC):** `2026-12-11T19:55:04.250Z`
```json
{
  "schema_version": 1,
  "clip_id": "clip_20261211_195500_a1b2",
  "player_name": "Connor",
  "triggered_by": "Connor",
  "triggered_at_utc": "2026-12-11T19:55:00.123Z",
  "drive_file_id": "1AbCdEfGhIjKlMnOpQrStUvWxYz",
  "drive_url": "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/view",
  "obs_saved_utc": "2026-12-11T19:55:04.250Z",
  "duration_sec": 60.0,
  "resolution": "1920x1080",
  "audio_tracks": ["Game", "Discord", "Mic"],
  "uploaded_at_utc": "2026-12-11T19:55:19.800Z"
}
```
````

Because all metadata lives inside Discord thread history, the Stage 3 Editor can reconstruct multi-POV timelines even if the Render relay restarts and loses its in-memory state.

---

## 5. HTTP Endpoints

### `GET /health`
Unauthenticated health check used by Render and client diagnostics.

**Response (`200 OK`):**
```json
{
  "status": "ok",
  "bot_ready": true,
  "connected_clients": 3
}
```

### `GET /api/thread/{thread_id}`
Fetches all structured `ClipMetadata` blocks from the given Discord thread ID so the Stage 3 POV Switcher Editor does not need a local Discord token.

- **Required Header:** `X-Room-Secret: <ROOM_SECRET>`
- **Error Responses:**
  - `401 Unauthorized`: Missing or invalid `X-Room-Secret`
  - `404 Not Found`: Unknown or inaccessible `thread_id`
  - `503 Service Unavailable`: Discord bot has not finished connecting yet
  - `502 Bad Gateway`: Upstream Discord API error

**Response (`200 OK`):**
```json
{
  "thread_id": "1316543210987654321",
  "clips": [
    {
      "schema_version": 1,
      "clip_id": "clip_20261211_195500_a1b2",
      "player_name": "Connor",
      "triggered_by": "Connor",
      "triggered_at_utc": "2026-12-11T19:55:00.123Z",
      "drive_file_id": "1AbCdEfGhIjKlMnOpQrStUvWxYz",
      "drive_url": "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/view",
      "obs_saved_utc": "2026-12-11T19:55:04.250Z",
      "duration_sec": 60.0,
      "resolution": "1920x1080",
      "audio_tracks": ["Game", "Discord", "Mic"],
      "uploaded_at_utc": "2026-12-11T19:55:19.800Z"
    }
  ]
}
```

---

## 6. Stage 3 Multi-POV Sync Math

Each player's OBS Replay Buffer ends at `obs_saved_utc` and spans `duration_sec`:

```text
clip_start_utc(player) = obs_saved_utc(player) - timedelta(seconds=duration_sec(player))
```

Given a reference timeline origin `T0 = min(clip_start_utc)` (or `triggered_at_utc` for a specific clip), a player's start offset on the shared timeline is:

```text
offset_sec(player) = (clip_start_utc(player) - T0).total_seconds()
```

This aligns all players' MP4 files on a unified multi-track timeline despite differing OBS buffer lengths, slight network trigger jitter, or multiple rapid clips grouped into the same 35-second Discord thread.
