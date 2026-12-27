"""dashboard.py 단위 테스트 (PLC·COM 포트 불필요)."""
import gzip
import http.client
import io
import json
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock
from datetime import datetime, timedelta
from pathlib import Path

import dashboard as d

OLD_LAN_WORD = "집" + " 안"        # 이 파일도 검사하므로 낱말을 붙여 쓰지 않는다
SCANNED_SUFFIXES = {".py", ".html", ".md", ".sh", ".ps1", ".conf", ".service"}
SKIPPED_DIRS = {"docs", ".git", "__pycache__", "data", "logs"}      # docs의 옛 문서는 당시 기록이라 그대로 둔다
SCANNED_JSON = ("site.example.json", "config.json", "inverter.json")   # site.json은 저장소 밖 값이라 보지 않음


def files_with_old_lan_word():
    """저장소에서 옛 문구가 남은 파일 이름."""
    root = Path(__file__).resolve().parent
    candidates = [root / name for name in SCANNED_JSON]
    candidates += [p for p in root.rglob("*") if p.suffix in SCANNED_SUFFIXES
                   and not SKIPPED_DIRS & set(p.relative_to(root).parts)]
    return sorted(p.relative_to(root).as_posix() for p in candidates
                  if p.is_file() and OLD_LAN_WORD in p.read_text(encoding="utf-8", errors="ignore"))

FAKE_PUBLIC_HOST = "dash.example.test"
FAKE_REMOTE_URL = "https://remote.example.test"
FAKE_CMD_PI = "ssh pi-test-lan ./plc-collector/pi_service.sh status"


def setUpModule():
    """HTTPServer.server_bind가 부르는 이름 조회를 건너뛴다. 이 노트북에서 getfqdn('127.0.0.2')는 약 5초 걸리고,
    서버 이름(server_name)은 dashboard가 쓰지 않는다(N-6). 이 모듈이 끝나면 되돌린다."""
    patcher = mock.patch("socket.getfqdn", side_effect=lambda name="": name)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def use_fake_site(test: unittest.TestCase, public_host=FAKE_PUBLIC_HOST, remote_url=FAKE_REMOTE_URL):
    """노트북 site.json 값과 상관없이 같은 결과가 나오게 가짜 값을 넣고, 시험이 끝나면 되돌린다."""
    for name, value in (("PUBLIC_HOST", public_host), ("REMOTE_URL", remote_url), ("CMD_PI", FAKE_CMD_PI)):
        patcher = mock.patch.object(d, name, value)
        patcher.start()
        test.addCleanup(patcher.stop)

T0 = datetime(2026, 12, 25, 9, 0, 0)            # v6(LADDER_V6_SINCE) 뒤
HEADER = "timestamp,status,PW0,PW2,MW0,MW1,MW2,MW3,MW10,CW0,CW1," + ",".join([f"TW{i}" for i in range(10)] + [f"DW{i}" for i in range(100, 104)])
NORMAL, BOOST, EMERGENCY, RECOVERY = 0x400, 0x800, 0x1000, 0x2000      # MW0 비트 10~13
FX, LOW, MID = 0x100, 0x200, 0x400                                      # PW2 팬 출력


def row(sec, mw0=NORMAL, t1=0, t2=0, t3=0, pw2=None, status="OK", base=T0, s=(600, 300, 100), pw0=None, mw1=None):
    """v6 행. pw2를 주지 않으면 상태에 맞는 램프만 켠다(팬 정지). pw0·mw1은 줄 때만 열을 넣는다."""
    if pw2 is None:
        pw2 = 0x20 if mw0 & (EMERGENCY | RECOVERY) else 0x40
    v = dict(PW2=pw2, MW0=mw0, TW1=t1, TW2=t2, TW3=t3, DW100=s[0], DW101=s[1], DW102=s[2], DW103=0)
    v.update({k: x for k, x in (("PW0", pw0), ("MW1", mw1)) if x is not None})
    if status == "FAIL":
        v = dict.fromkeys(v, "")
    return {"timestamp": (base + timedelta(seconds=sec)).isoformat(timespec="milliseconds"),
            "status": status, **{k: str(x) for k, x in v.items()}}


def line(r):
    return ",".join(r.get(c, "0") for c in HEADER.split(",")) + "\r\n"


def feed(*rows):
    t = d.Tracker()
    for r in rows:
        t.feed(r)
    return t


def at(sec):
    return T0 + timedelta(seconds=sec)


class PhaseTest(unittest.TestCase):
    """상태 판정: STOP → 타이머 → MW0 한 비트 (E-2a 플랜 2장)."""

    def test_four_states(self):
        for mw0, timers, phase, red in ((NORMAL, {}, "normal", False), (BOOST, {"t2": 50}, "boost", False),
                                        (EMERGENCY, {}, "emergency", True), (RECOVERY, {"t3": 30}, "recovery", True)):
            with self.subTest(phase=phase):
                s = feed(row(0, mw0=mw0, **timers), row(1, mw0=mw0, **timers)).state(at(1))
                self.assertEqual((s["conn"], s["phase"]), ("ok", phase))
                self.assertEqual(s["phase"] in d.RED_PHASES, red)

    def test_timer_wins_on_transition_rows(self):
        """12/24 실측: 18:12:15 MW0=평상인데 TW2=1, 18:16:32 MW0=비상인데 TW3=1 → 나중에 읽은 타이머가 맞다."""
        self.assertEqual(d.phase_of({"MW0": NORMAL, "TW1": 0, "TW2": 1, "TW3": 0}), "boost")
        self.assertEqual(d.phase_of({"MW0": EMERGENCY, "TW1": 0, "TW2": 0, "TW3": 1}), "recovery")
        self.assertEqual(d.phase_of({"MW0": BOOST, "TW1": 1, "TW2": 0, "TW3": 0}), "normal")

    def test_unknown_bits(self):
        """RUN 직후 첫 행(넷 다 꺼짐)과 두 비트가 함께 켜진 행은 판정하지 않는다."""
        for mw0 in (0, NORMAL | EMERGENCY):
            with self.subTest(mw0=hex(mw0)):
                self.assertIsNone(d.phase_of({"MW0": mw0, "TW1": 0, "TW2": 0, "TW3": 0}))
        t = feed(row(0, mw0=0), row(1, mw0=0))
        self.assertEqual((t.state(at(1))["phase"], [p for *_, p in t.segments]), (None, ["none"]))

    def test_fan_stage(self):
        for pw2, stage in ((0x40, "stop"), (0x40 | FX | LOW, "low"), (0x40 | FX | MID, "mid"), (0x20 | FX, "high"),
                           (0x40 | FX | LOW | MID, "low2")):   # H 단계 래더 v8: 평상 2단은 P6+P7(인버터 3속 St3)
            with self.subTest(stage=stage):
                self.assertEqual(d.fan_stage(pw2), stage)
        self.assertEqual(feed(row(0, pw2=0x40 | FX | LOW)).state(at(0))["fan"], "low")
        self.assertEqual(feed(row(0, pw2=0x40 | FX | LOW | MID)).state(at(0))["fan"], "low2")
        self.assertEqual(d.fan_stage(0x40 | LOW | MID), "stop")             # 운전 신호가 없으면 단자와 상관없이 정지

    def test_rows_before_v6_only_count_collection(self):
        """v6 앞(v5 신호등) 행은 수집 통계에만 넣는다. 12/24 18:03:16.958 행은 RUN이지만 v5 값이었다."""
        v5 = d.LADDER_V6_SINCE - timedelta(seconds=3)
        t = feed(row(0, base=v5, mw0=0x182, t3=38), row(1, base=v5), row(2, base=v5), row(3, base=v5, mw0=EMERGENCY))
        self.assertEqual((t.first_ts, t.prev[0], t.phase, t.emergency), (v5, v5 + timedelta(seconds=3), "emergency", 0))
        self.assertEqual(len(t.comm), 0)          # 시험 행에는 통신 열이 없다
        self.assertEqual(t.gaps, 0)


class RemainingTest(unittest.TestCase):
    def test_by_state(self):
        fan = 0x40 | FX | LOW
        cases = ((dict(mw0=NORMAL, t1=200, pw2=fan), 40.0),          # (600-200)/10
                 (dict(mw0=NORMAL, t1=0), None),                      # 팬이 멈춘 평상: 시간이 흐르지 않음
                 (dict(mw0=BOOST, t2=100, pw2=0x40 | FX | MID), 20.0),
                 (dict(mw0=RECOVERY, t3=40, pw2=0x20 | FX), 6.0),
                 (dict(mw0=EMERGENCY, pw2=0x20 | FX), None))          # 비상: 복구 버튼을 누를 때까지
        for kw, left in cases:
            with self.subTest(kw=kw):
                self.assertEqual(feed(row(0, **kw), row(1, **kw)).state(at(1))["remaining"], left)

    def test_settings(self):
        s = feed(row(0, s=(300, 200, 50))).state(at(0))["settings"]
        self.assertEqual(s, {"normal": 30.0, "boost": 20.0, "recovery": 5.0})
        bad = feed(row(0, s=(600, 0, 100)), row(1, mw0=BOOST, t2=10, s=(600, 0, 100))).state(at(1))
        self.assertEqual((bad["settings"], bad["remaining"]), (None, None))


class StatsTest(unittest.TestCase):
    """12/24 18:12:15(강화 버튼)와 18:09:44(평상 시간이 다 됨) 모양."""
    FAN_N, FAN_B, FAN_E = 0x40 | FX | LOW, 0x40 | FX | MID, 0x20 | FX

    def test_boost_by_timer(self):
        t = feed(row(0, t1=580, pw2=self.FAN_N), row(1, t1=590, pw2=self.FAN_N), row(2, mw0=BOOST, t2=9, pw2=self.FAN_B))
        s = t.state(at(2))
        self.assertEqual((s["phase"], s["mode"], s["stats"]["boost"], s["stats"]["boostButton"], s["presses"]),
                         ("boost", "timer", 1, 0, []))
        self.assertEqual(s["events"], [{"t": d._ms(at(2)), "to": "boost", "by": "timer", "sec": None}])

    def test_boost_by_button(self):
        t = feed(row(0, t1=294, pw2=self.FAN_N), row(1, t1=304, pw2=self.FAN_N), row(2, mw0=NORMAL, t2=1, pw2=self.FAN_N))
        s = t.state(at(2))
        self.assertEqual((s["mode"], s["stats"]["boost"], s["stats"]["boostButton"], s["presses"]),
                         ("button", 1, 1, [d._ms(at(2))]))

    def test_boost_while_fan_stopped_is_button(self):
        t = feed(row(0), row(1, mw0=BOOST, t2=5))
        self.assertEqual(t.state(at(1))["mode"], "button")

    def test_emergency_count_and_duration(self):
        f = self.FAN_E
        t = feed(row(0, t1=100, pw2=self.FAN_N), row(1, mw0=EMERGENCY, pw2=f), row(2, mw0=EMERGENCY, pw2=f),
                 row(3, mw0=EMERGENCY, pw2=f), row(4, mw0=RECOVERY, t3=5, pw2=f), row(5, mw0=RECOVERY, t3=15, pw2=f), row(6, t1=0, pw2=self.FAN_N))
        s = t.state(at(6))
        self.assertEqual((s["stats"]["emergency"], s["stats"]["emergencySec"]), (1, 3.0))
        self.assertEqual([(e["to"], e["sec"]) for e in s["events"]], [("normal", None), ("recovery", None), ("emergency", 3.0)])
        self.assertEqual(t.hour_emergency[9], 1)

    def test_start_after_gap_is_not_counted(self):
        """PLC를 켜면 늘 비상으로 시작한다(E-1 (가)). 끊긴 뒤의 첫 상태는 횟수에 넣지 않는다."""
        t = feed(row(0), row(10, mw0=EMERGENCY), row(11, mw0=EMERGENCY), row(12, mw0=RECOVERY, t3=5))
        s = t.state(at(12))
        self.assertEqual((s["stats"]["emergency"], s["stats"]["emergencySec"], [e["to"] for e in s["events"]]),
                         (0, 0.0, ["recovery"]))

    def test_day_change_resets_stats(self):
        late = datetime(2026, 12, 25, 23, 59, 58)
        t = feed(row(0, base=late), row(1, base=late, mw0=EMERGENCY))
        self.assertEqual(t.state(late + timedelta(seconds=1))["stats"]["emergency"], 1)
        t.feed(row(2, base=late, mw0=EMERGENCY))
        s = t.state(late + timedelta(seconds=2))
        self.assertEqual((s["stats"]["emergency"], s["events"]), (0, []))
        self.assertEqual([x["p"] for x in s["segments"]], ["normal", "emergency"])   # 타임라인은 날을 넘어 이어진다


class PlcStopTest(unittest.TestCase):
    @staticmethod
    def m(mode, sec, **kw):
        return {**row(sec, **kw), "mode": mode}

    def test_stop_and_restart(self):
        m = self.m
        t = feed(m("RUN", 0, mw0=EMERGENCY), *[m("STOP", i, mw0=EMERGENCY, pw2=0) for i in range(1, 4)])
        s = t.state(at(3))
        self.assertEqual((s["plc"], s["phase"], s["remaining"], s["fault"]), ("STOP", "stop", None, False))
        t.feed(m("RUN", 4, mw0=EMERGENCY))
        t.feed(m("RUN", 5, mw0=RECOVERY, t3=5))
        self.assertEqual([p for *_, p in t.segments], ["emergency", "stop", "emergency", "recovery"])
        self.assertEqual(t.emergency, 0)                 # STOP 앞뒤 비상은 새 발령이 아니다

    def test_mode_values(self):
        for mode, phase in (("STOP", "stop"), ("ERROR", "stop"), ("RUN", "normal"), ("", "normal"), (None, "normal")):
            with self.subTest(mode=mode):
                self.assertEqual(feed(self.m(mode, 0), self.m(mode, 1)).state(at(1))["phase"], phase)

    def test_no_response_wins(self):
        t = feed(self.m("STOP", 0, pw2=0), {**row(1, status="FAIL"), "mode": ""})
        s = t.state(at(1))
        self.assertEqual((s["conn"], s["phase"], s["plc"]), ("plc_fail", None, None))


class SwitchTest(unittest.TestCase):
    """G-3a: 3단 전환 스위치 자리(PW0)와 원격으로 걸린 비상 표시(MW1 M00014). 값은 12/25 CSV 실측"""
    REMOTE, LOCAL, OFF = 0x141, 0x160, 0x40

    def test_switch_of(self):  # A1
        for pw0, want in ((self.REMOTE, "remote"), (self.LOCAL, "local"), (self.OFF, "off"),
                          (0x21, "unknown")):           # 원격·현장이 함께 켜짐 = 배선 이상
            with self.subTest(pw0=hex(pw0)):
                self.assertEqual(d.switch_of(pw0), want)

    def test_remote_emergency(self):  # A2
        s = feed(row(0, mw0=EMERGENCY, pw0=self.REMOTE, mw1=0x10),
                 row(1, mw0=EMERGENCY, pw0=self.REMOTE, mw1=0x10)).state(at(1))
        self.assertEqual((s["switch"], s["remoteEmergency"]), ("remote", True))

    def test_field_emergency_and_skewed_row(self):  # A2, A3: 현장 비상, 평상인데 MW1만 어긋난 줄
        s = feed(row(0, mw0=EMERGENCY, pw0=self.LOCAL, mw1=0), row(1, mw0=EMERGENCY, pw0=self.LOCAL, mw1=0)).state(at(1))
        self.assertEqual((s["switch"], s["remoteEmergency"]), ("local", False))
        s = feed(row(0, pw0=self.REMOTE, mw1=0x16), row(1, pw0=self.REMOTE, mw1=0x16)).state(at(1))
        self.assertIs(s["remoteEmergency"], False)

    def test_no_response_is_null(self):  # A4
        t = feed(row(0, pw0=self.OFF, mw1=0x100), row(1, status="FAIL"))
        s = t.state(at(1))
        self.assertEqual((s["switch"], s["remoteEmergency"]), (None, None))

    def test_missing_columns(self):  # A6, A7: PW0·MW1을 못 읽어도 상태는 그대로, 두 값은 null
        with_cols = feed(row(0, t1=10, pw0=self.LOCAL, mw1=6), row(1, t1=20, pw0=self.LOCAL, mw1=6)).state(at(1))
        without = feed(row(0, t1=10), row(1, t1=20)).state(at(1))
        for key in ("phase", "remaining", "fan", "conn"):
            self.assertEqual(with_cols[key], without[key], key)
        self.assertEqual((without["switch"], without["remoteEmergency"]), (None, None))
        blank = feed(row(0, mw0=EMERGENCY), {**row(1, mw0=EMERGENCY, pw0=self.REMOTE), "MW1": ""}).state(at(1))
        self.assertEqual((blank["switch"], blank["remoteEmergency"]), ("remote", None))


class FaultTest(unittest.TestCase):
    def test_lamp_mismatch_needs_three_rows(self):
        rows = [row(i, mw0=EMERGENCY, pw2=0x40) for i in range(4)]     # 비상인데 파란불
        self.assertFalse(feed(*rows[:3]).state(at(2))["fault"])
        self.assertTrue(feed(*rows).state(at(3))["fault"])

    def test_one_row_output_lag_is_not_fault(self):
        """12/24 18:23:42: MW0는 강화인데 PW2는 한 행 늦게 바뀐다."""
        f = 0x40 | FX
        t = feed(row(0, t1=580, pw2=f | LOW), row(1, t1=590, pw2=f | LOW), row(2, mw0=BOOST, t2=1, pw2=f | LOW),
                 row(3, mw0=BOOST, t2=11, pw2=f | MID), row(4, mw0=BOOST, t2=21, pw2=f | MID))
        self.assertFalse(t.state(at(4))["fault"])

    def test_frozen_timer(self):
        f = 0x40 | FX | MID
        rows = [row(0, mw0=BOOST, t2=10, pw2=f)] + [row(i, mw0=BOOST, t2=20, pw2=f) for i in range(1, 5)]
        self.assertFalse(feed(*rows[:4]).state(at(3))["fault"])
        self.assertTrue(feed(*rows).state(at(4))["fault"])

    def test_no_timer_check_in_emergency_or_stopped_normal(self):
        for mw0, pw2 in ((EMERGENCY, 0x20 | FX), (NORMAL, 0x40)):
            with self.subTest(mw0=hex(mw0)):
                self.assertFalse(feed(*[row(i, mw0=mw0, pw2=pw2) for i in range(6)]).state(at(5))["fault"])


class FanCheckTest(unittest.TestCase):
    """PLC 지령과 인버터 단자 대조 (E-2a 플랜 3-1, 리더 W1). PLC는 .96초, 인버터는 .65초에 읽힌다."""
    LOW_RUN = 0x40 | FX | LOW            # 기대 단자 P1+P6 = 33

    def rows(self, secs, pw2, inputs):
        plc = [(T0 + timedelta(seconds=s + 0.96), pw2) for s in secs]
        inv = [(T0 + timedelta(seconds=s + 0.65), inputs) for s in secs]
        return plc, inv

    def test_same(self):
        r = d.fan_check(*self.rows(range(5), self.LOW_RUN, 33))
        self.assertEqual(r, {"ok": True, "same": True, "plc": 33, "inv": 33, "since": None})
        self.assertTrue(d.fan_check(*self.rows(range(5), 0x20 | FX, 1))["ok"])      # 비상: P1만

    def test_one_second_drop_is_ignored(self):
        """12/24 18:13:33: 인버터만 1초 동안 inputs 0."""
        plc, inv = self.rows(range(6), 0x20 | FX, 1)
        inv[3] = (inv[3][0], 0)
        self.assertTrue(d.fan_check(plc, inv)["ok"])
        r = d.fan_check(plc[:4], inv[:4])
        self.assertEqual((r["ok"], r["same"]), (True, False))   # 지금은 다르지만 아직 경고 전

    def test_three_seconds_warns(self):
        plc, inv = self.rows(range(8), 0x40 | FX | MID, 65)
        inv[3:] = [(ts, 1) for ts, _ in inv[3:]]           # P7이 들어오지 않음
        r = d.fan_check(plc[:6], inv[:6])
        self.assertTrue(r["ok"])                              # 3번째 행부터 2초
        r = d.fan_check(plc[:7], inv[:7])
        self.assertEqual((r["ok"], r["plc"], r["inv"], r["since"]), (False, 65, 1, d._ms(inv[3][0])))

    def test_no_pair_breaks_run_and_none(self):
        plc, inv = self.rows(range(8), self.LOW_RUN, 1)
        self.assertFalse(d.fan_check(plc, inv)["ok"])
        cut = [p for p in plc if not (3 <= (p[0] - T0).total_seconds() < 5)]   # PLC 행 2개가 빠짐
        self.assertTrue(d.fan_check(cut, inv)["ok"])          # 짝이 없던 곳에서 연속이 끊겨 2초만 남음
        self.assertIsNone(d.fan_check([], inv))
        far = [(ts + timedelta(seconds=5), v) for ts, v in plc]
        self.assertIsNone(d.fan_check(far[-1:], inv[:2]))    # 1초 넘게 떨어진 행은 짝이 아님

    def test_direction_and_inputs_from_inverter(self):
        self.assertEqual((d.run_direction(2114), d.run_direction(290), d.run_direction(0x5), d.run_direction(1)),
                         ("forward", "forward", "reverse", None))
        m = d.MotorTracker()
        m.feed({"timestamp": at(0).isoformat(), "status": "OK", "current_a": "0.2", "freq_hz": "25.00",
                "state": "2114", "trip": "0", "inputs": "65"})
        m.feed({"timestamp": at(1).isoformat(), "status": "OK", "current_a": "0.2", "freq_hz": "25.00",
                "state": "2114", "trip": "0", "inputs": ""})          # 입력 열이 빈 행은 대조에만 빠진다
        self.assertEqual((list(m.inputs), m.state(at(1))["dir"], m.state(at(1))["freqHz"]),
                         ([(at(0), 65)], "forward", 25.0))


class ReplayTest(unittest.TestCase):
    """12/24 현장 시험(E-1 F3, 18:12:15 강화 버튼, F7) 실제 CSV 행. 값은 MW0, PW2, TW1, TW2, TW3이다."""
    F3 = [("18:07:42.958", 4480, 32, 0, 0, 0)] + [
        (f"18:07:{43 + i}.959", 8576, 32, 0, 0, 3 + 10 * i) for i in range(10)] + [   # 복구 10초 (TW3 3→93)
        ("18:07:53.958", 1408, 64, 0, 0, 0), ("18:07:54.959", 1408, 64, 0, 0, 0)]
    BUTTON = [("18:12:13.959", 1440, 832, 294, 0, 0), ("18:12:14.959", 1440, 832, 304, 0, 0),
              ("18:12:15.958", 1440, 832, 0, 1, 0), ("18:12:16.957", 2464, 1344, 0, 11, 0)]
    F7 = [("18:12:49.960", 1440, 832, 41, 0, 0), ("18:12:50.959", 4512, 288, 0, 0, 0),
          ("18:12:51.959", 4512, 288, 0, 0, 0)]

    @staticmethod
    def play(rows):
        t = d.Tracker()
        for hms, mw0, pw2, t1, t2, t3 in rows:
            t.feed({"timestamp": f"2026-12-24T{hms}", "status": "OK", "mode": "RUN", "PW2": str(pw2), "MW0": str(mw0),
                    "TW1": str(t1), "TW2": str(t2), "TW3": str(t3), "DW100": "600", "DW101": "300", "DW102": "100"})
        return t

    def test_f3_recovery_then_normal(self):
        t = self.play(self.F3)
        self.assertEqual([p for *_, p in t.segments], ["emergency", "recovery", "normal"])
        self.assertEqual(t.segments[1][0].strftime("%H:%M:%S"), "18:07:43")
        self.assertEqual(t.segments[2][0].strftime("%H:%M:%S"), "18:07:53")
        self.assertEqual(t.emergency, 0)                 # 비상의 시작(RUN 직후)은 이 구간 밖

    def test_boost_button_1812(self):
        t = self.play(self.BUTTON)
        self.assertEqual((t.phase, t.mode, t.boost, t.boost_button), ("boost", "button", 1, 1))
        self.assertEqual(t.segments[-1][0].strftime("%H:%M:%S"), "18:12:15")   # MW0는 다음 행에 바뀌었다
        self.assertEqual(t.state(datetime(2026, 12, 24, 18, 12, 17))["fan"], "mid")

    def test_f7_emergency(self):
        t = self.play(self.F7)
        s = t.state(datetime(2026, 12, 24, 18, 12, 52))
        self.assertEqual((s["phase"], s["fan"], s["remaining"], s["stats"]["emergency"]), ("emergency", "high", None, 1))


class TodayGapTest(unittest.TestCase):
    def test_gaps_and_no_response(self):
        t = feed(row(0), row(1), row(9),                         # 8초 간격: 공백 1회, 7초
                 row(10, status="FAIL"), row(12, status="FAIL"),  # 무응답 1 + 2초
                 row(13, status="PARTIAL"),                       # 일부만 읽힌 행도 무응답
                 row(14), row(100, status="FAIL"), row(101))      # 86초: PLC가 아니라 공백
        self.assertEqual(t.state(at(161))["collect"], {"gaps": 2, "gapSec": 92.0, "failSec": 4.0,
                                                       "lastGap": {"at": "09:01", "sec": 85.0, "ago": 61},
                                                       "lastFail": {"at": "09:00", "sec": 4.0, "ago": 148}})
        self.assertEqual(feed(row(0), row(1), row(2)).state(at(2))["collect"],
                         {"gaps": 0, "gapSec": 0.0, "failSec": 0.0, "lastGap": None, "lastFail": None})

    def test_fail_runs(self):
        t = feed(row(0), row(1, status="FAIL"), row(3, status="FAIL"), row(4),   # 첫 구간 3초
                 row(5, status="FAIL"), row(6, status="PARTIAL"))                # 마지막 구간 2초(PARTIAL 포함)
        self.assertEqual(t.state(at(66))["collect"]["lastFail"], {"at": "09:00", "sec": 2.0, "ago": 60})
        self.assertEqual(t.state(at(66))["collect"]["failSec"], 5.0)
        t = feed(row(0), row(1, status="FAIL"), row(40, status="FAIL"), row(41, status="FAIL"))   # 공백 뒤는 새 구간
        self.assertEqual(t.state(at(41))["collect"]["lastFail"]["sec"], 1.0)
        nxt = datetime(2026, 12, 26)
        t.feed(row(0, base=nxt))
        self.assertIsNone(t.state(nxt)["collect"]["lastFail"])                    # 날이 바뀌면 지움

    def test_reset_at_midnight(self):
        late = datetime(2026, 12, 12, 23, 59, 50)
        t = feed(row(0, base=late), row(5, base=late), row(20, base=late), row(21, base=late))
        st = t.state(late + timedelta(seconds=21))
        self.assertEqual(st["collect"], {"gaps": 0, "gapSec": 0.0, "failSec": 0.0, "lastGap": None, "lastFail": None})   # 자정을 넘는 간격은 세지 않음
        self.assertEqual(feed(row(0, base=late), row(5, base=late)).state(late)["collect"]["gaps"], 1)
        self.assertEqual(t.state(late + timedelta(days=1))["collect"]["gaps"], 0)      # 오늘 기록이 없음
        g = feed(row(0, base=late), row(5, base=late))
        self.assertIsNotNone(g.state(late)["collect"]["lastGap"])
        self.assertIsNone(g.state(late + timedelta(days=1))["collect"]["lastGap"])   # 다음 날에는 노랑 아님


class AlarmTest(unittest.TestCase):
    def test_decode(self):
        self.assertEqual(d.decode_alarms((0, 0, 0x0300, 0x0070)),
                         {"errors": [], "warnings": ["고속링크 1, 2 파라미터 이상", "P2P 1~3 파라미터 이상"],
                          "errorBits": 0, "warningBits": 5})
        a = d.decode_alarms((0x0801, 1, 0x0028, 0x1000))
        self.assertEqual(a["errors"], ["CPU 구성 에러", "통신모듈 파라미터 이상", "스캔 워치독"])
        self.assertEqual(a["warnings"], ["운전 이상 정지", "배터리 이상", "고정주기 오류"])
        a = d.decode_alarms((0x0080, 0x0002, 0, 0x2000))             # 표에 없는 비트
        self.assertEqual(a["errors"], ["알 수 없는 에러(F0002 비트 7)", "알 수 없는 에러(F0003 비트 1)"])
        self.assertEqual(a["warnings"], ["알 수 없는 경고(F0005 비트 D)"])
        self.assertEqual(d.decode_alarms((0, 0, 0xFF00, 0x0F)), {"errors": [], "warnings": ["고속링크 1~12 파라미터 이상"],
                                                               "errorBits": 0, "warningBits": 12})
        self.assertIsNone(d.decode_alarms(None))

    def alarm_row(self, sec, words, **kw):
        r = row(sec, **kw)
        r.update({f"FW{i}": str(w) for i, w in zip(range(2, 6), words)})
        return r

    def test_state_and_card(self):
        t = feed(row(0), self.alarm_row(1, (0, 0, 0x0300, 0)))
        st = t.state(at(1))
        self.assertEqual(st["alarms"]["warnings"], ["고속링크 1, 2 파라미터 이상"])
        card = d.build_cards({**st, "plc": "RUN"}, info(), at(1))[0]
        self.assertEqual((card["main"], card["sub"], card["level"]), ("RUN", "경고 2개", "warn"))
        st = feed(self.alarm_row(0, (0x1000, 0, 0x0300, 0))).state(at(0))
        card = d.build_cards({**st, "plc": "STOP"}, info(), at(0))[0]
        self.assertEqual((card["sub"], card["level"]), ("에러 1개 · 경고 2개", "bad"))
        self.assertIsNone(feed(row(0)).state(at(0))["alarms"])                        # 경고 열이 없는 옛 행
        self.assertEqual(feed(self.alarm_row(0, (0, 0, 0, 0))).state(at(0))["alarms"]["warningBits"], 0)
        t = feed(self.alarm_row(0, (0, 0, 0x0300, 0)), row(1, status="FAIL"))
        self.assertIsNone(t.state(at(1))["alarms"])                                    # PLC 무응답
        t = feed(self.alarm_row(0, (0, 0, 0x0300, 0)), self.alarm_row(1, (0, 0, 0, 0)))
        self.assertEqual(t.state(at(1))["alarms"]["warnings"], [])                     # 사라지면 바로 정상

    def test_header_changes_mid_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = d.Tracker()
            f = d.CsvFeed(Path(tmp), t)
            new = HEADER + "," + ",".join(f"FW{i}" for i in range(6))
            r = self.alarm_row(1, (0, 0, 0x0300, 0x0070))
            (Path(tmp) / "plc_20261225.csv").write_text(
                "\ufeff" + HEADER + "\r\n" + line(row(0)) + new + "\r\n"
                + ",".join(r.get(c, "0") for c in new.split(",")) + "\r\n", encoding="utf-8")
            f.refresh(at(1))
            self.assertEqual(t.state(at(1))["alarms"]["warningBits"], 5)


def csv_file(path, *rows):
    path.write_text("\ufeff" + HEADER + "\r\n" + "".join(line(r) for r in rows), encoding="utf-8")


class DaySummaryTest(unittest.TestCase):
    def test_hourly_and_range(self):
        n, e = 0x40 | FX | LOW, 0x20 | FX
        t = feed(row(0, t1=100, pw2=n), row(1, mw0=EMERGENCY, pw2=e), row(2, mw0=EMERGENCY, pw2=e),   # 09시 비상 2초
                 row(3, mw0=RECOVERY, t3=5, pw2=e),
                 row(3600, t1=581, pw2=n), row(3601, t1=591, pw2=n), row(3602, mw0=BOOST, t2=1, pw2=n))   # 10시 강화(시간)
        s = d.day_summary(t, T0.date())
        self.assertEqual((s["day"], s["label"], s["v5"], s["v6From"], s["first"], s["last"]),
                         ("2026-12-25", "12/25", False, None, "09:00", "10:00"))
        self.assertEqual((s["emergency"], s["emergencySec"], s["boost"], s["boostButton"]), (1, 2.0, 1, 0))
        self.assertEqual((s["hourEmergency"][9], s["hourBoost"][10], sum(s["hourEmergency"])), (1, 1, 1))
        self.assertEqual((s["gapText"], s["failText"]), ("1회 · 59분 56초", "없음"))
        empty = d.day_summary(d.Tracker(), T0.date())
        self.assertEqual((empty["emergency"], empty["first"], len(empty["hourBoost"])), (0, None, 24))

    def test_v5_and_mixed_days(self):
        """12/24는 18:03부터 상태를 풀고, 그 앞 날은 v5 신호등 시기로 비운다(E-2a 플랜 3-1, 리더 W2)."""
        t = d.Tracker()
        mixed = d.day_summary(t, d.LADDER_V6_SINCE.date())
        self.assertEqual((mixed["v5"], mixed["v6From"]), (False, "18:03"))
        old = d.day_summary(t, d.LADDER_V6_SINCE.date() - timedelta(days=1))
        self.assertEqual((old["v5"], old["v6From"]), (True, None))

    def test_last_ok_excludes_fail_rows(self):
        """PLC를 끈 뒤에도 수집기는 FAIL 행을 쓰므로, 마지막 정상 시각은 last와 따로 본다."""
        t = feed(row(0), row(1), row(3600, status="FAIL"), row(3601, status="FAIL"))
        s = d.day_summary(t, T0.date())
        self.assertEqual((s["last"], s["lastOk"]), ("10:00", "09:00"))
        self.assertIsNone(d.day_summary(t, T0.date() + timedelta(days=1))["lastOk"])   # 다른 날의 정상 행은 쓰지 않음
        self.assertIsNone(d.day_summary(d.Tracker(), T0.date())["lastOk"])

    def test_boost_just_after_midnight(self):
        nxt = datetime(2026, 12, 26)
        t = feed(row(0, t1=50, base=nxt), row(1, mw0=BOOST, t2=5, base=nxt))
        s = d.day_summary(t, nxt.date())
        self.assertEqual((s["boostButton"], s["hourBoost"][0]), (1, 1))


class HourStateTest(unittest.TestCase):
    def test_seconds_by_state(self):
        stop = {**row(8), "mode": "STOP"}
        t = feed(row(0), row(1),                                      # 파란(평상) 1 + 1 (첫 행은 1초)
                 row(2, mw0=EMERGENCY), row(3, mw0=EMERGENCY),        # 빨간(비상) 1 + 1
                 row(5, status="FAIL"), row(7, status="FAIL"),        # 무응답 2 + 2 (행 간격)
                 stop,                                                # 정지 1
                 row(16), row(17))                                    # 8초 공백은 1초만, 파란 1
        self.assertEqual(t.hour_sec[9], [4.0, 2.0, 5.0])
        self.assertEqual(t.state(at(17))["collect"]["gaps"], 1)        # 기존 공백 계산은 그대로
        t = feed(row(3599), row(3600))                                # 9:59:59 → 10:00:00
        self.assertEqual((t.hour_sec[9][0], t.hour_sec[10][0]), (1.0, 1.0))

    def test_summary(self):
        t = feed(row(0))
        t.hour_sec[9] = [600.0, 2280.0, 360.0]                        # 10분, 38분, 6분 → 나머지 6분
        t.hour_sec[10] = [900.0, 900.0, 0.0]                          # 15분씩 동점 → 파란, 나머지 30분이 가장 김
        t.hour_sec[11] = [1800.0, 1800.0, 0.0]                        # 30분 동점 → 앞쪽(파란)
        s = d.day_summary(t, T0.date())["hourState"]
        self.assertEqual(s[9], {"blue": 10, "red": 38, "down": 6, "none": 6, "main": "red"})
        self.assertEqual((s[10]["main"], s[11]["main"]), ("none", "blue"))
        self.assertEqual(s[0], {"blue": 0, "red": 0, "down": 0, "none": 60, "main": "none"})
        self.assertEqual(len(s), 24)
        other = d.day_summary(t, T0.date() + timedelta(days=1))["hourState"]   # 다른 날 Tracker
        self.assertTrue(all(x["main"] == "none" for x in other))

    def test_today_future_hours(self):
        t = feed(row(0))
        t.hour_sec[10] = [1200.0, 0.0, 0.0]
        s = d.day_summary(t, T0.date(), datetime(2026, 12, 25, 10, 30))["hourState"]
        self.assertEqual(s[10], {"blue": 20, "red": 0, "down": 0, "none": 10, "main": "blue"})   # 30분까지만
        self.assertTrue(all(x is None for x in s[11:]))
        self.assertIsNotNone(s[9])
        t.hour_sec[10] = [2400.0, 0.0, 0.0]                           # 경계 반올림으로 넘쳐도 음수 없음
        self.assertEqual(d.day_summary(t, T0.date(), datetime(2026, 12, 25, 10, 30))["hourState"][10]["none"], 0)


class RawValuesTest(unittest.TestCase):
    def test_values_in_header_order(self):
        r = {"timestamp": "2026-12-12T09:00:01.250", "status": "OK", "mode": "RUN", "PW0": "4", "MW0": "8", "TW1": "125"}
        self.assertEqual(d.raw_values(r), {"ts": "09:00:01.250", "status": "OK", "mode": "RUN",
                                           "values": [["PW0", 4], ["MW0", 8], ["TW1", 125]]})

    def test_unreadable_and_empty(self):
        r = {"timestamp": "2026-12-12T09:00:01.250", "status": "FAIL", "mode": "", "PW0": "", "MW0": "x"}
        self.assertEqual(d.raw_values(r)["values"], [["PW0", None], ["MW0", None]])
        self.assertEqual(d.raw_values(r)["mode"], "")
        self.assertIsNone(d.raw_values(None))
        self.assertIsNone(d.Tracker().state(at(0))["raw"])

    def test_tracker_keeps_last_row(self):
        t = feed(row(0), row(1, status="FAIL"))
        raw = t.state(at(1))["raw"]
        self.assertEqual((raw["status"], raw["ts"]), ("FAIL", "09:00:01.000"))
        self.assertTrue(all(v is None for _, v in raw["values"]))
        t.feed(row(0))                                                # 역행 행은 무시
        self.assertEqual(t.state(at(1))["raw"]["status"], "FAIL")
        t.feed(row(2, mw0=8))
        self.assertIn(["MW0", 8], t.state(at(2))["raw"]["values"])


def crow(sec, ms, retry=0, status="OK", **kw):
    """수집기 2단계 이후 행: 끝에 read_ms, retry 열이 있다."""
    return {**row(sec, status=status, **kw), "read_ms": str(ms), "retry": str(retry)}


class CommTest(unittest.TestCase):
    def test_old_rows_have_no_comm(self):
        self.assertIsNone(feed(row(0), row(1)).state(at(1))["comm"])

    def test_average_excludes_fail_rows(self):
        t = feed(crow(0, 460), crow(1, 470), crow(2, 1469, retry=1),
                 crow(4, 2010, status="FAIL"), crow(6, 2012, status="FAIL"), crow(7, 300, status="PARTIAL"))
        self.assertEqual(t.state(at(7))["comm"],
                         {"rows": 6, "avgMs": 800, "maxMs": 1469, "retry": 1, "fail": 2, "retryToday": 1})

    def test_window_and_day(self):
        t = feed(crow(0, 460, retry=1), crow(1, 470))
        self.assertEqual(t.state(at(1 + d.WINDOW_SEC))["comm"]["rows"], 1)    # 10분 지난 행은 빠짐
        self.assertIsNone(t.state(at(2 + d.WINDOW_SEC))["comm"])
        t = feed(crow(0, 460, retry=2), crow(1, 2010, status="FAIL"))
        c = t.state(at(1))["comm"]
        self.assertEqual((c["retryToday"], c["fail"]), (2, 1))
        only_fail = feed(crow(0, 2010, status="FAIL")).state(at(0))["comm"]
        self.assertEqual((only_fail["avgMs"], only_fail["maxMs"]), (None, None))
        late = datetime(2026, 12, 25, 23, 59, 59)
        t = feed(crow(0, 460, retry=3, base=late), crow(2, 460, base=late))   # 자정을 넘으면 오늘 재시도는 0부터
        self.assertEqual(t.state(late + timedelta(seconds=2))["comm"]["retryToday"], 0)

    def test_raw_values_skip_comm_columns(self):
        names = [k for k, _ in d.raw_values(crow(0, 460))["values"]]
        self.assertNotIn("read_ms", names)
        self.assertNotIn("retry", names)
        self.assertIn("MW0", names)


class DayHistoryTest(unittest.TestCase):
    TODAY = T0.date()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data, self.store = Path(tmp.name) / "data", Path(tmp.name) / "logs" / "day_stats.json"
        self.data.mkdir()
        self.old = self.data / "plc_20261224.csv"
        csv_file(self.old, *(row(s, t1=581 + 10 * s, pw2=0x40 | FX | LOW, base=datetime(2026, 12, 24, 19)) for s in range(2)),
                 row(2, mw0=BOOST, t2=1, pw2=0x40 | FX | MID, base=datetime(2026, 12, 24, 19)))
        csv_file(self.data / "plc_20261225.csv", row(0))                                  # 오늘은 계산하지 않음
        csv_file(self.data / "plc_20261224_전환전.csv", row(0))                            # 보존 파일 제외
        csv_file(self.data / "plc_20261127.csv", row(0))                                  # 14일 밖

    def days(self, h):
        return {x["day"]: x for x in h.get(self.TODAY)}

    def test_compute_store_and_reuse(self):
        h = d.DayHistory(self.data, self.store)
        self.assertEqual(self.days(h), {"2026-12-24": {"day": "2026-12-24", "label": "12/24", "pending": True}})
        self.assertTrue(h.update(self.TODAY))
        self.assertEqual((self.days(h)["2026-12-24"]["boost"], self.days(h)["2026-12-24"]["first"]), (1, "19:00"))
        self.assertEqual(list(self.days(h)), ["2026-12-24"])
        self.assertFalse(h.update(self.TODAY))                                            # 바뀐 것 없음
        again = d.DayHistory(self.data, self.store)                                       # 다시 시작해도 재계산 없음
        with mock.patch.object(d, "load_day", side_effect=AssertionError("재계산")):
            self.assertFalse(again.update(self.TODAY))
        self.assertEqual(self.days(again)["2026-12-24"]["boost"], 1)

    def test_changed_file_broken_store_and_version(self):
        h = d.DayHistory(self.data, self.store)
        h.update(self.TODAY)
        with open(self.old, "a", encoding="utf-8") as f:
            f.write(line(row(3600, base=datetime(2026, 12, 24, 19))))
        self.assertTrue(h.update(self.TODAY))
        self.assertEqual(self.days(h)["2026-12-24"]["last"], "20:00")
        for text in ("{", "[]", '{"version": 0, "days": {}}'):
            self.store.write_text(text, encoding="utf-8")
            self.assertTrue(d.DayHistory(self.data, self.store).update(self.TODAY), text)
        self.assertFalse(list(self.store.parent.glob("*.tmp")))

    def test_old_days_dropped(self):
        h = d.DayHistory(self.data, self.store)
        h.update(self.TODAY)
        self.assertNotIn("2026-11-27", self.days(h))                                      # 14일 밖은 계산하지 않음
        later = datetime(2027, 1, 8).date()                                             # 12/24가 14일 밖
        self.assertEqual(h.get(later), [])
        h.update(later)
        self.assertNotIn("20261224", self.store.read_text(encoding="utf-8"))


class BackupLogTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.logs = Path(tmp.name)

    def write(self, name, *lines):
        (self.logs / name).write_text("".join(l + "\n" for l in lines), encoding="utf-8")

    def test_last_success_and_failure(self):
        self.assertEqual(d.read_backup_log(self.logs), (None, False))
        self.write("backup.log.1", "2026-12-12 03:05:01,895 INFO 백업 완료: 저장 2개, 경고 0개, 실패 0개 (/mnt/x)")
        self.assertEqual(d.read_backup_log(self.logs), (datetime(2026, 12, 12, 3, 5, 1), False))
        self.write("backup.log",
                   "2026-12-12 04:05:01,000 INFO 백업 완료: 저장 2개, 경고 1개, 실패 0개 (/mnt/x)",
                   "2026-12-12 04:05:30,000 INFO 검사 통과: 파일 5개, 문제 0개",
                   "2026-12-12 05:05:01,000 ERROR 백업 실패 plc_20261212.csv: 쓰기 오류",
                   "2026-12-12 05:05:02,000 INFO 백업 일부 실패: 저장 1개, 경고 0개, 실패 1개 (/mnt/x)",
                   "2026-12-12 05:06:00,000 WARNING 다른 백업이 실행 중이라 건너뜀")
        self.assertEqual(d.read_backup_log(self.logs), (datetime(2026, 12, 12, 4, 5, 1), True))
        with open(self.logs / "backup.log", "a", encoding="utf-8") as f:
            f.write("2026-12-12 06:05:01,000 ERROR 백업 실패: USB 메모리가 연결되지 않음: /mnt/plc-backup\n"
                    "2026-12-12 07:05:01,000 INFO 백업 완료: 저장 2개, 경고 0개, 실패 0개 (/mnt/x)\n")
        self.assertEqual(d.read_backup_log(self.logs), (datetime(2026, 12, 12, 7, 5, 1), False))

    def test_reads_only_the_end(self):
        old = "2026-12-12 01:00:00,000 INFO 백업 완료: 저장 1개\n"
        (self.logs / "backup.log").write_text(old + "가" * 40000 + "\n", encoding="utf-8")   # 64KB 밖
        self.assertEqual(d.read_backup_log(self.logs), (None, False))


def info(**kw):
    s = {"onPi": True, "backup": datetime(2026, 12, 12, 8, 5), "backupFailed": False, "usb": True, "temp": 40.0, "disk": 11.0}
    s.update(kw)
    return s


class CardTest(unittest.TestCase):
    NOW = datetime(2026, 12, 12, 9, 0)

    def cards(self, conn="ok", plc="RUN", collect=None, **kw):
        st = {"conn": conn, "plc": plc, "collect": collect or {"gaps": 0, "gapSec": 0.0, "failSec": 0.0}}
        return {c["name"]: c for c in d.build_cards(st, info(**kw), self.NOW)}

    def level(self, name, **kw):
        return self.cards(**kw)[name]["level"]

    def test_all_good(self):
        c = self.cards()
        self.assertEqual([x["level"] for x in c.values()], ["good"] * 4)
        self.assertEqual([x["main"] for x in c.values()], ["RUN", "정상", "08:05", "40°C"])
        self.assertEqual([x["sub"] for x in c.values()],
                         ["오늘 무응답 없음", "오늘 공백 없음", "USB 메모리 연결됨", "저장 공간 11%"])

    def test_plc(self):
        self.assertEqual(self.level("PLC", plc="STOP"), "warn")
        self.assertEqual(self.level("PLC", plc="ERROR"), "bad")
        c = self.cards(conn="plc_fail", plc=None, collect={"gaps": 0, "gapSec": 0.0, "failSec": 75.0})
        self.assertEqual((c["PLC"]["main"], c["PLC"]["level"], c["PLC"]["sub"]), ("무응답", "bad", "오늘 무응답 1분 15초"))
        self.assertEqual(c["수집"]["level"], "good")                 # 수집기는 FAIL 행을 계속 기록 중
        c = self.cards(conn="stopped", plc=None)
        self.assertEqual((c["PLC"]["level"], c["수집"]["main"], c["수집"]["level"]), ("none", "중단", "bad"))
        self.assertEqual(self.cards(conn="nodata", plc=None)["수집"]["main"], "데이터 없음")

    def test_public_off_is_gray(self):
        """방문자: 장비가 꺼져 있으면 PLC·수집 칸을 회색(none)으로. 운영자와 정상 상태는 그대로."""
        def lv(conn, public):
            st = {"conn": conn, "plc": "RUN" if conn == "ok" else None,
                  "collect": {"gaps": 0, "gapSec": 0.0, "failSec": 0.0}}
            return [c["level"] for c in d.build_cards(st, info(), self.NOW, public=public)][:2]
        for conn in ("plc_fail", "stopped", "nodata"):
            self.assertEqual(lv(conn, True), ["none", "none"], conn)
            self.assertIn("bad", lv(conn, False), conn)
        self.assertEqual(lv("ok", True), ["good", "good"])

    def test_plc_recent_fail(self):
        def plc(ago, fail=600.0, **kw):
            lf = None if ago is None else {"at": "08:10", "sec": 18343.0, "ago": ago}
            col = {"gaps": 0, "gapSec": 0.0, "failSec": fail, "lastFail": lf}
            return self.cards(collect=col, **kw)["PLC"]
        for ago in (0, d.RECENT_SEC):                   # 다시 켠 지 1시간 안(경계 포함)
            c = plc(ago)
            self.assertEqual((c["level"], c["sub"]), ("warn", "08:10 복구 · 5시간 5분 무응답"))
        c = plc(d.RECENT_SEC + 1)                       # 1시간 넘음
        self.assertEqual((c["main"], c["level"], c["sub"]), ("RUN", "good", "최근 1시간 무응답 없음"))
        self.assertEqual(plc(0, plc="STOP")["level"], "warn")
        self.assertEqual(plc(0, plc="ERROR")["level"], "bad")
        c = self.cards(collect={"gaps": 0, "gapSec": 0.0, "failSec": 600.0})["PLC"]   # lastFail 없는 입력
        self.assertEqual((c["level"], c["sub"]), ("good", "최근 1시간 무응답 없음"))
        self.assertEqual(plc(None, fail=0.0)["sub"], "오늘 무응답 없음")

    def test_alarm_text_wins_over_recent_fail(self):
        st = {"conn": "ok", "plc": "RUN", "alarms": {"errorBits": 0, "warningBits": 1},
              "collect": {"gaps": 0, "gapSec": 0.0, "failSec": 60.0, "lastFail": {"at": "08:10", "sec": 60.0, "ago": 0}}}
        c = {x["name"]: x for x in d.build_cards(st, info(), self.NOW)}["PLC"]
        self.assertEqual((c["level"], c["sub"]), ("warn", "경고 1개"))

    def test_collect_gap(self):
        def gap(ago):
            return self.cards(collect={"gaps": 2, "gapSec": 3725.0, "failSec": 0.0,
                                       "lastGap": {"at": "08:10", "sec": 680.0, "ago": ago}})["수집"]
        for ago in (0, 600, d.RECENT_SEC):         # 1시간 안(경계 포함): 마지막 공백을 보여 줌
            c = gap(ago)
            self.assertEqual((c["level"], c["sub"]), ("warn", "08:10 공백 11분 20초"))
        c = gap(d.RECENT_SEC + 1)                  # 지난 공백: 합계만, 초록
        self.assertEqual((c["level"], c["sub"]), ("good", "오늘 공백 2회 · 1시간 2분"))
        c = self.cards(collect={"gaps": 2, "gapSec": 3725.0, "failSec": 0.0})["수집"]   # lastGap 없는 입력
        self.assertEqual((c["level"], c["sub"]), ("good", "오늘 공백 2회 · 1시간 2분"))
        c = self.cards(conn="stopped", plc=None, collect={"gaps": 2, "gapSec": 3725.0, "failSec": 0.0,
                                                         "lastGap": {"at": "08:10", "sec": 680.0, "ago": 0}})["수집"]
        self.assertEqual(c["level"], "bad")            # 중단은 여전히 빨강

    def test_backup(self):
        self.assertEqual(self.level("백업", backup=self.NOW - timedelta(hours=3)), "good")
        c = self.cards(backup=self.NOW - timedelta(hours=3, seconds=1))["백업"]
        self.assertEqual((c["level"], c["sub"]), ("bad", "3시간 넘게 성공 없음"))
        c = self.cards(usb=False)["백업"]
        self.assertEqual((c["level"], c["sub"]), ("bad", "USB 메모리 없음"))
        c = self.cards(backupFailed=True)["백업"]
        self.assertEqual((c["level"], c["sub"]), ("warn", "마지막 시도 실패"))
        c = self.cards(backup=None)["백업"]
        self.assertEqual((c["main"], c["level"]), ("기록 없음", "bad"))
        self.assertEqual(self.cards(backup=datetime(2026, 12, 11, 23, 5))["백업"]["main"], "12/11 23:05")
        c = self.cards(onPi=False, usb=None, backup=self.NOW - timedelta(hours=6))["백업"]   # 노트북은 6시간마다
        self.assertEqual((c["level"], c["sub"]), ("good", "OneDrive"))

    def test_device(self):
        for temp, level in ((69.9, "good"), (70.0, "warn"), (80.0, "bad")):
            self.assertEqual(self.level("파이", temp=temp), level, temp)
        for disk, level in ((79.9, "good"), (80.0, "warn"), (90.0, "bad")):
            self.assertEqual(self.level("파이", disk=disk), level, disk)
        c = self.cards(temp=81.0, disk=85.0)["파이"]
        self.assertEqual((c["main"], c["sub"], c["level"]), ("81°C 높음", "저장 공간 85% 부족", "bad"))
        c = self.cards(onPi=False, temp=None, disk=None)["노트북"]
        self.assertEqual((c["main"], c["sub"], c["level"]), ("-", "저장 공간 -", "none"))


class SystemStatusTest(unittest.TestCase):
    def test_reads_and_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp = Path(tmp) / "temp"
            temp.write_text("41234\n")
            s = d.SystemStatus(Path(tmp), Path(tmp), on_pi=True)
            with mock.patch.object(d, "THERMAL", temp), mock.patch.object(d.os.path, "ismount", return_value=False), \
                    mock.patch.object(d, "read_backup_log", return_value=(None, False)) as r, \
                    mock.patch.object(d.time, "monotonic", side_effect=[0, 5, d.STATUS_CACHE_SEC]):
                a = s.get()
                self.assertIs(s.get(), a)                     # 10초 안에는 다시 읽지 않음
                s.get()
            self.assertEqual(r.call_count, 2)
            self.assertEqual((a["temp"], a["usb"], a["onPi"]), (41.2, False, True))
            self.assertTrue(0 < a["disk"] < 100)
            pc = d.SystemStatus(Path(tmp) / "없음", Path(tmp), on_pi=False).get()
            self.assertEqual((pc["temp"], pc["usb"], pc["disk"]), (None, None, None))


class FeedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.t = d.Tracker()
        self.f = d.CsvFeed(self.dir, self.t)

    def put(self, day, text, mode="ab"):
        with open(self.dir / f"plc_{day}.csv", mode) as f:
            f.write(text.encode())

    def test_incremental_partial_line_and_rollover(self):
        self.f.refresh(at(0))                             # 파일 없음
        full = line(row(1, t1=20))
        self.put("20261225", "﻿" + HEADER + "\r\n" + line(row(0, t1=10)) + full[:25])
        self.f.refresh(at(1))
        self.assertEqual(self.t.prev[1]["TW1"], 10)
        self.put("20261225", full[25:])
        self.f.refresh(at(1))
        self.assertEqual(self.t.prev[1]["TW1"], 20)
        late = datetime(2026, 12, 25, 23, 59, 59)
        self.put("20261225", line(row(0, t1=30, base=late)))   # 자정 직전에 남은 줄
        nxt = datetime(2026, 12, 26)
        self.put("20261226", "﻿" + HEADER + "\r\n" + line(row(0, t1=40, base=nxt)))
        self.f.refresh(nxt)
        self.assertEqual(self.t.prev[1]["TW1"], 40)
        self.assertEqual(self.t.segments[0][0], late)

    def test_recreated_file(self):
        self.put("20261225", HEADER + "\r\n" + line(row(0, t1=10)) + line(row(1, t1=20)))
        self.f.refresh(at(1))
        self.put("20261225", HEADER + "\r\n" + line(row(5, t1=60)), "wb")
        self.f.refresh(at(5))
        self.assertEqual(self.t.prev[1]["TW1"], 60)


INV_HEADER = "timestamp,status,current_a,freq_hz,volt_v,dc_v,power_kw,state,trip,inputs,read_ms,retry"
LVT = 0x8000                 # 저전압 트립 비트. 인버터 전원을 끌 때 잠깐 나온다


def inv_row(sec, hz=40.0, amp=0.2, state=0x842, trip=0, status="OK", base=T0):
    ts = (base + timedelta(seconds=sec)).isoformat(timespec="milliseconds")
    if status == "FAIL":
        return {"timestamp": ts, "status": "FAIL", "current_a": "", "freq_hz": "", "state": "", "trip": ""}
    return {"timestamp": ts, "status": "OK", "current_a": f"{amp:.1f}", "freq_hz": f"{hz:.2f}",
            "state": str(state), "trip": str(trip)}


def motor(*rows):
    m = d.MotorTracker()
    for r in rows:
        m.feed(r)
    return m


class MotorTest(unittest.TestCase):
    def test_running_values(self):
        st = motor(inv_row(0), inv_row(1)).state(at(1.5))
        self.assertEqual((st["conn"], st["freqHz"], st["currentA"], st["state"], st["trip"], st["level"]),
                         ("ok", 40.0, 0.2, "정방향 운전", None, "good"))
        self.assertEqual(st["valueAt"], d._ms(at(1)))

    def test_off_cases(self):
        self.assertEqual(d.MotorTracker().state(at(0))["conn"], "off")                     # 행 없음
        self.assertEqual(motor(inv_row(0), inv_row(1, status="FAIL")).state(at(1.5))["conn"], "off")
        self.assertEqual(motor(inv_row(0)).state(at(d.STALE_SEC + 1))["conn"], "off")    # 변환기 없음·수집 멈춤
        st = motor(inv_row(0), inv_row(1, status="FAIL")).state(at(1.5))
        self.assertEqual((st["freqHz"], st["level"]), (None, "none"))
        self.assertEqual(st["valueAt"], d._ms(at(0)))                                    # 마지막 값 시각은 남김

    def test_trip_levels(self):
        self.assertEqual(motor(inv_row(0, state=9, trip=LVT)).state(at(0.5))["level"], "warn")
        st = motor(inv_row(0, state=9, trip=1)).state(at(0.5))
        self.assertEqual((st["level"], st["state"], st["trip"]), ("bad", "고장", "OCT"))

    def test_points_only_on_change_and_breaks(self):
        rows = [inv_row(s) for s in range(5)] + [inv_row(5, hz=0, state=1), inv_row(6, status="FAIL"),
                                                 inv_row(7, hz=0, state=1), inv_row(20, hz=0, state=1)]
        pts = motor(*rows).state(at(20.5))["points"]
        self.assertEqual(pts, [[d._ms(at(0)), 40.0], [d._ms(at(5)), 0.0], [d._ms(at(6)), None],
                               [d._ms(at(7)), 0.0], [d._ms(at(7)), None], [d._ms(at(20)), 0.0]])

    def test_old_points_dropped(self):
        m = motor(inv_row(0, hz=0, state=1), inv_row(100), inv_row(200, hz=0, state=1))
        pts = m.state(at(800))["points"]
        self.assertEqual(pts[0][0], d._ms(at(800 - d.WINDOW_SEC)))
        self.assertEqual([p[1] for p in pts[:2]], [0.0, None])        # 200초의 0Hz만 창 앞으로 당겨 남음

    def test_long_steady_run_fills_window(self):
        m = motor(*[inv_row(s) for s in range(0, 721)])                # 12분 동안 40Hz
        pts = m.state(at(720.5))["points"]
        self.assertEqual(pts, [[d._ms(at(720.5 - d.WINDOW_SEC)), 40.0]])

    def test_last_change_long_ago_stays_open_while_ok(self):
        m = motor(inv_row(0, hz=0, state=1), *[inv_row(s) for s in range(1, 302)])    # 바뀐 지 5분
        st = m.state(at(301.5))
        self.assertEqual((st["conn"], st["points"][-1]), ("ok", [d._ms(at(1)), 40.0]))   # 화면이 now까지 잇는다

    def test_off_closes_line(self):
        st = motor(inv_row(0), inv_row(1)).state(at(30))                  # 행이 끊김(변환기 없음)
        self.assertEqual((st["conn"], st["points"][-1]), ("off", [d._ms(at(1)), None]))

    def test_off_longer_than_window_has_no_points(self):
        st = motor(inv_row(0, hz=0, state=1), inv_row(1, hz=0, state=1)).state(at(900))   # 꺼진 지 15분
        self.assertEqual((st["conn"], st["points"], st["valueAt"]), ("off", [], d._ms(at(1))))

    def test_bad_number_row_is_skipped(self):
        st = motor(inv_row(0), {**inv_row(1), "freq_hz": "x"}).state(at(1.5))
        self.assertEqual((st["conn"], st["freqHz"]), ("ok", 40.0))


class MotorFeedTest(unittest.TestCase):
    def test_reads_only_inverter_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            day = Path(tmp)
            (day / "plc_20261225.csv").write_text(HEADER + "\n" + line(row(0)), encoding="utf-8")
            text = INV_HEADER + "\n" + ",".join(inv_row(0).get(c, "0") for c in INV_HEADER.split(",")) + "\n"
            (day / "inv_20261225.csv").write_text("\ufeff" + text, encoding="utf-8")
            m = d.MotorTracker()
            d.CsvFeed(day, m, prefix="inv").refresh(at(0.5))
            self.assertEqual(m.state(at(0.5))["freqHz"], 40.0)

    def test_dashboard_state_has_motor_for_all_viewers(self):
        with tempfile.TemporaryDirectory() as tmp:
            dash = d.Dashboard(Path(tmp))
            for viewer in ("public", "operator"):
                self.assertEqual(dash.state(viewer)["motor"]["conn"], "off")

    def test_page_draws_frequency_to_now_only_when_ok(self):
        body = (Path(d.__file__).parent / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("function freqPath(", body)
        self.assertIn('m.conn === "ok"', body)
        self.assertIn('id="motor"', body)
        self.assertIn("인버터 전원 꺼짐 또는 감시 안 됨", body)


TEST_CLIPS = (   # T0(2026-12-25 09:00:00)부터 1초 간격 행 0~4초 중 1~3초만 구간에 든다
    {"label": "시험 구간 A", "day": "20261225", "start": "09:00:01", "end": "09:00:03", "ladder": "v8"},
    {"label": "시험 구간 B", "day": "20261225", "start": "09:00:00", "end": "09:00:04", "ladder": "v6"},
)


def write_clip_csv(folder: Path):
    """PLC 행 0~4초(3초에 비상), 인버터 행 0~4초(3초부터 40Hz → 그 전 15Hz)."""
    plc_rows = [row(s, pw2=0x40 | FX | LOW) for s in range(3)] + [row(s, EMERGENCY, pw2=0x20 | FX) for s in (3, 4)]
    (folder / "plc_20261225.csv").write_text(HEADER + "\n" + "".join(line(r) for r in plc_rows), encoding="utf-8")
    inv = [inv_row(s, hz=15.0 if s < 3 else 40.0) for s in range(5)]
    text = INV_HEADER + "\n" + "".join(",".join(r.get(c, "0") for c in INV_HEADER.split(",")) + "\n" for r in inv)
    (folder / "inv_20261225.csv").write_text("\ufeff" + text, encoding="utf-8")


class ReplayClipTest(unittest.TestCase):
    """N-2 장비 꺼짐 때 기록 재생: 고정 구간을 실시간과 같은 계산으로 다시 만든다."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        write_clip_csv(self.dir)

    def test_frames_only_inside_clip(self):
        frames = d.replay_frames(self.dir, TEST_CLIPS[0])
        self.assertEqual([f["now"] for f in frames], [d._ms(at(s)) for s in (1, 2, 3)])
        self.assertEqual([(f["phase"], f["fan"]) for f in frames], [("normal", "low"), ("normal", "low"), ("emergency", "high")])
        self.assertEqual([f["motor"]["freqHz"] for f in frames], [15.0, 15.0, 40.0])
        json.dumps(frames)                                   # default 없이 JSON이 된다
        self.assertNotIn("cmd", frames[0])                   # 운영자용 명령은 넣지 않는다

    def test_cache_builds_once_and_gzips(self):
        calls = []
        cache = d.ReplayCache(self.dir, TEST_CLIPS, build=lambda folder, clip: calls.append(clip) or d.replay_frames(folder, clip))
        first, second = cache.get(0), cache.get(0)
        self.assertIs(first, second)
        self.assertEqual(len(calls), 1)
        body = json.loads(gzip.decompress(first))
        self.assertEqual((body["label"], body["ladder"], len(body["frames"])), ("시험 구간 A", "v8", 3))
        self.assertIsNone(cache.get(2))                      # 목록 끝 다음
        self.assertIsNone(cache.get(-1))

    def test_concurrent_first_requests_build_each_clip_once(self):
        calls, gate = [], threading.Event()

        def slow_build(folder, clip):
            calls.append(clip["label"])
            gate.wait(2)                                     # 다른 스레드가 모두 기다리게 붙잡는다
            return d.replay_frames(folder, clip)

        cache = d.ReplayCache(self.dir, TEST_CLIPS, build=slow_build)
        threads = [threading.Thread(target=cache.get, args=(n % 2,)) for n in range(8)]
        for t in threads:
            t.start()
        time.sleep(0.2)
        gate.set()
        for t in threads:
            t.join(5)
        self.assertEqual(sorted(calls), ["시험 구간 A", "시험 구간 B"])

    def test_missing_files_not_listed(self):
        cache = d.ReplayCache(self.dir, TEST_CLIPS + ({**TEST_CLIPS[0], "day": "20261201"},))
        self.assertEqual([c["clip"] for c in cache.available()], [0, 1])
        self.assertIsNone(cache.get(2))                      # 파일 없음
        (self.dir / "inv_20261225.csv").unlink()
        self.assertEqual(cache.available(), [])              # 두 파일이 다 있어야 한다

    def test_state_lists_replays(self):
        with mock.patch.object(d, "REPLAY_CLIPS", TEST_CLIPS), mock.patch.object(d.ReplayCache.__init__, "__defaults__",
                                                                                 (TEST_CLIPS, d.replay_frames)):
            st = d.Dashboard(self.dir).state("public")
        self.assertEqual(st["replays"], [{"clip": 0, "label": "시험 구간 A", "ladder": "v8"},
                                         {"clip": 1, "label": "시험 구간 B", "ladder": "v6"}])

    def test_real_clips_are_fixed_and_numbered_from_zero(self):
        self.assertEqual([c["day"] for c in d.REPLAY_CLIPS], ["20261226", "20261224"])
        for c in d.REPLAY_CLIPS:
            self.assertRegex(c["start"] + c["end"], r"^(\d\d:\d\d:\d\d){2}$")
            self.assertLess(c["start"], c["end"])


class ReplayHttpTest(unittest.TestCase):
    def setUp(self):
        use_fake_site(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        write_clip_csv(Path(tmp.name))
        patcher = mock.patch.object(d.ReplayCache.__init__, "__defaults__", (TEST_CLIPS, d.replay_frames))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.dir = Path(tmp.name)

    def serve(self, access=None):
        srv = d.make_server(0, self.dir, access, host="127.0.0.1")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.host, self.port = srv.server_address

    def get(self, path, method="GET", **headers):
        c = http.client.HTTPConnection(self.host, self.port, timeout=5)
        self.addCleanup(c.close)
        c.request(method, path, headers={"Host": f"{self.host}:{self.port}", **headers})
        r = c.getresponse()
        return r.status, r.read(), r.headers

    def test_gzip_and_plain(self):
        self.serve()
        code, body, h = self.get("/api/replay?clip=0", **{"Accept-Encoding": "gzip"})
        self.assertEqual((code, h["Content-Encoding"], h["Vary"]), (200, "gzip", "Accept-Encoding"))
        self.assertEqual(len(json.loads(gzip.decompress(body))["frames"]), 3)
        code, body, h = self.get("/api/replay?clip=1")
        self.assertEqual((code, h["Content-Encoding"]), (200, None))
        self.assertEqual(len(json.loads(body)["frames"]), 5)

    def test_bad_clip_is_404(self):
        self.serve()
        for q in ("?clip=2", "?clip=-1", "?clip=0x1", "?clip=", "?clip=1;x", "", "?clip=000", "?clip=%30%0A",
                  "?clip=+1", "?clip=%201", "?other=0"):
            self.assertEqual(self.get("/api/replay" + q)[0], 404, q)
        self.assertEqual(self.get("/api/replay?clip=0", method="POST")[0], 404)    # 쓰기 경로 없음

    def test_pin_mode_needs_cookie(self):
        access = d.PhoneAccess(self.dir / "logs" / "phone_access.json")
        self.serve(access)
        self.assertEqual(self.get("/api/replay?clip=0")[0], 401)
        self.assertEqual(self.get("/api/replay?clip=0", Cookie=f"{access.COOKIE}={access.token}")[0], 200)

    def test_page_replay_texts(self):
        body = (Path(d.__file__).parent / "dashboard.html").read_text(encoding="utf-8")
        for text in ("기록 재생 · ", "지금 장비 상태가 아님", "이 기록 구간 통계", "장비가 켜져 실시간으로 돌아왔습니다",
                     "이 시각에는 PLC 응답이 없었습니다(기록)", "운전 허가 스위치: ", "const REPLAY_FAST = 10;"):
            self.assertIn(text, body)
        # 재생 버튼은 장비가 꺼져 있을 때만(서버 끊김 제외), 장비가 켜지면 재생을 끝낸다
        self.assertIn('box.hidden = !!replay || !OFF.includes(s.conn) || s.conn === "server" || !list.length;', body)
        self.assertIn('if (replay && !OFF.includes(live.conn)) endReplay(', body)
        self.assertIn('$("status").hidden = !!replay;', body)


class HttpTest(unittest.TestCase):
    def setUp(self):
        use_fake_site(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.srv = d.make_server(0, Path(tmp.name))
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)

    def get(self, path, method="GET", host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(c.close)
        c.request(method, path, headers={"Host": host or f"127.0.0.1:{self.port}"})
        r = c.getresponse()
        return r.status, r.read()

    def test_routes(self):
        self.assertEqual(self.get("/")[0], 200)
        code, body = self.get("/api/state")
        st = json.loads(body)
        self.assertEqual((code, st["conn"]), (200, "nodata"))
        self.assertEqual([c["name"] for c in st["cards"]][:3], ["PLC", "수집", "백업"])
        self.assertEqual(st["cards"][2]["main"], "기록 없음")
        code, body = self.get("/api/history")
        h = json.loads(body)
        self.assertEqual((code, h["days"][0]["today"], h["days"][0]["emergency"]), (200, True, 0))
        self.assertEqual(self.get("/../config.json")[0], 404)
        self.assertEqual(self.get("/api/state", host="evil.example")[0], 403)
        self.assertEqual(self.get("/login", method="POST")[0], 404)   # 휴대폰 접속이 꺼진 상태
        self.assertEqual(self.srv.server_address[0], "127.0.0.1")

    def test_port_conflict(self):
        with self.assertRaises(OSError):
            d.make_server(self.port, Path("."))

    def test_restart_right_after_request(self):
        self.get("/api/state")                # 방금 끝난 연결이 남아 있어도
        self.srv.shutdown()
        self.srv.server_close()
        d.make_server(self.port, Path(".")).server_close()     # 같은 포트로 바로 다시 열림

    def test_server_bind_skips_name_lookup(self):
        """N-6: 127.0.0.2 서버를 여는 데 이름 조회(약 5초)를 기다리지 않는다(setUpModule)."""
        with tempfile.TemporaryDirectory() as tmp:
            started = time.monotonic()
            d.make_server(0, Path(tmp), host="127.0.0.2").server_close()
            self.assertLess(time.monotonic() - started, 1.0)


class PhoneTest(unittest.TestCase):
    """127.0.0.2 서버에 127.0.0.2에서 접속하면 내부 휴대폰과 같은 경로를 지난다.
    보내는 쪽 주소를 정하지 않으면 Windows는 127.0.0.1에서 보낸다(터널과 같은 상대방 주소)."""

    def setUp(self):
        use_fake_site(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "logs" / "phone_access.json"
        self.access = d.PhoneAccess(self.file)
        self.bad = "000000" if self.access.pin != "000000" else "111111"

    def serve(self, ip):
        srv = d.make_server(0, self.file.parent, self.access, host=ip)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.ip, self.port = srv.server_address

    def req(self, path, method="GET", body=None, src=None, **headers):
        """src: 보내는 쪽 주소(상대방 주소). 헤더 이름의 _는 -로 바꾼다(Cf_Connecting_IP)."""
        c = http.client.HTTPConnection(self.ip, self.port, timeout=5, source_address=src and (src, 0))
        self.addCleanup(c.close)
        headers = {k.replace("_", "-"): v for k, v in headers.items()}
        c.request(method, path, body, {"Host": f"{self.ip}:{self.port}", **headers})
        r = c.getresponse()
        return r.status, r.read().decode(), r.headers

    def test_pin_required_then_cookie_works(self):
        self.serve("127.0.0.2")
        code, body, _ = self.req("/")
        self.assertEqual(code, 200)
        self.assertIn("PIN 6자리", body)
        self.assertEqual(self.req("/api/state")[0], 401)
        self.assertEqual(self.req("/api/history")[0], 401)
        self.assertEqual(self.req("/api/state", Cookie="plc_dash=wrong")[0], 401)
        self.assertEqual(self.req("/login", "POST", f"pin={self.bad}")[0], 401)
        code, _, h = self.req("/login", "POST", f"pin={self.access.pin}")
        self.assertEqual((code, h["Location"]), (303, "/"))
        self.assertIn("HttpOnly; SameSite=Strict", h["Set-Cookie"])
        self.assertNotIn(self.access.pin, h["Location"])
        cookie = h["Set-Cookie"].split(";")[0]
        self.assertEqual(self.req("/api/state", Cookie=cookie)[0], 200)
        self.assertNotIn("PIN 6자리", self.req("/", Cookie=cookie)[1])

    def test_lock_after_failures(self):
        self.serve("127.0.0.2")
        codes = [self.req("/login", "POST", f"pin={self.bad}")[0] for _ in range(5)]
        self.assertEqual(codes, [401] * 4 + [429])
        self.assertEqual(self.req("/login", "POST", f"pin={self.access.pin}")[0], 429)   # 맞아도 잠김
        for rec in self.access._clients.values():
            rec[1] = 0.0                      # 1분이 지난 것처럼
        self.assertEqual(self.req("/login", "POST", f"pin={self.access.pin}")[0], 303)
        self.assertEqual(len(self.access._clients), 0)     # 성공하면 기록을 지움

    def test_bad_requests(self):
        self.serve("127.0.0.2")
        for host in ("evil.example", f"localhost:{self.port}", f"127.0.0.1:{self.port}"):
            self.assertEqual(self.req("/", Host=host)[0], 403)
        self.assertEqual(self.req("/login", "POST", f"pin={self.access.pin}", Origin="http://evil.example")[0], 403)
        self.assertEqual(self.req("/login", "POST", "x" * 101)[0], 400)
        self.assertEqual(self.req("/login", "POST", "pin=%ED%95%9C")[0], 401)
        self.assertEqual(self.req("/logs/phone_access.json")[0], 404)

    def login(self, pin=None, **kw):
        return self.req("/login", "POST", f"pin={pin or self.access.pin}", **kw)

    def test_this_pc_also_needs_pin(self):
        """① 터널(cloudflared)도 127.0.0.1에서 오므로 이 PC라고 PIN을 생략하지 않는다."""
        self.serve("127.0.0.1")
        for host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}", d.PUBLIC_HOST):
            self.assertEqual(self.req("/api/state", Host=host)[0], 401)
            self.assertEqual(self.req("/api/history", Host=host)[0], 401)
            self.assertIn("PIN 6자리", self.req("/", Host=host)[1])

    def test_tunnel_login(self):
        """② 공개 주소 + https Origin으로 로그인, ④ 터널 쿠키에는 Secure."""
        self.serve("127.0.0.1")
        code, _, h = self.login(Host=d.PUBLIC_HOST, Origin=f"https://{d.PUBLIC_HOST}", Cf_Connecting_IP="203.0.113.5")
        self.assertEqual(code, 303)
        self.assertTrue(h["Set-Cookie"].endswith("; Secure"))
        cookie = h["Set-Cookie"].split(";")[0]
        self.assertEqual(self.req("/api/state", Host=d.PUBLIC_HOST, Cookie=cookie)[0], 200)
        self.assertEqual(self.login(Host=d.PUBLIC_HOST, Origin=f"http://{d.PUBLIC_HOST}")[0], 303)
        for origin in ("https://evil.example", f"https://{d.PUBLIC_HOST}:8443", f"https://{d.PUBLIC_HOST}.evil.example"):
            self.assertEqual(self.login(Host=d.PUBLIC_HOST, Origin=origin)[0], 403)

    def test_home_login_has_no_secure(self):
        """③ 내부 http 로그인 쿠키에는 Secure가 없다(붙이면 http에서 저장되지 않음)."""
        self.serve("127.0.0.2")
        code, _, h = self.login(src="127.0.0.2")
        self.assertEqual(code, 303)
        self.assertNotIn("Secure", h["Set-Cookie"])
        self.assertEqual(self.login(src="127.0.0.2", Origin=f"https://{d.PUBLIC_HOST}")[0], 403)
        # 내부 접속자가 Host만 공개 주소로 바꿔도 터널로 보지 않는다
        self.assertNotIn("Secure", self.login(src="127.0.0.2", Host=d.PUBLIC_HOST)[2]["Set-Cookie"])

    def test_lock_is_per_client(self):
        """⑤ 터널 너머 A가 잠겨도 B는 로그인할 수 있다."""
        self.serve("127.0.0.1")
        a = {"Host": d.PUBLIC_HOST, "Cf_Connecting_IP": "203.0.113.5"}
        codes = [self.login(self.bad, **a)[0] for _ in range(5)]
        self.assertEqual(codes, [401] * 4 + [429])
        self.assertEqual(self.login(**a)[0], 429)
        self.assertEqual(self.login(Host=d.PUBLIC_HOST, Cf_Connecting_IP="2001:db8::7")[0], 303)
        # IPv6는 /64로 묶여 주소를 바꿔도 같은 접속자
        v6 = [self.login(self.bad, Host=d.PUBLIC_HOST, Cf_Connecting_IP=f"2001:db8:0:1::{i}")[0] for i in range(1, 7)]
        self.assertEqual(v6, [401] * 4 + [429, 429])
        self.assertIn("2001:db8:0:1::/64", self.access._clients)
        # 헤더가 없거나 이상한 값이면 127.0.0.1 하나로 묶인다(A와는 따로)
        self.assertEqual(self.login(self.bad, Host=d.PUBLIC_HOST, Cf_Connecting_IP="evil")[0], 401)
        self.assertIn("127.0.0.1", self.access._clients)

    def test_home_cannot_fake_client(self):
        """⑥ 내부 접속자는 Cf-Connecting-IP를 바꿔 가며 보내도 자기 주소로 잠긴다."""
        self.serve("127.0.0.2")
        codes = [self.login(self.bad, src="127.0.0.2", Cf_Connecting_IP=f"198.51.100.{i}")[0] for i in range(5)]
        self.assertEqual(codes, [401] * 4 + [429])
        self.assertEqual(self.login(src="127.0.0.2", Cf_Connecting_IP="198.51.100.99")[0], 429)
        self.assertEqual(list(self.access._clients), ["127.0.0.2"])

    def test_rejected_post_still_gets_response(self):
        """거절할 때도 본문을 읽고 닫아야 상대가 응답을 받는다. 읽지 않고 닫으면 늦게 온 본문에
        OS가 RST로 답해, 상대가 응답을 읽기 전에 연결이 끊긴다(이슈보고서 261222-2139)."""
        self.serve("127.0.0.2")
        good = f"{self.ip}:{self.port}"
        cases = [("/login", good, "https://evil.example", b"pin=000000", "403"),
                 ("/login", "evil.example", None, b"pin=000000", "403"),
                 ("/other", good, None, b"pin=000000", "404"),
                 ("/login", good, None, b"x" * 101, "400")]
        for path, host, origin, body, expected in cases:
            with self.subTest(path=path, host=host, origin=origin, size=len(body)):
                self.assertEqual(self.post_with_late_body(path, host, origin, body), expected)

    def post_with_late_body(self, path, host, origin, body):
        """머리를 먼저 보내고 본문은 서버가 머리를 읽은 뒤에 보낸다. 받은 상태 코드나 오류 이름을 돌려준다."""
        head = f"POST {path} HTTP/1.1\r\nHost: {host}\r\nContent-Length: {len(body)}\r\n"
        if origin:
            head += f"Origin: {origin}\r\n"
        with socket.create_connection((self.ip, self.port), timeout=5, source_address=("127.0.0.2", 0)) as s:
            try:
                s.sendall((head + "\r\n").encode())
                time.sleep(0.05)
                s.sendall(body)
                time.sleep(0.1)
                reply = s.recv(65536)
            except OSError as e:
                return type(e).__name__
        return reply.split(b" ")[1].decode() if reply else "빈 응답"

    def serve_plain(self, **kw):
        """PIN 없는 서버. kw는 make_server에 그대로 넘긴다(public, host)."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        srv = d.make_server(0, Path(tmp.name), **kw)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.ip, self.port = srv.server_address

    def test_public_host_needs_pin_or_public_mode(self):
        """PIN도 공개 모드도 아닌 서버(이 PC 전용)에 터널이 붙어도 공개 주소는 거부한다."""
        self.serve_plain()
        self.assertEqual(self.ip, "127.0.0.1")
        self.assertEqual(self.req("/api/state", Host=d.PUBLIC_HOST)[0], 403)
        self.assertEqual(self.req("/api/state")[0], 200)

    def test_public_mode_open_without_pin(self):
        """공개 모드: 공개 주소와 공유기 안 주소 모두 PIN 없이 보이고, 로그인 창구는 없다."""
        self.serve_plain(public=True, host="127.0.0.2")
        for host in (f"127.0.0.2:{self.port}", d.PUBLIC_HOST):
            for path in ("/", "/api/state", "/api/history"):
                code, body, _ = self.req(path, Host=host)
                self.assertEqual(code, 200, (host, path))
                self.assertNotIn("PIN 6자리", body)
        self.assertEqual(self.req("/login", "POST", "pin=123456", Host=d.PUBLIC_HOST,
                                  Content_Type="application/x-www-form-urlencoded")[0], 404)
        for host in ("evil.example", f"{d.PUBLIC_HOST}.evil.example", f"{d.PUBLIC_HOST}:8443"):
            self.assertEqual(self.req("/api/state", Host=host)[0], 403, host)

    def test_tabs_and_remote_frame(self):
        """통합 페이지: 기본 탭은 소개, 원격 제어 iframe은 처음엔 src 없음, CSP는 plc-remote만 iframe 허용."""
        self.serve_plain(public=True, host="127.0.0.2")
        code, body, h = self.req("/", Host=d.PUBLIC_HOST)
        self.assertEqual(code, 200)
        csp = h["Content-Security-Policy"]
        self.assertIn(f"frame-src {d.REMOTE_URL} https://www.youtube-nocookie.com;", csp)
        self.assertIn("frame-ancestors 'none'", csp)          # 이 화면을 남이 끼워 넣는 것은 계속 막음
        self.assertIn('id="tab-collector" aria-controls="tabCollector" aria-selected="false" tabindex="-1"', body)
        self.assertIn('id="tab-remote" aria-controls="tabRemote" aria-selected="false"', body)
        self.assertIn('id="tabRemote" class="panel" role="tabpanel" aria-labelledby="tab-remote" hidden', body)
        frame = body[body.index('<iframe id="remoteFrame"'):]
        frame = frame[:frame.index(">")]
        self.assertNotIn(" src=", frame)                     # 처음 열 때만 불러온다
        self.assertIn(f'data-src="{d.REMOTE_URL}/"', frame)

    def test_empty_public_host_rejects_empty_host_header(self):
        """site.json에 public_host가 없으면 Host가 빈 요청이 공개 주소로 통과하지 않는다. 내부 주소는 그대로 열린다."""
        use_fake_site(self, public_host="")
        self.serve_plain(public=True, host="127.0.0.2")
        for path in ("/", "/api/state"):
            self.assertEqual(self.req(path, Host="")[0], 403, path)
            self.assertEqual(self.req(path)[0], 200, path)

    def test_no_remote_url_hides_remote_tab(self):
        """remote_url이 없으면 iframe을 허용하지 않고, 원격 제어 탭을 숨기고, 자리표시 글자를 남기지 않는다."""
        use_fake_site(self, remote_url="")
        self.serve_plain(public=True, host="127.0.0.2")
        code, body, h = self.req("/", Host=FAKE_PUBLIC_HOST)
        self.assertEqual(code, 200)
        self.assertIn("; frame-src https://www.youtube-nocookie.com;", h["Content-Security-Policy"])   # 빈 칸·None 없이
        self.assertIn('id="tab-remote" aria-controls="tabRemote" aria-selected="false" tabindex="-1" hidden>', body)
        self.assertNotIn("__REMOTE", body)

    def test_remote_url_in_page(self):
        """remote_url이 있으면 탭이 보이고, iframe 주소와 새 창 링크에 같은 값이 들어간다."""
        self.serve_plain(public=True, host="127.0.0.2")
        body = self.req("/", Host=FAKE_PUBLIC_HOST)[1]
        self.assertIn('id="tab-remote" aria-controls="tabRemote" aria-selected="false" tabindex="-1">', body)
        self.assertIn(f'href="{FAKE_REMOTE_URL}/"', body)
        self.assertNotIn("__REMOTE", body)

    def test_viewer_and_cmd(self):
        """공개 주소나 Cloudflare 헤더가 있으면 방문자(복구 명령 없음), 내부 주소는 운영자(명령 있음)."""
        self.serve_plain(public=True, host="127.0.0.2")
        cases = [({"Host": d.PUBLIC_HOST}, "public"), ({"Cf_Ray": "abc"}, "public"),
                 ({"Cf_Connecting_IP": "203.0.113.5"}, "public"), ({}, "operator")]
        for headers, want in cases:
            code, body, _ = self.req("/api/state", **headers)
            st = json.loads(body)
            self.assertEqual((code, st["viewer"]), (200, want), headers)
            self.assertEqual("cmd" in st, want == "operator", headers)

    def test_operator_cmd_by_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            dash = d.Dashboard(Path(tmp))
            dash.system.on_pi = True
            self.assertEqual(dash.state()["cmd"], d.CMD_PI)
            dash.system.on_pi = False
            self.assertEqual(dash.state()["cmd"], f"cd {d.BASE_DIR}; python collector.py")
            self.assertNotIn("cmd", dash.state("public"))

    def test_public_responses_have_no_private_strings(self):
        """공개 주소 응답 전체에 사용자 경로, SSH 별칭, 드라이브 경로가 없다."""
        self.serve_plain(public=True, host="127.0.0.2")
        for path in ("/", "/api/state", "/api/history"):
            code, body, _ = self.req(path, Host=d.PUBLIC_HOST)
            self.assertEqual(code, 200, path)
            for word in ("pi-test-lan", "C:\\", "C:\\\\", "192.168.", *d.SITE.get("private_words", [])):
                self.assertNotIn(word, body, (path, word))

    def test_v7_live_texts(self):
        """G-3b: 신호 카드의 전환 스위치 줄, 원격으로 걸린 비상, 팬이 멈춘 까닭 두 가지, 원격 탭 안내, 원본 값 설명"""
        html = (Path(d.__file__).parent / "dashboard.html").read_text(encoding="utf-8")
        for s in ('id="switchLine"', "원격으로 걸림", "s.remoteEmergency",
                  "전환 스위치가 끔(OFF)이라 팬이 멈춰 평상 시간이 흐르지 않습니다",
                  "정지 버튼·팬 이상이면 전환 스위치를 끔으로 했다가 되돌리세요",
                  "공개 주소에서는 보기 전용입니다", "P00000 전환 스위치 원격", "M00014 원격으로 걸린 비상",
                  "M0000E 원격 비상 요청", "M0001B 평상 2단 기억"):
            self.assertIn(s, html)
        self.assertNotIn("허가 꺼짐", html)

    def test_about_tab(self):
        """탭 3개(소개 기본·맨 앞, 수집·모니터링, 원격 제어). #collector·#remote·#about으로 바로 열 수 있음(사용자 지시 12/25)."""
        self.serve_plain(public=True, host="127.0.0.2")
        body = self.req("/", Host=d.PUBLIC_HOST)[1]
        self.assertEqual(body.count('role="tab" '), 3)
        self.assertIn('id="tab-about" aria-controls="tabAbout" aria-selected="true">', body)
        self.assertIn('id="tabAbout" class="panel about" role="tabpanel" aria-labelledby="tab-about">', body)
        self.assertIn('id="tabCollector" class="panel" role="tabpanel" aria-labelledby="tab-collector" hidden>', body)
        self.assertLess(body.index('id="tab-about"'), body.index('id="tab-collector"'))   # 버튼 순서
        self.assertLess(body.index('id="tab-collector"'), body.index('id="tab-remote"'))
        self.assertIn('const TABS = [["tab-about", "tabAbout"], ["tab-collector", "tabCollector"], ["tab-remote", "tabRemote"]]', body)   # 화살표 키 순서
        self.assertIn('const HASH_TABS = {"#about": "tab-about", "#collector": "tab-collector", "#remote": "tab-remote"};', body)
        self.assertIn('<div id="conn" role="status" hidden>', body)   # 첫 화면(소개)에서는 연결 표시를 숨김
        self.assertIn("원격 비상·환기 강화·평상 단계 선택은 현장 관리자가 내부 네트워크에서만", body)   # N-7a 원격 탭 아래 글
        self.assertIn('low2: "팬 저속+중속"', body)            # N-7a: 팬 표시는 단자 이름으로(시나리오 표와 같게)
        self.assertNotIn('low2: "팬 평상 2단"', body)
        self.assertIn("<svg class=\"arch\"", body)
        about = body[body.index('id="tabAbout"'):body.index('id="tabCollector"')]
        for word in ("P00025", "래더 (v8, 42렁)", "P00005", "P00028", "P0002A", "M0000C", "T0008", "CH343G", "MQTT",
                     "전원을 켜면 늘 비상으로 시작", "공개 주소에서 늘 보기 전용",
                     "P00000", "M0000E", "M00013", "M00014", "M00018", "전환 스위치", "입력 8 · 출력 5",
                     "출처: PIARC 도로터널 매뉴얼"):          # 터널 지식 문장은 출처와 함께(E-3)
            self.assertIn(word, about)
        for word in ("평상 1단", "평상 2단", "15Hz", "20Hz", "25Hz", "40Hz", "St3", "M0001B", "M0001D",   # H: 래더 v8 평상 단계
                     "다음 평상부터 적용", "버튼이 비활성", "RUN할 때도 비상으로 시작", "P0002A</td><td>중속"):
            self.assertIn(word, about)
        self.assertNotIn("저속과 중속 출력은", about)        # v8부터 평상 2단에서 P6·P7을 함께 켬
        self.assertNotIn("변환기 교체 중", about)          # 12/17부터 인버터 감시가 동작함
        for word in ("v4", "v5", "v6", "v7", "30렁", "31렁", "37렁", "보행자", "적색", "청색",   # 실제 PLC는 v7(12/25 16:25부터)
                     "허가", "로그인 기능이 생길 때까지", "로그인 전까지",           # G-3b: 3단 전환 스위치, G-2 로그인
                     "대피 중에 바꾸면 위험"):          # 원문을 확인하지 못한 주장(E-3 보고서)
            self.assertNotIn(word, about)
        self.assertNotIn("cloudflare", about.lower())      # 공개 방식은 소개하지 않음
        for word in ("OPC UA 출력", "읽기 전용", "서명·암호화", "등록한 클라이언트", "OPC UA(asyncua)"):   # D-3, D-4
            self.assertIn(word, about)
        self.assertNotIn("보안 정책 None", about)          # D-4부터 암호화 접속만 받음
        self.assertNotIn("4840", about)                    # 내부 전용 포트는 공개 화면에 쓰지 않음(MQTT 1884와 같음)
        self.assertNotIn("1884", about)
        rungs = about[about.index("래더 (v8"):]
        for n in range(7, 43):
            self.assertEqual(rungs.count(f"<tr><td>{n}</td>"), 1, n)
        self.assertLess(about.index("<h2>시나리오"), about.index("<h2>구성도"))   # 처음 온 사람은 무엇을 하는지부터
        # 데모 영상: 자동 재생 없이 끼워 넣고, 소개 탭을 처음 열 때만 불러온다. 막힌 곳을 위해 새 탭 링크도 둔다
        self.assertIn('<a href="https://youtu.be/EJ5rLOVUr4I" target="_blank" rel="noopener noreferrer">', about)
        self.assertIn('<a href="https://youtu.be/mq9Il4rZTZk" target="_blank" rel="noopener noreferrer">', about)   # 데모 영상 2(원격 제어)
        self.assertIn('<a href="https://youtu.be/WHED0ZipzGc" target="_blank" rel="noopener noreferrer">', about)   # 데모 영상 3(평상 단계)
        self.assertEqual(about.count("<iframe"), 3)
        self.assertLess(about.index("<h3>영상 1: 현장 동작</h3>"), about.index("<h3>영상 2: 원격 제어</h3>"))
        self.assertLess(about.index("<h3>영상 2: 원격 제어</h3>"), about.index("<h3>영상 3: 평상 1단·2단</h3>"))
        for video_id in ("EJ5rLOVUr4I", "mq9Il4rZTZk", "WHED0ZipzGc"):
            embed = f'data-src="https://www.youtube-nocookie.com/embed/{video_id}"'
            start = about.rindex("<iframe", 0, about.index(embed))
            video = about[start:about.index(">", start)]
            self.assertIn('class="video', video)
            self.assertIn('loading="lazy"', video)
            self.assertNotIn(" src=", video)
            self.assertNotIn("autoplay", video)
        self.assertIn('querySelectorAll("#tabAbout iframe.video[data-src]")', body)   # 영상이 몇 개든 처음 열 때만 불러옴

    def test_visitor_view_when_equipment_off(self):
        """장비가 꺼져도 방문자에게 무엇인지 알리고, 빈 카드 대신 마지막으로 동작한 날을 보인다(화면 다듬기)."""
        self.serve_plain(public=True, host="127.0.0.2")
        body = self.req("/", Host=d.PUBLIC_HOST)[1]
        self.assertIn('$("intro").hidden = !pub;', body)                  # 꺼져도 첫 줄 안내를 숨기지 않음
        for path in ("dashboard.html", "README.md"):                   # 사용자 지시(12/25): "책상 위" 문구는 쓰지 않음
            self.assertNotIn("책상", (Path(__file__).resolve().parent / path).read_text(encoding="utf-8"), path)
        self.assertEqual(files_with_old_lan_word(), [])              # 사용자 지시(12/25): 옛 문구를 "내부"로 바꿈
        self.assertIn("이 화면은 실제 PLC로 만든 터널 진입 신호와 환기팬에 연결돼", body)   # 꺼짐 안내
        self.assertIn("PLC 무응답에는 전원을 끈 시간이 들어 있습니다", body)      # 날짜별 기록 설명
        self.assertIn('id="lastRun"', body)
        self.assertIn("마지막으로 동작한 날", body)
        self.assertIn("그날 마지막 기록", body)
        self.assertIn('id="eventsCard"', body)                              # 오늘 변화가 없으면 꺼짐 때 숨김
        self.assertIn('$("eventsCard").hidden = equipmentOffView && !s.events.length;', body)

    def test_public_mode_listens_on_all(self):
        """실제로 0.0.0.0을 열면 Windows 방화벽 창이 뜰 수 있어, 서버 생성 인자만 본다."""
        with mock.patch.object(d, "Server") as srv:
            d.make_server(0, Path(tempfile.gettempdir()), public=True)
            d.make_server(0, Path(tempfile.gettempdir()))
        self.assertEqual([c.args[0][0] for c in srv.call_args_list], ["0.0.0.0", "127.0.0.1"])

    def test_lan_and_public_together_rejected(self):
        import io
        err = io.TextIOWrapper(io.BytesIO())          # main()이 reconfigure를 부르므로 진짜 텍스트 스트림
        with mock.patch("sys.stderr", err), self.assertRaises(SystemExit) as e:
            d.main(["--lan", "--public"])
        self.assertEqual(e.exception.code, 2)

    def test_client_memory_is_bounded(self):
        with mock.patch.object(d.PhoneAccess, "MAX_CLIENTS", 3):
            for i in range(10):
                self.access.check_pin(self.bad, f"10.0.0.{i}")
            self.assertEqual(list(self.access._clients), ["10.0.0.7", "10.0.0.8", "10.0.0.9"])

    def test_file_is_kept_and_repaired(self):
        self.assertEqual(d.PhoneAccess(self.file).pin, self.access.pin)
        self.file.write_text("[]", encoding="utf-8")
        self.assertRegex(d.PhoneAccess(self.file).pin, r"^\d{6}$")


if __name__ == "__main__":
    unittest.main()


class SiteValueTest(unittest.TestCase):
    """site.json 값을 공개 주소, 원격 제어 주소, 복구 명령으로 바꾸는 규칙."""

    def test_remote_url_only_https_origin(self):
        good = {"https://a.test": "https://a.test", "https://a.test/": "https://a.test",
                "https://a.test:8443": "https://a.test:8443", "": ""}
        for raw, want in good.items():
            self.assertEqual(d.remote_url_from({"remote_url": raw}), want, raw)
        bad = ('https://a.test" onload="x', "javascript:alert(1)", "http://a.test", "https://a.test; script-src *",
               "https://a.test/path", "https://a.test /", "https://<b>.test")
        with mock.patch("sys.stderr", new=io.StringIO()) as err:
            for raw in bad:
                self.assertEqual(d.remote_url_from({"remote_url": raw}), "", raw)
        self.assertNotIn("javascript", err.getvalue())          # 값은 기록에 내지 않는다
        self.assertEqual(d.remote_url_from({}), "")

    def test_public_host_only_domain(self):
        self.assertEqual(d.public_host_from({"public_host": "dash.example.test"}), "dash.example.test")
        self.assertEqual(d.public_host_from({}), "")
        with mock.patch("sys.stderr", new=io.StringIO()):
            for raw in ("dash.example.test:443", "a b", "evil\r\nX: y"):
                self.assertEqual(d.public_host_from({"public_host": raw}), "", raw)

    def test_status_cmd(self):
        self.assertEqual(d.status_cmd_from({"pi_ssh": "pi-test-lan"}),
                         "ssh pi-test-lan ./plc-collector/pi_service.sh status")
        self.assertEqual(d.status_cmd_from({}), "파이에서 ./plc-collector/pi_service.sh status")

    def test_warns_when_public_mode_has_no_public_host(self):
        """--public·--lan인데 public_host가 없으면 시작할 때 알린다. 이 PC 전용 모드는 공개 주소를 안 쓰므로 조용하다."""
        srv = mock.Mock()
        srv.serve_forever.side_effect = KeyboardInterrupt
        for args, warned in ((["--public"], True), (["--lan"], True), ([], False)):
            with mock.patch.object(d, "PUBLIC_HOST", ""), mock.patch.object(d, "make_server", return_value=srv), \
                 mock.patch.object(d, "PhoneAccess"), mock.patch("sys.stderr", new=io.StringIO()) as err, \
                 mock.patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(d.main(args), 0)
            self.assertEqual("public_host" in err.getvalue(), warned, args)
