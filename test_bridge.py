"""bridge.py 단위 테스트 (PLC·브로커·paho 불필요)."""
import json
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import bridge as b
import dashboard as d

T0 = datetime(2026, 12, 22, 12, 0, 0)
PLC_HEADER = ("timestamp,status,mode,PW0,PW2,MW0,MW1,MW2,MW3,MW10,CW0,CW1,TW0,TW1,TW2,TW3,TW4,TW5,TW6,TW7,"
              "TW8,TW9,DW100,DW101,DW102,DW103,FW0,FW1,FW2,FW3,FW4,FW5,read_ms,retry")
INV_HEADER = "timestamp,status,current_a,freq_hz,volt_v,dc_v,power_kw,state,trip,inputs,read_ms,retry"


def at(sec: float) -> datetime:
    return T0 + timedelta(seconds=sec)


def plc_state(conn="ok", phase="normal", mode=None, fan="low", **extra) -> dict:
    """Tracker.state()와 같은 모양의 값. 화면용 키도 일부 넣어 허용 목록이 걸러 내는지 본다."""
    st = {k: None for k in b.TRACKER_KEYS}
    st.update(now=d._ms(at(0)), conn=conn, phase=phase, mode=mode, fan=fan,
              segments=[[1, 2, "blue"]], raw={"PW0": 1}, cards=[], cmd="secret", **extra)
    return st


def motor_state(conn="ok") -> dict:
    if conn != "ok":
        return {"conn": "off", "freqHz": None, "currentA": None, "state": None, "trip": None,
                "level": "none", "points": [], "valueAt": None}
    return {"conn": "ok", "freqHz": 40.0, "currentA": 0.2, "state": "정방향 운전", "trip": None,
            "level": "good", "points": [[1, 40.0]], "valueAt": 1}


def by_topic(messages) -> dict:
    return {m[0].removeprefix(b.TOPIC_BASE + "/"): m for m in messages}


class FakeClient:
    """paho Client 대신 부른 것만 적어 둔다."""

    def __init__(self):
        self.calls = []
        self.published = []
        self.on_connect = None

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))
        return record

    def publish(self, topic, payload=None, qos=0, retain=False):
        self.published.append((topic, json.loads(payload), qos, retain))

    def names(self):
        return [c[0] for c in self.calls]


class BuildMessagesTest(unittest.TestCase):
    def test_topics_qos_retain(self):
        msgs, _ = b.build_messages(plc_state(), motor_state(), prev=None, now=at(0))
        t = by_topic(msgs)
        self.assertEqual(sorted(t), ["inverter", "state"])           # 첫 계산: event·status 없음
        self.assertEqual(t["state"][2:], (0, True))
        self.assertEqual(t["inverter"][2:], (0, True))

    def test_state_has_only_allowed_keys(self):
        msgs, _ = b.build_messages(plc_state(), motor_state(), prev=None, now=at(0))
        payload = by_topic(msgs)["state"][1]
        self.assertEqual(set(payload), set(b.STATE_KEYS))
        for secret in ("cmd", "cards", "raw", "segments"):
            self.assertNotIn(secret, payload)

    def test_inverter_running(self):
        msgs, _ = b.build_messages(plc_state(), motor_state(), prev=None, now=at(0))
        self.assertEqual(by_topic(msgs)["inverter"][1],
                         {"conn": "ok", "freq_hz": 40.0, "current_a": 0.2, "state": "정방향 운전",
                          "trip": None, "ts": d._ms(at(0))})

    def test_inverter_off_is_null(self):
        msgs, _ = b.build_messages(plc_state(), motor_state("off"), prev=None, now=at(0))
        payload = by_topic(msgs)["inverter"][1]
        self.assertEqual(payload["conn"], "off")
        self.assertEqual([payload[k] for k in ("freq_hz", "current_a", "state", "trip")], [None] * 4)
        self.assertNotIn("points", payload)

    def test_scenario_and_fan(self):
        msgs, _ = b.build_messages(plc_state(fan="mid"), motor_state(), prev=None, now=at(0))
        payload = by_topic(msgs)["state"][1]
        self.assertEqual((payload["scenario"], payload["fan"], payload["fanCheck"]), ("tunnel-v7", "mid", None))
        check = {"ok": True, "same": True, "plc": 33, "inv": 33, "since": None}
        msgs, _ = b.build_messages(plc_state(), motor_state(), prev=None, now=at(0), fan_check_result=check)
        self.assertEqual(by_topic(msgs)["state"][1]["fanCheck"], check)

    def test_switch_and_remote_emergency(self):  # A5: 래더 v7 값도 MQTT state에 실린다
        msgs, _ = b.build_messages(plc_state(phase="emergency", switch="remote", remoteEmergency=True),
                                   motor_state(), prev=None, now=at(0))
        payload = by_topic(msgs)["state"][1]
        self.assertEqual((payload["switch"], payload["remoteEmergency"]), ("remote", True))

    def test_event_only_on_change(self):
        _, prev = b.build_messages(plc_state(), motor_state(), prev=None, now=at(0))
        msgs, prev = b.build_messages(plc_state(), motor_state(), prev=prev, now=at(1))
        self.assertNotIn("event", by_topic(msgs))
        msgs, _ = b.build_messages(plc_state(phase="boost", mode="button", fan="mid"), motor_state(),
                                   prev=prev, now=at(2))
        self.assertEqual(by_topic(msgs)["event"],
                         (f"{b.TOPIC_BASE}/event",
                          {"type": "phase", "from": "normal", "to": "boost", "mode": "button",
                           "ts": d._ms(at(2))}, 1, False))

    def test_mode_alone_is_not_event(self):
        """v6에서 mode는 강화가 시작된 방법이라 phase 이벤트 안에 들어간다. 따로 보내면 겹친다."""
        _, prev = b.build_messages(plc_state(phase="boost", mode=None), motor_state(), prev=None, now=at(0))
        msgs, _ = b.build_messages(plc_state(phase="boost", mode="timer"), motor_state(), prev=prev, now=at(1))
        self.assertNotIn("event", by_topic(msgs))

    def test_power_on_emergency_is_event(self):
        """PLC를 켜면 늘 비상으로 시작한다. 대시보드 횟수에는 넣지 않지만 이벤트는 보낸다(from null)."""
        _, prev = b.build_messages(plc_state(conn="plc_fail", phase=None, fan=None), motor_state("off"),
                                   prev=None, now=at(0))
        msgs, _ = b.build_messages(plc_state(phase="emergency", fan="stop"), motor_state("off"),
                                   prev=prev, now=at(1))
        events = [m[1] for m in msgs if m[0].endswith("/event")]
        self.assertEqual(events, [{"type": "phase", "from": None, "to": "emergency", "mode": None,
                                   "ts": d._ms(at(1))}])

    def test_status_when_plc_conn_changes(self):
        _, prev = b.build_messages(plc_state(conn="ok"), motor_state(), prev=None, now=at(0))
        msgs, _ = b.build_messages(plc_state(conn="stopped", phase=None, mode=None), motor_state(),
                                   prev=prev, now=at(1))
        self.assertEqual(by_topic(msgs)["status"][1:],
                         ({"bridge": "up", "plc": "stopped", "ts": d._ms(at(1))}, 1, True))

    def test_tracker_state_has_allowed_keys(self):
        """대시보드가 키 이름을 바꾸면 여기서 알려 준다. v5 키(request, autoOff)는 없어졌다."""
        st = d.Tracker().state(at(0))
        self.assertEqual([k for k in b.TRACKER_KEYS if k not in st], [])
        self.assertEqual([k for k in ("request", "autoOff") if k in st or k in b.STATE_KEYS], [])
        self.assertEqual(set(b.STATE_KEYS), {*b.TRACKER_KEYS, "scenario", "fanCheck"})


class BridgeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.client = FakeClient()
        self.bridge = b.Bridge(self.client, self.data)

    def tearDown(self):
        self.tmp.cleanup()

    def test_connect_sets_will_and_queue_limit_before_connecting(self):
        self.bridge.connect()
        names = self.client.names()
        self.assertLess(names.index("will_set"), names.index("connect_async"))
        will = self.client.calls[names.index("will_set")]
        self.assertEqual(will[1][0], f"{b.TOPIC_BASE}/status")
        self.assertEqual(json.loads(will[1][1]), {"bridge": "down"})
        self.assertEqual((will[2]["qos"], will[2]["retain"]), (1, True))
        self.assertIn(("max_queued_messages_set", (b.MAX_QUEUED,), {}), self.client.calls)
        self.assertIn(("connect_async", (b.BROKER_HOST, b.BROKER_PORT), {"keepalive": b.KEEPALIVE_SEC}),
                      self.client.calls)
        self.assertIn("loop_start", names)

    def test_every_successful_connect_after_first_step_publishes_up(self):
        self.bridge.connect()
        self.bridge.step(datetime.now())
        self.client.published.clear()
        for _ in range(2):                                 # 처음 접속과 다시 접속
            self.client.on_connect(self.client, None, {}, 0)
        ups = [p for p in self.client.published if p[0].endswith("/status")]
        self.assertEqual(len(ups), 2)
        self.assertEqual((ups[0][1]["bridge"], ups[0][1]["plc"], ups[0][2], ups[0][3]), ("up", "nodata", 1, True))

    def test_failed_connect_publishes_nothing(self):
        self.bridge.connect()
        self.client.on_connect(self.client, None, {}, 5)   # 브로커가 거절
        self.assertEqual(self.client.published, [])

    def test_step_reads_both_files(self):
        now = datetime.now().replace(microsecond=0)
        (self.data / f"plc_{now:%Y%m%d}.csv").write_text(PLC_HEADER + "\n", encoding="utf-8")
        row = f"{now - timedelta(seconds=1):%Y-%m-%dT%H:%M:%S.000},OK,0.2,40.00,220.0,310.0,0.0,2114,0,0,50,0"
        (self.data / f"inv_{now:%Y%m%d}.csv").write_text(INV_HEADER + "\n" + row + "\n", encoding="utf-8")
        self.bridge.step(now)
        t = by_topic(self.client.published)
        self.assertEqual(t["state"][1]["conn"], "nodata")
        self.assertEqual((t["inverter"][1]["conn"], t["inverter"][1]["freq_hz"]), ("ok", 40.0))

    def test_fan_check_matches_dashboard(self):
        """두 파일을 다 받으면 대시보드와 같은 fan_check 결과를, PLC가 없으면 null을 보낸다."""
        now = datetime.now().replace(microsecond=0)
        plc_rows = [f"{now - timedelta(seconds=s):%Y-%m-%dT%H:%M:%S}.960,OK,RUN,64,832,1440,2,0,0,0,0,0,0,300,0,0,"
                    "0,0,0,0,0,0,600,300,100,0,0,0,0,0,0,0,40,0" for s in (3, 2, 1)]
        inv_rows = [f"{now - timedelta(seconds=s):%Y-%m-%dT%H:%M:%S}.650,OK,0.2,15.00,220.0,310.0,0.0,2114,0,"
                    "33,50,0" for s in (3, 2, 1)]
        (self.data / f"inv_{now:%Y%m%d}.csv").write_text("\n".join([INV_HEADER, *inv_rows, ""]), encoding="utf-8")
        self.bridge.step(now)
        self.assertIsNone(by_topic(self.client.published)["state"][1]["fanCheck"])      # PLC 파일 없음
        (self.data / f"plc_{now:%Y%m%d}.csv").write_text("\n".join([PLC_HEADER, *plc_rows, ""]), encoding="utf-8")
        self.client.published.clear()
        self.bridge.step(now)
        state = by_topic(self.client.published)["state"][1]
        self.assertEqual((state["phase"], state["fan"]), ("normal", "low"))
        self.assertEqual(state["fanCheck"], d.fan_check(self.bridge.plc.commands, self.bridge.motor.inputs))
        self.assertEqual(state["fanCheck"], {"ok": True, "same": True, "plc": 33, "inv": 33, "since": None})

    def test_connect_before_first_step_waits_for_plc_state(self):
        """첫 계산보다 접속이 먼저 끝나도 plc가 빈 status는 보내지 않는다. 첫 계산이 채워서 보낸다."""
        self.bridge.connect()
        self.client.on_connect(self.client, None, {}, 0)
        self.assertEqual(self.client.published, [])
        self.bridge.step(datetime.now())
        statuses = [p[1]["plc"] for p in self.client.published if p[0].endswith("/status")]
        self.assertEqual(statuses, ["nodata"])

    def test_connect_after_first_step_publishes_current_plc(self):
        self.bridge.connect()
        self.bridge.step(datetime.now())
        self.client.on_connect(self.client, None, {}, 0)
        statuses = [p[1]["plc"] for p in self.client.published if p[0].endswith("/status")]
        self.assertEqual(statuses, ["nodata", "nodata"])          # 첫 계산 때, 접속 때

    def test_stop_publishes_down_then_disconnects(self):
        self.bridge.connect()
        self.bridge.stop()
        self.assertEqual(self.client.published[-1], (f"{b.TOPIC_BASE}/status", {"bridge": "down"}, 1, True))
        names = self.client.names()
        self.assertLess(names.index("disconnect"), names.index("loop_stop"))   # 루프가 돌 때 끊어야 down이 나간다

    def test_publish_error_does_not_raise(self):
        def broken(*a, **k):
            raise OSError("브로커 없음")
        self.client.publish = broken
        self.bridge.step(datetime.now())                   # 예외 없이 지나가야 한다


class MakeClientTest(unittest.TestCase):
    def fake_paho(self, with_api_version: bool):
        made = []
        client_mod = types.SimpleNamespace(Client=lambda *a, **k: made.append((a, k)) or object())
        if with_api_version:
            client_mod.CallbackAPIVersion = types.SimpleNamespace(VERSION1="V1")
        paho = types.ModuleType("paho")
        mqtt = types.ModuleType("paho.mqtt")
        mqtt.__version__ = "2.1.0" if with_api_version else "1.6.1"
        mqtt.client = client_mod
        paho.mqtt = mqtt
        mods = {"paho": paho, "paho.mqtt": mqtt, "paho.mqtt.client": client_mod}
        return made, mods

    def test_paho_1(self):
        made, mods = self.fake_paho(with_api_version=False)
        with mock.patch.dict(sys.modules, mods):
            b.make_client()
        self.assertEqual(made, [((), {"client_id": b.CLIENT_ID})])

    def test_paho_2_uses_version1_callbacks(self):
        made, mods = self.fake_paho(with_api_version=True)
        with mock.patch.dict(sys.modules, mods):
            b.make_client()
        self.assertEqual(made, [(("V1",), {"client_id": b.CLIENT_ID})])


class BrokerConfigTest(unittest.TestCase):
    """deploy/의 브로커 설정이 bridge 코드와 어긋나지 않는지 본다."""

    def lines(self, name: str) -> list[str]:
        text = (Path(b.__file__).parent / "deploy" / name).read_text(encoding="utf-8")
        return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]

    def test_readonly_acl_covers_bridge_topics_only_for_reading(self):
        self.assertEqual(self.lines("plc-readonly.acl"), [f"topic read {b.TOPIC_BASE.split('/')[0]}/#"])

    def test_publish_port_is_local_only(self):
        conf = self.lines("mosquitto-plc.conf")
        self.assertEqual(conf[0], "per_listener_settings true")          # 리스너 설정보다 앞에 있어야 한다
        self.assertIn(f"listener {b.BROKER_PORT} {b.BROKER_HOST}", conf)
        acl_at = conf.index("acl_file /etc/mosquitto/plc-readonly.acl")
        self.assertGreater(acl_at, conf.index("listener 1884"))            # 읽기 전용은 1884에만 건다


class OnceTest(unittest.TestCase):
    def test_once_needs_no_paho(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(sys.modules, {"paho": None, "paho.mqtt": None, "paho.mqtt.client": None}), \
                mock.patch("sys.stdout") as out:
            self.assertEqual(b.main(["--once", "--data", tmp]), 0)
        printed = "".join(c.args[0] for c in out.write.call_args_list)
        self.assertIn(f"{b.TOPIC_BASE}/state", printed)
        self.assertIn(f"{b.TOPIC_BASE}/inverter", printed)


if __name__ == "__main__":
    unittest.main()
