/**
 * clip-notifier: Google Drive upload web app.
 *
 * Paste this whole file into a new Apps Script project (script.google.com),
 * then Deploy > New deployment > Web app with
 *   Execute as: Me    Who has access: Anyone
 * and put the web app URL (…/exec) into clip-notifier's settings page.
 *
 * It runs as you, so files land in your own Drive. clip-notifier sends one
 * file per request (base64 JSON); this saves it in the folder it names and
 * returns the file link. Keep the web app URL private: anyone who has it
 * can upload into that folder. To change it, create a new deployment.
 *
 * Before each upload, files in that folder older than keepDays (sent by
 * clip-notifier, 0 = keep all) are deleted for good, not moved to the trash,
 * because trashed files still use your storage. Keep nothing else in it.
 */
const VERSION = 2;
const DEFAULT_FOLDER = "SentryUSB";
const MAX_DELETE = 100;            // per upload, so one request stays short

function doPost(e) {
  try {
    const req = JSON.parse(e.postData.contents);
    if (req.action === "ping") {
      return reply({ ok: true, version: VERSION });
    }
    if (req.action !== "upload" || !req.name || !req.data) {
      return reply({ ok: false, version: VERSION, error: "bad request" });
    }
    const folder = getFolder(req.folder || DEFAULT_FOLDER);
    // Clean up first, so a full Drive gets room for this file.
    let cleaned = { deleted: 0, failed: 0 };
    try {
      cleaned = cleanup(folder, Number(req.keepDays) || 0);
    } catch (err) {
      cleaned.error = String(err);
    }
    const blob = Utilities.newBlob(Utilities.base64Decode(req.data),
                                   req.mimeType || "application/octet-stream", req.name);
    const file = folder.createFile(blob);
    if (req.share) {
      file.setSharing(DriveApp.Access.ANYONE_WITH_LINK, DriveApp.Permission.VIEW);
    }
    return reply({ ok: true, version: VERSION, id: file.getId(), url: file.getUrl(),
                   name: file.getName(), size: file.getSize(), folder: folder.getName(),
                   deleted: cleaned.deleted, delete_failed: cleaned.failed,
                   cleanup_error: cleaned.error });
  } catch (err) {
    return reply({ ok: false, version: VERSION, error: String(err) });
  }
}

function doGet() {
  return reply({ ok: true, version: VERSION, app: "clip-notifier-drive" });
}

// Run this once from the editor after pasting a new version, to approve
// any new permission (deleting old files needs "connect to an external
// service" for the Drive API call).
function setup() {
  getFolder(DEFAULT_FOLDER);
  UrlFetchApp.fetch("https://www.googleapis.com/drive/v3/about?fields=user",
                    { headers: { Authorization: "Bearer " + ScriptApp.getOAuthToken() } });
}

function cleanup(folder, keepDays) {
  const out = { deleted: 0, failed: 0 };
  if (!(keepDays > 0)) {
    return out;
  }
  const cutoff = Date.now() - keepDays * 86400000;
  const token = ScriptApp.getOAuthToken();
  const files = folder.getFiles();
  while (files.hasNext() && out.deleted + out.failed < MAX_DELETE) {
    const f = files.next();
    if (f.getDateCreated().getTime() >= cutoff) {
      continue;
    }
    const res = UrlFetchApp.fetch("https://www.googleapis.com/drive/v3/files/" + f.getId(),
                                  { method: "delete", muteHttpExceptions: true,
                                    headers: { Authorization: "Bearer " + token } });
    if (res.getResponseCode() === 204) {
      out.deleted++;
      continue;
    }
    try {                          // at least move it out of the folder
      f.setTrashed(true);
      out.deleted++;
    } catch (err) {
      out.failed++;
    }
  }
  return out;
}

function getFolder(name) {
  const found = DriveApp.getFoldersByName(name);
  return found.hasNext() ? found.next() : DriveApp.createFolder(name);
}

function reply(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
