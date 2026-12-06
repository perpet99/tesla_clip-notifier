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
 */
const VERSION = 1;
const DEFAULT_FOLDER = "SentryUSB";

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
    const blob = Utilities.newBlob(Utilities.base64Decode(req.data),
                                   req.mimeType || "application/octet-stream", req.name);
    const file = folder.createFile(blob);
    if (req.share) {
      file.setSharing(DriveApp.Access.ANYONE_WITH_LINK, DriveApp.Permission.VIEW);
    }
    return reply({ ok: true, version: VERSION, id: file.getId(), url: file.getUrl(),
                   name: file.getName(), size: file.getSize(), folder: folder.getName() });
  } catch (err) {
    return reply({ ok: false, version: VERSION, error: String(err) });
  }
}

function doGet() {
  return reply({ ok: true, version: VERSION, app: "clip-notifier-drive" });
}

function getFolder(name) {
  const found = DriveApp.getFoldersByName(name);
  return found.hasNext() ? found.next() : DriveApp.createFolder(name);
}

function reply(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
