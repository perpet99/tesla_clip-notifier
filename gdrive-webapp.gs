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
 * Before each upload it makes room in that folder, oldest files first:
 *  - minFreeBytes: when less than this (plus the new file) is free in your
 *    Drive, delete just enough of the oldest files to get it back;
 *  - keepDays: delete files older than this.
 * Either is off at 0. Files are deleted for good, not moved to the trash,
 * because trashed files still use your storage. Keep nothing else in it.
 *
 * action "test" (the settings page's upload test) checks deleting works:
 * it creates a small file, deletes it the same way and confirms it is gone,
 * and reports what the cleanup would delete now without deleting anything.
 */
const VERSION = 4;
const DEFAULT_FOLDER = "SentryUSB";
const MAX_DELETE = 100;            // per upload, so one request stays short
const API = "https://www.googleapis.com/drive/v3/files";
let lastDeleteError = "";

function doPost(e) {
  try {
    const req = JSON.parse(e.postData.contents);
    if (req.action === "ping") {
      return reply(Object.assign({ ok: true, version: VERSION }, storage()));
    }
    if (req.action === "test") {
      return reply(Object.assign({ ok: true, version: VERSION },
                                 selfTest(getFolder(req.folder || DEFAULT_FOLDER),
                                          Number(req.keepDays) || 0, Number(req.minFreeBytes) || 0),
                                 storage()));
    }
    if (req.action !== "upload" || !req.name || !req.data) {
      return reply({ ok: false, version: VERSION, error: "bad request" });
    }
    const folder = getFolder(req.folder || DEFAULT_FOLDER);
    const incoming = Math.ceil(req.data.length * 3 / 4);
    // Clean up first, so a full Drive gets room for this file.
    let cleaned = { deleted: 0, failed: 0, freed: 0 };
    try {
      cleaned = cleanup(folder, Number(req.keepDays) || 0, Number(req.minFreeBytes) || 0, incoming);
    } catch (err) {
      cleaned.error = String(err);
    }
    const blob = Utilities.newBlob(Utilities.base64Decode(req.data),
                                   req.mimeType || "application/octet-stream", req.name);
    const file = folder.createFile(blob);
    if (req.share) {
      file.setSharing(DriveApp.Access.ANYONE_WITH_LINK, DriveApp.Permission.VIEW);
    }
    return reply(Object.assign({
      ok: true, version: VERSION, id: file.getId(), url: file.getUrl(),
      name: file.getName(), size: file.getSize(), folder: folder.getName(),
      deleted: cleaned.deleted, delete_failed: cleaned.failed, freed: cleaned.freed,
      reason: cleaned.reason, cleanup_error: cleaned.error }, storage()));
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
  UrlFetchApp.fetch(API + "?pageSize=1&fields=files(id)",
                    { headers: { Authorization: "Bearer " + ScriptApp.getOAuthToken() } });
}

// Free space in the whole account (Drive, Gmail and Photos share it).
// limit is 0 when the account has no fixed limit.
function storage() {
  const limit = DriveApp.getStorageLimit();
  const used = DriveApp.getStorageUsed();
  return { storage_limit: limit, storage_used: used,
           storage_free: limit > 0 ? Math.max(0, limit - used) : null };
}

// Create a file, delete it like the cleanup does and check it is gone;
// then a dry run of the cleanup with the current settings.
function selfTest(folder, keepDays, minFree) {
  const token = ScriptApp.getOAuthToken();
  const file = folder.createFile(Utilities.newBlob("clip-notifier delete test", "text/plain",
                                                   "clip-notifier-delete-test.txt"));
  const id = file.getId();
  lastDeleteError = "";
  const how = remove(id, token);
  let state = "exists";
  try {
    if (DriveApp.getFileById(id).isTrashed()) {
      state = "trashed";
    }
  } catch (err) {
    state = "gone";                // permanently deleted: no longer found
  }
  const plan = cleanup(folder, keepDays, minFree, 0, true);
  return { delete_method: how, delete_state: state, delete_error: lastDeleteError,
           plan_count: plan.deleted, plan_bytes: plan.freed, plan_reason: plan.reason || "",
           plan_error: plan.error || "" };
}

// dryRun: count what would go (as if deleted for good) without deleting.
function cleanup(folder, keepDays, minFree, incoming, dryRun) {
  const out = { deleted: 0, failed: 0, freed: 0 };
  const cutoff = keepDays > 0 ? Date.now() - keepDays * 86400000 : 0;
  let short = 0;                   // bytes still to free for minFree
  if (minFree > 0) {
    const st = storage();
    if (st.storage_free !== null) {
      short = Math.max(0, minFree + incoming - st.storage_free);
    }
  }
  if (!cutoff && !short) {
    return out;
  }
  const token = ScriptApp.getOAuthToken();
  for (const f of oldestFirst(folder, token)) {
    if (out.deleted + out.failed >= MAX_DELETE) {
      break;
    }
    const tooOld = cutoff && f.created < cutoff;
    if (!tooOld && (out.freed >= short || out.noSpace)) {
      break;                       // oldest first: nothing later is older
    }
    const how = dryRun ? "deleted" : remove(f.id, token);
    if (how) {
      out.deleted++;
      if (how === "deleted") {
        out.freed += f.size;
      } else if (!tooOld) {
        out.noSpace = true;        // trashing frees nothing: stop deleting for space
      }
      out.reason = out.reason || (tooOld ? "age" : "space");
    } else {
      out.failed++;
    }
  }
  if (out.noSpace && !dryRun) {
    out.error = "permanent delete failed, moved to trash instead: " + lastDeleteError;
  }
  return out;
}

// Files in the folder, oldest first: one Drive API call, or DriveApp if
// that is not available.
function oldestFirst(folder, token) {
  const q = "'" + folder.getId() + "' in parents and trashed = false";
  try {
    const res = UrlFetchApp.fetch(API + "?orderBy=createdTime&pageSize=" + MAX_DELETE +
                                  "&fields=files(id,size,createdTime)&q=" + encodeURIComponent(q),
                                  { muteHttpExceptions: true,
                                    headers: { Authorization: "Bearer " + token } });
    if (res.getResponseCode() === 200) {
      return (JSON.parse(res.getContentText()).files || []).map(function (f) {
        return { id: f.id, size: Number(f.size) || 0, created: Date.parse(f.createdTime) };
      });
    }
  } catch (err) {
    // not approved yet (run setup): fall back to DriveApp
  }
  const list = [];
  const files = folder.getFiles();
  while (files.hasNext()) {
    const f = files.next();
    list.push({ id: f.getId(), size: f.getSize(), created: f.getDateCreated().getTime() });
  }
  return list.sort(function (a, b) { return a.created - b.created; });
}

// "deleted" (for good), "trashed" (fallback) or "" (failed); the reason a
// permanent delete did not work is kept in lastDeleteError.
function remove(id, token) {
  try {
    const res = UrlFetchApp.fetch(API + "/" + id,
                                  { method: "delete", muteHttpExceptions: true,
                                    headers: { Authorization: "Bearer " + token } });
    if (res.getResponseCode() === 204) {
      return "deleted";
    }
    lastDeleteError = "HTTP " + res.getResponseCode() + " " + res.getContentText().slice(0, 300);
  } catch (err) {
    lastDeleteError = String(err);
  }
  try {                            // at least move it out of the folder
    DriveApp.getFileById(id).setTrashed(true);
    return "trashed";
  } catch (err) {
    lastDeleteError += " / trash: " + err;
    return "";
  }
}

function getFolder(name) {
  const found = DriveApp.getFoldersByName(name);
  return found.hasNext() ? found.next() : DriveApp.createFolder(name);
}

function reply(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
