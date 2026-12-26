"""opcua_server.py 시험.

값 변환 시험은 asyncua 없이 돈다. 서버 시험(실제 접속, 권한 거절)은 asyncua가 있을 때만 돈다:
    ~/venvs/plc-opcua/bin/python -m unittest test_opcua_server      (파이)
"""
import asyncio
import socket
import unittest
from datetime import datetime, timedelta, timezone

import bridge as b
import dashboard as d
import opcua_server as o

try:
    from asyncua import Client, ua
    HAS_ASYNCUA = True
except ImportError:
    HAS_ASYNCUA = False

T0 = datetime(2026, 12, 26, 9, 0, 0)
FAN_CHECK = {"ok": True, "same": True, "plc": 33, "inv": 33, "since": None}


def plc_state(conn="ok", **extra) -> dict:
    """Tracker.state()와 같은 모양. 화면용 키(segments, cmd)도 넣어 노드로 새지 않는지 본다."""
    st = {k: None for k in b.TRACKER_KEYS}
    st.update(now=d._ms(T0), conn=conn, segments=[[1, 2, "blue"]], cmd="secret")
    if conn == "ok":
        st.update(plc="RUN", phase="boost", mode="button", fan="mid", switch="local", remoteEmergency=False,
                  settings={"normal": 60.0, "boost": 30.0, "recovery": 10.0}, remaining=12.5,
                  valueAt=d._ms(T0 - timedelta(seconds=1)), fault=False,
                  alarms={"errors": [], "errorBits": 0, "warnings": ["배터리 전압 낮음"], "warningBits": 1})
    st.update(extra)
    return st


def motor_state(conn="ok") -> dict:
    if conn != "ok":
        return {"conn": "off", "freqHz": None, "currentA": None, "state": None, "trip": None}
    return {"conn": "ok", "freqHz": 40.0, "currentA": 0.2, "state": "정방향 운전", "trip": None}


class NodeNamesTest(unittest.TestCase):
    def test_state_names_match_mqtt(self):
        """MQTT state 키와 노드 이름이 같아야 한다. bridge에 키를 더하면 여기도 함께 고친다."""
        names = set(o.STATE_LEAVES) | set(o.STATE_GROUPS)
        self.assertEqual(names, set(b.STATE_KEYS))

    def test_inverter_names_match_mqtt(self):
        payload = b.inverter_payload(motor_state(), T0)
        self.assertEqual(set(o.INVERTER_LEAVES), set(payload) - {"ts"})

    def test_screen_keys_not_exported(self):
        paths = set(o.NODE_TYPES)
        for secret in ("segments", "cmd", "raw", "cards", "stats"):
            self.assertFalse([p for p in paths if p.endswith("." + secret)], secret)


class ComputeReadingsTest(unittest.TestCase):
    def test_connected_values_are_good(self):
        r = o.compute_readings(plc_state(), motor_state(), FAN_CHECK, T0)
        self.assertEqual(set(r), set(o.NODE_TYPES))
        self.assertTrue(all(x.is_good for x in r.values()))
        self.assertEqual(r["plc1.state.phase"].value, "boost")
        self.assertEqual(r["plc1.state.settings.boost"].value, 30.0)
        self.assertEqual(r["plc1.state.alarms.warnings"].value, ["배터리 전압 낮음"])
        self.assertEqual(r["plc1.state.fanCheck.plc"].value, 33)
        self.assertEqual(r["plc1.inverter.freq_hz"].value, 40.0)
        self.assertEqual(r["plc1.state.scenario"].value, "tunnel-v7")

    def test_plc_values_carry_value_time(self):
        r = o.compute_readings(plc_state(), motor_state(), FAN_CHECK, T0)
        value_at = d._ms(T0 - timedelta(seconds=1))
        self.assertEqual(r["plc1.state.phase"].source_ms, value_at)
        self.assertEqual(r["plc1.state.valueAt"].value, datetime.fromtimestamp(value_at / 1000, timezone.utc))
        self.assertEqual(r["plc1.state.conn"].source_ms, d._ms(T0))

    def test_plc_off_is_bad_and_empty(self):
        r = o.compute_readings(plc_state("stopped"), motor_state(), None, T0)
        self.assertEqual((r["plc1.state.conn"].value, r["plc1.state.conn"].is_good), ("stopped", True))
        self.assertTrue(r["plc1.state.scenario"].is_good)
        self.assertEqual(r["plc1.state.valueAt"], o.Reading(None, True, d._ms(T0)))   # 받은 적 없음
        r = o.compute_readings(plc_state("stopped", valueAt=d._ms(T0) - 5000), motor_state(), None, T0)
        self.assertEqual(r["plc1.state.valueAt"].value,                               # 끊기기 전 마지막 값
                         datetime.fromtimestamp((d._ms(T0) - 5000) / 1000, timezone.utc))
        for path in ("plc1.state.phase", "plc1.state.fan", "plc1.state.fault", "plc1.state.settings.normal",
                     "plc1.state.alarms.errorBits", "plc1.state.fanCheck.ok"):
            self.assertEqual((r[path].value, r[path].is_good), (None, False), path)
        self.assertTrue(r["plc1.inverter.freq_hz"].is_good)        # 인버터는 따로 판단한다

    def test_inverter_off_is_bad(self):
        r = o.compute_readings(plc_state(), motor_state("off"), None, T0)
        self.assertEqual((r["plc1.inverter.conn"].value, r["plc1.inverter.conn"].is_good), ("off", True))
        for key in ("freq_hz", "current_a", "state", "trip"):
            self.assertFalse(r[f"plc1.inverter.{key}"].is_good, key)
        self.assertFalse(r["plc1.state.fanCheck.same"].is_good)    # 인버터가 없으면 비교도 없다
        self.assertTrue(r["plc1.state.phase"].is_good)

    def test_null_while_connected_stays_good(self):
        """강화가 아닐 때 mode, 고장이 없을 때 trip처럼 '없음'도 정상 값이다."""
        r = o.compute_readings(plc_state(mode=None, phase="normal"), motor_state(), FAN_CHECK, T0)
        self.assertEqual((r["plc1.state.mode"].value, r["plc1.state.mode"].is_good), (None, True))
        self.assertEqual((r["plc1.inverter.trip"].value, r["plc1.inverter.trip"].is_good), (None, True))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(HAS_ASYNCUA, "asyncua 없음 (파이 venv에서 실행)")
class ServerTest(unittest.IsolatedAsyncioTestCase):
    """실제 서버를 띄워 읽기는 되고, 바꾸는 요청은 모두 거절되는지 본다(플랜 6장 시험 3~7)."""

    async def asyncSetUp(self):
        self.port = free_port()
        self.server = await o.make_server(self.port)
        self.nodes = await o.build_address_space(self.server)
        await self.server.start()
        readings = o.compute_readings(plc_state(), motor_state("off"), None, T0)
        await o.publish(self.server, self.nodes, readings)
        self.url = f"opc.tcp://127.0.0.1:{self.port}/plc-demo/"

    async def asyncTearDown(self):
        await self.server.stop()

    async def client_node(self, client, path):
        idx = await client.get_namespace_index(o.NAMESPACE_URI)
        return client.get_node(ua.NodeId(path, idx))

    async def test_anonymous_read_and_status(self):
        async with Client(self.url) as client:
            phase = await (await self.client_node(client, "plc1.state.phase")).read_data_value()
            self.assertEqual(phase.Value.Value, "boost")
            self.assertTrue(phase.StatusCode.is_good())
            freq = await (await self.client_node(client, "plc1.inverter.freq_hz")).read_data_value(
                raise_on_bad_status=False)
            self.assertEqual(freq.StatusCode.value, ua.StatusCodes.BadNoCommunication)
            names = {(await n.read_browse_name()).Name
                     for n in await (await self.client_node(client, "plc1")).get_children()}
            self.assertEqual(names, {"state", "inverter"})

    async def test_values_follow_changes(self):
        """값이 있다가 없어지거나(강화 끝 → mode 없음), 끊겼다가 돌아와도 새 값이 나가야 한다."""
        sequence = [
            (plc_state(phase="normal", mode=None, remaining=None), motor_state()),
            (plc_state("stopped"), motor_state("off")),
            (plc_state(), motor_state()),
        ]
        expected = [
            {"mode": (None, True), "remaining": (None, True), "phase": ("normal", True), "freq": (40.0, True)},
            {"mode": (None, False), "remaining": (None, False), "phase": (None, False), "freq": (None, False)},
            {"mode": ("button", True), "remaining": (12.5, True), "phase": ("boost", True), "freq": (40.0, True)},
        ]
        paths = {"mode": "plc1.state.mode", "remaining": "plc1.state.remaining", "phase": "plc1.state.phase",
                 "freq": "plc1.inverter.freq_hz"}
        async with Client(self.url) as client:
            for (plc, motor), want in zip(sequence, expected):
                await o.publish(self.server, self.nodes, o.compute_readings(plc, motor, FAN_CHECK, T0))
                for name, path in paths.items():
                    dv = await (await self.client_node(client, path)).read_data_value(raise_on_bad_status=False)
                    value = dv.Value.Value if dv.Value is not None else None
                    self.assertEqual((value, dv.StatusCode.is_good()), want[name], (name, want))

    async def test_write_denied(self):
        async with Client(self.url) as client:
            node = await self.client_node(client, "plc1.state.phase")
            with self.assertRaises(ua.UaStatusCodeError) as caught:
                await node.write_value(ua.DataValue(ua.Variant("emergency", ua.VariantType.String)))
            self.assertEqual(caught.exception.code, ua.StatusCodes.BadUserAccessDenied)
        self.assertEqual((await self.nodes["plc1.state.phase"].read_value()), "boost")

    async def test_call_denied(self):
        async with Client(self.url) as client:
            server_node = client.get_node(ua.ObjectIds.Server)
            method = client.get_node(ua.ObjectIds.Server_GetMonitoredItems)
            with self.assertRaises(ua.UaStatusCodeError) as caught:
                await server_node.call_method(method, ua.Variant(1, ua.VariantType.UInt32))
            self.assertEqual(caught.exception.code, ua.StatusCodes.BadUserAccessDenied)

    async def test_add_nodes_denied(self):
        async with Client(self.url) as client:
            with self.assertRaises(ua.UaStatusCodeError) as caught:
                await client.nodes.objects.add_folder(2, "intruder")
            self.assertEqual(caught.exception.code, ua.StatusCodes.BadUserAccessDenied)

    async def test_admin_username_denied(self):
        for name in ("admin", "Admin", "reader"):
            client = Client(self.url)
            client.set_user(name)
            client.set_password("anything")
            with self.assertRaises(ua.UaStatusCodeError, msg=name) as caught:
                await client.connect()
            self.assertIn(caught.exception.code, (ua.StatusCodes.BadIdentityTokenRejected,
                                                  ua.StatusCodes.BadUserAccessDenied), name)
            client.disconnect_socket()
            await asyncio.sleep(0)

    async def test_no_writable_access_level(self):
        write_bit = ua.AccessLevel.CurrentWrite
        for path, node in self.nodes.items():
            levels = await node.get_access_level()
            self.assertNotIn(write_bit, levels, path)
