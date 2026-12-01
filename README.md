# clip-notifier

차가 `TeslaCam/SentryClips` 또는 `TeslaCam/SavedClips`에 새 이벤트 폴더를 만들면 Iris 웹훅으로 카카오톡에 알립니다. 감지한 이벤트의 사진이나 영상도 함께 보냅니다. [Sentry-USB-Rusty](https://github.com/Sentry-Six/Sentry-USB-Rusty)가 설치된 Raspberry Pi에서 동작하며, SentryUSB 기존 코드는 건드리지 않는 독립 서비스입니다.

## 동작 방식

1. **감지:** 10초마다 `/backingfiles/cam_disk.bin`을 **마운트하지 않고 읽기 전용으로** 읽습니다. MBR과 exFAT/FAT32 구조를 직접 해석해 이벤트 폴더 목록을 얻습니다.
   - USB gadget은 이 파일에 일반 파일 쓰기로 기록합니다. 그래서 같은 파일을 읽으면 페이지 캐시를 통해 차가 방금 쓴 내용이 보입니다.
2. **감지 알림:** 새 폴더를 찾으면 바로 "🚨 이벤트 감지" 메시지를 보냅니다(단계별 알림이 켜져 있을 때).
3. **파일 대기:** 묶음 대기 시간 동안 이벤트를 모읍니다. 그다음 이벤트 시각이 들어 있는 클립을 고르고, 차가 그 클립을 다 쓸 때까지(파일 크기가 더 이상 바뀌지 않을 때까지) 기다립니다.
4. **변환:** 항상 전면, 후면, 좌측, 우측 4대 카메라의 클립을 이미지에서 꺼내 ffmpeg로 처리합니다.
   - **사진:** 이벤트 시점 화면을 카메라별로 1장씩, 모두 4장 보냅니다.
   - **영상:** 4대 카메라의 이벤트 앞뒤 구간을 2×2 화면 분할로 합쳐 **파일 하나**로 보냅니다. 배치는 ↖전면 ↗후면 ↙좌측 ↘우측이고, 없는 카메라는 검은 화면으로 채웁니다.
   - 영상에는 무음 오디오 트랙을 넣습니다. 카카오톡이 오디오 없는 영상을 거부할 수 있기 때문입니다.
   - 인코딩은 소프트웨어(libx264 `ultrafast`)로만 합니다. Pi 4의 하드웨어 인코더(`h264_v4l2m2m`)는 테스트 중 커널 드라이버가 먹통이 되어(`bcm2835-codec: Mutex fail`) 이후 모든 인코딩이 멈췄습니다.
   - 결과가 최대 전송 크기를 넘으면 한 단계 더 작게 다시 만듭니다.
5. **전송:** "⬆️ 업로드 중" 메시지를 보낸 뒤 파일과 설명을 한 번에 보냅니다. 실패하면 이유를 텍스트로 알립니다.

단계별 알림을 끄면 마지막 메시지(파일과 설명)만 갑니다.

### Pi 4에서 측정한 처리 시간

| 작업 | 시간 | 크기 |
|---|---|---|
| 클립 추출 (25MB) | 0.7초 | – |
| 사진, 보통(960px) | 카메라당 0.5초 | 장당 약 30KB |
| 4분할 영상 20초, 보통(1280×960) | 약 35초 | 약 5.8MB |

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

1. **코드 받기:** `clip_notifier.py`와 `clip-notifier.service`가 옆에 없으면 GitHub에서 받습니다. 저장소 전체를 받아 둔 폴더에서 `sudo ./install.sh`로 실행하면 그 폴더의 파일을 씁니다.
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
5. **최근 이벤트로 테스트**를 눌러 사진·영상까지 오는지 확인합니다. 디스크에 이벤트가 하나 이상 있어야 합니다.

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
| 확인 주기 / 묶음 대기 / 최대 대기 | 10 / 15 / 40초 | |
| 웹훅 주소 | 비어 있음 | `https://서버:5443/api/webhooks/방_ID`. 설치 후 처음 한 번 입력해야 알림이 갑니다 |
| 인증서 검증 | 끔 | 자체 서명 인증서 서버용 |
| 단계별 진행 알림 | 켬 | 감지 → 준비 → 업로드 → 완료 |
| 보낼 파일 | 사진 | 사진 / 영상 / 보내지 않음 |
| 카메라 | 4대 고정 | 전면, 후면, 좌측, 우측 |
| 파일 크기 | 보통 | 사진: 원본 / 960px / 640px, 4분할 영상: 2560×1920 / 1280×960 / 640×480 |
| 영상 길이 | 20초 | 이벤트 시점 앞뒤 |
| 최대 전송 크기 | 45MB | 웹훅 서버 기본 제한은 50MB |
| 파일 저장 대기 | 90초 | |
| 전원 부족 알림 | 켬 | |
| 전원 확인 주기 | 5초 | |
| 정상화 판단 | 10분 | 이 시간 동안 다시 떨어지지 않으면 정상화 알림 |

"최근 이벤트로 테스트" 버튼은 디스크에 있는 가장 최근 이벤트로 전체 과정을 한 번 실행합니다. 이때 보내는 메시지에는 `[테스트]`가 붙습니다.

설정은 `/mutable/clip-notifier/settings.json`에 저장됩니다. 웹 페이지에는 로그인이 없으니, Pi에 접속할 수 있는 네트워크라면 누구나 설정을 바꿀 수 있습니다. SentryUSB 웹 UI와 같은 조건입니다.

`/mutable/clip-notifier/env`에는 웹 서버 주소를 적을 수 있습니다. 바꾼 뒤에는 서비스를 재시작하세요.

```
CLIP_NOTIFIER_WEB_PORT=8091
CLIP_NOTIFIER_WEB_BIND=0.0.0.0
```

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
