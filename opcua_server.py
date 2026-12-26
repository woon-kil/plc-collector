"""PLC와 인버터 상태를 OPC UA로 내보낸다 (읽기 전용, 내부 망 전용, 라즈베리파이에서 실행).

수집기가 쓰는 CSV를 MQTT 발행(bridge.py)과 같은 계산으로 읽어 1초마다 노드 값을 고친다.
시리얼 포트는 열지 않는다. 노드 이름은 MQTT 내용의 키와 같다.
dashboard.py나 bridge.py를 배포하면 이 서비스도 다시 시작해야 새 해석이 나간다.

사용법:
    ~/venvs/plc-opcua/bin/python opcua_server.py           # 0.0.0.0:4840에서 서버 실행
    python3 opcua_server.py --once                          # 한 번 계산해 노드 값을 출력만 함 (asyncua 불필요)

주소 공간 (네임스페이스 urn:plc-demo:plc1, NodeId는 ns=<번호>;s=<경로>):
    plc1.state.*      터널 진입 신호와 환기팬 상태 (MQTT plc-demo/plc1/state)
    plc1.inverter.*   주파수·전류·상태·고장 (MQTT plc-demo/plc1/inverter)

PLC나 인버터가 끊기면 그쪽 값은 비우고 상태를 BadNoCommunication으로 둔다.
마지막 값을 Good으로 남기면 받는 쪽이 꺼진 장비의 옛 값을 정상으로 믿기 때문이다.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import logging.handlers
import signal
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from bridge import SCENARIO, current_fan_check, inverter_payload
from dashboard import BASE_DIR, CsvFeed, MotorTracker, Tracker, _ms

NAMESPACE_URI = "urn:plc-demo:plc1"
ENDPOINT = "opc.tcp://0.0.0.0:{port}/plc-demo/"
SERVER_NAME = "PLC demo OPC UA (read-only)"
DEFAULT_PORT = 4840
INTERVAL_SEC = 1.0

# 노드 형식. 문자열이 아닌 이름은 make_server()에서 asyncua의 VariantType으로 바꾼다
STRING, BOOL, DOUBLE, DATETIME, UINT16, UINT32, STRINGS = (
    "String", "Boolean", "Double", "DateTime", "UInt16", "UInt32", "String[]")

STATE_LEAVES = {
    "scenario": STRING, "now": DATETIME, "conn": STRING, "plc": STRING, "phase": STRING,
    "mode": STRING, "fan": STRING, "switch": STRING, "remoteEmergency": BOOL, "remaining": DOUBLE,
    "valueAt": DATETIME, "fault": BOOL,
}
STATE_GROUPS = {
    "settings": {"normal": DOUBLE, "boost": DOUBLE, "recovery": DOUBLE},
    "alarms": {"errors": STRINGS, "errorBits": UINT32, "warnings": STRINGS, "warningBits": UINT32},
    "fanCheck": {"ok": BOOL, "same": BOOL, "plc": UINT16, "inv": UINT16, "since": DATETIME},
}
INVERTER_LEAVES = {"conn": STRING, "freq_hz": DOUBLE, "current_a": DOUBLE, "state": STRING, "trip": STRING}

# 장비가 끊겨도 뜻이 있는 값. 나머지는 끊기면 Bad가 된다. valueAt은 끊긴 뒤에 "마지막으로 받은 때"를 알려 준다
ALWAYS_GOOD = {"scenario", "now", "conn", "valueAt"}
DATETIME_KEYS = {"now", "valueAt", "since"}

log = logging.getLogger("opcua")


@dataclass(frozen=True)
class Reading:
    value: object          # None이면 노드 값을 비운다
    is_good: bool
    source_ms: int | None  # 값이 만들어진 시각(밀리초). None이면 서버가 쓴 시각만 남는다


def node_types() -> dict[str, str]:
    """경로 → 형식. 주소 공간을 만들 때와 시험에서 함께 쓴다."""
    types = {f"plc1.state.{key}": kind for key, kind in STATE_LEAVES.items()}
    for group, leaves in STATE_GROUPS.items():
        types.update({f"plc1.state.{group}.{key}": kind for key, kind in leaves.items()})
    types.update({f"plc1.inverter.{key}": kind for key, kind in INVERTER_LEAVES.items()})
    return types


NODE_TYPES = node_types()


def compute_readings(plc: dict, motor: dict, fan_check_result, now: datetime) -> dict[str, Reading]:
    """Tracker·MotorTracker 상태를 노드 경로별 값으로 바꾼다. bridge가 MQTT로 보내는 값과 같은 원본이다."""
    now_ms = _ms(now)
    plc_ok = plc["conn"] == "ok"
    plc_ts = plc.get("valueAt") or now_ms
    state = {"scenario": SCENARIO, **plc}

    readings = {}
    for key in STATE_LEAVES:
        is_good = plc_ok or key in ALWAYS_GOOD
        source = now_ms if key in ALWAYS_GOOD else plc_ts
        readings[f"plc1.state.{key}"] = _reading(key, state.get(key), is_good, source)

    group_values = {"settings": plc.get("settings"), "alarms": plc.get("alarms"), "fanCheck": fan_check_result}
    for group, leaves in STATE_GROUPS.items():
        values = group_values[group]
        # fanCheck는 PLC와 인버터를 둘 다 받을 때만 있다. 통째로 없으면 하위 값도 믿을 수 없다
        is_good = plc_ok and not (group == "fanCheck" and values is None)
        for key in leaves:
            value = values.get(key) if values else None
            readings[f"plc1.state.{group}.{key}"] = _reading(key, value, is_good, plc_ts)

    inverter = inverter_payload(motor, now)
    inverter_ok = inverter["conn"] == "ok"
    for key in INVERTER_LEAVES:
        is_good = inverter_ok or key in ALWAYS_GOOD
        readings[f"plc1.inverter.{key}"] = _reading(key, inverter[key], is_good, now_ms)
    return readings


def _reading(key: str, value, is_good: bool, source_ms: int | None) -> Reading:
    if not is_good:
        return Reading(None, False, source_ms)
    if key in DATETIME_KEYS and value is not None:
        value = datetime.fromtimestamp(value / 1000, timezone.utc)
    return Reading(value, True, source_ms)


class StateSource:
    """CSV를 읽어 1초마다 노드 값을 만든다. bridge.Bridge와 같은 순서로 계산한다."""

    def __init__(self, data_dir: Path):
        self.plc = Tracker()
        self.plc_feed = CsvFeed(data_dir, self.plc)
        self.motor = MotorTracker()
        self.motor_feed = CsvFeed(data_dir, self.motor, prefix="inv")

    def read(self, now: datetime) -> dict[str, Reading]:
        self.plc_feed.refresh(now)
        self.motor_feed.refresh(now)
        plc, motor = self.plc.state(now), self.motor.state(now)
        return compute_readings(plc, motor, current_fan_check(self.plc, self.motor, plc, motor), now)


# ---------------------------------------------------------------- 서버 (asyncua 필요)
async def make_server(port: int):
    """읽기 전용으로 잠근 서버를 만든다.

    asyncua 2.2.0 기본값은 읽기 전용이 아니다. 익명 접속도 User 역할이 되어 Write·Call이 되고,
    사용자 이름이 admin이면 비밀번호 없이 Admin이 되어 노드를 더하고 지울 수 있다.
    그래서 아래 다섯 가지를 모두 한다(플랜 3-3).
    """
    from asyncua import Server, ua

    log.info("asyncua 서버 준비, 포트 %s", port)
    server = Server(user_manager=AnonymousOnlyUserManager())                       # 2. 익명만 받는다
    await server.init()
    server.allow_remote_admin(False)                                               # 1. admin 이름 우회를 닫는다
    server.set_endpoint(ENDPOINT.format(port=port))
    server.set_server_name(SERVER_NAME)
    server.set_security_policy([ua.SecurityPolicyType.NoSecurity],                 # 내부 시연용(플랜 3-4 A안)
                               permission_ruleset=ReadOnlyRuleset())               # 3. 읽기 서비스만
    server.set_identity_tokens([ua.AnonymousIdentityToken])                        # 4. 익명 신원만
    return server


async def build_address_space(server) -> dict:
    """경로 → Node. set_writable()을 부르지 않으므로 모든 변수는 읽기 전용이다(5)."""
    from asyncua import ua

    idx = await server.register_namespace(NAMESPACE_URI)
    folders = {}

    async def folder(path: str):
        if path not in folders:
            parent_path, _, name = path.rpartition(".")
            parent = await folder(parent_path) if parent_path else server.nodes.objects
            folders[path] = await parent.add_object(ua.NodeId(path, idx), name)
        return folders[path]

    nodes = {}
    for path, kind in NODE_TYPES.items():
        parent_path, _, name = path.rpartition(".")
        parent = await folder(parent_path)
        # 형식은 DataType으로 정한다. 값이 비어 있어도(Null) 받는 쪽이 형식을 알 수 있다
        datatype = getattr(ua.ObjectIds, kind.removesuffix("[]"))
        nodes[path] = await parent.add_variable(ua.NodeId(path, idx), name, _variant(kind, None), datatype=datatype)
    return nodes


async def publish(server, nodes: dict, readings: dict[str, Reading]) -> None:
    from asyncua import ua

    for path, reading in readings.items():
        status = ua.StatusCode(ua.StatusCodes.Good if reading.is_good else ua.StatusCodes.BadNoCommunication)
        source = (datetime.fromtimestamp(reading.source_ms / 1000, timezone.utc)
                  if reading.source_ms is not None else None)
        variant = _variant(NODE_TYPES[path], reading.value)
        data = ua.DataValue(variant, StatusCode=status, SourceTimestamp=source)
        if variant is None:
            # asyncua 2.2.0은 Null Variant를 형식 검사에서 거절하고(옛 값이 남는다), DataValue를 만들 때
            # None을 Null Variant로 바꾼다. 값 칸을 비워야 검사를 지나므로 만든 뒤에 비운다(시험이 지킴)
            object.__setattr__(data, "Value", None)
        # server.write_attribute_value는 형식이 안 맞아 거절돼도 알리지 않는다. 결과를 받으려고 주소 공간에 직접 쓴다
        result = await server.iserver.aspace.write_attribute_value(nodes[path].nodeid, ua.AttributeIds.Value, data)
        if not result.is_good():
            log.warning("노드 값 쓰기 실패 %s: %s", path, result.name)


def _variant(kind: str, value):
    """노드에 넣을 Variant. 비어 있는 배열은 빈 목록이다.

    비어 있는 단일 값은 None이다. asyncua는 형식 있는 None Variant를 만들지 못한다.
    """
    from asyncua import ua

    is_array = kind.endswith("[]")
    if value is None and not is_array:
        return None
    variant_type = getattr(ua.VariantType, kind.removesuffix("[]"))
    return ua.Variant(value or [] if is_array else value, variant_type, is_array=is_array)


def _read_only_rules():
    from asyncua import ua

    ids = ua.ObjectIds
    return [
        ids.CreateSessionRequest_Encoding_DefaultBinary, ids.ActivateSessionRequest_Encoding_DefaultBinary,
        ids.CloseSessionRequest_Encoding_DefaultBinary, ids.CloseSecureChannelRequest_Encoding_DefaultBinary,
        ids.GetEndpointsRequest_Encoding_DefaultBinary, ids.FindServersRequest_Encoding_DefaultBinary,
        ids.ReadRequest_Encoding_DefaultBinary, ids.BrowseRequest_Encoding_DefaultBinary,
        ids.BrowseNextRequest_Encoding_DefaultBinary, ids.TranslateBrowsePathsToNodeIdsRequest_Encoding_DefaultBinary,
        ids.RegisterNodesRequest_Encoding_DefaultBinary, ids.UnregisterNodesRequest_Encoding_DefaultBinary,
        ids.CreateSubscriptionRequest_Encoding_DefaultBinary, ids.ModifySubscriptionRequest_Encoding_DefaultBinary,
        ids.DeleteSubscriptionsRequest_Encoding_DefaultBinary, ids.SetPublishingModeRequest_Encoding_DefaultBinary,
        ids.CreateMonitoredItemsRequest_Encoding_DefaultBinary, ids.ModifyMonitoredItemsRequest_Encoding_DefaultBinary,
        ids.DeleteMonitoredItemsRequest_Encoding_DefaultBinary, ids.SetMonitoringModeRequest_Encoding_DefaultBinary,
        ids.PublishRequest_Encoding_DefaultBinary, ids.RepublishRequest_Encoding_DefaultBinary,
    ]


class ReadOnlyRuleset:
    """누가 접속하든 읽기·찾아보기·구독만 허용한다.

    Write, Call, HistoryRead, AddNodes, DeleteNodes, AddReferences, DeleteReferences,
    RegisterServer, TransferSubscriptions는 목록에 없어서 BadUserAccessDenied가 된다.
    asyncua는 세션이 있는 모든 요청마다 check_validity를 부른다(uaprocessor.py _process_message).
    """

    def __init__(self):
        from asyncua import ua

        self._allowed = {ua.NodeId(i) for i in _read_only_rules()}

    def check_validity(self, user, action_type_id, body) -> bool:
        return action_type_id in self._allowed


class AnonymousOnlyUserManager:
    """이름·비밀번호·인증서가 붙은 접속은 모두 거절한다(None을 돌려주면 BadUserAccessDenied)."""

    def get_user(self, iserver, username=None, password=None, certificate=None):
        from asyncua.crypto.permission_rules import User, UserRole

        if username or password or certificate:
            log.warning("익명이 아닌 접속을 거절함 (사용자 이름 있음: %s)", bool(username))
            return None
        return User(role=UserRole.Anonymous, name="anonymous")


async def serve(data_dir: Path, port: int, stopping: asyncio.Event | None = None) -> None:
    stopping = stopping or asyncio.Event()
    server = await make_server(port)
    nodes = await build_address_space(server)
    source = StateSource(data_dir)
    async with server:
        log.info("서버 시작 %s", ENDPOINT.format(port=port))
        while not stopping.is_set():
            await publish(server, nodes, source.read(datetime.now()))
            try:
                await asyncio.wait_for(stopping.wait(), INTERVAL_SEC)
            except asyncio.TimeoutError:
                pass
    log.info("종료")


async def run(data_dir: Path, port: int) -> None:
    stopping = asyncio.Event()
    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stopping.set)   # systemd가 끌 때
    except NotImplementedError:                                                       # Windows 시험
        pass
    await serve(data_dir, port, stopping)


# ---------------------------------------------------------------- 실행
def print_once(data_dir: Path) -> int:
    for path, reading in StateSource(data_dir).read(datetime.now()).items():
        status = "Good" if reading.is_good else "BadNoCommunication"
        print(f"{path} = {reading.value!r} ({status})")
    return 0


def setup_logging() -> None:
    (BASE_DIR / "logs").mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    fh = logging.handlers.RotatingFileHandler(BASE_DIR / "logs" / "opcua.log", encoding="utf-8",
                                              maxBytes=1_000_000, backupCount=3)
    for h in (fh, logging.StreamHandler()):
        h.setFormatter(fmt)
        logging.getLogger().addHandler(h)
    log.setLevel(logging.INFO)
    logging.getLogger("asyncua").setLevel(logging.WARNING)   # 접속마다 남는 INFO는 빼고, 권한 거절 경고는 남긴다


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="PLC·인버터 상태 OPC UA 서버 (읽기 전용)")
    ap.add_argument("--once", action="store_true", help="한 번 계산해 노드 값을 출력만 함")
    ap.add_argument("--data", default=str(BASE_DIR / "data"), help="수집 CSV 폴더")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="OPC UA 포트")
    args = ap.parse_args(argv)
    if args.once:
        return print_once(Path(args.data))
    setup_logging()
    try:
        asyncio.run(run(Path(args.data), args.port))
    except KeyboardInterrupt:
        pass
    except ImportError:
        log.error("asyncua가 없습니다: ~/venvs/plc-opcua 가상환경의 python으로 실행하세요(README)")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
