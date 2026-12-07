# 구글 드라이브 업로드 설정

clip-notifier가 이벤트 영상·사진을 카카오톡에 첨부하는 대신 **내 구글 드라이브**에 올리고, 알림에는 링크만 보내도록 설정하는 방법입니다. clip-notifier 설치와 기본 설정은 [README](README.md)를 보세요.

웹 설정의 "구글 드라이브에 업로드"를 켜면, 변환한 영상·사진을 카카오톡에 첨부하지 않고 **내 구글 드라이브**에 올립니다. 알림에는 설명과 링크만 보냅니다.

업로드는 각자 자기 구글 계정에 만든 작은 **Apps Script 웹 앱**이 맡습니다. 웹 앱은 만든 사람의 계정으로 실행되므로, 파일은 각자의 드라이브에 저장됩니다. clip-notifier에는 그 웹 앱 주소 하나만 넣으면 됩니다. Google Cloud 프로젝트나 OAuth 설정은 필요 없습니다.

- **업로드 위치:** 내 드라이브의 `SentryUSB` 폴더입니다(웹 설정에서 이름 변경 가능). 같은 이름의 폴더가 없으면 새로 만들고, 있으면 그 폴더를 씁니다. 파일 이름은 `SentryClips_2026-12-01_23-24-40-4cam.mp4`처럼 붙습니다.
- **오래된 파일 자동 정리:** 업로드할 때마다 먼저 공간을 확인합니다.
  - **남은 용량 기준 (기본 켬):** 구글 계정의 남은 용량이 **1GB**(웹 설정 "최소 남은 용량")보다 적으면, 업로드 폴더에서 **가장 오래된 파일부터** 필요한 만큼만 지웁니다. 지우는 양은 다시 1GB + 새 파일 크기가 남을 만큼입니다. 용량이 넉넉하면 아무것도 지우지 않습니다.
  - **보관 기간 기준 (기본 끔):** "보관 기간"을 정하면, 남은 용량과 상관없이 그보다 오래된 파일도 지웁니다.
  - 휴지통에 있는 파일도 용량을 차지하므로, 휴지통을 거치지 않고 **바로 완전히 삭제**합니다. 한 번에 최대 100개까지 지웁니다.
  - 남은 용량은 Gmail·구글 포토와 함께 쓰는 계정 전체 기준입니다. 웹 설정 "구글 드라이브" 칸 상태에 표시됩니다.
  - 업로드 폴더에는 **다른 파일을 두지 마세요.** 지운 파일 수는 서비스 로그에 남습니다.
- **업로드 실패 시:** 카카오톡 첨부로 대신 보내지 않고, 실패 이유만 알립니다.
- **공유 범위:** 기본은 비공개라서 내 구글 계정으로 로그인해야 링크가 열립니다. "링크가 있는 사람 누구나 보기"를 켜면 단톡방의 다른 사람도 열 수 있지만, 영상이 링크만으로 공개됩니다.
- **파일 크기:** 파일 하나당 35MB까지입니다. 웹 앱 요청 한도가 약 50MB이고, 파일을 글자(base64)로 바꿔 보내면 크기가 약 1/3 늘기 때문입니다. "작게"·"보통" 영상은 2~10MB라 충분합니다.
- **주소 보안:** 웹 앱 주소는 **비밀번호처럼 다루세요.** 주소를 아는 사람은 그 폴더에 파일을 올릴 수 있습니다. clip-notifier는 이 주소를 Pi에 root만 읽을 수 있게 저장하고, 웹 페이지에는 끝부분만 보여 줍니다. 주소가 새어 나가면 Apps Script에서 기존 배포를 보관(삭제)하고 새로 배포한 주소로 바꾸세요.
- **전송량:** 드라이브로 올린 양도 월 전송량에 포함되고, 따로 표시됩니다.

## 1. 웹 앱 만들기 (처음 한 번)

1. [script.google.com](https://script.google.com)에 내 구글 계정으로 들어가 **새 프로젝트**를 만듭니다. 프로젝트 이름은 예를 들어 `clip-notifier-drive`로 합니다.
2. 기본으로 있는 `Code.gs`의 내용을 모두 지우고, 아래 코드를 그대로 붙여 넣은 뒤 저장합니다. 저장소의 [`gdrive-webapp.gs`](gdrive-webapp.gs)와 같은 코드입니다.

```javascript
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
```

3. 오른쪽 위 **배포 → 새 배포**를 누르고, 유형 선택(톱니바퀴)에서 **웹 앱**을 고릅니다.
   - **다음 사용자 인증 정보로 실행:** 나
   - **액세스 권한이 있는 사용자:** 모든 사용자
4. **배포**를 누르면 권한 승인 창이 뜹니다. 내 계정을 고르고 허용합니다.
   - "Google에서 확인하지 않은 앱" 경고가 나오면 **고급 → (프로젝트 이름)(으)로 이동(안전하지 않음)**을 누릅니다. 내가 직접 만든 스크립트라서 나오는 경고입니다.
   - 이 스크립트가 요청하는 권한은 두 가지입니다.
     - **드라이브 접근:** 폴더와 파일을 만듭니다.
     - **외부 서비스 연결:** 드라이브 API로 오래된 파일을 완전히 삭제합니다.
   - 위 코드는 받은 파일을 지정한 폴더에 저장하고, 그 폴더의 오래된 파일을 지우는 일만 합니다.
5. 배포가 끝나면 나오는 **웹 앱 URL**(`https://script.google.com/macros/s/…/exec`)을 복사합니다.

## 2. clip-notifier에 연결

1. 웹 설정 "구글 드라이브" 칸의 **구글 드라이브 웹 앱 주소**에 복사한 URL을 붙여 넣습니다.
2. **업로드 테스트**를 누릅니다. 설정을 저장한 뒤 아래를 차례로 확인합니다.
   - **업로드:** 작은 텍스트 파일을 올려 링크를 보여 줍니다. 링크가 내 드라이브의 `SentryUSB` 폴더 안 파일로 열리면 성공입니다.
   - **삭제:** 테스트 파일을 하나 더 만들어 정리할 때와 같은 방법으로 지우고, 정말 사라졌는지 확인합니다.
     - "완전히 지웠습니다"가 나오면 정상입니다.
     - "휴지통으로만 옮겼습니다"가 나오면 권한 승인이 안 된 것입니다. Apps Script에서 **setup** 함수를 실행해 승인한 뒤, 새 버전으로 다시 배포하세요.
   - **정리 미리보기:** 지금 설정이라면 오래된 파일을 몇 개 지울지와 남은 용량을 보여 줍니다. 실제로 지우지는 않습니다.
3. **구글 드라이브에 업로드**를 켜고 저장합니다. 그다음 SentryClips나 SavedClips 테스트 버튼으로 실제 영상이 드라이브 링크로 오는지 확인합니다.

## 스크립트를 바꿨을 때

- **다시 배포해야 반영됩니다:** 코드를 바꾸면 아래 순서로 다시 배포합니다. 주소는 그대로 유지됩니다.
  1. `Code.gs`를 새 코드로 바꾸고 저장합니다.
  2. 위쪽 함수 선택에서 **setup**을 고르고 **실행**을 누릅니다. 새 권한(외부 서비스 연결)을 승인하는 창이 뜨면 허용합니다. 이 단계를 건너뛰면 업로드는 되지만 오래된 파일이 지워지지 않습니다.
  3. **배포 → 배포 관리 → (연필 아이콘) → 버전: 새 버전 → 배포**를 누릅니다.
- **오래된 스크립트 알림:** clip-notifier가 더 새로운 스크립트를 기대하면, 웹 페이지 상태에 "웹 앱 스크립트가 오래됐습니다"라고 표시합니다. 그때는 위 코드로 바꾸고 다시 배포하세요.
