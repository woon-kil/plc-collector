#!/usr/bin/env bash
# 라즈베리파이에서 수집기와 대시보드를 자동 실행하고, 매시간 USB 메모리에 백업한다 (systemd)
#
#   sudo ./pi_service.sh install     등록(이미 있으면 갱신) 후 바로 시작, 방화벽 허용
#   sudo ./pi_service.sh start       다시 켜기
#   sudo ./pi_service.sh stop        끄기. 파이를 다시 켜도 꺼진 상태 유지 (백업은 계속)
#   sudo ./pi_service.sh uninstall   끄고 등록 삭제 (데이터와 로그는 유지)
#   ./pi_service.sh restart          코드를 바꾼 뒤 둘 다 다시 실행 (약 10초 수집 공백)
#   ./pi_service.sh restart dashboard   대시보드만 다시 실행 (수집 공백 없음)
#   ./pi_service.sh restart collector   수집기만 다시 실행 (약 10초 수집 공백)
#   sudo ./pi_service.sh install-inverter     인버터 수집기만 등록하고 시작 (PLC 수집기와 대시보드는 그대로)
#   sudo ./pi_service.sh uninstall-inverter   인버터 수집기만 끄고 등록 삭제 (데이터 유지)
#   ./pi_service.sh restart inverter    인버터 수집기만 다시 실행
#   sudo ./pi_service.sh install-bridge     MQTT 발행만 등록하고 시작 (먼저 python3-paho-mqtt 설치, 다른 서비스는 그대로)
#   sudo ./pi_service.sh uninstall-bridge   MQTT 발행만 끄고 등록 삭제
#   ./pi_service.sh restart bridge      MQTT 발행만 다시 실행
#   sudo ./pi_service.sh install-opcua      OPC UA 서버만 등록하고 시작, 4840 내부 대역 방화벽 허용 (먼저 venv 설치, README)
#   sudo ./pi_service.sh uninstall-opcua    OPC UA 서버만 끄고 등록·방화벽 규칙 삭제
#   ./pi_service.sh restart opcua       OPC UA 서버만 다시 실행
#   ./pi_service.sh status           동작 상태 확인
#   ./pi_service.sh pin              화면 접속 PIN 확인 (공개 모드라 PIN 없음)
#   ./pi_service.sh backup           지금 USB 메모리에 백업
#   ./pi_service.sh backup-check     백업 파일이 온전한지 검사
#   ./pi_service.sh alert-test       알림 시험 메일 1통 (설정: ~/.config/plc-alert/smtp.json)
set -euo pipefail

DIR=$(dirname "$(readlink -f "$0")")
OWNER=$(stat -c %U "$DIR")
PORT=8765
# 화면 접속을 허용할 공유기 대역(site.json의 lan). 내부 사설 대역의 일부일 때만 받고, 아니면 빈 값
LAN=$(/usr/bin/python3 - "$DIR/site.json" <<'PY'
import ipaddress, json, sys
HOME_LANS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
try:
    net = ipaddress.ip_network(json.load(open(sys.argv[1], encoding="utf-8"))["lan"], strict=False)
    print(net if any(net.version == 4 and net.subnet_of(h) for h in HOME_LANS) else "")
except Exception:
    print("")        # 없거나 틀리면 빈 값. set -e로 스크립트가 멈추지 않게 여기서 끝낸다
PY
)
NO_LAN_MSG="site.json의 lan이 없거나 내부 대역이 아니어서 화면 접속 방화벽 규칙을"
USB=/mnt/plc-backup                   # 백업용 USB 메모리
BACKUP_WARN_HOURS=3
SERVICES=(plc-collector plc-dashboard)
INVERTER=plc-inverter                 # 따로 등록하고 따로 끈다
BRIDGE=plc-bridge                     # MQTT 발행. 따로 등록하고 따로 끈다
OPCUA=plc-opcua                       # OPC UA 서버. 따로 등록하고 따로 끈다
OPCUA_PORT=4840
# asyncua는 apt에 없어 폴더 주인의 가상환경에 설치한다(requirements-opcua.txt). sudo로 실행해도 주인의 홈을 본다
OPCUA_PYTHON="$(getent passwd "$OWNER" | cut -d: -f6)/venvs/plc-opcua/bin/python"
RULE=(allow from "$LAN" to any port "$PORT" proto tcp)
OPCUA_RULE=(allow from "$LAN" to any port "$OPCUA_PORT" proto tcp)

die() { echo "오류: $*" >&2; exit 1; }
need_root() { [ "$(id -u)" = 0 ] || die "관리자 권한이 필요합니다: sudo $DIR/pi_service.sh $1"; }

# 이름, 설명, 실행할 파일과 옵션, 쓰기 허용 폴더, 추가 설정, 파이썬(생략하면 시스템 파이썬)
write_unit() {
    cat > "/etc/systemd/system/$1.service" <<UNIT
# pi_service.sh가 만든 파일
[Unit]
Description=$2
After=network.target
StartLimitIntervalSec=0

[Service]
User=$OWNER
WorkingDirectory=$DIR
ExecStart=${6:-/usr/bin/python3} $DIR/$3
Restart=always
RestartSec=10
Environment=PYTHONDONTWRITEBYTECODE=1
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=$4
$5

[Install]
WantedBy=multi-user.target
UNIT
}

# 시리얼 포트를 쓰는 수집기의 추가 설정.
# 켤 때 커널이 배터리 시계(RTC)에서 시각을 가져왔으면(hctosys=1) 기다리지 않는다.
# 아니면 전원을 켠 뒤 2분까지만 인터넷 시각 동기화를 기다린다
SERIAL_UNIT="SupplementaryGroups=dialout
DevicePolicy=closed
DeviceAllow=char-ttyUSB rw
TimeoutStartSec=180
ExecStartPre=/bin/bash -c 'while ! grep -qs 1 /sys/class/rtc/rtc0/hctosys && [ ! -e /run/systemd/timesync/synchronized ] && read -r up _ < /proc/uptime && [ \$\${up%%%%.*} -lt 120 ]; do sleep 1; done'"

# 인버터 변환기(CH343G)는 ttyACM으로 잡힌다. 서비스가 시작할 때 드라이버가 올라와 있어야 허용 목록에 들어간다.
# ttyUSB(FT232) 권한도 그대로 두어 되돌릴 수 있다
INVERTER_UNIT="$SERIAL_UNIT
DeviceAllow=char-ttyACM rw

[Unit]
Wants=modprobe@cdc_acm.service
After=modprobe@cdc_acm.service"

# MQTT 발행은 시리얼 포트를 쓰지 않는다. 브로커(mosquitto)가 있으면 그 뒤에 켜고, 없어도 혼자 다시 접속한다.
# CSV를 읽기만 하므로 수집을 방해하지 않게 우선순위를 낮춘다
BRIDGE_UNIT="PrivateDevices=yes
Nice=10

[Unit]
Wants=mosquitto.service
After=mosquitto.service"

# OPC UA 서버도 CSV만 읽는다. 방화벽(ufw)에 더해 서비스 자체도 파이 안과 내부 대역에서 온 접속만 받는다.
# 내부 대역을 모르면(site.json) 파이 안에서만 받는다
OPCUA_UNIT="PrivateDevices=yes
Nice=10
IPAddressDeny=any
IPAddressAllow=localhost${LAN:+ $LAN}"

# 수집을 방해하지 않게 가장 낮은 우선순위로 실행한다. USB 메모리 연결 여부는 backup.py가 확인한다
write_backup_units() {
    cat > /etc/systemd/system/plc-backup.service <<UNIT
# pi_service.sh가 만든 파일
[Unit]
Description=PLC 데이터 USB 백업
After=$(systemd-escape -p --suffix=mount "$USB")

[Service]
Type=oneshot
User=$OWNER
WorkingDirectory=$DIR
ExecStart=/usr/bin/python3 $DIR/backup.py
TimeoutStartSec=30min
Nice=15
IOSchedulingClass=idle
Environment=PYTHONDONTWRITEBYTECODE=1
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=$DIR/logs -$USB
PrivateDevices=yes
UNIT
    cat > /etc/systemd/system/plc-backup.timer <<UNIT
# pi_service.sh가 만든 파일
[Unit]
Description=매시간 PLC 데이터 USB 백업

[Timer]
OnCalendar=*-*-* *:05:00
Persistent=true

[Install]
WantedBy=timers.target
UNIT
}

write_alert_units() {
    cat > /etc/systemd/system/plc-alert.service <<UNIT
# pi_service.sh가 만든 파일
[Unit]
Description=PLC 문제 알림 메일

[Service]
Type=oneshot
User=$OWNER
WorkingDirectory=$DIR
ExecStart=/usr/bin/python3 $DIR/alert.py
TimeoutStartSec=2min
Nice=15
Environment=PYTHONDONTWRITEBYTECODE=1
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=$DIR/logs
PrivateDevices=yes
UNIT
    cat > /etc/systemd/system/plc-alert.timer <<UNIT
# pi_service.sh가 만든 파일
[Unit]
Description=5분마다 PLC 문제 확인

[Timer]
OnCalendar=*:0/5:30

[Install]
WantedBy=timers.target
UNIT
}

prepare_install() {
    [ "$OWNER" != root ] || die "프로젝트 폴더의 소유자가 root입니다. 일반 계정의 폴더에 설치하세요."
    /usr/bin/python3 -c 'import serial' || die "pyserial이 없습니다: sudo apt install python3-serial"
    install -d -o "$OWNER" -g "$(id -gn "$OWNER")" "$DIR/data" "$DIR/logs"
}

install_inverter() {
    prepare_install
    write_unit "$INVERTER" "인버터 수집기" inverter.py "$DIR/data $DIR/logs" "$INVERTER_UNIT"
    systemctl daemon-reload
    systemctl enable "$INVERTER"
    systemctl restart "$INVERTER"
}

uninstall_inverter() {
    [ -e "/etc/systemd/system/$INVERTER.service" ] || { echo "인버터 수집기: 등록되어 있지 않음"; return; }
    systemctl disable --now "$INVERTER"
    rm "/etc/systemd/system/$INVERTER.service"
    systemctl daemon-reload
    echo "인버터 수집기 등록을 삭제했습니다. 데이터와 로그는 그대로 있습니다."
}

install_bridge() {
    prepare_install
    /usr/bin/python3 -c 'import paho.mqtt' || die "paho-mqtt가 없습니다: sudo apt install python3-paho-mqtt"
    write_unit "$BRIDGE" "PLC MQTT 발행" bridge.py "$DIR/logs" "$BRIDGE_UNIT"
    systemctl daemon-reload
    systemctl enable "$BRIDGE"
    systemctl restart "$BRIDGE"
}

uninstall_bridge() {
    [ -e "/etc/systemd/system/$BRIDGE.service" ] || { echo "MQTT 발행: 등록되어 있지 않음"; return; }
    systemctl disable --now "$BRIDGE"
    rm "/etc/systemd/system/$BRIDGE.service"
    systemctl daemon-reload
    echo "MQTT 발행 등록을 삭제했습니다. 로그는 그대로 있습니다."
}

install_opcua() {
    prepare_install
    runuser -u "$OWNER" -- "$OPCUA_PYTHON" -c 'import asyncua, serial' \
        || die "OPC UA 가상환경이 없거나 패키지가 빠졌습니다: $OPCUA_PYTHON (README의 OPC UA 설치 참고)"
    write_unit "$OPCUA" "PLC OPC UA 서버" opcua_server.py "$DIR/logs" "$OPCUA_UNIT" "$OPCUA_PYTHON"
    systemctl daemon-reload
    systemctl enable "$OPCUA"
    systemctl restart "$OPCUA"
    if ! command -v ufw > /dev/null; then return 0; fi
    if [ -n "$LAN" ]; then ufw "${OPCUA_RULE[@]}"; else echo "site.json의 lan이 없어 OPC UA 방화벽 규칙을 만들지 않음(파이 안에서만 접속)"; fi
}

uninstall_opcua() {
    [ -e "/etc/systemd/system/$OPCUA.service" ] || { echo "OPC UA 서버: 등록되어 있지 않음"; return; }
    systemctl disable --now "$OPCUA"
    rm "/etc/systemd/system/$OPCUA.service"
    systemctl daemon-reload
    if command -v ufw > /dev/null && [ -n "$LAN" ]; then ufw delete "${OPCUA_RULE[@]}" || true; fi
    echo "OPC UA 서버 등록을 삭제했습니다. 로그와 가상환경은 그대로 있습니다."
}

install_services() {
    prepare_install
    write_unit plc-collector "PLC 수집기" collector.py "$DIR/data $DIR/logs" "$SERIAL_UNIT"
    # 포트폴리오 공개: PIN 없이 공유기 안과 공개 주소(Cloudflare 터널)에서 누구나 본다. 화면은 읽기 전용
    write_unit plc-dashboard "PLC 대시보드" "dashboard.py --port $PORT --public" "$DIR/logs" "PrivateDevices=yes"
    write_backup_units
    write_alert_units
    systemctl daemon-reload
    systemctl enable --now plc-backup.timer plc-alert.timer
    systemctl enable "${SERVICES[@]}"
    systemctl restart "${SERVICES[@]}"
    if ! command -v ufw > /dev/null; then return 0; fi
    if [ -n "$LAN" ]; then ufw "${RULE[@]}"; else echo "$NO_LAN_MSG 만들지 않음"; fi
}

uninstall_services() {
    if [ -e /etc/systemd/system/plc-alert.timer ]; then
        systemctl disable --now plc-alert.timer
        rm /etc/systemd/system/plc-alert.{timer,service}
    fi
    if [ -e /etc/systemd/system/plc-backup.timer ]; then
        systemctl disable --now plc-backup.timer
        rm /etc/systemd/system/plc-backup.{timer,service}
    fi
    for s in "${SERVICES[@]}"; do
        [ -e "/etc/systemd/system/$s.service" ] || continue
        systemctl disable --now "$s"
        rm "/etc/systemd/system/$s.service"
    done
    systemctl daemon-reload
    if command -v ufw > /dev/null; then
        if [ -n "$LAN" ]; then ufw delete "${RULE[@]}" || true
        else echo "$NO_LAN_MSG 지우지 않음. sudo ufw status로 남은 규칙을 확인하세요"; fi
    fi
    echo "등록을 삭제했습니다. 데이터와 로그는 그대로 있습니다."
}

# 같은 계정이면 관리자 암호 없이 프로세스를 끝낼 수 있고, systemd가 10초 뒤 다시 실행한다
restart_services() {
    local targets
    case "${1:-}" in
        "")        targets=("${SERVICES[@]}") ;;
        dashboard) targets=(plc-dashboard) ;;
        collector) targets=(plc-collector) ;;
        inverter)  targets=("$INVERTER") ;;
        bridge)    targets=("$BRIDGE") ;;
        opcua)     targets=("$OPCUA") ;;
        *)         echo "오류: restart 대상은 dashboard, collector, inverter, bridge, opcua입니다 (생략하면 앞의 둘)" >&2; exit 2 ;;
    esac
    for s in "${targets[@]}"; do
        pid=$(systemctl show -p MainPID --value "$s")
        if [ "$pid" != 0 ]; then kill "$pid"; else echo "$s: 동작 중이 아님"; fi
    done
    sleep 13
    show_status
}

show_backup() {
    echo "백업: 자동 실행 $(systemctl is-enabled plc-backup.timer 2> /dev/null || true)"
    mountpoint -q "$USB" || echo "  경고: USB 메모리가 연결되지 않음 ($USB)"
    last=$(cat "$DIR"/logs/backup.log.1 "$DIR"/logs/backup.log 2> /dev/null | grep ' INFO 백업 완료' | tail -n 1 | cut -c1-19 || true)
    if [ -z "$last" ]; then
        echo "  경고: 성공한 백업이 없음"
        return
    fi
    echo "  마지막 성공: $last"
    if [ $(($(date +%s) - $(date -d "$last" +%s))) -gt $((BACKUP_WARN_HOURS * 3600)) ]; then
        echo "  경고: ${BACKUP_WARN_HOURS}시간 넘게 성공하지 못함 ($DIR/logs/backup.log 확인)"
    fi
}

show_alert() {
    echo "알림: 자동 실행 $(systemctl is-enabled plc-alert.timer 2> /dev/null || true)"
    local home
    home=$(getent passwd "$OWNER" | cut -d: -f6)      # sudo로 실행해도 폴더 주인의 설정을 봄
    [ -f "$home/.config/plc-alert/smtp.json" ] || echo "  메일 설정 없음: $home/.config/plc-alert/smtp.json"
    if [ -f "$DIR/logs/alert.log" ]; then echo "  최근: $(tail -n 1 "$DIR/logs/alert.log")"; fi
}

show_inverter() {
    [ -e "/etc/systemd/system/$INVERTER.service" ] || return 0
    echo "인버터 수집기: 자동 실행 $(systemctl is-enabled "$INVERTER" 2> /dev/null || true)," \
         "상태 $(systemctl is-active "$INVERTER" || true), 재시작 $(systemctl show -p NRestarts --value "$INVERTER")회"
    local csv
    csv="$DIR/data/inv_$(date +%Y%m%d).csv"
    if [ -s "$csv" ]; then echo "  마지막 행: $(tail -n 1 "$csv")"; else echo "  오늘 CSV: 없음"; fi
}

show_bridge() {
    [ -e "/etc/systemd/system/$BRIDGE.service" ] || return 0
    echo "MQTT 발행: 자동 실행 $(systemctl is-enabled "$BRIDGE" 2> /dev/null || true)," \
         "상태 $(systemctl is-active "$BRIDGE" || true), 재시작 $(systemctl show -p NRestarts --value "$BRIDGE")회," \
         "브로커(mosquitto) $(systemctl is-active mosquitto 2> /dev/null || true)"
    if [ -f "$DIR/logs/bridge.log" ]; then echo "  최근 로그: $(tail -n 1 "$DIR/logs/bridge.log")"; fi
}

show_opcua() {
    [ -e "/etc/systemd/system/$OPCUA.service" ] || return 0
    echo "OPC UA 서버: 자동 실행 $(systemctl is-enabled "$OPCUA" 2> /dev/null || true)," \
         "상태 $(systemctl is-active "$OPCUA" || true), 재시작 $(systemctl show -p NRestarts --value "$OPCUA")회"
    if [ -f "$DIR/logs/opcua.log" ]; then echo "  최근 로그: $(tail -n 1 "$DIR/logs/opcua.log")"; fi
}

# 값은 보이지 않고, 비어 있는 항목 이름만 알린다
show_site() {
    /usr/bin/python3 - "$DIR/site.json" <<'PY' || true
import json, sys
KEYS = ("pi_ssh", "dash_url", "lan", "public_host")
try:
    site = json.load(open(sys.argv[1], encoding="utf-8"))
except FileNotFoundError:
    print("집마다 다른 설정(site.json): 설정 없음. site.example.json을 복사해 채우세요")
    sys.exit()
except (OSError, ValueError) as e:
    print("집마다 다른 설정(site.json): 읽지 못함", type(e).__name__)
    sys.exit()
empty = [k for k in KEYS if not (isinstance(site, dict) and isinstance(site.get(k), str) and site[k])]
print("집마다 다른 설정(site.json):", "빈 항목: " + ", ".join(empty) if empty else "모두 채움")
PY
    if [ -z "$LAN" ]; then echo "  $NO_LAN_MSG 만들 수 없음(install)"; fi
}

show_status() {
    for s in "${SERVICES[@]}"; do
        echo "$s: 자동 실행 $(systemctl is-enabled "$s" 2> /dev/null || true)," \
             "상태 $(systemctl is-active "$s" || true), 재시작 $(systemctl show -p NRestarts --value "$s")회"
    done
    python3 - "$PORT" <<'PY' || true
import json, sys, urllib.error, urllib.request
# 공개 모드(--public)는 200으로 연결 상태를 준다. 예전처럼 PIN이 켜져 있으면 401을 주는데, 401·302도 살아 있다는 뜻으로 본다.
host = f"127.0.0.1:{sys.argv[1]}"
req = urllib.request.Request(f"http://{host}/api/state", headers={"Host": host})
try:
    conn = json.load(urllib.request.urlopen(req, timeout=5))["conn"]
    print("화면:", {"ok": "정상 수신", "plc_fail": "PLC 무응답", "stopped": "수집 중단", "nodata": "데이터 없음"}.get(conn, conn))
except urllib.error.HTTPError as e:          # OSError의 하위 클래스라 먼저 잡는다
    print("화면: 응답함 (PIN 필요)" if e.code in (401, 302) else f"화면: 응답 이상 HTTP {e.code}")
except (OSError, ValueError, KeyError, TypeError) as e:
    print("화면: 응답 없음", e)
PY
    for ip in $(hostname -I); do
        case $ip in *:*) ;; *) echo "주소: http://$ip:$PORT" ;; esac
    done
    csv="$DIR/data/plc_$(date +%Y%m%d).csv"
    if [ -s "$csv" ]; then echo "오늘 CSV 마지막 행: $(tail -n 1 "$csv")"; else echo "오늘 CSV: 없음"; fi
    if [ -f "$DIR/logs/collector.log" ]; then echo "최근 로그:"; tail -n 5 "$DIR/logs/collector.log" | sed 's/^/  /'; fi
    if [ -s "$DIR/logs/hang.log" ]; then echo "멈춤 기록 있음: $DIR/logs/hang.log"; fi
    show_inverter
    show_bridge
    show_opcua
    show_backup
    show_alert
    show_site
}

case "${1:-}" in
    install)   need_root install; install_services; sleep 5; show_status ;;
    start)     need_root start; systemctl enable --now "${SERVICES[@]}"; sleep 5; show_status ;;
    stop)      need_root stop; systemctl disable --now "${SERVICES[@]}"; show_status ;;
    uninstall) need_root uninstall; uninstall_opcua; uninstall_bridge; uninstall_inverter; uninstall_services ;;
    install-inverter)   need_root install-inverter; install_inverter; sleep 5; show_inverter ;;
    uninstall-inverter) need_root uninstall-inverter; uninstall_inverter ;;
    install-bridge)     need_root install-bridge; install_bridge; sleep 5; show_bridge ;;
    uninstall-bridge)   need_root uninstall-bridge; uninstall_bridge ;;
    install-opcua)      need_root install-opcua; install_opcua; sleep 5; show_opcua ;;
    uninstall-opcua)    need_root uninstall-opcua; uninstall_opcua ;;
    restart)   restart_services "${2:-}" ;;
    status)    show_status ;;
    pin)       echo "PIN 없음: 대시보드는 공개 모드(--public)라 누구나 봅니다" ;;
    backup)    exec python3 "$DIR/backup.py" ;;
    backup-check) exec python3 "$DIR/backup.py" --check ;;
    alert-test) exec python3 "$DIR/alert.py" --test ;;
    *)         sed -n '2,/^set/{/^#/s/^# \{0,1\}//p}' "$0"; exit 2 ;;
esac
