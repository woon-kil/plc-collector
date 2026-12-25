"""inverter 단위 테스트 (하드웨어 불필요). 응답 값은 2026-12-15 실기(SV004iG5A-1)에서 읽은 것이다."""
import csv
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import serial

import inverter as inv
from collector import ConfigError
from test_xgt_client import Clock

STOPPED = [0, 0, 0, 3140, 0, 0x0001, 0, 0]
RUNNING = [2, 4000, 1467, 3110, 0, 0x0802, 0, 0x01]
CFG = {"port": "X", "baudrate": 9600, "station": 1, "interval_sec": 1.0, "response_timeout_sec": 0.1, "reconnect_sec": 5.0}


def reply(words, station=1):
    body = bytes([station, 3, 2 * len(words)]) + b"".join(w.to_bytes(2, "big") for w in words)
    return body + inv.crc16(body)


class FakeSerial:
    """write마다 정해진 응답을 하나씩 준다. 응답이 예외면 그때 일으킨다."""

    def __init__(self, *replies):
        self.replies, self.written, self._buf, self.closed = list(replies), [], b"", False

    in_waiting = property(lambda self: len(self._buf))

    def reset_input_buffer(self):
        self._buf = b""

    def write(self, data):
        self.written.append(data)
        r = self.replies.pop(0) if self.replies else b""
        if isinstance(r, BaseException):
            raise r
        self._buf = r

    def read(self, n):
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def close(self):
        self.closed = True

    __enter__ = lambda self: self
    __exit__ = lambda self, *a: self.close()


class ModbusTest(unittest.TestCase):
    def test_crc_known_frame(self):
        self.assertEqual(inv.crc16(bytes.fromhex("010300000001")), bytes.fromhex("840A"))
        self.assertEqual(reply([0x0027]), bytes.fromhex("0103020027f85e"))        # 실기 응답

    def test_request_address_minus_one(self):
        self.assertEqual(inv.read_request(1, 0x0009, 8)[:6], bytes.fromhex("010300080008"))

    def test_noise_around_reply(self):
        for buf in (reply(RUNNING), b"\xff" + reply(RUNNING), b"\xff\xff\x01\x03" + reply(RUNNING) + b"\xff" * 9):
            self.assertEqual(inv.find_reply(buf, 1, 8), RUNNING)

    def test_partial_broken_or_other_station(self):
        good = reply(RUNNING)
        for buf in (b"", b"\xff", good[:-1], good[:-1] + b"\x00", good[:5] + b"\x55" + good[6:], reply(RUNNING, 2), reply([1])):
            self.assertIsNone(inv.find_reply(buf, 1, 8))

    def test_exception_reply(self):
        with self.assertRaisesRegex(inv.InverterError, "예외 코드 3"):
            inv.find_reply(b"\xff" + bytes.fromhex("0183030131") + b"\xff\xff", 1, 9)      # 실기 응답
        self.assertIsNone(inv.find_reply(bytes.fromhex("0183030132"), 1, 8))               # CRC 틀림

    def test_retry_only_on_timeout(self):
        broken = bytes.fromhex("01200400000000000c5d0000000100000000bd35ff")       # 실기: 앞 3바이트가 깨진 응답
        self.assertEqual(inv.read_once(FakeSerial(broken, b"\xff", reply(STOPPED)), CFG), (STOPPED, 2))
        s = FakeSerial(b"", b"", b"", reply(STOPPED))
        with self.assertRaises(inv.InverterTimeout):
            inv.read_once(s, CFG)
        self.assertEqual(len(s.written), 3)
        s = FakeSerial(bytes.fromhex("0183030131"), reply(STOPPED))
        with self.assertRaises(inv.InverterError):
            inv.read_once(s, CFG)
        self.assertEqual(len(s.written), 1)

    def test_never_writes(self):
        """보내는 명령은 읽기(03)뿐이고, 포트에 쓰는 곳은 한 군데다."""
        s = FakeSerial(b"", reply(STOPPED))
        inv.read_once(s, CFG)
        self.assertEqual({f[1] for f in s.written}, {3})
        self.assertEqual(len(re.findall(r"ser\.write\(", Path(inv.__file__).read_text(encoding="utf-8"))), 1)


class ValueTest(unittest.TestCase):
    def test_scale(self):
        self.assertEqual(inv.scale(RUNNING), ["0.2", "40.00", "146.7", "311.0", "0.0", 0x0802, 0, 1])
        self.assertEqual(len(inv.scale(STOPPED)), len(inv.COLUMNS))

    def test_names(self):
        for state, name in ((0x0001, "정지"), (0x4001, "정지"), (0x0802, "정방향 운전"), (0x0812, "가속"), (0x0822, "감속"),
                            (0x0009, "고장"), (0, "알 수 없음(0x0000)")):
            self.assertEqual(inv.state_name(state), name)
        self.assertEqual(inv.trip_names(0), "없음")
        self.assertEqual(inv.trip_names(0x8001), "OCT, LVT")


class ConfigTest(unittest.TestCase):
    def check(self, text):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            p.write_text(text, encoding="utf-8")
            return inv.load_config(p)

    def test_shipped_config(self):
        self.assertEqual(inv.load_config(inv.BASE_DIR / "inverter.json")["station"], 1)

    def test_bad_values(self):
        self.assertEqual(self.check(json.dumps(CFG)), CFG)
        for key, v in (("port", ""), ("baudrate", 1), ("station", 0), ("station", True), ("interval_sec", 0.1),
                       ("response_timeout_sec", "1"), ("reconnect_sec", None)):
            with self.assertRaises(ConfigError, msg=key):
                self.check(json.dumps({**CFG, key: v}))
        for text in ("{", "[]"):
            with self.assertRaises(ConfigError):
                self.check(text)


class LoopTest(unittest.TestCase):
    def run_loop(self, *ports):
        """가짜 포트를 차례로 열며 실행한다. 마지막 포트의 KeyboardInterrupt로 끝난다. → (CSV 행, 로그, sleep 목록)"""
        sleeps = []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(inv, "BASE_DIR", Path(d)), \
                mock.patch.object(inv, "open_port", side_effect=ports), \
                mock.patch.object(inv.time, "sleep", side_effect=sleeps.append), self.assertLogs("inverter", "INFO") as logs:
            self.assertEqual(inv.run_loop(CFG), 0)
            files = list((Path(d) / "data").glob("inv_????????.csv"))
            rows = [r for f in sorted(files) for r in csv.DictReader(f.read_text(encoding="utf-8-sig").splitlines())]
        return rows, [r.getMessage() for r in logs.records], sleeps

    def test_rows_and_transitions(self):
        s = FakeSerial(reply(STOPPED), reply(RUNNING), *[b""] * 6, reply(RUNNING), KeyboardInterrupt())
        rows, logs, _ = self.run_loop(s)
        self.assertEqual([r["status"] for r in rows], ["OK", "OK", "FAIL", "FAIL", "OK"])
        self.assertEqual((rows[1]["freq_hz"], rows[1]["current_a"], rows[1]["retry"]), ("40.00", "0.2", "0"))
        self.assertEqual((rows[2]["freq_hz"], rows[2]["state"], rows[2]["retry"]), ("", "", "2"))
        self.assertEqual(sum("읽기 실패" in m for m in logs), 1)                  # 무응답이 이어져도 한 번만
        self.assertEqual(sum("복구" in m and "응답 복구" in m for m in logs), 1)
        self.assertTrue(s.closed)

    def test_trip_logged(self):
        trip = [0, 0, 0, 3140, 0, 0x0009, 0x0100, 0]
        _, logs, _ = self.run_loop(FakeSerial(reply(STOPPED), reply(trip), reply(trip), reply(STOPPED), KeyboardInterrupt()))
        self.assertEqual([m for m in logs if "인버터 고장" in m], ["인버터 고장: OLT", "인버터 고장: 없음"])

    def test_termios_error_reconnects(self):
        class Unplugged(Exception):
            pass
        with mock.patch.object(inv, "TermiosError", Unplugged):
            rows, _, _ = self.run_loop(FakeSerial(Unplugged("뽑힘")), FakeSerial(reply(STOPPED), KeyboardInterrupt()))
        self.assertEqual([r["status"] for r in rows], ["OK"])

    def test_port_missing_then_unplugged(self):
        """시작할 때 포트가 없거나 도중에 뽑혀도 끝나지 않고 다시 연다."""
        a, b = FakeSerial(reply(STOPPED), serial.SerialException("뽑힘")), FakeSerial(reply(STOPPED), KeyboardInterrupt())
        rows, logs, sleeps = self.run_loop(serial.SerialException("없음"), serial.SerialException("없음"), a, b)
        self.assertEqual([r["status"] for r in rows], ["OK", "OK"])
        self.assertTrue(a.closed and b.closed)
        self.assertEqual(sum("포트를 열 수 없음" in m for m in logs), 1)
        self.assertGreaterEqual(sleeps.count(5.0), 3)


class ReopenTest(unittest.TestCase):
    """무응답이 이어지면 포트를 다시 연다."""
    REFUSED = bytes([1, 0x83, 2]) + inv.crc16(bytes([1, 0x83, 2]))

    def run_loop(self, *ports):
        clock, opened, todo = Clock(), [], list(ports)

        def open_port(cfg):
            opened.append(clock.now)
            p = todo.pop(0)
            if isinstance(p, Exception):
                raise p
            return p

        with tempfile.TemporaryDirectory() as d, mock.patch.object(inv, "BASE_DIR", Path(d)), \
                mock.patch.object(inv, "open_port", open_port), mock.patch.object(inv, "time", clock), \
                self.assertLogs("inverter", "INFO") as logs:
            self.assertEqual(inv.run_loop(CFG), 0)
            files = sorted((Path(d) / "data").glob("inv_????????.csv"))
            rows = [r["status"] for f in files for r in csv.DictReader(f.read_text(encoding="utf-8-sig").splitlines())]
        self.assertEqual(todo, [])
        return rows, [r.getMessage() for r in logs.records], opened

    def test_deaf_port_is_reopened_every_30s(self):
        a, b, c = FakeSerial(reply(STOPPED)), FakeSerial(), FakeSerial(reply(STOPPED), KeyboardInterrupt())
        rows, logs, opened = self.run_loop(a, b, c)
        self.assertEqual((rows[0], rows[-1], set(rows[1:-1])), ("OK", "OK", {"FAIL"}))
        for x, y in zip(opened, opened[1:]):
            self.assertTrue(30 <= y - x <= 33, opened)
        self.assertTrue(a.closed and b.closed and c.closed)
        self.assertEqual(sum("포트를 다시 엽니다" in m for m in logs), 1)
        self.assertIn("인버터 응답 복구 (포트를 2번 다시 연 뒤)", logs)

    def test_short_silence_is_not_reopened(self):
        one = [reply(STOPPED)] + [b""] * 60                   # 한 주기에 3번 시도 → 약 20초
        rows, logs, opened = self.run_loop(FakeSerial(*one, *one, reply(STOPPED), KeyboardInterrupt()))
        self.assertEqual((rows.count("FAIL"), len(opened)), (40, 1))
        self.assertEqual(logs.count("인버터 응답 복구"), 2)

    def test_refusal_is_not_reopened(self):
        rows, _, opened = self.run_loop(FakeSerial(*[self.REFUSED] * 50, KeyboardInterrupt()))
        self.assertEqual((rows, len(opened)), (["FAIL"] * 50, 1))

    def test_close_error_does_not_stop(self):
        class Stuck(FakeSerial):
            def close(self):
                raise OSError(5, "닫기 오류")
        rows, logs, _ = self.run_loop(Stuck(reply(STOPPED)), FakeSerial(reply(STOPPED), KeyboardInterrupt()))
        self.assertEqual(rows[-1], "OK")
        self.assertTrue(any("포트 다시 열기 실패" in m for m in logs))

    def test_reopen_failure_waits_for_port(self):
        rows, logs, _ = self.run_loop(FakeSerial(reply(STOPPED)), serial.SerialException("없음"),
                                      serial.SerialException("없음"), FakeSerial(reply(STOPPED), KeyboardInterrupt()))
        self.assertEqual(rows[-1], "OK")
        self.assertIn("포트 다시 열기 실패: 없음", logs)


if __name__ == "__main__":
    unittest.main()
