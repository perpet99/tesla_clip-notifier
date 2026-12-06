# clip-notifier

차가 `TeslaCam/SentryClips` 또는 `TeslaCam/SavedClips`에 새 이벤트 폴더를 만들면 Iris 웹훅으로 카카오톡에 알립니다. 감지한 이벤트의 사진이나 영상도 함께 보냅니다. [Sentry-USB-Rusty](https://github.com/Sentry-Six/Sentry-USB-Rusty)가 설치된 Raspberry Pi에서 동작하며, SentryUSB 기존 코드는 건드리지 않는 독립 서비스입니다.

## 동작 방식

1. **감지:** 10초마다 `/backingfiles/cam_disk.bin`을 **마운트하지 않고 읽기 전용으로** 읽습니다. MBR과 exFAT/FAT32 구조를 직접 해석해 이벤트 폴더 목록을 얻습니다.
   - USB gadget은 이 파일에 일반 파일 쓰기로 기록합니다. 그래서 같은 파일을 읽으면 페이지 캐시를 통해 차가 방금 쓴 내용이 보입니다.
2. **감지 알림:** 새 폴더를 찾으면 바로 "🚨 이벤트 감지" 메시지를 보냅니다(단계별 알림이 켜져 있을 때).
3. **파일 대기:** 묶음 대기 시간 동안 이벤트를 모읍니다. 그다음 이벤트 시각이 들어 있는 클립을 고르고, 차가 그 클립을 다 쓸 때까지(파일 크기가 더 이상 바뀌지 않을 때까지) 기다립니다.
   - **기준 시각:** 이벤트 폴더에 `event.json`이 있으면 그 안의 `timestamp`를 기준으로 삼습니다. 실제 차에서는 이 값이 폴더 이름보다 1분쯤 앞서 있습니다. `event.json`이 없거나 폴더 시각과 15분 넘게 차이 나면(시간대가 다른 값으로 보고) 폴더 이름의 시각을 씁니다. 알림 메시지에 어느 시각을 기준으로 잘랐는지 표시합니다.
   - **클립 경계:** 기준 시각 앞뒤 구간이 클립 경계에 걸치면 앞이나 뒤 클립(최대 3개)을 이어 붙여 자릅니다.
4. **변환:** 항상 전면, 후면, 좌측, 우측 4대 카메라의 클립을 이미지에서 꺼내 ffmpeg로 처리합니다.
   - **사진:** 이벤트 시점 화면을 카메라별로 1장씩, 모두 4장 보냅니다.
   - **영상:** 4대 카메라의 이벤트 앞뒤 구간을 2×2 화면 분할로 합쳐 **파일 하나**로 보냅니다. 배치는 ↖전면 ↗후면 ↙좌측 ↘우측이고, 없는 카메라는 검은 화면으로 채웁니다.
   - **이벤트 종류별 영상 구성:** SentryClips와 SavedClips 각각 "4분할", "전면만", "4분할 + 전면" 중에서 고릅니다(기본: SentryClips 4분할, SavedClips 전면만).
     - "전면만"은 전면 카메라만 크게, 원래 화면 비율 그대로 보냅니다(가로 원본 1280 / 보통 960 / 작게 640). 전면 클립 하나만 처리하므로 가장 빠릅니다. 실측(보통, 20초, 3코어)으로 4분할은 약 86초, 전면만은 약 51초 걸렸습니다.
     - "4분할 + 전면"은 같은 구간, 같은 시각 표시로 두 영상을 함께 보냅니다.
     - 사진 모드에서 "전면만"이면 전면 사진 1장만 보냅니다.
   - 영상에는 무음 오디오 트랙을 넣습니다. 카카오톡이 오디오 없는 영상을 거부할 수 있기 때문입니다.
   - 인코딩은 소프트웨어(libx264 `ultrafast`)로만 합니다. Pi 4의 하드웨어 인코더(`h264_v4l2m2m`)는 테스트 중 커널 드라이버가 먹통이 되어(`bcm2835-codec: Mutex fail`) 이후 모든 인코딩이 멈췄습니다.
   - 결과가 최대 전송 크기를 넘으면 한 단계 더 작게 다시 만듭니다.
   - ffmpeg가 쓸 수 있는 CPU에 상한을 겁니다(기본 3코어). systemd scope의 `CPUQuota`로 커널이 강제하므로, 영상을 합치는 동안에도 녹화와 전원에 여유가 남습니다. 대신 변환이 느려집니다(Pi 4 실측, 보통·20초: 제한 없음 약 40초, 2코어 약 100초).
5. **전송:** "⬆️ 업로드 중" 메시지를 보낸 뒤 파일과 설명을 한 번에 보냅니다. 실패하면 이유를 텍스트로 알립니다.

단계별 알림을 끄면 마지막 메시지(파일과 설명)만 갑니다.

### Pi 4에서 측정한 처리 시간

| 작업 | 시간 | 크기 |
|---|---|---|
| 클립 추출 (25MB) | 0.7초 | – |
| 사진, 보통(960px) | 카메라당 0.5초 | 장당 약 30KB |
| 4분할 영상 20초, 보통(1280×960), CPU 제한 없음 | 약 35~43초 | 약 5.8MB |
| 4분할 영상 20초, 보통(1280×960), CPU 2코어 | 약 100초 | 약 5.9MB |

## 암호화된 블랙박스 영상 경고

테슬라 소프트웨어 2026.20부터 일부 차량에서는 "블랙박스 녹화 암호화"가 기본으로 켜집니다. 이때 영상은 일반 MP4가 아니라 암호화된 형식으로 `TeslaCam/EncryptedClips`에 저장됩니다. 암호화된 영상은 clip-notifier의 이벤트 감지와 첨부, SentryUSB의 백업과 웹 재생에 쓸 수 없습니다.

- **감시:** `TeslaCam` 아래에서 이름에 "encrypt"가 들어간 폴더를 2단계 깊이까지 봅니다. 파일 이름 형식은 따지지 않습니다.
- **알림:** 새 항목이 생기면 "🔒 암호화된 블랙박스 영상 감지" 알림으로 차량에서 끄는 방법(컨트롤 > 안전 > 블랙박스 녹화 암호화 → 끄기)과, 이미 암호화된 영상을 푸는 방법을 알려 줍니다.
- **반복 주기:** 암호화 영상이 계속 생겨도 알림은 최대 6시간에 한 번입니다.
- **설치 직후:** 설치할 때 이미 암호화 영상이 있으면 바로 알립니다.
- **웹 페이지:** 상태 칸에 암호화 영상 개수를 표시합니다. "감지 → 암호화 영상 경고"에서 끌 수 있습니다.

## 인터넷 연결 알림

30초마다 일반 인터넷(1.1.1.1, 8.8.8.8)과 웹훅 서버에 접속되는지 확인합니다.

- **처음 연결될 때:** 서비스가 시작된 뒤 웹훅 서버에 처음 닿으면 "🌐 인터넷 연결됨"을 보냅니다. 메시지에는 경로(Wi-Fi / USB 모뎀·LTE / 유선)가 들어가고, 시작할 때 끊겨 있었다면 그 시간도 들어갑니다.
- **다시 연결될 때:** 2번 연속 실패하면 끊긴 것으로 봅니다. 다시 닿으면 "🌐 인터넷 다시 연결됨"을 보냅니다. 메시지에는 경로, 끊긴 시간, 그동안 실패한 전송 건수가 들어갑니다.
- **끊긴 동안:** 알림을 보낼 수 없으므로 연결이 돌아온 뒤에 한꺼번에 알립니다.
- **이번 달 전송량:** 두 알림 모두 이번 달에 clip-notifier가 webhook 서버로 보낸 데이터 양(요청 건수, 파일 수 포함)을 붙입니다. 서버가 응답한 요청의 본문 크기에 요청 헤더 추정치(건당 약 400바이트)를 더해 셉니다. 응답이 없던 시간 초과·연결 실패는 빠집니다. 달이 바뀌면 새로 세고, 지난달 합계는 웹 페이지 상태 칸에 함께 표시합니다. 기록은 `/mutable/clip-notifier/usage.json`에 남습니다.
  - SentryUSB 아카이브, 시스템 업데이트 같은 다른 프로그램의 통신은 포함하지 않습니다.
  - 달은 Pi 시계 기준이라, Pi 시계가 틀려 있으면 다른 달로 셀 수 있습니다.
- **버전:** 두 알림 모두 맨 끝에 설치된 clip-notifier의 커밋 번호(예: `버전: 4dd7cf5`)를 붙입니다. 웹 페이지 상태 칸에도 표시됩니다.

웹 페이지 상태 칸에 연결 상태와 경로가 표시됩니다. 인터넷은 되는데 웹훅 서버에만 닿지 않으면 "웹훅 서버 접속 불가"로 따로 표시합니다. 서버 방화벽이 지금 쓰는 경로의 IP(예: LTE 통신사 IP)를 막고 있을 때 이렇게 됩니다.

## 전원 부족 감시

5초마다 Pi 전원 상태를 확인합니다. 읽는 곳은 `rpi_volt` hwmon의 `in0_lcrit_alarm`과 `vcgencmd get_throttled`입니다.

- 전압이 기준(약 4.63V) 아래로 떨어지면 바로 "⚡ Pi 전원 부족 감지"를 보냅니다. 그 순간 CPU 스로틀이 걸려 있으면 같이 알려 줍니다.
- 전원이 오락가락하는 동안에는 알림을 더 보내지 않고 횟수만 셉니다.
- 정해진 시간(기본 10분) 동안 다시 떨어지지 않으면 "🔌 Pi 전원 정상화"로 그동안의 횟수를 요약합니다.
- 확인 주기 사이에 지나간 짧은 전압 저하도, 부팅 후 기록 비트가 새로 켜진 것으로 한 번은 잡아냅니다.

웹 페이지 상태 칸에 현재 전원 상태, 부팅 후 기록(전원 부족, 스로틀 등), 감지 횟수가 표시됩니다.

## Iris 웹훅

Discord 웹훅 형식을 씁니다.

- **텍스트:** `{"content": ...}` JSON
- **파일:** `multipart/form-data`, 필드는 `payload_json`과 `files[n]`

**파일 첨부는 웹훅 서버가 첨부를 지원해야 됩니다.** kahl_schedule의 경우 `be5c651` 커밋부터 지원합니다. 지원하지 않는 서버는 `HTTP 415`로 거부합니다. 이때 clip-notifier는 "❌ 파일 전송 실패" 텍스트로 안내합니다.

## 구글 드라이브 업로드 (선택)

웹 설정의 "구글 드라이브에 업로드"를 켜면, 변환한 영상·사진을 카카오톡에 첨부하지 않고 **내 구글 드라이브**에 올립니다. 알림에는 설명과 링크만 보냅니다.

업로드는 각자 자기 구글 계정에 만든 작은 **Apps Script 웹 앱**이 맡습니다. 웹 앱은 만든 사람의 계정으로 실행되므로, 파일은 각자의 드라이브에 저장됩니다. clip-notifier에는 그 웹 앱 주소 하나만 넣으면 됩니다. Google Cloud 프로젝트나 OAuth 설정은 필요 없습니다.

- **업로드 위치:** 내 드라이브의 `SentryUSB` 폴더입니다(웹 설정에서 이름 변경 가능). 같은 이름의 폴더가 없으면 새로 만들고, 있으면 그 폴더를 씁니다. 파일 이름은 `SentryClips_2026-12-01_23-24-40-4cam.mp4`처럼 붙습니다.
- **업로드 실패 시:** 카카오톡 첨부로 대신 보내지 않고, 실패 이유만 알립니다.
- **공유 범위:** 기본은 비공개라서 내 구글 계정으로 로그인해야 링크가 열립니다. "링크가 있는 사람 누구나 보기"를 켜면 단톡방의 다른 사람도 열 수 있지만, 영상이 링크만으로 공개됩니다.
- **파일 크기:** 파일 하나당 35MB까지입니다. 웹 앱 요청 한도가 약 50MB이고, 파일을 글자(base64)로 바꿔 보내면 크기가 약 1/3 늘기 때문입니다. "작게"·"보통" 영상은 2~10MB라 충분합니다.
- **주소 보안:** 웹 앱 주소는 **비밀번호처럼 다루세요.** 주소를 아는 사람은 그 폴더에 파일을 올릴 수 있습니다. clip-notifier는 이 주소를 Pi에 root만 읽을 수 있게 저장하고, 웹 페이지에는 끝부분만 보여 줍니다. 주소가 새어 나가면 Apps Script에서 기존 배포를 보관(삭제)하고 새로 배포한 주소로 바꾸세요.
- **전송량:** 드라이브로 올린 양도 월 전송량에 포함되고, 따로 표시됩니다.

### 1. 웹 앱 만들기 (처음 한 번)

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
```

3. 오른쪽 위 **배포 → 새 배포**를 누르고, 유형 선택(톱니바퀴)에서 **웹 앱**을 고릅니다.
   - **다음 사용자 인증 정보로 실행:** 나
   - **액세스 권한이 있는 사용자:** 모든 사용자
4. **배포**를 누르면 권한 승인 창이 뜹니다. 내 계정을 고르고 허용합니다.
   - "Google에서 확인하지 않은 앱" 경고가 나오면 **고급 → (프로젝트 이름)(으)로 이동(안전하지 않음)**을 누릅니다. 내가 직접 만든 스크립트라서 나오는 경고입니다.
   - 이 스크립트는 드라이브에 폴더와 파일을 만들기 위해 드라이브 접근 권한을 요청합니다. 위 코드는 받은 파일을 지정한 폴더에 저장하고 링크를 돌려주는 일만 합니다.
5. 배포가 끝나면 나오는 **웹 앱 URL**(`https://script.google.com/macros/s/…/exec`)을 복사합니다.

### 2. clip-notifier에 연결

1. 웹 설정 "구글 드라이브" 칸의 **구글 드라이브 웹 앱 주소**에 복사한 URL을 붙여 넣습니다.
2. **업로드 테스트**를 누릅니다. 설정이 저장되고, 작은 텍스트 파일을 올려 그 링크를 보여 줍니다. 링크가 내 드라이브의 `SentryUSB` 폴더 안 파일로 열리면 성공입니다.
3. **구글 드라이브에 업로드**를 켜고 저장합니다. 그다음 SentryClips나 SavedClips 테스트 버튼으로 실제 영상이 드라이브 링크로 오는지 확인합니다.

### 스크립트를 바꿨을 때

- **다시 배포해야 반영됩니다:** Apps Script 코드를 고치면 **배포 → 배포 관리 → (연필 아이콘) → 버전: 새 버전 → 배포**로 다시 배포해야 반영됩니다. 이렇게 하면 주소는 그대로입니다.
- **오래된 스크립트 알림:** clip-notifier가 더 새로운 스크립트를 기대하면, 웹 페이지 상태에 "웹 앱 스크립트가 오래됐습니다"라고 표시합니다. 그때는 위 코드로 바꾸고 다시 배포하세요.

## 설치 (Sentry-USB-Rusty 설치 후)

[Sentry-USB-Rusty](https://github.com/Sentry-Six/Sentry-USB-Rusty) 설치가 끝나 Pi가 정상 동작하는 상태에서 진행합니다. 아직 설치하지 않았다면 그 저장소의 안내를 먼저 따라 하세요.

**준비 조건**
- Pi가 인터넷에 연결돼 있어야 합니다.
- SSH로 접속해 `sudo`를 쓸 수 있어야 합니다.

clip-notifier는 SentryUSB 파일을 고치지 않고 아래 위치에만 설치됩니다.

| 위치 | 내용 |
|---|---|
| `/opt/clip-notifier/clip_notifier.py` | 서비스 코드 |
| `/etc/systemd/system/clip-notifier.service` | systemd 서비스 |
| `/mutable/clip-notifier/` | 설정(`settings.json`)과 상태(`state.json`) |

### 1. Pi에 SSH로 접속

```bash
ssh <사용자>@<Pi 주소>
```

### 2. install.sh 받아서 실행

```bash
curl -fsSL https://raw.githubusercontent.com/perpet99/tesla_clip-notifier/main/install.sh -o /tmp/install.sh
sudo bash /tmp/install.sh
```

받지 않고 한 줄로 실행해도 됩니다.

```bash
curl -fsSL https://raw.githubusercontent.com/perpet99/tesla_clip-notifier/main/install.sh | sudo bash
```

`install.sh`는 다음을 차례로 합니다.

1. **코드 받기:** `clip_notifier.py`와 `clip-notifier.service`가 옆에 없으면 GitHub에서 받습니다. 저장소 전체를 받아 둔 폴더에서 `sudo ./install.sh`로 실행하면 그 폴더의 파일을 씁니다. GitHub에서 받을 때는 `main`의 최신 커밋 번호를 먼저 조회해 그 커밋의 파일을 받으므로, GitHub 캐시 때문에 예전 파일을 받는 일이 없습니다. 이 커밋 번호는 `/opt/clip-notifier/VERSION`에 기록됩니다.
2. **쓰기 가능으로 전환:** SentryUSB는 루트 파일시스템을 읽기 전용으로 쓰므로, 설치하는 동안만 쓰기 가능으로 바꿉니다.
3. **ffmpeg 설치:** 없으면 설치합니다. 사진·영상 첨부에 필요하고, 몇 분 걸릴 수 있습니다. 설치에 실패해도 멈추지 않고 경고만 냅니다. 이 경우 텍스트 알림만 갑니다. 건너뛰려면 `sudo CLIP_NOTIFIER_SKIP_FFMPEG=1 bash /tmp/install.sh`로 실행하세요.
   - Pi 시계가 아직 맞춰지지 않았으면 apt가 저장소 서명을 "Not live until …"으로 거부해 설치가 실패할 수 있습니다. `date`로 시각을 확인하고, 틀리면 잠시 뒤(시간 동기화 후) 다시 실행하세요.
4. **서비스 등록:** 코드와 서비스를 설치하고 서비스를 시작합니다. 부팅할 때도 자동으로 시작됩니다.
5. **원래대로 복구:** 루트 파일시스템을 원래 상태로 되돌립니다.

### 3. 웹 페이지에서 설정

1. 브라우저에서 `http://<Pi 주소>:8091/`에 접속합니다.
2. **Iris 전송 → 웹훅 주소**에 `https://서버:5443/api/webhooks/카카오톡_방_ID`를 입력합니다. 서버가 자체 서명 인증서를 쓰면 **인증서 검증**은 끈 채로 둡니다.
3. **저장**을 누릅니다.
4. **텍스트 테스트**를 눌러 카카오톡 방에 메시지가 오는지 확인합니다.
5. "첨부 파일" 칸의 **SentryClips 테스트**, **SavedClips 테스트**를 눌러 사진·영상까지 오는지 확인합니다. 각각 디스크에 그 종류의 이벤트가 하나 이상 있어야 합니다.

처음 실행할 때는 디스크에 이미 있던 이벤트를 기록만 하고 알림은 보내지 않습니다. 이후 새로 생기는 이벤트부터 알립니다.

### 4. 동작 확인

```bash
systemctl status clip-notifier
journalctl -u clip-notifier -f
```

## 업데이트

설치 2단계를 다시 하면 최신 코드로 바뀝니다. 설정과 상태는 `/mutable`에 있어서 그대로 유지되고, ffmpeg가 이미 있으면 다시 설치하지 않습니다.

## 제거

```bash
curl -fsSL https://raw.githubusercontent.com/perpet99/tesla_clip-notifier/main/install.sh -o /tmp/install.sh
sudo bash /tmp/install.sh uninstall
```

- 서비스와 `/opt/clip-notifier`를 지웁니다.
- 설정과 상태(`/mutable/clip-notifier`)는 남겨 둡니다. 완전히 지우려면 `sudo rm -rf /mutable/clip-notifier`도 실행하세요.
- ffmpeg는 그대로 둡니다. 필요 없으면 `sudo apt-get remove ffmpeg`로 지우세요. 이때도 루트 파일시스템을 잠시 쓰기 가능으로 바꿔야 합니다(`sudo mount / -o remount,rw`).

## SentryUSB를 다시 설치하거나 업데이트한 경우

- **SD 카드를 새로 굽거나 Sentry-USB-Rusty를 처음부터 다시 설치한 경우:** clip-notifier와 ffmpeg가 모두 사라집니다. 설치 1~3단계를 다시 하세요.
- **SentryUSB 업데이트 후:** `systemctl status clip-notifier`로 서비스가 살아 있는지 확인하세요. 사라졌다면 설치 2단계를 다시 하면 됩니다. 설정이 `/mutable`에 남아 있으면 3단계는 건너뛰어도 됩니다.

## 설정 (웹 페이지)

브라우저에서 `http://<Pi 주소>:8091/`에 접속합니다. 저장하면 재시작 없이 바로 적용됩니다.

| 항목 | 기본값 | 설명 |
|---|---|---|
| 알림 켜기, SentryClips, SavedClips | 켬 | 꺼 둔 동안 생긴 이벤트는 기록만 하므로, 다시 켜도 몰아서 오지 않습니다 |
| 암호화 영상 경고 | 켬 | 최대 6시간에 1번 |
| 확인 주기 / 묶음 대기 / 최대 대기 | 10 / 15 / 40초 | |
| 웹훅 주소 | 비어 있음 | `https://서버:5443/api/webhooks/방_ID`. 설치 후 처음 한 번 입력해야 알림이 갑니다 |
| 인증서 검증 | 끔 | 자체 서명 인증서 서버용 |
| 단계별 진행 알림 | 켬 | 감지 → 준비 → 업로드 → 완료 |
| 보낼 파일 | 영상 | 영상(4분할) / 사진 / 보내지 않음 |
| 카메라 | 4대 고정 | 전면, 후면, 좌측, 우측 |
| SentryClips 파일 크기 | 보통 | 사진: 원본 / 960px / 640px, 4분할: 2560×1920 / 1280×960 / 640×480, 전면만: 가로 1280 / 960 / 640 |
| SavedClips 파일 크기 | 보통 | 위와 같음 |
| 영상 길이 | 20초 | 이벤트 시점 앞뒤 |
| 최대 전송 크기 | 45MB | 웹훅 서버 기본 제한은 50MB |
| 파일 저장 대기 | 90초 | |
| 영상 변환 CPU 제한 | 3코어 | 제한 없음 / 3코어 / 2코어 / 1코어 |
| SentryClips 영상 구성 | 4분할 | 4분할 / 전면만 / 4분할 + 전면 |
| SavedClips 영상 구성 | 전면만 | 4분할 / 전면만 / 4분할 + 전면 |
| 구글 드라이브에 업로드 | 끔 | 켜면 첨부 대신 내 드라이브에 올리고 링크만 알림 |
| 구글 드라이브 웹 앱 주소 | 비어 있음 | 내 Apps Script 웹 앱 주소(…/exec). 끝부분만 표시 |
| 구글 드라이브 업로드 폴더 | SentryUSB | |
| 링크가 있는 사람 누구나 보기 | 끔 | 켜면 링크만으로 영상이 공개됨 |
| 전원 부족 알림 | 켬 | |
| 전원 확인 주기 | 5초 | |
| 정상화 판단 | 10분 | 이 시간 동안 다시 떨어지지 않으면 정상화 알림 |
| 인터넷 연결 알림 | 켬 | |
| 연결 확인 주기 | 30초 | 2회 연속 실패하면 끊김으로 판단 |

"첨부 파일" 칸에서 SentryClips와 SavedClips마다 영상 구성, 파일 크기, 테스트 버튼을 따로 둡니다. "SentryClips 테스트"·"SavedClips 테스트" 버튼은 디스크에 있는 그 종류의 가장 최근 이벤트로 전체 과정을 한 번 실행합니다. 누르면 화면에서 바꾼 설정을 먼저 저장한 뒤 실행합니다("텍스트 테스트"도 같음). 저장할 수 없는 값이 있으면 이유를 보여 주고 테스트하지 않습니다. 이때 보내는 메시지에는 `[테스트]`가 붙습니다. 예전 버전의 "파일 크기" 설정은 두 항목에 그대로 이어집니다.

설정은 `/mutable/clip-notifier/settings.json`에 저장됩니다. 웹 페이지에는 로그인이 없으니, Pi에 접속할 수 있는 네트워크라면 누구나 설정을 바꿀 수 있습니다. SentryUSB 웹 UI와 같은 조건입니다.

`/mutable/clip-notifier/env`에는 웹 서버 주소를 적을 수 있습니다. 바꾼 뒤에는 서비스를 재시작하세요.

```
CLIP_NOTIFIER_WEB_PORT=8091
CLIP_NOTIFIER_WEB_BIND=0.0.0.0
```

## 버전 확인과 업데이트 (웹 페이지)

웹 페이지의 "버전" 칸에서 설치된 버전과 GitHub `main`의 최신 버전을 비교해 보여 줍니다.

- **비교 결과:** 최신 버전이면 "최신 버전입니다"를 표시합니다. 새 버전이 있으면 몇 개의 커밋이 새로 올라왔는지와 각 커밋 메시지를 보여 줍니다.
- **확인 주기:** GitHub 조회 횟수 제한 때문에 결과를 10분 동안 재사용합니다. "다시 확인"을 누르면 바로 다시 조회합니다.
- **업데이트 버튼:** 새 버전이 있거나 설치 버전을 알 수 없을 때(`local` 등) 나타납니다. 누르면 확인 창을 띄운 뒤, 확인한 최신 커밋으로 `install.sh`를 실행합니다.
  - 업데이트 중에는 clip-notifier가 재시작되므로, 업데이트 작업은 서비스와 분리된 systemd 작업(`clip-notifier-update`)으로 돌립니다.
  - 진행 로그는 페이지에 실시간으로 보이고 `/mutable/clip-notifier/update.log`에도 남습니다.
  - 끝나면 페이지가 새로 고쳐져 새 버전을 표시합니다. 재시작한 서비스는 "🌐 인터넷 연결됨" 알림에 새 버전 번호를 붙여 보냅니다.
- **주의:** 웹 페이지에는 로그인이 없으니, 같은 네트워크에 있는 사람은 누구나 업데이트를 실행할 수 있습니다. 설치되는 코드는 항상 GitHub `main`의 최신 커밋입니다.

## 디버그 명령

```bash
python3 clip_notifier.py ls TeslaCam/SentryClips   # 이미지 안 폴더 목록
python3 clip_notifier.py scan                      # 현재 이벤트 폴더
python3 clip_notifier.py test-notify [--url URL]   # Iris 텍스트 테스트
```

## 한계

- 차가 폴더 정보를 고치는 도중에 읽으면 스캔이 실패하거나 일부만 보일 수 있습니다. 이 경우 그 회차는 건너뜁니다. 한 번 사라졌다 다시 보인 폴더로 알림이 중복되지는 않습니다.
- 차가 디스크에 쓰는 시점은 차가 정합니다. 감지 알림은 보통 1분 안에 오지만 보장되지는 않습니다.
- 한 번에 이벤트가 여러 개 들어오면 최근 3개만 파일을 보내고, 나머지는 이름만 알립니다.
- 차 안에서 알림을 받으려면 Pi가 인터넷에 연결돼 있어야 합니다.
