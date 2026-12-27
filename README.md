# plc-collector

실제 PLC(LS XBC-DR32H)로 만든 **터널 진입 신호와 환기팬(3상 모터)**을 RS-485로 1초마다 읽어, 라즈베리파이에서 실시간 대시보드로 보여 주는 프로젝트입니다.

- 대시보드는 **읽기 전용**입니다. 원격 화면(별도 서비스 plc-remote)은 공개 주소에서 늘 보기 전용이고, 원격 비상·원격 환기 강화·평상 단계 선택은 현장 관리자가 내부 네트워크에서 PIN으로 로그인했을 때만 됩니다. 복구와 정지, 그 밖의 운전 조작은 현장에서만 합니다.
- 데모 영상(약 2분): [YouTube](https://youtu.be/EJ5rLOVUr4I) — 비상 → 복구 → 평상 → 환기 강화 → 정지를 실제 장비(웹캠)와 대시보드로 함께 보여 줍니다.
- 데모 영상 2(원격 제어, 약 3분): [YouTube](https://youtu.be/mq9Il4rZTZk) — 전환 스위치가 원격일 때만 되는 원격 환기 강화·원격 비상, 현장 복구, 공개 주소의 보기 전용 화면을 보여 줍니다.
- 데모 영상 3(평상 단계, 약 4분): [YouTube](https://youtu.be/WHED0ZipzGc) — 전환 스위치가 원격일 때 원격 화면에서 평상 2단(저속+중속 20Hz)과 1단(15Hz)을 고르고, 환기 강화가 끝나면 고른 단계로 돌아오는 것을 보여 줍니다.

## 구성

```
 PLC (LS XBC-DR32H, 래더 v8)
  │  RS-485 · LS Cnet(XGT 전용 프로토콜) · USB 변환기
  ▼
 라즈베리파이 4 (Ubuntu, systemd)
  ├─ plc-collector  ← 이 저장소: 1초 수집 → 날짜별 CSV → 실시간 대시보드 ──HTTPS──▶ 브라우저(PC·휴대폰)
  │                    ├─ bridge.py ─MQTT─▶ mosquitto ─1884(내부, 읽기 전용)─▶ 구독자
  │                    └─ opcua_server.py ─OPC UA─4840(내부, 암호화·읽기 전용)─▶ 클라이언트
  └─ plc-remote     ← 별도 저장소: 원격 화면(공개는 보기 전용, 내부+PIN에서 원격 비상·강화) ┘
  ▲
  │  RS-485 · Modbus RTU(읽기 전용) · USB 변환기
 인버터 (LS iG5A) + 3상 모터(환기팬)  ◀── PLC가 릴레이 3개(운전, 저속, 중속)로 움직임
```

## 동작

| 상태 | 진입 신호 | 환기팬 | 다음 상태 |
|---|---|---|---|
| 평상 1단 | 파란 (진입 가능) | 저속 15Hz | 팬이 60초 돌면 환기 강화. 강화 버튼으로 바로 강화 |
| 평상 2단 | 파란 (진입 가능) | 저속+중속 20Hz | 평상 1단과 같음. 원격 제어에서 2단을 고른 때 |
| 환기 강화 | 파란 (진입 가능) | 중속 25Hz | 30초 뒤 평상 |
| 비상 | 빨간 (진입 금지) | 고속 40Hz | 현장의 복구 버튼을 누를 때까지 유지 |
| 복구 | 빨간 (진입 금지) | 고속 40Hz | 10초 뒤 평상. 그사이 비상 버튼을 누르면 다시 비상 |

- 비상 버튼은 언제든 비상으로 바꿉니다. 비상을 푸는 것은 현장의 복구 버튼뿐입니다.
- 팬은 3단 전환 스위치가 현장(LOCAL)이나 원격(REMOTE)일 때 돌고, 끔(OFF)이면 멈춥니다. 팬이 멈추면 평상 시간도 흐르지 않습니다.
- 원격 비상·원격 환기 강화 요청은 전환 스위치가 원격(REMOTE)일 때만 PLC가 받습니다(래더가 직접 확인).
- 평상 단계(1단 15Hz, 2단 20Hz)는 원격 제어 화면에서 고릅니다. 강화·비상·복구 중에 고르면 다음 평상부터 적용되고, 원격을 벗어나거나 PLC 전원을 다시 켜면 1단으로 돌아갑니다.
- PLC 전원을 켜면 늘 비상으로 시작합니다(안전한 쪽). 대시보드는 이 비상을 횟수에 넣지 않습니다.
- 시간 값은 PLC 데이터 레지스터(D00100~D00102)에 있어, 프로그램을 고치지 않고 바꿀 수 있습니다.
- 정지 버튼, 인버터 고장, PLC 전원 복귀 뒤에는 전환 스위치를 끔(OFF)으로 했다가 되돌려야 팬이 다시 돕니다.

I/O 맵과 래더(v8, 42렁) 설명은 대시보드의 **소개** 탭(`dashboard.html`)에 있습니다. 래더가 바뀌면 소개 탭과 이 README를 함께 고칩니다.

2026-12-24 18:03 전에는 같은 장비가 보행자 신호등(래더 v5)이었습니다. 그 전 기록은 대시보드 날짜별 기록에 "v5 신호등 시기"로 보입니다.

## 기능

| 기능 | 파일 |
|---|---|
| LS Cnet 통신 클라이언트. 라이브러리 없이 프로토콜 문서로 구현 | `xgt_client.py` |
| PLC 1초 수집, 날짜별 CSV. 변환기가 빠지면 다시 연결하고, 30초 동안 응답이 없으면 포트를 다시 엶 | `collector.py`, `config.json` |
| 인버터 수집: 주파수, 전류, 상태, 고장. 읽기 함수(03)만 보냄 | `inverter.py`, `inverter.json` |
| 실시간 대시보드 (아래 목록) | `dashboard.py`, `dashboard.html` |
| 문제 알림 메일: 수집 멈춤, PLC 무응답·에러, 백업, 온도 등. 파이에서 5분마다 확인 | `alert.py` |
| 이중 백업: 파이는 매시간 USB 메모리로, 노트북은 6시간마다 OneDrive로 | `backup.py`, `backup.ps1` |
| MQTT 발행: PLC·인버터 상태를 1초마다. 구독하지 않고 PLC에 쓰지 않음 | `bridge.py`, `deploy/` |
| OPC UA 서버: 같은 상태를 노드로. 등록한 클라이언트의 암호화 접속만 받고, 읽기 전용(쓰기·메서드·노드 추가 거절) | `opcua_server.py`, `requirements-opcua.txt` |
| 파이 서비스 등록·관리 | `pi_service.sh` |

대시보드가 보여 주는 것:
- 진입 신호와 상태, 남은 시간, 최근 상태 변화
- 최근 10분 타임라인
- 환기팬 회전 표시, PLC 지령과 인버터 단자 대조, 최근 10분 주파수 그래프
- 날짜별 기록(비상·환기 강화 횟수), 통신 품질, 원본 레지스터 값
- 장비가 꺼져 있을 때 지난 운전 구간 재생(고정 목록, 읽기 전용)

## 실행

필요한 것: Python 3, `pyserial`. 나머지는 표준 라이브러리입니다.

노트북(Windows):
```
python collector.py          # config.json 기준 수집 → data/plc_YYYYMMDD.csv
python collector.py --once   # 한 번 읽어 화면에 출력
python dashboard.py          # http://127.0.0.1:8765
```

라즈베리파이:
```
sudo ./pi_service.sh install            # 수집기와 대시보드 등록·시작
sudo ./pi_service.sh install-inverter   # 인버터 수집기 등록·시작
./pi_service.sh status                  # 상태 확인
./pi_service.sh restart dashboard       # 대시보드만 다시 시작 (수집 공백 없음)
./pi_service.sh restart bridge          # MQTT 발행 다시 시작 (수집 공백 없음)
./pi_service.sh restart opcua           # OPC UA 서버 다시 시작 (수집 공백 없음)
```

`dashboard.py`나 `bridge.py`를 바꾸면 대시보드, MQTT 발행, OPC UA 서버를 **모두** 다시 시작합니다. 셋이 같은 코드로 상태를 계산하기 때문입니다.

MQTT 브로커와 발행 서비스 (라즈베리파이, 저장소 폴더에서):
```
sudo apt install mosquitto mosquitto-clients python3-paho-mqtt
sudo install -o root -g mosquitto -m 640 deploy/plc-readonly.acl /etc/mosquitto/plc-readonly.acl
sudo install -o root -g root -m 644 deploy/mosquitto-plc.conf /etc/mosquitto/conf.d/plc.conf
sudo systemctl restart mosquitto
sudo ufw allow from <LAN 대역> to any port 1884 proto tcp
sudo ./pi_service.sh install-bridge     # 다시 시작은 ./pi_service.sh restart bridge
```

OPC UA 서버 설치 (라즈베리파이, 저장소 폴더에서). asyncua는 apt에 없어 저장소 밖 가상환경에 설치하고, 패키지는 해시로 고정합니다:
```
sudo apt install python3-venv
python3 -m venv ~/venvs/plc-opcua
~/venvs/plc-opcua/bin/pip install --require-hashes --only-binary :all: -r requirements-opcua.txt
~/venvs/plc-opcua/bin/python opcua_server.py --make-cert   # 서버 키·인증서를 ~/.config/plc-opcua에 만듦 (sudo 없이)
# 클라이언트 인증서를 ~/.config/plc-opcua/trusted/에 하나 이상 넣는다 (아래 "OPC UA로 받기")
sudo ./pi_service.sh install-opcua      # 등록·시작, 4840을 내부 대역에만 엶. 다시 시작은 ./pi_service.sh restart opcua
```
키·인증서가 없거나, 키 권한이 600보다 넓거나, `trusted/`가 비어 있으면 서버는 시작하지 않고 `logs/opcua.log`에 까닭을 남깁니다(서비스가 10초마다 다시 시도). 암호화 없이 몰래 돌지 않게 하려는 것입니다.

되돌리기는 `sudo ./pi_service.sh uninstall-opcua`입니다(서비스와 방화벽 규칙 삭제, 가상환경과 로그는 남김).

- 알림 메일 계정은 저장소 밖의 사용자 설정 파일에 둡니다. 자세한 내용은 `alert.py` 머리말에 있습니다.
- 명령의 전체 목록은 `pi_service.sh` 머리말에 있습니다.

## 시험

```
python -m unittest
```
PLC와 COM 포트 없이 돌아갑니다. 2026-12-26 기준 312개이고 약 35초 걸립니다. 선택 패키지가 없으면 그 시험(OPC UA 서버·인증서·읽기 예제 24개 등 27개)은 건너뜁니다. OPC UA 서버 시험은 파이에서 `~/venvs/plc-opcua/bin/python -m unittest test_opcua_server`로 돌립니다.

## MQTT로 받기

내부 네트워크에서 구독합니다. 1884는 읽기만 되고, 1883은 파이 안 전용입니다.
```
mosquitto_sub -h <파이 주소> -p 1884 -t 'plc-demo/#' -v
```

| 주제 | 보내는 때 | retained | QoS | 내용 |
|---|---|---|---|---|
| `plc-demo/plc1/status` | 접속할 때, PLC 연결 상태가 바뀔 때. 비정상으로 끊기면 브로커가 대신 보냄 | 예 | 1 | `bridge`("up"/"down"), `plc`(연결 상태), `ts` |
| `plc-demo/plc1/state` | 1초마다 | 예 | 0 | `scenario, now, conn, plc, phase, mode, fan, switch, remoteEmergency, settings, remaining, valueAt, fault, alarms, fanCheck` |
| `plc-demo/plc1/inverter` | 1초마다 | 예 | 0 | `conn, freq_hz, current_a, state, trip, ts` |
| `plc-demo/plc1/event` | 상태(`phase`)가 바뀔 때만 | 아니오 | 1 | `type, from, to, mode, ts` |

`state`의 값:

| 키 | 값 |
|---|---|
| `scenario` | `"tunnel-v7"`(래더 v7: REMOTE에서도 팬이 돌고 원격 요청을 받음). 2026-12-25 G-3 배포 전에는 `"tunnel-v6"`, 2026-12-24 18:03 전에는 이 키가 없고 신호등(v5) 뜻의 값이 나갔습니다 |
| `phase` | `normal`(평상), `boost`(환기 강화), `emergency`(비상), `recovery`(복구), `stop`(PLC STOP), `null`(알 수 없음) |
| `mode` | 강화가 시작된 방법: `timer`(평상 시간이 다 됨), `button`(강화 버튼). 강화가 아니면 `null` |
| `fan` | PLC가 인버터에 낸 지령: `stop`, `low`(저속 15Hz), `low2`(평상 2단 20Hz, 래더 v8), `mid`(중속 25Hz), `high`(고속 40Hz) |
| `switch` | 3단 전환 스위치 자리: `local`(현장), `off`(끔, 팬 정지), `remote`(원격), `unknown`(현장·원격이 함께 켜짐 = 배선 이상). 못 읽으면 `null` |
| `remoteEmergency` | 지금 비상이 원격 요청으로 걸린 것이면 `true`(PLC M00014), 아니면 `false`. 못 읽으면 `null` |
| `settings` | PLC 설정 시간(초): `normal`, `boost`, `recovery` |
| `fanCheck` | 지령과 인버터 입력 단자 대조: `ok`(3초 이상 계속 다르면 false), `same`(지금 같은지), `plc`·`inv`(단자 비트 P1=1, P6=32, P7=64), `since`. PLC나 인버터를 못 받으면 `null` |


- PLC 값(`state`)은 대시보드와 같은 이름(camelCase)이고, 인버터 값은 `freq_hz`처럼 밑줄 이름(snake_case)입니다.
- 시각(`ts`, `now`, `valueAt`)은 밀리초 단위 유닉스 시각입니다.
- 인버터 전원이 꺼져 있으면 `inverter`의 `conn`은 "off"이고, 나머지 값은 `null`입니다.
- `status`의 `bridge`가 "down"이면 발행이 멈춘 것입니다. 발행 서비스가 다시 켜질 때는 첫 계산(몇 초)이 끝난 뒤 up을 보냅니다.
- `event`의 `from`이 `null`이면 그 전 상태를 모르는 것입니다. PLC 전원을 켜면 `from: null, to: "emergency"`가 나갑니다.

## OPC UA로 받기

내부 네트워크에서 OPC UA 클라이언트(UaExpert, asyncua 등)로 접속합니다. 읽기만 됩니다.
```
opc.tcp://<파이 주소>:4840/plc-demo/          네임스페이스 urn:plc-demo:plc1
보안 정책 Basic256Sha256, 모드 SignAndEncrypt, 신원 익명      (None과 Sign만 하는 접속은 없음)
```

새 클라이언트를 등록하는 순서 (클라이언트마다 한 번):
1. 클라이언트 프로그램에서 자기 인증서를 만들거나 찾습니다. UaExpert는 처음 실행할 때 만들고, asyncua는 `setup_self_signed_certificate`로 만듭니다. 인증서 안의 앱 URI는 클라이언트가 접속할 때 쓰는 앱 URI와 같아야 합니다(다르면 `BadCertificateUriInvalid`).
2. 그 **인증서 파일만**(DER 또는 PEM, 개인 키 말고) 파이의 `~/.config/plc-opcua/trusted/`에 복사합니다.
3. `./pi_service.sh restart opcua` — 신뢰 목록은 서버가 시작할 때만 읽습니다.
4. 클라이언트에서도 서버 인증서(`~/.config/plc-opcua/server_cert.der`)를 신뢰합니다. UaExpert는 첫 접속 때 묻습니다.
5. 접속해 값을 읽어 봅니다. 등록하지 않은 인증서는 `BadCertificateUntrusted`로 거절됩니다.

읽기 예제 `opcua_read_example.py`는 `plc1` 아래 값을 한 번 읽어 한 줄씩 출력합니다(읽기만 함). asyncua 2.2.0이 있는 파이썬으로 돌립니다(다른 PC는 `pip install asyncua==2.2.0`).
```
python opcua_read_example.py --url opc.tcp://<파이 주소>:4840/plc-demo/ --cert my_cert.der --key my_key.pem --server-cert server_cert.der

plc1.state.conn = ok
plc1.state.phase = normal
plc1.inverter.freq_hz = (BadNoCommunication)      ← Good이 아니면 값 대신 상태
```
- 네 인자는 모두 필요합니다. 앱 URI는 클라이언트 인증서 안에서 읽습니다.
- 종료 코드: 0 정상, 1 접속·인증서 문제(할 일을 한 줄로 알려 줌), 2 인자 빠짐.
- 클라이언트 개인 키는 그 PC에만 둡니다. 서버(파이)에는 인증서(.der)만 넣습니다. 키와 인증서는 저장소에 넣지 않습니다(`.gitignore`가 `*.pem`, `*.der`를 막음).
- 처음에 asyncua가 "certificate does not contain the hostname in DNSNames" 경고를 한 줄 낼 수 있습니다. 클라이언트 인증서의 호스트 이름이 이 PC 이름과 달라서 나는 경고이고, 서버는 받아들입니다.

등록을 빼려면 `trusted/`에서 그 파일을 옮기고 다시 시작합니다. 서버 인증서는 1년짜리이고, 만료 30일 전부터 시작할 때 로그에 WARNING이 남습니다. 새로 만들 때는 `server_cert.der`를 다른 이름으로 옮겨 두고 `--make-cert`를 다시 실행한 뒤 다시 시작합니다(키는 그대로). 클라이언트는 새 서버 인증서를 다시 신뢰해야 합니다.

```
Objects
└─ plc1
   ├─ state      scenario, now, conn, plc, phase, mode, fan, switch, remoteEmergency, remaining, valueAt, fault
   │  ├─ settings   normal, boost, recovery
   │  ├─ alarms     errors, errorBits, warnings, warningBits
   │  └─ fanCheck   ok, same, plc, inv, since
   └─ inverter   conn, freq_hz, current_a, state, trip
```

- 이름과 뜻은 위 MQTT `state`·`inverter`와 같습니다. NodeId는 경로 그대로입니다(예: `ns=<번호>;s=plc1.state.phase`).
- 시각(`now`, `valueAt`, `since`)은 DateTime입니다. 각 값의 SourceTimestamp는 PLC 값이면 `valueAt`(마지막 정상 값의 시각)입니다.
- PLC를 못 받으면(`conn`이 "ok"가 아님) PLC 값은 비우고 상태를 `BadNoCommunication`으로 둡니다. 꺼진 장비의 옛 값을 정상으로 오해하지 않게 하려는 것입니다. `scenario`, `now`, `conn`, `valueAt`은 끊겨도 Good입니다. 인버터 값도 인버터 `conn` 기준으로 같습니다.
- 강화가 아닐 때 `mode`처럼 "없음"이 정상인 값은 Good + 빈 값입니다.

## 보안 설계

- 대시보드는 CSV를 읽기만 합니다. PLC와 COM 포트에는 접근하지 않습니다.
- 보안 헤더(CSP 등)를 보내고, Host 헤더를 검사합니다.
- 공개 주소 방문자와 운영자의 화면이 다릅니다. 복구 명령 같은 운영 정보는 운영자에게만 보입니다.
- 제어는 별도 서비스(plc-remote)로 나누었습니다.
- MQTT 발행은 1883(파이 안 전용)으로만 하고, 내부 구독용 1884는 읽기 전용 권한 파일(ACL)로 발행을 막습니다. 방화벽은 내부 대역만 허용하고, 공유기 포트포워딩은 하지 않습니다.
- OPC UA 서버(asyncua 2.2.0)는 기본값이 읽기 전용이 아니어서(익명도 쓰기·메서드 호출이 되고, 사용자 이름 admin이면 비밀번호 없이 관리자) 다섯 가지를 잠갔습니다: 원격 관리자 끔, 사용자 관리(아래), 읽기·찾아보기·구독만 허용하는 권한 규칙, 익명 신원만, 쓰기 가능한 노드 없음. 쓰기·메서드 호출·노드 추가·admin 접속이 거절되는지 시험으로 확인합니다. 방화벽과 서비스 설정(IPAddressAllow) 둘 다 내부 대역만 받습니다.
- OPC UA는 Basic256Sha256 서명·암호화(SignAndEncrypt)만 열고, `trusted/`에 등록한 클라이언트 인증서만 받습니다(시간·앱 URI·키 용도도 확인). 서버 키는 저장소 밖(`~/.config/plc-opcua`, 권한 600)에 두고 커밋하지 않습니다(`.gitignore`에 `*.pem`, `*.der`).
- 사용자 관리는 2026-12-26(D-4)에 바꿨습니다. asyncua는 보안 정책에서 None을 빼도 엔드포인트 찾기용 None 채널에서 세션을 만드는 것을 막지 않습니다. 그래서 세션을 활성화할 때 **보안 채널의 클라이언트 인증서가 없으면 거절**합니다. 이름·비밀번호가 붙은 접속도 거절하고, 나머지는 익명 역할만 줍니다. 클라이언트 프로그램의 검사를 건너뛰고 None 채널로 직접 세션을 만들어도 활성화와 읽기가 거절되는지 시험으로 확인합니다.
- 거절된 접속(신뢰 안 된 인증서, 쓰기, 활성화 안 된 세션)은 asyncua가 `~/plc-collector/logs/opcua.log`에 ERROR와 Traceback으로 남깁니다. 같은 줄이 `journalctl -u plc-opcua` 출력에도 글자로 나오지만, 표준 출력으로 들어가 journal 우선순위는 info라서 `journalctl -p err`로 거르면 보이지 않습니다. 누가 접속을 시도했는지 남기려고 숨기지 않습니다. 서버 이상은 우리 로거 `opcua`의 ERROR로 판단합니다.

## 지금 한계 (2026-12-26 기준)

- 원격 쓰기는 원격 비상과 원격 환기 강화 두 가지뿐이고, 내부 네트워크 + PIN 로그인 + 전환 스위치 원격(REMOTE)일 때만 됩니다. 복구와 정지는 원격으로 하지 않습니다(안전 쪽).
- USB 수신 오류는 좋아졌지만 아직 관찰 중입니다. 신호등 시기에는 약 400바퀴(약 4시간 40분)에 1번 났습니다. 12/24 원격 제어 쪽 USB 연장선을 바꾸고 램프 릴레이를 뺀 뒤로는, 12/25 12:20까지 PLC가 답한 약 23시간 동안 수신 멈춤과 커널 USB 오류가 0번입니다(그 사이 무응답 3번은 배선 작업으로 PLC 전원을 끈 때). 다시 나도 30초 뒤 포트를 다시 열어 스스로 복구합니다.
- MQTT는 내부 네트워크에서만, 계정 없이 읽기 전용으로 열려 있습니다. 밖으로 공개하려면 계정과 TLS가 먼저 필요합니다 (예정).
- OPC UA 인증서는 자체 서명이고, 신뢰 목록은 파일을 손으로 넣고 서비스를 다시 시작해야 바뀝니다. 폐기 목록(CRL)은 쓰지 않으므로 등록을 빼려면 파일을 옮깁니다. 서버 인증서는 1년마다 새로 만들어야 합니다.
- 화면에서 속도를 바꾸는 기능은 **아직 없습니다** (예정).

## 문제 해결 기록

`docs/`에 단계마다 플랜과 완료 보고서가 있습니다. 대표적인 것:

- [PLC 에러 LED 점멸 해결](docs/261212-0041-PLC에러LED점멸해결-완료보고서.md)
- [USB 변환기 분리 시 재연결](docs/261212-0956-USB변환기분리시재연결-완료보고서.md)
- [USB 수신 멈춤 해결](docs/261216-1506-USB수신멈춤해결-완료보고서.md)
- [대시보드 공개 대비 보안 수정](docs/261214-1411-대시보드공개대비보안수정-완료보고서.md)
- [신호등 래더 v5](docs/261215-1448-신호등래더v5-파일생성-완료보고서.md)
- [릴레이 다이오드 시험 결과](docs/261219-1000-릴레이다이오드시험-결과보고서.md)
- [모터 화면](docs/261222-1917-모터화면M단계-완료보고서.md)
- [터널 래더 v6과 중속 배선, 현장 시험](docs/261224-1825-E1래더v6과중속배선-완료보고서.md)
- [대시보드 터널 해석 1차](docs/261225-0840-E2a1대시보드터널해석-완료보고서.md), [2차](docs/261225-0857-E2a2대시보드터널해석-완료보고서.md)

## 폴더

```
collector.py  xgt_client.py  config.json     PLC 수집
inverter.py   inverter.json                  인버터 수집
dashboard.py  dashboard.html                 대시보드
bridge.py     deploy/                        MQTT 발행, 브로커 설정
opcua_server.py  requirements-opcua.txt      OPC UA 서버, 가상환경 패키지(해시 고정)
alert.py  backup.py  backup.ps1  auto_start.ps1  pi_service.sh   운영
test_*.py                                    시험
docs/                                        플랜·보고서·배선 그림
data/, logs/                                 수집 결과 (저장소에 넣지 않음)
```
