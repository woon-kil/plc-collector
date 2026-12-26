"""opcua_server.py 시험.

값 변환 시험은 asyncua 없이 돈다. 서버·인증서 시험(실제 암호화 접속, 권한 거절)은 asyncua가 있을 때만 돈다:
    ~/venvs/plc-opcua/bin/python -m unittest test_opcua_server      (파이)
"""
import asyncio
import contextlib
import io
import os
import re
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from datetime import datetime, timedelta, timezone

import bridge as b
import dashboard as d
import opcua_server as o

try:
    from asyncua import Client, ua
    from asyncua.crypto.cert_gen import setup_self_signed_certificate
    from asyncua.crypto.security_policies import SecurityPolicyBasic256Sha256
    from cryptography.x509.oid import ExtendedKeyUsageOID
    import opcua_read_example as ex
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


class KeyModeTest(unittest.TestCase):
    def test_key_mode(self):
        self.assertFalse(o.is_key_too_open(0o100600))
        self.assertFalse(o.is_key_too_open(0o100400))
        for mode in (0o100644, 0o100640, 0o100604, 0o100660):
            self.assertTrue(o.is_key_too_open(mode), oct(mode))

    def test_missing_files_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(o.SecuritySetupError) as caught:
                o.check_security_files(o.SecurityFiles.in_dir(Path(folder)))
            self.assertIn("--make-cert", str(caught.exception))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


CLIENT_URI = {"good": "urn:plc-demo:test-client-good", "bad": "urn:plc-demo:test-client-bad"}


async def make_client_cert(folder: Path, name: str) -> tuple[Path, Path]:
    key, cert = folder / f"{name}_key.pem", folder / f"{name}_cert.der"
    await setup_self_signed_certificate(key, cert, CLIENT_URI[name], "localhost",
                                        [ExtendedKeyUsageOID.CLIENT_AUTH], {"commonName": name})
    return key, cert


@unittest.skipUnless(HAS_ASYNCUA, "asyncua 없음 (파이 venv에서 실행)")
class CertificateTest(unittest.IsolatedAsyncioTestCase):
    """--make-cert가 만드는 파일과 서버가 시작을 거절하는 경우(D-4 플랜 6장 시험 7)."""

    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.files = o.SecurityFiles.in_dir(Path(self.folder.name) / "plc-opcua")

    async def asyncTearDown(self):
        self.folder.cleanup()

    async def test_make_cert_creates_files_once(self):
        await o.make_cert(self.files, "localhost")
        with self.assertRaises(o.SecuritySetupError) as caught:    # 만든 직후엔 신뢰할 클라이언트가 없다
            o.check_security_files(self.files)
        self.assertIn("신뢰할 클라이언트", str(caught.exception))
        (self.files.trusted / "client.der").write_bytes(self.files.cert.read_bytes())
        o.check_security_files(self.files)
        self.assertIn(o.days_until_expiry(self.files.cert, datetime.now(timezone.utc)), (364, 365))
        key_before = self.files.key.read_bytes()
        await o.make_cert(self.files, "localhost")                 # 다시 불러도 키를 바꾸지 않는다
        self.assertEqual(self.files.key.read_bytes(), key_before)

    @unittest.skipUnless(os.name == "posix", "권한 비트는 리눅스에서만 뜻이 있다")
    async def test_make_cert_modes(self):
        await o.make_cert(self.files, "localhost")
        modes = {p.name: p.stat().st_mode & 0o777 for p in
                 (self.files.key, self.files.cert, self.files.trusted, self.files.key.parent)}
        self.assertEqual(modes, {"server_key.pem": 0o600, "server_cert.der": 0o644,
                                 "trusted": 0o700, "plc-opcua": 0o700})
        (self.files.trusted / "client.der").write_bytes(self.files.cert.read_bytes())
        o.check_security_files(self.files)
        self.files.key.chmod(0o644)
        with self.assertRaises(o.SecuritySetupError):
            o.check_security_files(self.files)

    async def test_server_refuses_without_cert(self):
        """키가 없거나 신뢰할 클라이언트가 없으면 암호화 없이 뜨지 않고 시작부터 거절한다."""
        with self.assertRaises(o.SecuritySetupError):
            await o.make_server(free_port(), self.files)
        await o.make_cert(self.files, "localhost")
        with self.assertRaises(o.SecuritySetupError):
            await o.make_server(free_port(), self.files)


@unittest.skipUnless(HAS_ASYNCUA, "asyncua 없음 (파이 venv에서 실행)")
class ServerTest(unittest.IsolatedAsyncioTestCase):
    """실제 서버를 띄워 신뢰한 클라이언트의 암호화 읽기는 되고, 나머지는 모두 거절되는지 본다
    (D 플랜 6장 시험 3~7, D-4 플랜 6장 시험 1~6)."""

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.files = o.SecurityFiles.in_dir(Path(cls.folder.name) / "plc-opcua")
        cls.client_files = {}

        async def prepare():
            await o.make_cert(cls.files, "localhost")
            for name in CLIENT_URI:
                cls.client_files[name] = await make_client_cert(Path(cls.folder.name), name)
            good_cert = cls.client_files["good"][1]
            (cls.files.trusted / good_cert.name).write_bytes(good_cert.read_bytes())   # good만 신뢰
        asyncio.run(prepare())

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    async def asyncSetUp(self):
        self.port = free_port()
        self.server = await o.make_server(self.port, self.files)
        self.nodes = await o.build_address_space(self.server)
        await self.server.start()
        readings = o.compute_readings(plc_state(), motor_state("off"), None, T0)
        await o.publish(self.server, self.nodes, readings)
        self.url = f"opc.tcp://127.0.0.1:{self.port}/plc-demo/"

    async def asyncTearDown(self):
        await self.server.stop()

    async def secure_client(self, name="good") -> "Client":
        key, cert = self.client_files[name]
        client = Client(self.url)
        client.application_uri = CLIENT_URI[name]
        await client.set_security(SecurityPolicyBasic256Sha256, str(cert), str(key),
                                  server_certificate=str(self.files.cert),
                                  mode=ua.MessageSecurityMode.SignAndEncrypt)
        return client

    async def client_node(self, client, path):
        idx = await client.get_namespace_index(o.NAMESPACE_URI)
        return client.get_node(ua.NodeId(path, idx))

    async def assert_connect_refused(self, client, codes):
        with self.assertRaises(ua.UaStatusCodeError) as caught:
            await client.connect()
        self.assertIn(caught.exception.code, codes)
        client.disconnect_socket()
        await asyncio.sleep(0)

    async def test_only_encrypted_endpoint(self):
        endpoints = await Client(self.url).connect_and_get_server_endpoints()
        self.assertEqual([(e.SecurityPolicyUri, e.SecurityMode) for e in endpoints],
                         [(SecurityPolicyBasic256Sha256.URI, ua.MessageSecurityMode.SignAndEncrypt)])

    async def test_unencrypted_client_refused(self):
        """보통 클라이언트는 None 엔드포인트가 없어 스스로 멈춘다."""
        with self.assertRaises(ua.UaError):
            async with Client(self.url) as client:
                await (await self.client_node(client, "plc1.state.phase")).read_value()

    async def test_unencrypted_session_refused_by_server(self):
        """클라이언트 검사를 건너뛰고 None 채널로 세션을 직접 만들어도 서버가 활성화와 읽기를 거절한다."""
        client = Client(self.url)
        await client.connect_socket()
        try:
            await client.send_hello()
            await client.open_secure_channel()                     # 엔드포인트 찾기용 None 채널은 열린다
            session = ua.CreateSessionParameters(
                ClientDescription=ua.ApplicationDescription(ApplicationUri="urn:probe",
                                                            ApplicationType=ua.ApplicationType.Client),
                EndpointUrl=self.url, SessionName="probe", ClientNonce=b"x" * 32, RequestedSessionTimeout=60000)
            await client.uaclient.create_session(session)
            read = ua.ReadParameters(NodesToRead=[ua.ReadValueId(NodeId=self.nodes["plc1.state.phase"].nodeid,
                                                                 AttributeId=ua.AttributeIds.Value)])
            with self.assertRaises(ua.UaStatusCodeError) as caught:
                await client.uaclient.read(read)
            self.assertEqual(caught.exception.code, ua.StatusCodes.BadSessionNotActivated)
            activate = ua.ActivateSessionParameters(LocaleIds=["en"],
                                                    UserIdentityToken=ua.AnonymousIdentityToken(PolicyId="anonymous"))
            with self.assertRaises(ua.UaStatusCodeError) as caught:
                await client.uaclient.activate_session(activate)
            self.assertEqual(caught.exception.code, ua.StatusCodes.BadUserAccessDenied)
            with self.assertRaises(ua.UaStatusCodeError):
                await client.uaclient.read(read)
        finally:
            client.disconnect_socket()
            await asyncio.sleep(0)

    async def test_untrusted_client_refused(self):
        await self.assert_connect_refused(await self.secure_client("bad"), (ua.StatusCodes.BadCertificateUntrusted,))

    async def test_x509_identity_refused(self):
        """클라이언트 인증서를 신원으로 내밀어도 익명 역할 밖으로 나가지 못한다(잠금 4)."""
        client = await self.secure_client()
        key, cert = self.client_files["good"]
        await client.load_client_certificate(str(cert))
        await client.load_private_key(str(key))
        await self.assert_connect_refused(client, (ua.StatusCodes.BadIdentityTokenRejected,
                                                   ua.StatusCodes.BadUserAccessDenied))

    async def test_anonymous_read_and_status(self):
        async with await self.secure_client() as client:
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
        async with await self.secure_client() as client:
            for (plc, motor), want in zip(sequence, expected):
                await o.publish(self.server, self.nodes, o.compute_readings(plc, motor, FAN_CHECK, T0))
                for name, path in paths.items():
                    dv = await (await self.client_node(client, path)).read_data_value(raise_on_bad_status=False)
                    value = dv.Value.Value if dv.Value is not None else None
                    self.assertEqual((value, dv.StatusCode.is_good()), want[name], (name, want))

    async def test_write_denied(self):
        async with await self.secure_client() as client:
            node = await self.client_node(client, "plc1.state.phase")
            with self.assertRaises(ua.UaStatusCodeError) as caught:
                await node.write_value(ua.DataValue(ua.Variant("emergency", ua.VariantType.String)))
            self.assertEqual(caught.exception.code, ua.StatusCodes.BadUserAccessDenied)
        self.assertEqual((await self.nodes["plc1.state.phase"].read_value()), "boost")

    async def test_call_denied(self):
        async with await self.secure_client() as client:
            server_node = client.get_node(ua.ObjectIds.Server)
            method = client.get_node(ua.ObjectIds.Server_GetMonitoredItems)
            with self.assertRaises(ua.UaStatusCodeError) as caught:
                await server_node.call_method(method, ua.Variant(1, ua.VariantType.UInt32))
            self.assertEqual(caught.exception.code, ua.StatusCodes.BadUserAccessDenied)

    async def test_add_nodes_denied(self):
        async with await self.secure_client() as client:
            with self.assertRaises(ua.UaStatusCodeError) as caught:
                await client.nodes.objects.add_folder(2, "intruder")
            self.assertEqual(caught.exception.code, ua.StatusCodes.BadUserAccessDenied)

    async def test_admin_username_denied(self):
        for name in ("admin", "Admin", "reader"):
            client = await self.secure_client()                    # 신뢰한 암호화 채널이어도 이름은 거절
            client.set_user(name)
            client.set_password("anything")
            await self.assert_connect_refused(client, (ua.StatusCodes.BadIdentityTokenRejected,
                                                       ua.StatusCodes.BadUserAccessDenied))

    async def test_no_writable_access_level(self):
        write_bit = ua.AccessLevel.CurrentWrite
        for path, node in self.nodes.items():
            levels = await node.get_access_level()
            self.assertNotIn(write_bit, levels, path)

    # --- N-4 받기 예제(opcua_read_example.py)를 같은 시험 서버에 돌린다 ---

    def example_args(self, name="good", server_cert=None, url=None) -> list[str]:
        key, cert = self.client_files[name]
        return ["--url", url or self.url, "--cert", str(cert), "--key", str(key),
                "--server-cert", str(server_cert or self.files.cert)]

    async def run_example(self, args) -> tuple[int, str]:
        """예제 main()은 asyncio.run을 부르므로 다른 스레드에서 돌리고 출력을 모은다."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = await asyncio.to_thread(ex.main, args)
        return code, out.getvalue()

    async def test_example_reads_every_variable(self):
        _, cert = self.client_files["good"]
        rows = await ex.read_all(self.url, cert, self.client_files["good"][0], self.files.cert, CLIENT_URI["good"])
        found = {path: (value, status) for path, value, status in rows}
        self.assertEqual(set(found), set(self.nodes))
        self.assertEqual(found["plc1.state.phase"], ("boost", "Good"))
        self.assertEqual(found["plc1.inverter.freq_hz"][1], "BadNoCommunication")     # 시험 서버의 인버터는 꺼짐

    async def test_example_main_prints_lines(self):
        code, out = await self.run_example(self.example_args())
        self.assertEqual(code, 0)
        self.assertIn("plc1.state.phase = boost\n", out)
        self.assertIn("plc1.inverter.freq_hz = (BadNoCommunication)\n", out)

    async def test_example_untrusted_cert(self):
        code, out = await self.run_example(self.example_args("bad"))
        self.assertEqual(code, 1)
        self.assertIn("BadCertificateUntrusted", out)
        self.assertIn("trusted/", out)

    async def test_example_wrong_server_cert(self):
        """다른 서버 인증서로는 서버가 답하지 않아 시간 초과로 끝난다(값을 읽지 않는다)."""
        with mock.patch.object(ex, "TIMEOUT_SEC", 2):
            code, out = await self.run_example(self.example_args(server_cert=self.client_files["bad"][1]))
        self.assertEqual(code, 1)
        self.assertNotIn("plc1.", out)
        self.assertIn("--server-cert", out)

    async def test_example_closed_port(self):
        code, out = await self.run_example(self.example_args(url=f"opc.tcp://127.0.0.1:{free_port()}/plc-demo/"))
        self.assertEqual(code, 1)
        self.assertIn("서버에 닿지 않습니다", out)


@unittest.skipUnless(HAS_ASYNCUA, "asyncua 없음 (파이 venv에서 실행)")
class ReadExampleOfflineTest(unittest.IsolatedAsyncioTestCase):
    """서버 없이 보는 예제 시험: 인증서의 앱 URI, 인자, 소스에 내부 주소·쓰기 호출이 없음."""

    async def test_app_uri_from_der_and_pem(self):
        with tempfile.TemporaryDirectory() as folder:
            key, cert = await make_client_cert(Path(folder), "good")
            pem = Path(folder) / "good_cert.pem"
            pem.write_bytes(x509_to_pem(cert.read_bytes()))
            self.assertEqual(ex.app_uri_from_cert(cert), CLIENT_URI["good"])
            self.assertEqual(ex.app_uri_from_cert(pem), CLIENT_URI["good"])

    def test_all_arguments_required(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            ex.main([])
        self.assertEqual(caught.exception.code, 2)

    def test_missing_or_broken_files(self):
        """파일 문제는 접속 전에 알려 준다("서버에 닿지 않습니다"로 잘못 안내하지 않음)."""
        with tempfile.TemporaryDirectory() as folder:
            real = Path(folder) / "real.der"
            real.write_bytes(b"not a certificate")
            missing = str(Path(folder) / "missing.pem")
            base = ["--url", "opc.tcp://127.0.0.1:1/plc-demo/", "--cert", str(real), "--key", str(real),
                    "--server-cert", str(real)]
            for args, expected in ((base[:5] + [missing] + base[6:], "--key 파일이 없습니다"),
                                   (base, "--cert를 인증서로 읽지 못했습니다")):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(ex.main(args), 1)
                self.assertIn(expected, out.getvalue())

    def test_source_has_no_internal_address_or_writes(self):
        source = Path(ex.__file__).read_text(encoding="utf-8")
        for pattern in (r"\b192\.168\.\d+\.\d+\b", r"\b10\.\d+\.\d+\.\d+\b",       # 사설 대역 3개
                        r"\b172\.(1[6-9]|2\d|3[01])\.\d+\.\d+\b", r"write_value", r"call_method"):
            self.assertIsNone(re.search(pattern, source), pattern)


def x509_to_pem(der: bytes) -> bytes:
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding
    return x509.load_der_x509_certificate(der).public_bytes(Encoding.PEM)
