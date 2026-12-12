/**
 * Connor's Clippings — Google Apps Script Drive Resumable Upload Broker
 *
 * Allows the desktop client to upload large (50-100+ MB) MP4 clips directly
 * to Google Drive via a resumable upload session URL without requiring users
 * to sign in to Google and without hitting Apps Script's 50 MB POST limit.
 */

function jsonResponse(payload) {
  return ContentService
    .createTextOutput(JSON.stringify(payload))
    .setMimeType(ContentService.MimeType.JSON);
}

/**
 * Constant-time string comparison to avoid timing leaks on UPLOAD_SECRET.
 */
function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") {
    return false;
  }
  if (a.length !== b.length) {
    return false;
  }
  var diff = 0;
  for (var i = 0; i < a.length; i++) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

/**
 * Health check endpoint.
 */
function doGet() {
  return jsonResponse({
    ok: true,
    service: "connors-clippings-uploader"
  });
}

/**
 * Initiates a Google Drive API v3 resumable upload session.
 *
 * Expected JSON body:
 * {
 *   "secret": "...",
 *   "filename": "clip_20261211_195500_ab12_connor.mp4",
 *   "mimeType": "video/mp4",
 *   "fileSize": 84213760
 * }
 */
function doPost(e) {
  var body;
  try {
    var raw = e && e.postData && e.postData.contents;
    if (!raw) {
      return jsonResponse({ ok: false, error: "invalid_json" });
    }
    body = JSON.parse(raw);
  } catch (err) {
    return jsonResponse({ ok: false, error: "invalid_json" });
  }

  var props = PropertiesService.getScriptProperties();
  var expectedSecret = props.getProperty("UPLOAD_SECRET");
  if (!expectedSecret || !body || typeof body.secret !== "string" || !constantTimeEqual(body.secret, expectedSecret)) {
    return jsonResponse({ ok: false, error: "unauthorized" });
  }

  var filename = typeof body.filename === "string" ? body.filename.trim() : "";
  var mimeType = typeof body.mimeType === "string" ? body.mimeType.trim() : "";
  var fileSize = Number(body.fileSize);

  if (!filename || !mimeType || !isFinite(fileSize) || fileSize <= 0 || Math.floor(fileSize) !== fileSize) {
    return jsonResponse({ ok: false, error: "invalid_parameters" });
  }

  var folderId = props.getProperty("FOLDER_ID");
  if (!folderId) {
    return jsonResponse({ ok: false, error: "missing_folder_id" });
  }

  var metadata = {
    name: filename,
    parents: [folderId],
    mimeType: mimeType
  };

  var res = UrlFetchApp.fetch(
    "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable",
    {
      method: "post",
      muteHttpExceptions: true,
      headers: {
        "Authorization": "Bearer " + ScriptApp.getOAuthToken(),
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Type": mimeType,
        "X-Upload-Content-Length": String(fileSize)
      },
      payload: JSON.stringify(metadata)
    }
  );

  var code = res.getResponseCode();
  if (code < 200 || code >= 300) {
    return jsonResponse({
      ok: false,
      error: "drive_init_failed",
      status: code,
      details: res.getContentText()
    });
  }

  var headers = res.getAllHeaders();
  var location = null;
  var keys = Object.keys(headers || {});
  for (var i = 0; i < keys.length; i++) {
    if (keys[i].toLowerCase() === "location") {
      var val = headers[keys[i]];
      location = Array.isArray(val) ? val[0] : val;
      break;
    }
  }

  if (!location) {
    return jsonResponse({ ok: false, error: "missing_upload_url" });
  }

  return jsonResponse({
    ok: true,
    uploadUrl: location
  });
}
