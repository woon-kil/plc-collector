"""PLC와 인버터 상태를 MQTT로 내보낸다 (읽기 전용, 라즈베리파이에서 실행).

수집기가 쓰는 CSV를 대시보드와 같은 코드(dashboard.py)로 읽어 1초마다 발행한다.
그래서 dashboard.py를 배포하면 이 서비스도 다시 시작해야 새 해석이 나간다.
PLC·인버터에 쓰는 경로는 없고, 아무 주제도 구독하지 않는다.

사용법:
    python3 bridge.py                   # 127.0.0.1:1883 브로커로 1초마다 발행
    python3 bridge.py --once            # 한 번 계산해 보낼 내용을 출력만 함 (paho 불필요)

주제 (TOPIC_BASE 아래):
    status    bridge 살아 있음/끊김, PLC 연결 상태 (retained, QoS 1, 비정상 종료는 LWT)
    state     터널 진입 신호와 환기팬 상태 STATE_KEYS만 (retained, QoS 0, 1초마다)
    inverter  주파수·전류·상태·고장 (retained, QoS 0, 1초마다)
    event     상태(phase)가 바뀔 때 (QoS 1)
"""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import signal
import sys
import threading
from datetime import datetime
from pathlib import Path

from dashboard import BASE_DIR, CsvFeed, MotorTracker, Tracker, _ms, fan_check

TOPIC_BASE = "plc-demo/plc1"
CLIENT_ID = "plc-bridge"
BROKER_HOST = "127.0.0.1"
BROKER_PORT = 1883
KEEPALIVE_SEC = 30
INTERVAL_SEC = 1.0
MAX_QUEUED = 1000        # 브로커가 오래 꺼져 있을 때 event가 끝없이 쌓이지 않게 (paho 기본값 0은 무제한)

# 받는 쪽이 값의 뜻을 구별하게 한다. 12/24 18:03 전에는 같은 주제로 보행자 신호등(v5) 값이 나갔다
SCENARIO = "tunnel-v7"   # 래더 v7(12/25): REMOTE에서도 팬이 돌고 원격 요청을 받는다
# Tracker 상태에는 화면용 데이터(segments, raw, cards, 운영자 명령)가 많다. 내보낼 값만 고른다
TRACKER_KEYS = ("now", "conn", "plc", "phase", "mode", "fan", "switch", "remoteEmergency", "settings",
                "remaining", "valueAt", "fault", "alarms")
STATE_KEYS = ("scenario", *TRACKER_KEYS, "fanCheck")
# mode(강화가 시작된 방법)는 phase가 강화로 바뀔 때 함께 바뀌므로 따로 보내지 않고 phase 이벤트에 넣는다
EVENT_KEYS = ("phase",)
DOWN = {"bridge": "down"}

log = logging.getLogger("bridge")


def topic(name: str) -> str:
    return f"{TOPIC_BASE}/{name}"


def status_message(plc_conn, now: datetime) -> tuple:
    return topic("status"), {"bridge": "up", "plc": plc_conn, "ts": _ms(now)}, 1, True


def build_messages(plc: dict, motor: dict, prev: dict | None, now: datetime,
                   fan_check_result=None) -> tuple[list, dict]:
    """보낼 (주제, 내용, QoS, retained) 목록과, 다음 계산에 넘길 값을 돌려준다.

    prev가 None이면 첫 계산이다. 바뀐 것을 알 수 없으므로 event와 status를 보내지 않는다
    (status는 Bridge가 첫 계산 때와 접속할 때 따로 보낸다).
    PLC를 켜면 from이 null인 emergency 이벤트가 나간다. 대시보드는 이 비상을 횟수에 넣지 않지만,
    받는 쪽이 비상을 놓치지 않게 이벤트는 그대로 보낸다.
    """
    state = {"scenario": SCENARIO, **{k: plc.get(k) for k in TRACKER_KEYS}, "fanCheck": fan_check_result}
    messages = [
        (topic("state"), state, 0, True),
        (topic("inverter"), inverter_payload(motor, now), 0, True),
    ]
    if prev is not None:
        if plc["conn"] != prev["conn"]:
            messages.append(status_message(plc["conn"], now))
        for key in EVENT_KEYS:
            if plc[key] != prev[key]:
                event = {"type": key, "from": prev[key], "to": plc[key], "mode": plc.get("mode"),
                         "ts": _ms(now)}
                messages.append((topic("event"), event, 1, False))
    return messages, {k: plc[k] for k in ("conn", *EVENT_KEYS)}


def current_fan_check(plc_tracker: Tracker, motor_tracker: MotorTracker, plc: dict, motor: dict):
    """대시보드 /api/state의 fanCheck와 같은 조건으로 계산한다(PLC와 인버터를 둘 다 받고 있을 때만)."""
    if plc["conn"] != "ok" or motor["conn"] != "ok":
        return None
    return fan_check(plc_tracker.commands, motor_tracker.inputs)


def inverter_payload(motor: dict, now: datetime) -> dict:
    """MotorTracker.state()에서 v2 플랜이 정한 이름으로 옮긴다. 그래프 점은 넣지 않는다."""
    return {"conn": motor["conn"], "freq_hz": motor["freqHz"], "current_a": motor["currentA"],
            "state": motor["state"], "trip": motor["trip"], "ts": _ms(now)}


def make_client():
    """paho는 여기서만 불러온다. paho가 없는 노트북에서도 시험과 --once가 돌아가게 하려는 것이다."""
    import paho.mqtt as paho_mqtt
    import paho.mqtt.client as mqtt

    log.info("paho-mqtt %s", paho_mqtt.__version__)
    if hasattr(mqtt, "CallbackAPIVersion"):              # 2.x: 버전을 밝혀야 옛 콜백 모양을 그대로 쓴다
        return mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=CLIENT_ID)
    return mqtt.Client(client_id=CLIENT_ID)


class Bridge:
    """CSV를 읽어 상태를 만들고 MQTT 클라이언트로 발행한다."""

    def __init__(self, client, data_dir: Path):
        self.client = client
        self.plc = Tracker()
        self.plc_feed = CsvFeed(data_dir, self.plc)
        self.motor = MotorTracker()
        self.motor_feed = CsvFeed(data_dir, self.motor, prefix="inv")
        self.prev = None
        self.plc_conn = None

    def connect(self) -> None:
        self.client.on_connect = self._on_connect
        self.client.will_set(topic("status"), json.dumps(DOWN), qos=1, retain=True)
        self.client.max_queued_messages_set(MAX_QUEUED)
        # 브로커가 아직 없어도 기다리지 않는다. loop_start의 스레드가 첫 접속부터 계속 다시 시도한다
        self.client.connect_async(BROKER_HOST, BROKER_PORT, keepalive=KEEPALIVE_SEC)
        self.client.loop_start()

    def _on_connect(self, client, userdata, flags, rc) -> None:
        if rc != 0:
            log.warning("브로커가 접속을 거절함 rc=%s", rc)
            return
        log.info("브로커 접속")
        if self.plc_conn is None:     # 첫 계산 전: plc를 모르므로 첫 계산이 채워서 보낸다
            return
        self._publish([status_message(self.plc_conn, datetime.now())])   # 다시 접속할 때 up으로 덮어쓴다

    def step(self, now: datetime) -> None:
        self.plc_feed.refresh(now)
        self.motor_feed.refresh(now)
        plc, motor = self.plc.state(now), self.motor.state(now)
        is_first = self.prev is None
        messages, self.prev = build_messages(plc, motor, self.prev, now,
                                             current_fan_check(self.plc, self.motor, plc, motor))
        self.plc_conn = plc["conn"]
        if is_first:      # 첫 계산 결과로 status를 처음 보낸다(접속 전이면 줄을 서 있다가 나간다)
            messages.append(status_message(self.plc_conn, now))
        self._publish(messages)

    def stop(self) -> None:
        self._publish([(topic("status"), DOWN, 1, True)])
        # 보낼 순서대로 줄을 서므로 down이 먼저 나가고 끊는다. 루프는 그 뒤에 멈춰야 실제로 나간다.
        # 정상으로 끊으면 브로커는 LWT를 보내지 않는다
        self.client.disconnect()
        self.client.loop_stop()

    def _publish(self, messages: list) -> None:
        for name, payload, qos, retain in messages:
            try:
                self.client.publish(name, json.dumps(payload, ensure_ascii=False), qos=qos, retain=retain)
            except Exception as e:                       # 끊긴 동안의 오류로 발행 루프가 멈추면 안 된다
                log.warning("발행 실패 %s: %s", name, e)


def print_once(data_dir: Path) -> int:
    now = datetime.now()
    plc, motor = Tracker(), MotorTracker()
    CsvFeed(data_dir, plc).refresh(now)
    CsvFeed(data_dir, motor, prefix="inv").refresh(now)
    plc_state, motor_state = plc.state(now), motor.state(now)
    messages, _ = build_messages(plc_state, motor_state, None, now,
                                 current_fan_check(plc, motor, plc_state, motor_state))
    for name, payload, qos, retain in messages:
        print(f"{name} (QoS {qos}, retained={retain}) {json.dumps(payload, ensure_ascii=False)}")
    return 0


def run(data_dir: Path) -> int:
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())      # systemd가 끌 때
    bridge = Bridge(make_client(), data_dir)
    bridge.connect()
    try:
        while not stopping.is_set():
            bridge.step(datetime.now())
            stopping.wait(INTERVAL_SEC)
    except KeyboardInterrupt:
        pass
    finally:
        bridge.stop()
        log.info("종료")
    return 0


def setup_logging() -> None:
    (BASE_DIR / "logs").mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.handlers.RotatingFileHandler(BASE_DIR / "logs" / "bridge.log", encoding="utf-8",
                                              maxBytes=1_000_000, backupCount=3)
    for h in (fh, logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="PLC·인버터 상태 MQTT 발행 (읽기 전용)")
    ap.add_argument("--once", action="store_true", help="한 번 계산해 보낼 내용을 출력만 함")
    ap.add_argument("--data", default=str(BASE_DIR / "data"), help="수집 CSV 폴더")
    args = ap.parse_args(argv)
    if args.once:
        return print_once(Path(args.data))
    setup_logging()
    try:
        return run(Path(args.data))
    except ImportError:
        log.error("paho-mqtt가 없습니다: sudo apt install python3-paho-mqtt")
        return 2


if __name__ == "__main__":
    sys.exit(main())
