"""xgt_client / collector 단위 테스트 (하드웨어 불필요).

응답 프레임은 2026-12-11 실기(XBC-DR32H) Spike에서 수신한 실제 바이트열이다.
"""
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import serial

import collector
import xgt_client as x
from collector import ConfigError, find_port, item_columns, load_config, read_all

T0 = datetime(2026, 12, 12)


class FakeSerial:
    """write 후 정해진 응답을 돌려주는 가짜 시리얼."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.written = []
        self._buf = b""

    @property
    def in_waiting(self):
        return len(self._buf)

    def reset_input_buffer(self):
        self._buf = b""

    def write(self, data):
        self.written.append(data)
        self._buf = self.responses.pop(0) if self.responses else b""

    def read(self, n):
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def close(self):
        pass


class TestFrame(unittest.TestCase):
    def test_bcc_matches_accepted_frame(self):
        # 실기에서 ACK 받은 프레임
        self.assertEqual(x.build_rss(1, ["%MW0"]), b"\x0501RSS0104%MW0\x0420")
        self.assertEqual(x.build_rsb(1, "%TW0", 10), b"\x0501RSB04%TW00A\x0426")

    def test_rss_block_limit(self):
        x.build_rss(1, ["%MW0"] * 16)
        with self.assertRaises(ValueError):
            x.build_rss(1, ["%MW0"] * 17)
        with self.assertRaises(ValueError):
            x.build_rss(1, [])

    def test_rsb_word_limit(self):
        x.build_rsb(1, "%DW0", 60)
        for bad in (0, 61):
            with self.assertRaises(ValueError):
                x.build_rsb(1, "%DW0", bad)

    def test_device_name_injection_rejected(self):
        for bad in ("%MW0\x04", "MW0", "%MW0;", "%mw0", "%ZW0", "%MW0RSS"):
            with self.assertRaises(ValueError, msg=bad):
                x.build_rss(1, [bad])
        for bad in ("%MX2", "%MWA", "%MW0\x05"):
            with self.assertRaises(ValueError, msg=bad):
                x.build_rsb(1, bad, 1)

    def test_station_range(self):
        with self.assertRaises(ValueError):
            x.build_frame(32, "RSS0104%MW0")


class TestParse(unittest.TestCase):
    def test_rss_single(self):
        self.assertEqual(x.parse_rss(b"\x0601RSS01020004\x03", 1, 1), [4])

    def test_rss_bit(self):
        self.assertEqual(x.parse_rss(b"\x0601RSS010101\x03", 1, 1), [1])

    def test_rss_16_blocks_real(self):
        resp = (b"\x0601RSS100200000200C002000402000002000002000002000002000102000102"
                b"000002000A02000A02000A02001402001E02003C\x03")
        self.assertEqual(x.parse_rss(resp, 1, 16),
                         [0, 0xC0, 4, 0, 0, 0, 0, 1, 1, 0, 10, 10, 10, 20, 30, 60])

    def test_rsb_real(self):
        resp = b"\x0601RSB01140000000A000A000A0014001E003C000800000064\x03"
        self.assertEqual(x.parse_rsb(resp, 1, 10), [0, 10, 10, 10, 20, 30, 60, 8, 0, 100])

    def test_nak(self):
        with self.assertRaises(x.XgtNak) as cm:
            x.parse_rsb(b"\x1501RSB1232\x03", 1, 60)
        self.assertEqual(cm.exception.code, "1232")

    def test_length_mismatch(self):
        with self.assertRaises(x.XgtError):
            x.parse_rsb(b"\x0601RSB01140000000A\x03", 1, 10)
        with self.assertRaises(x.XgtError):  # 워드 수는 맞지만 요청과 다름
            x.parse_rsb(b"\x0601RSB01020004\x03", 1, 2)

    def test_echo_mismatch(self):
        with self.assertRaises(x.XgtError):
            x.parse_rss(b"\x0602RSS01020004\x03", 1, 1)   # 국번 다름
        with self.assertRaises(x.XgtError):
            x.parse_rsb(b"\x0601RSS01020004\x03", 1, 1)   # 명령 다름

    def test_garbage(self):
        for bad in (b"", b"\x06", b"\x0601RSS0102000", b"\x0601RSS0102ZZZZ\x03", b"\xff\xfe\x03\x03\x03\x03\x03"):
            with self.assertRaises(x.XgtError, msg=bad):
                x.parse_rss(bad, 1, 1)


class TestClient(unittest.TestCase):
    def test_read_block_roundtrip(self):
        fake = FakeSerial([b"\x0601RSB01140000000A000A000A0014001E003C000800000064\x03"])
        c = x.XgtClient("COMX", ser=fake)
        self.assertEqual(c.read_block("%TW0", 10)[6], 60)
        self.assertEqual(fake.written, [b"\x0501RSB04%TW00A\x0426"])

    def test_timeout(self):
        c = x.XgtClient("COMX", ser=FakeSerial([b""]), response_timeout=0.05)
        with self.assertRaises(x.XgtTimeout):
            c.read_block("%MW0", 1)

    def test_read_all_partial(self):
        fake = FakeSerial([b"\x0601RSB01020004\x03", b"\x1501RSB1232\x03"])
        c = x.XgtClient("COMX", ser=fake)
        items = [{"device": "%MW0", "count": 1}, {"device": "%DW0", "count": 2}]
        values, status = read_all(c, items)
        self.assertEqual((values, status), ([4, None, None], "PARTIAL"))

    @unittest.skipUnless(os.name == "posix", "Windows는 원래 COM 포트를 하나만 열 수 있음")
    def test_port_cannot_be_opened_twice(self):
        import pty
        fds = pty.openpty()
        self.addCleanup(lambda: [os.close(fd) for fd in fds])
        name = os.ttyname(fds[1])
        with x.XgtClient(name):
            with self.assertRaises(serial.SerialException):
                x.XgtClient(name).open()
        with x.XgtClient(name):               # 닫으면 다시 열 수 있음
            pass


class TestCollectorEdge(unittest.TestCase):
    def test_read_all_plc_no_response_skips_rest(self):
        # 첫 블록: 무응답 → 재시도도 무응답 → FAIL, 두 번째 블록은 시도하지 않음
        fake = FakeSerial([b"", b"", b"\x0601RSB01020004\x03"])
        c = x.XgtClient("COMX", ser=fake, response_timeout=0.05)
        items = [{"device": "%MW0", "count": 1}, {"device": "%DW0", "count": 2}]
        values, status = read_all(c, items)
        self.assertEqual((values, status), ([None, None, None], "FAIL"))
        self.assertEqual(len(fake.written), 2)  # 첫 요청 + 재시도 1회

    def test_retry_after_timeout_succeeds(self):
        fake = FakeSerial([b"", b"\x0601RSB01020004\x03", b"\x0601RSB010400010002\x03"])
        c = x.XgtClient("COMX", ser=fake, response_timeout=0.05)
        items = [{"device": "%MW0", "count": 1}, {"device": "%CW0", "count": 2}]
        with self.assertLogs("collector", level="INFO") as logs:
            values, status = read_all(c, items)
        self.assertEqual((values, status), ([4, 1, 2], "OK"))
        self.assertEqual(len(fake.written), 3)               # 첫 블록 2회 + 두 번째 블록 1회
        self.assertEqual(fake.written[0], fake.written[1])   # 같은 요청을 재시도
        self.assertTrue(any("재시도 성공: %MW0" in m for m in logs.output))

    def test_retried_blocks_are_reported(self):
        """통신 품질 기록용: 재시도에 성공한 블록만 caller의 리스트에 쌓인다."""
        cases = [([b"", b"\x0601RSB01020004\x03", b"\x0601RSB010400010002\x03"], ["%MW0"]),   # 재시도 성공
                 ([b"\x0601RSB01020004\x03", b"\x0601RSB010400010002\x03"], []),             # 재시도 없음
                 ([b"\x0601RSB01020004\x03", b"", b""], []),                                   # 재시도도 실패
                 ([b"", b""], [])]                                                              # 첫 블록 무응답
        items = [{"device": "%MW0", "count": 1}, {"device": "%CW0", "count": 2}]
        for replies, want in cases:
            retried = []
            with self.assertLogs("collector", level="DEBUG"):
                logging.getLogger("collector").debug("기록 없음 방지")
                read_all(x.XgtClient("COMX", ser=FakeSerial(replies), response_timeout=0.05), items, retried)
            self.assertEqual(retried, want)

    def test_retry_timeout_twice_on_later_block_is_partial(self):
        fake = FakeSerial([b"\x0601RSB01020004\x03", b"", b""])
        c = x.XgtClient("COMX", ser=fake, response_timeout=0.05)
        items = [{"device": "%MW0", "count": 1}, {"device": "%CW0", "count": 2}]
        values, status = read_all(c, items)
        self.assertEqual((values, status), ([4, None, None], "PARTIAL"))
        self.assertEqual(len(fake.written), 3)

    def test_nak_is_not_retried(self):
        fake = FakeSerial([b"\x0601RSB01020004\x03", b"\x1501RSB1232\x03", b"\x0601RSB01020004\x03"])
        c = x.XgtClient("COMX", ser=fake)
        items = [{"device": "%MW0", "count": 1}, {"device": "%DW0", "count": 2}]
        values, status = read_all(c, items)
        self.assertEqual((values, status), ([4, None, None], "PARTIAL"))
        self.assertEqual(len(fake.written), 2)               # NAK 블록은 1회만 요청

    def test_serial_error_during_retry_propagates(self):
        import serial

        class UnpluggedOnRetry(FakeSerial):
            def write(self, data):
                if self.written:                             # 두 번째 write(재시도) 시 USB 분리
                    raise serial.SerialException("WriteFile failed")
                super().write(data)

        c = x.XgtClient("COMX", ser=UnpluggedOnRetry([b""]), response_timeout=0.05)
        with self.assertRaises(serial.SerialException):
            read_all(c, [{"device": "%MW0", "count": 1}])

    def test_port_os_errors_become_serial_exception(self):
        """리눅스에서 변환기를 뽑으면 termios.error/OSError가 그대로 나옴 → SerialException으로."""
        import serial

        class TermiosError(Exception):                       # termios.error처럼 OSError가 아닌 오류
            pass

        for where, err in (("reset_input_buffer", TermiosError(5, "Input/output error")),
                           ("in_waiting", OSError(5, "Input/output error"))):
            class Unplugged(FakeSerial):
                def reset_input_buffer(self):
                    if where == "reset_input_buffer":
                        raise err

                @property
                def in_waiting(self):
                    if where == "in_waiting":
                        raise err
                    return 0

            c = x.XgtClient("COMX", ser=Unplugged([b""]), response_timeout=0.05)
            with mock.patch.object(x, "_PORT_ERRORS", x._PORT_ERRORS + (TermiosError,)), \
                    self.assertRaisesRegex(serial.SerialException, "포트 입출력 오류") as cm:
                read_all(c, [{"device": "%MW0", "count": 1}])
            self.assertIs(cm.exception.__cause__, err, where)

    @unittest.skipUnless(hasattr(x, "termios"), "리눅스 전용")
    def test_real_termios_error_is_port_error(self):
        self.assertIn(x.termios.error, x._PORT_ERRORS)

    def test_csv_write_locked_file_does_not_raise(self):
        from collector import DailyCsv
        with tempfile.TemporaryDirectory() as d:
            blocker = Path(d) / "data"
            blocker.write_text("파일이라 디렉터리 생성 불가")  # mkdir 실패 → OSError 유도
            out = DailyCsv(blocker, ["timestamp"])
            self.assertFalse(out.write(datetime(2026, 12, 11), ["x"]))
            out.close()

    def test_csv_header_once_and_rollover(self):
        from collector import DailyCsv
        with tempfile.TemporaryDirectory() as d:
            out = DailyCsv(Path(d), ["timestamp", "v"])
            self.assertTrue(out.write(datetime(2026, 12, 11, 23, 59, 59), ["a", 1]))
            self.assertTrue(out.write(datetime(2026, 12, 12, 0, 0, 0), ["b", 2]))
            out.close()
            out = DailyCsv(Path(d), ["timestamp", "v"])      # 재시작 시 헤더 중복 없음
            self.assertTrue(out.write(datetime(2026, 12, 12, 0, 0, 1), ["c", 3]))
            out.close()
            d11 = (Path(d) / "plc_20261211.csv").read_text(encoding="utf-8-sig").splitlines()
            d12 = (Path(d) / "plc_20261212.csv").read_text(encoding="utf-8-sig").splitlines()
            self.assertEqual(d11, ["timestamp,v", "a,1"])
            self.assertEqual(d12, ["timestamp,v", "b,2", "c,3"])

    def test_csv_new_columns_same_file(self):
        from collector import DailyCsv
        ts = datetime(2026, 12, 12, 9, 0, 0)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "plc_20261212.csv"
            for header, row in ((["timestamp", "v"], ["a", 1]), (["timestamp", "v", "w"], ["b", 2, 3]),
                                (["timestamp", "v", "w"], ["c", 4, 5])):      # 같은 구성으로 다시 시작하면 헤더 없음
                out = DailyCsv(Path(d), header)
                self.assertTrue(out.write(ts, row))
                out.close()
            data = path.read_bytes()
            self.assertTrue(data.startswith(b"\xef\xbb\xbftimestamp,v\r\n"))
            self.assertEqual(data.count(b"\xef\xbb\xbf"), 1)                  # BOM은 맨 앞에만
            self.assertEqual(data.decode("utf-8-sig").splitlines(),
                             ["timestamp,v", "a,1", "timestamp,v,w", "b,2,3", "c,4,5"])

    def test_csv_cut_line_and_no_header(self):
        from collector import DailyCsv
        ts = datetime(2026, 12, 12, 9, 0, 0)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "plc_20261212.csv"
            path.write_bytes("\ufefftimestamp,v\r\na,1\r\nb,".encode())    # 정전으로 줄 중간에서 끝남
            out = DailyCsv(Path(d), ["timestamp", "v"])
            out.write(ts, ["c", 3])
            out.close()
            self.assertEqual(path.read_text(encoding="utf-8-sig").splitlines(),
                             ["timestamp,v", "a,1", "b,", "c,3"])
            path.write_bytes(b"x,1\r\n")                                       # 헤더가 없는 파일
            out = DailyCsv(Path(d), ["timestamp", "v"])
            out.write(ts, ["d", 4])
            out.close()
            self.assertEqual(path.read_text(encoding="utf-8-sig").splitlines(), ["x,1", "timestamp,v", "d,4"])


class TestConfig(unittest.TestCase):
    BASE = {"serial": {"port": "COM7", "baudrate": 9600, "parity": "N", "bytesize": 8, "stopbits": 1},
            "station": 1, "interval_sec": 1.0, "response_timeout_sec": 1.0, "reconnect_sec": 5.0,
            "items": [{"name": "M", "device": "%MW0", "count": 4}]}

    def _load(self, cfg):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            p.write_text(json.dumps(cfg), encoding="utf-8")
            return load_config(p)

    def test_default_config_file_valid(self):
        cfg = load_config(Path(__file__).with_name("config.json"))
        cols = [c for it in cfg["items"] for c in item_columns(it)]
        self.assertEqual(cols[:3], ["PW0", "PW2", "MW0"])
        self.assertIn("MW10", cols)
        self.assertEqual(cols[-7:], ["DW103", "FW0", "FW1", "FW2", "FW3", "FW4", "FW5"])   # FW2~FW5: PLC 에러·경고

    def test_valid(self):
        self._load(self.BASE)

    def test_invalid(self):
        cases = [
            ("items", [{"device": "%MX0", "count": 1}]),
            ("items", [{"device": "%MW0", "count": 61}]),
            ("items", [{"device": "%MW0", "count": 2}, {"device": "%MW1", "count": 1}]),  # 중복
            ("station", 99),
            ("interval_sec", 0.1),
        ]
        for key, val in cases:
            cfg = json.loads(json.dumps(self.BASE))
            cfg[key] = val
            with self.assertRaises(ConfigError, msg=f"{key}={val}"):
                self._load(cfg)


def fake_ports(*ch340):
    """Bluetooth 포트 2개와 지정한 이름의 CH340 변환기 목록."""
    return ([SimpleNamespace(device=d, vid=None, pid=None) for d in ("COM3", "COM4")]
            + [SimpleNamespace(device=d, vid=0x1A86, pid=0x7523) for d in ch340])


class Clock:
    """sleep과 시각 조회만큼만 흐르는 가짜 시계. 30초를 실제로 기다리지 않고 시험한다."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        self.now += 0.01
        return self.now

    def sleep(self, sec):
        self.now += sec


class TestReopen(unittest.TestCase):
    """무응답이 이어지면 포트를 다시 연다(USB 오류로 커널이 읽기를 멈춘 경우)."""
    OK = b"\x0601RSB01020004\x03"

    def run_loop(self, *scripts, items=1):
        """scripts: 포트를 열 때마다 쓸 응답 목록, 또는 여는 중에 낼 예외. → (CSV 상태 목록, 로그, 포트를 연 시각, 닫힌 수)"""
        cfg = {"serial": {"port": "COM7", "baudrate": 9600, "parity": "N", "bytesize": 8, "stopbits": 1},
               "station": 1, "interval_sec": 1.0, "response_timeout_sec": 1.0, "reconnect_sec": 5.0,
               "items": [{"name": f"M{i}", "device": f"%MW{i}", "count": 1} for i in range(items)]}
        clock, opened, closed, todo = Clock(), [], [], list(scripts)

        class Port(FakeSerial):
            def __init__(self, **_):
                opened.append(clock.now)
                script = todo.pop(0)
                if isinstance(script, Exception):
                    raise script
                super().__init__(script)

            def write(self, data):
                if self.responses and self.responses[0] is KeyboardInterrupt:
                    raise KeyboardInterrupt
                super().write(data)

            def close(self):
                closed.append(self)

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(collector, "BASE_DIR", Path(d)), \
                mock.patch.object(collector, "time", clock), mock.patch.object(x, "time", clock), \
                mock.patch.object(serial, "Serial", Port), self.assertLogs("collector", level="INFO") as logs:
            self.assertEqual(collector.run_loop(cfg), 0)
            files = sorted((Path(d) / "data").glob("plc_*.csv"))
            rows = [r for f in files for r in f.read_text(encoding="utf-8-sig").splitlines()[1:]]
        self.assertEqual(todo, [])
        return [r.split(",")[1] for r in rows], [r.getMessage() for r in logs.records], opened, len(closed)

    def test_deaf_port_is_reopened(self):
        rows, logs, opened, closed = self.run_loop([self.OK] * 3, [self.OK, KeyboardInterrupt])
        self.assertEqual((rows[:2], rows[-1], set(rows[2:-1])), (["OK", "OK"], "OK", {"FAIL"}))
        self.assertTrue(30 <= opened[1] - opened[0] <= 36, opened)
        self.assertEqual(closed, 2)
        self.assertEqual(sum("포트를 다시 엽니다" in m for m in logs), 1)
        self.assertIn("PLC 응답 복구 (포트를 1번 다시 연 뒤)", logs)

    def test_long_silence_reopens_every_30s_and_logs_once(self):
        _, logs, opened, _ = self.run_loop([self.OK] * 2, [], [], [], [self.OK, KeyboardInterrupt])
        for a, b in zip(opened[1:], opened[2:]):
            self.assertTrue(30 <= b - a <= 34, opened)
        self.assertEqual(sum("포트를 다시 엽니다" in m for m in logs), 1)
        self.assertIn("PLC 응답 복구 (포트를 4번 다시 연 뒤)", logs)

    def test_short_silence_is_not_reopened(self):
        silent = [b""] * 20                                   # 재시도까지 한 주기에 2번 → 약 20초
        rows, logs, opened, _ = self.run_loop(([self.OK] * 2 + silent) * 2 + [self.OK, KeyboardInterrupt])
        self.assertEqual(rows.count("FAIL"), 20)
        self.assertEqual(len(opened), 1)                      # 응답이 오면 30초를 처음부터 다시 잰다
        self.assertEqual(logs.count("PLC 응답 복구"), 2)

    def test_partial_is_not_reopened(self):
        rows, _, opened, _ = self.run_loop([self.OK] + [self.OK, b"", b""] * 40 + [KeyboardInterrupt], items=2)
        self.assertEqual((set(rows), len(opened)), ({"PARTIAL"}, 1))

    def test_reopen_failure_goes_to_reconnect(self):
        gone = serial.SerialException("없음")
        rows, logs, _, _ = self.run_loop([self.OK] * 2, gone, gone, [self.OK, KeyboardInterrupt])
        self.assertEqual(rows[-1], "OK")
        self.assertIn("포트 다시 열기 실패: 없음", logs)
        self.assertIn("재연결 성공", logs)


class TestFindPort(unittest.TestCase):
    def _find(self, port, *ch340):
        with mock.patch.object(collector.list_ports, "comports", return_value=fake_ports(*ch340)) as m:
            return find_port(port), m.call_count

    def test_auto_finds_converter(self):
        with self.assertLogs("collector", level="INFO") as logs:
            self.assertEqual(self._find("auto", "COM5")[0], "COM5")
        self.assertIn("포트 자동 선택: COM5", logs.output[0])

    def test_auto_without_converter(self):
        with self.assertRaisesRegex(serial.SerialException, "찾을 수 없음"):
            self._find("auto")

    def test_auto_with_two_converters(self):
        with self.assertRaisesRegex(serial.SerialException, "2개 있음: COM5, COM7"):
            self._find("auto", "COM7", "COM5")

    def test_fixed_port_is_not_searched(self):
        self.assertEqual(self._find("COM9", "COM5"), ("COM9", 0))

    def test_reconnect_searches_again(self):
        """COM7에서 수집 중 분리 → 변환기 없음 → COM5로 다시 꽂힘."""
        self._reconnect(serial.SerialException("WriteFile failed"))                    # Windows

    def test_reconnect_after_linux_io_error(self):
        """리눅스: write 전에 reset_input_buffer에서 OSError(EIO) → 종료하지 않고 재연결."""
        self._reconnect(OSError(5, "Input/output error"), at="reset")

    def _reconnect(self, err, at="write"):
        cfg = {"serial": {"port": "auto", "baudrate": 9600, "parity": "N", "bytesize": 8, "stopbits": 1},
               "station": 1, "interval_sec": 1.0, "response_timeout_sec": 0.05, "reconnect_sec": 1.0,
               "items": [{"name": "M", "device": "%MW0", "count": 1}]}
        opened = []

        class Port(FakeSerial):
            def __init__(self, port, **_):
                super().__init__([b"\x0601RSB01020004\x03"] * 2)
                self.port = port
                opened.append(port)

            def reset_input_buffer(self):
                if at == "reset" and self.port == "COM7" and self.written:
                    raise err
                super().reset_input_buffer()

            def write(self, data):
                if at == "write" and self.port == "COM7" and self.written:   # 시작 테스트 읽기 다음 요청에서 분리
                    raise err
                if self.port == "COM5" and self.written:     # 재연결 후 1주기 수집하면 종료
                    raise KeyboardInterrupt
                return super().write(data)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(collector, "BASE_DIR", Path(d)), \
                mock.patch.object(collector.time, "sleep"), \
                mock.patch.object(serial, "Serial", Port), \
                mock.patch.object(collector.list_ports, "comports",
                                  side_effect=[fake_ports("COM7"), fake_ports(), fake_ports("COM5")]), \
                self.assertLogs("collector", level="INFO") as logs:
            self.assertEqual(collector.run_loop(cfg), 0)
            rows = next((Path(d) / "data").glob("plc_*.csv")).read_text(encoding="utf-8-sig").splitlines()
        self.assertEqual(opened, ["COM7", "COM5"])
        self.assertEqual(len(rows), 2)                       # 헤더 + 재연결 후 1행
        cols = rows[1].split(",")
        self.assertEqual(cols[1:4], ["OK", "", "4"])          # %FW0을 읽지 않으면 mode는 빈 값
        self.assertTrue(cols[4].isdigit())                    # read_ms
        self.assertEqual(cols[5], "0")                        # 재시도 없음
        self.assertTrue(any("재연결 실패: USB-RS485 변환기" in m for m in logs.output))
        self.assertTrue(any("시리얼 오류(USB 분리 등)" in m for m in logs.output))


class TestPlcMode(unittest.TestCase):
    def test_plc_mode(self):
        for state, want in ((0x2041, "RUN"), (0x2042, "STOP"),       # 2026-12-11 실측값
                            (0x0004, "ERROR"), (0x0006, "ERROR"), (0x0008, "DEBUG"),
                            (0x0003, "UNKNOWN"), (0x2040, "UNKNOWN"), (None, "")):
            self.assertEqual(collector.plc_mode(state), want, msg=state)

    def test_mode_is_recorded_and_logged_on_change(self):
        """RUN → STOP → 무응답 → STOP → RUN: 행마다 mode를 기록하고 바뀔 때만 로그."""
        cfg = {"serial": {"port": "COM9", "baudrate": 9600}, "station": 1, "interval_sec": 1.0,
               "reconnect_sec": 1.0, "items": [{"device": "%MW0", "count": 1}, {"device": "%FW0", "count": 1}]}
        reads = [([4, 0x2041], "OK"), ([4, 0x2042], "OK"), ([None, None], "FAIL"),
                 ([4, 0x2042], "OK"), ([5, 0x2041], "OK"), KeyboardInterrupt]
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(collector, "BASE_DIR", Path(d)), \
                mock.patch.object(collector.time, "sleep"), \
                mock.patch.object(collector, "make_client"), \
                mock.patch.object(collector, "read_all", side_effect=reads), \
                self.assertLogs("collector", level="INFO") as logs:
            self.assertEqual(collector.run_loop(cfg), 0)
            rows = next((Path(d) / "data").glob("plc_*.csv")).read_text(encoding="utf-8-sig").splitlines()
        self.assertEqual(rows[0], "timestamp,status,mode,MW0,FW0,read_ms,retry")   # 통신 품질 열은 맨 끝
        self.assertEqual([",".join(r.split(",")[1:5]) for r in rows[1:]],
                         ["OK,RUN,4,8257", "OK,STOP,4,8258", "FAIL,,,", "OK,STOP,4,8258", "OK,RUN,5,8257"])
        self.assertTrue(all(r.split(",")[5].isdigit() and r.split(",")[6] == "0" for r in rows[1:]))
        self.assertEqual([m for m in logs.output if "운전 상태" in m],
                         ["INFO:collector:PLC 운전 상태: RUN",
                          "WARNING:collector:PLC 운전 상태: RUN → STOP",
                          "INFO:collector:PLC 운전 상태: STOP → RUN"])


class TestSaveThread(unittest.TestCase):
    """SD 카드 쓰기가 막혀도 읽기가 밀리지 않아야 한다."""

    CFG = {"serial": {"port": "COM9", "baudrate": 9600}, "station": 1, "interval_sec": 0.05,
           "reconnect_sec": 1.0, "items": [{"device": "%MW0", "count": 1}]}

    def _loop(self, reads, slow_write):
        """run_loop를 실행해 (종료 코드, CSV의 [시각, 값])을 돌려준다."""
        real = collector.DailyCsv.write
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(collector, "BASE_DIR", Path(d)), \
                mock.patch.object(collector, "make_client"), \
                mock.patch.object(collector, "read_all", side_effect=reads), \
                mock.patch.object(collector.DailyCsv, "write", lambda s, ts, row: slow_write(row) or real(s, ts, row)), \
                self.assertLogs("collector", level="INFO"):
            code = collector.run_loop(self.CFG)
            lines = [ln for f in sorted((Path(d) / "data").glob("plc_*.csv"))
                     for ln in f.read_text(encoding="utf-8-sig").splitlines()[1:]]
        return code, [(datetime.fromisoformat(ln.split(",")[0]), int(ln.split(",")[3])) for ln in lines]

    def test_slow_save_does_not_delay_reading(self):
        reads = [([i], "OK") for i in range(20)] + [KeyboardInterrupt]
        code, rows = self._loop(reads, lambda row: time.sleep(0.6) if row[3] == 3 else None)
        self.assertEqual(code, 0)
        self.assertEqual([v for _, v in rows], list(range(20)))       # 빠짐없이 순서대로
        gaps = [(b[0] - a[0]).total_seconds() for a, b in zip(rows, rows[1:])]
        self.assertLess(max(gaps), 0.3)                               # 시각은 읽은 때 그대로

    def test_pending_rows_are_saved_on_exit(self):
        reads = [([i], "OK") for i in range(5)] + [KeyboardInterrupt]
        code, rows = self._loop(reads, lambda row: time.sleep(0.1))
        self.assertEqual((code, [v for _, v in rows]), (0, list(range(5))))

    def test_full_queue_stops_collector(self):
        go = threading.Event()
        self.addCleanup(go.set)
        out = mock.Mock(write=mock.Mock(side_effect=lambda *a: go.wait(10)))
        w = collector.CsvWriter(out, limit=3)
        with self.assertRaises(collector.SaveError):
            for i in range(10):
                w.write(T0, [i])
                time.sleep(0.02)
        with self.assertLogs("collector", level="ERROR") as logs:
            w.close(timeout=0.1)
        self.assertIn("저장하지 못한 행", logs.output[0])

    def test_unexpected_save_error_stops_collector(self):
        out = mock.Mock(write=mock.Mock(side_effect=ValueError("시험 오류")))
        w = collector.CsvWriter(out)
        w.write(T0, [1])
        w._thread.join(5)
        with self.assertRaises(collector.SaveError) as cm:
            w.write(T0, [2])
        self.assertIsInstance(cm.exception.__cause__, ValueError)
        w.close(timeout=0.1)
        out.close.assert_called_once()

    def test_pending_rows_keep_their_date(self):
        with tempfile.TemporaryDirectory() as d:
            w = collector.CsvWriter(collector.DailyCsv(Path(d), ["timestamp"]))
            w.write(datetime(2026, 12, 11, 23, 59, 59), ["a"])
            w.write(datetime(2026, 12, 12), ["b"])
            w.close()
            for day, v in (("11", "a"), ("12", "b")):
                text = (Path(d) / f"plc_202612{day}.csv").read_text(encoding="utf-8-sig")
                self.assertEqual(text.splitlines(), ["timestamp", v])

    def test_slow_log_does_not_block(self):
        handlers = collector.log.handlers[:]
        self.addCleanup(lambda: setattr(collector.log, "handlers", handlers))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(collector, "BASE_DIR", Path(d)):
            listener = collector.setup_logging()
            file = next(h for h in listener.handlers if isinstance(h, logging.FileHandler))
            real = file.emit
            file.emit = lambda r: time.sleep(0.5) or real(r)
            t = time.monotonic()
            collector.log.warning("느린 로그")
            self.assertLess(time.monotonic() - t, 0.2)
            listener.stop()                                           # 끝낼 때 밀린 로그를 저장
            file.close()
            self.assertIn("WARNING 느린 로그", (Path(d) / "logs" / "collector.log").read_text(encoding="utf-8"))


class TestWatch(unittest.TestCase):
    """감시는 프로세스를 끝내므로 임시 폴더에 복사한 수집기를 하위 프로세스로 실행한다."""

    def _run(self, body):
        with tempfile.TemporaryDirectory() as d:
            for name in ("collector.py", "xgt_client.py", "config.json"):
                shutil.copy(Path(__file__).with_name(name), d)
            code = "import time, collector as c\nc.HANG_SEC = 1.0\n" + body + "\nraise SystemExit(c.main([]))"
            r = subprocess.run([sys.executable, "-c", code], cwd=d, capture_output=True, timeout=30)
            logs = Path(d) / "logs"
            return (r.returncode, (logs / "collector.log").read_text(encoding="utf-8"),
                    (logs / "hang.log").read_text(encoding="utf-8"))

    def test_hang_exits_and_records_location(self):
        code, log, hang = self._run("def stuck(cfg): time.sleep(20)\nc.run_loop = stuck")
        self.assertEqual(code, 1)
        self.assertIn("프로세스 시작 pid=", log)
        self.assertIn("in stuck", hang)

    def test_feed_keeps_running(self):
        code, _, hang = self._run("def ok(cfg):\n    for _ in range(10): c.feed_watch(); time.sleep(0.3)\n"
                                  "    return 0\nc.run_loop = ok")
        self.assertEqual((code, hang), (0, ""))

    def test_unexpected_error_is_logged(self):
        code, log, hang = self._run("def bad(cfg): raise RuntimeError('시험 오류')\nc.run_loop = bad")
        self.assertEqual((code, hang), (1, ""))
        self.assertIn("RuntimeError: 시험 오류", log)


if __name__ == "__main__":
    unittest.main()
