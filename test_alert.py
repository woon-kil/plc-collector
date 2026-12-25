"""alert.py 테스트: 문제 판단, 상태가 바뀔 때만 메일, 실패 후 재전송, 1시간 제한, 재시작 알림, 설정 파일."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import alert as a

NOW = datetime(2026, 12, 12, 12, 0, 0)
HEADER = "timestamp,status,mode,MW0,FW0,FW1,FW2,FW3,FW4,FW5"


def csv_line(ts, status="OK", mode="RUN", fw=(0, 0, 0, 0)):
    vals = ["" for _ in range(6)] if status == "FAIL" else ["1", "8257", "40960"] + [str(w) for w in fw]
    return ",".join([ts.isoformat(timespec="milliseconds"), status, "" if status == "FAIL" else mode] + vals) + "\r\n"


class Env(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.data, self.logs, self.usb = root / "data", root / "logs", root / "usb"
        for p in (self.data, self.logs, self.usb):
            p.mkdir()
        self.thermal = root / "temp"
        self.thermal.write_text("45000")
        self.devs = root / "usbdevs"
        self.add_dev("1-1.3", "1a86", "7523")                                 # CH340
        (self.devs / "1-1.3_if0").mkdir()          # 인터페이스 폴더(파이에선 1-1.3:1.0, idVendor 없음)
        self.state, self.cfg = root / "state.json", root / "smtp.json"
        self.cfg.write_text(json.dumps({"from": "a@x", "to": "a@x", "password": "abcd efgh"}), encoding="utf-8")
        if os.name != "nt":
            os.chmod(self.cfg, 0o600)
        self.backup(NOW - timedelta(minutes=55))
        self.write(*(csv_line(NOW - timedelta(seconds=s)) for s in range(300, 0, -1)))
        self.sent = []
        self.remote = {"conn": True, "lastRead": f"{NOW:%H:%M:%S}"}         # plc-remote /api/state (가짜)
        patches = [mock.patch.object(a.os.path, "ismount", side_effect=lambda p: Path(p) == self.usb),
                   mock.patch.object(a, "boot_id", return_value="boot-1"),
                   mock.patch.object(a, "fetch_remote_state", side_effect=lambda: self.remote)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def add_dev(self, name, vid, pid):
        p = self.devs / name
        p.mkdir(parents=True)
        (p / "idVendor").write_text(vid + "\n")
        (p / "idProduct").write_text(pid + "\n")

    def write(self, *lines, day=NOW, header=True):
        p = self.data / f"plc_{day:%Y%m%d}.csv"
        p.write_text(("﻿" + HEADER + "\r\n" if header else "") + "".join(lines), encoding="utf-8")

    def backup(self, ts, word="완료"):
        ok = f"{ts - timedelta(hours=1):%Y-%m-%d %H:%M:%S},123 INFO 백업 완료: 저장 2개\n"
        (self.logs / "backup.log").write_text(ok + f"{ts:%Y-%m-%d %H:%M:%S},123 INFO 백업 {word}: 저장 2개\n", encoding="utf-8")

    def check(self, now=NOW):
        return a.check(now, self.data, self.logs, self.usb, self.thermal, usb_devices=self.devs)

    def run_once(self, now=NOW, sender=None):
        return a.run(now, self.state, self.cfg, sender or (lambda c, s, b: self.sent.append((s, b))),
                     data_dir=self.data, logs_dir=self.logs, usb_dir=self.usb, thermal=self.thermal, usb_devices=self.devs)


class CheckTest(Env):
    def test_all_good(self):
        self.assertEqual(self.check(), {})

    def test_collect_stopped(self):
        self.assertEqual(self.check(NOW + timedelta(minutes=2)), {})
        p = self.check(NOW + timedelta(minutes=4))
        self.assertEqual(list(p), ["collect"])
        self.assertIn("마지막 기록 11:59:59 (4분 1초 전)", p["collect"][1])
        (self.data / f"plc_{NOW:%Y%m%d}.csv").unlink()
        self.assertEqual(self.check()["collect"][1], "수집 멈춤: 오늘 기록 없음")

    def test_just_after_midnight_uses_yesterday(self):
        mid = datetime(2026, 12, 13, 0, 1)
        self.backup(mid - timedelta(minutes=30))
        self.write(*(csv_line(mid - timedelta(seconds=s)) for s in range(70, 60, -1)))  # 어제 23:59:50~59
        self.assertEqual(self.check(mid), {})
        self.assertIn("collect", self.check(datetime(2026, 12, 13, 0, 4)))

    def test_plc_fail_mode_alarms(self):
        self.write(*(csv_line(NOW - timedelta(seconds=s), "FAIL") for s in range(179, 0, -3)))
        self.assertEqual(list(self.check()), ["plc_fail"])
        self.write(csv_line(NOW - timedelta(seconds=5), mode="STOP", fw=(0x0800, 1, 0x0300, 0x0070)))
        p = self.check()
        self.assertEqual(p["plc_mode"], ("STOP", "PLC 운전 상태: STOP"))
        self.assertEqual(p["plc_error"][1], "PLC 에러: 통신모듈 파라미터 이상, 스캔 워치독")
        self.assertEqual(p["plc_warn"][1], "PLC 경고: 고속링크 1, 2 파라미터 이상, P2P 1~3 파라미터 이상")

    def test_last_header_used_and_tail_only(self):
        old = "timestamp,status,MW0\r\n" + "".join(f"{(NOW - timedelta(hours=1)).isoformat()},OK,1\r\n" for _ in range(5000))
        new = HEADER + "\r\n" + csv_line(NOW - timedelta(seconds=2), fw=(0, 0, 0x0100, 0))
        (self.data / f"plc_{NOW:%Y%m%d}.csv").write_text("﻿" + old + new, encoding="utf-8")
        self.assertEqual(list(self.check()), ["plc_warn"])
        with mock.patch.object(a, "TAIL_BYTES", 300):
            self.assertEqual(list(self.check()), ["plc_warn"])

    def test_backup_usb_temp_disk(self):
        self.backup(NOW - timedelta(hours=4))
        self.assertIn("3시간 넘게", self.check()["backup"][1])
        self.backup(NOW - timedelta(minutes=5), "실패")
        self.assertIn("마지막 시도 실패", self.check()["backup"][1])
        (self.logs / "backup.log").unlink()
        self.assertEqual(self.check()["backup"][1], "백업: 성공 기록 없음")
        self.thermal.write_text("81500")
        with mock.patch.object(a.os.path, "ismount", return_value=False), \
                mock.patch.object(a.shutil, "disk_usage", return_value=mock.Mock(used=95, total=100)):
            p = self.check()
        self.assertEqual(sorted(p), ["backup", "disk", "temp", "usb"])
        self.assertEqual(p["temp"][1], "파이 온도 82°C (기준 80°C)")


    def test_adapter_missing_only_when_collect_stopped(self):
        import shutil
        shutil.rmtree(self.devs / "1-1.3")
        self.add_dev("1-1.1", "0403", "6001")                                  # 다른 장치(FTDI)는 세지 않음
        self.assertEqual(a.count_ch340(self.devs), 0)
        self.assertEqual(self.check(), {})                                     # 수집이 되면 알리지 않음
        p = self.check(NOW + timedelta(minutes=4))
        self.assertEqual(list(p), ["collect", "adapter"])
        self.assertIn("파이 재부팅", p["adapter"][1])
        self.add_dev("1-1.3", "1a86", "7523")
        self.assertEqual(a.count_ch340(self.devs), 1)
        self.assertEqual(list(self.check(NOW + timedelta(minutes=4))), ["collect"])   # 변환기 있으면 수집 멈춤만

    def test_adapter_unknown_without_device_dir(self):
        self.assertIsNone(a.count_ch340(self.devs / "none"))
        p = a.check(NOW + timedelta(minutes=4), self.data, self.logs, self.usb, self.thermal, usb_devices=self.devs / "none")
        self.assertEqual(list(p), ["collect"])


class RemoteTest(Env):
    """plc-remote(채널 1) 읽기 실패: 수집기(채널 2)가 정상인데 원격만 5분 넘게 못 읽을 때 알린다."""

    def stale(self, sec):
        self.remote = {"conn": False, "lastRead": f"{NOW - timedelta(seconds=sec):%H:%M:%S}"}

    def test_reading_ok_or_short_failure_is_quiet(self):
        self.assertEqual(self.check(), {})
        self.stale(10)
        self.assertEqual(self.check(), {})
        self.stale(a.REMOTE_STALE_SEC - 5)
        self.assertEqual(self.check(), {})

    def test_long_failure_alerts(self):
        self.stale(600)
        p = self.check()
        self.assertEqual(list(p), ["remote"])
        self.assertEqual(p["remote"][1], "원격 제어 PLC 읽기 실패: 마지막 읽기 11:50:00 (채널 1 배선·변환기 확인. 수집기는 정상)")
        self.remote = {"conn": False, "lastRead": None}                        # 서비스 시작 뒤 한 번도 못 읽음
        self.assertIn("마지막 읽기 없음", self.check()["remote"][1])

    def test_midnight_last_read_is_yesterday(self):
        mid = datetime(2026, 12, 13, 0, 2)
        self.write(*(csv_line(mid - timedelta(seconds=s)) for s in range(60, 0, -1)), day=mid)
        self.remote = {"conn": False, "lastRead": "23:50:00"}                  # 12분 전(어제)
        self.assertIn("remote", self.check(mid))
        self.remote = {"conn": False, "lastRead": "00:01:00"}                  # 1분 전
        self.assertNotIn("remote", self.check(mid))                            # 자정 무렵엔 백업 경고가 따로 있을 수 있음

    def test_service_not_answering(self):
        self.remote = None
        self.assertEqual(self.check()["remote"][1],
                         "원격 제어 응답 없음: plc-remote 서비스가 답하지 않음 (pi_service.sh status로 확인)")

    def test_not_checked_unless_collector_latest_row_ok(self):
        self.stale(600)
        self.write(*(csv_line(NOW - timedelta(seconds=s), "FAIL") for s in range(179, 0, -3)))
        self.assertEqual(list(self.check()), ["plc_fail"])                       # PLC 전원 끔: 원격은 따로 안 알림
        self.write(*(csv_line(NOW - timedelta(seconds=s)) for s in range(300, 20, -1)),
                   *(csv_line(NOW - timedelta(seconds=s), "FAIL") for s in range(20, 0, -1)))
        self.assertEqual(self.check(), {})                                      # 끈 직후(plc_fail 전)도 조용히
        self.write(*(csv_line(NOW - timedelta(seconds=s)) for s in range(300, 30, -1)))
        self.assertEqual(self.check(), {})                                      # 최근 OK가 10초보다 오래됨(수집 끊김 시작)


class RunTest(Env):
    def test_first_run_quiet_then_problem_and_resolve(self):
        self.assertEqual(self.run_once(), "변화 없음")
        self.assertEqual(self.sent, [])
        later = NOW + timedelta(minutes=5)
        self.assertEqual(self.run_once(later), "보냄: [PLC 알림] 수집 멈춤")
        self.assertIn("■ 새 문제\n- 수집 멈춤: 마지막 기록 11:59:59", self.sent[-1][1])
        self.assertEqual(self.run_once(later + timedelta(minutes=5)), "변화 없음")       # 계속되는 문제는 다시 안 보냄
        self.write(*(csv_line(later + timedelta(minutes=10) - timedelta(seconds=s)) for s in range(10, 0, -1)))
        self.assertEqual(self.run_once(later + timedelta(minutes=10)), "보냄: [PLC 알림] 모두 해결")
        self.assertIn("■ 해결됨\n- 수집 멈춤", self.sent[-1][1])
        self.assertEqual(len(self.sent), 2)

    @mock.patch.object(a, "SITE", {"pi_ssh": "pi-test", "dash_url": "http://pi-test:8765"})
    def test_adapter_mail_and_resolve(self):
        import shutil
        self.run_once()
        shutil.rmtree(self.devs / "1-1.3")
        later = NOW + timedelta(minutes=5)
        self.assertEqual(self.run_once(later), "보냄: [PLC 알림] 수집 멈춤 외 1건")
        self.assertIn("- USB 변환기 안 보임", self.sent[-1][1])
        self.assertIn("ssh pi-test sudo reboot", self.sent[-1][1])
        self.assertIn("대시보드: http://pi-test:8765\n상태 확인: ssh pi-test ./plc-collector/pi_service.sh status",
                      self.sent[-1][1])
        self.assertEqual(self.run_once(later + timedelta(minutes=5)), "변화 없음")
        self.add_dev("1-1.3", "1a86", "7523")
        self.write(*(csv_line(later + timedelta(minutes=10) - timedelta(seconds=s)) for s in range(10, 0, -1)))
        self.assertEqual(self.run_once(later + timedelta(minutes=10)), "보냄: [PLC 알림] 모두 해결")
        self.assertIn("- 수집 멈춤\n- USB 변환기", self.sent[-1][1])

    @mock.patch.object(a, "SITE", {})
    def test_mail_without_site_file_tells_to_run_on_pi(self):
        """site.json이 없으면 접속 이름과 주소 없이, 파이에서 실행할 명령만 안내한다."""
        import shutil
        self.run_once()
        shutil.rmtree(self.devs / "1-1.3")
        self.run_once(NOW + timedelta(minutes=5))
        body = self.sent[-1][1]
        self.assertIn("파이 재부팅: 파이에서 sudo reboot", body)
        self.assertIn("상태 확인: 파이에서 ./plc-collector/pi_service.sh status", body)
        self.assertNotIn("대시보드:", body)
        self.assertNotIn("ssh ", body)

    def test_changed_alarm_is_new_and_partial_resolve(self):
        self.run_once()
        self.backup(NOW - timedelta(hours=4))
        self.write(csv_line(NOW - timedelta(seconds=1), fw=(0, 0, 0x0100, 0)))
        self.assertEqual(self.run_once(), "보냄: [PLC 알림] PLC 경고 외 1건")
        self.write(csv_line(NOW - timedelta(seconds=1), fw=(0, 0, 0x0300, 0)))         # 경고 내용이 바뀜
        self.assertEqual(self.run_once(), "보냄: [PLC 알림] PLC 경고")
        self.assertIn("■ 계속되는 문제\n- 백업 실패", self.sent[-1][1])
        self.write(csv_line(NOW - timedelta(seconds=1)))
        self.assertEqual(self.run_once(), "보냄: [PLC 알림] 일부 해결 (남은 문제 1건)")

    def test_send_failure_retries_and_config_errors(self):
        self.run_once()
        later = NOW + timedelta(minutes=5)

        def fail(c, s, b):
            raise OSError("network down")
        self.assertTrue(self.run_once(later, fail).startswith("보내기 실패"))
        self.cfg.unlink()
        self.assertEqual(self.run_once(later), f"보내지 않음: 설정 없음: {self.cfg}")
        self.cfg.write_text('{"from": "a@x"}', encoding="utf-8")
        if os.name != "nt":
            os.chmod(self.cfg, 0o600)
        self.assertIn("from, to, password", self.run_once(later))
        self.cfg.write_text(json.dumps({"from": "a@x", "to": "a@x", "password": "p"}), encoding="utf-8")
        if os.name != "nt":
            os.chmod(self.cfg, 0o644)
            self.assertIn("권한이 넓음", self.run_once(later))
            os.chmod(self.cfg, 0o600)
        self.assertEqual(self.run_once(later), "보냄: [PLC 알림] 수집 멈춤")             # 밀린 문제를 이제 보냄
        self.assertEqual(len(self.sent), 1)

    def test_rate_limit(self):
        self.run_once()
        t = NOW
        for i in range(8):                                   # 매번 바뀌는 경고
            t += timedelta(minutes=1)
            self.write(csv_line(t - timedelta(seconds=1), fw=(0, 0, 1 << (i + 8), 0)))
            r = self.run_once(t)
        self.assertEqual(len(self.sent), 6)
        self.assertIn("1시간 동안 메일을 멈춥니다", self.sent[-1][1])
        self.assertEqual(r, "보류: 1시간에 6통을 넘음")
        t = NOW + timedelta(minutes=62)
        self.write(csv_line(t - timedelta(seconds=1), fw=(0, 0, 1 << 15, 0)))
        self.assertTrue(self.run_once(t).startswith("보냄"))

    def test_reboot_event(self):
        self.run_once()
        with mock.patch.object(a, "boot_id", return_value="boot-2"), \
                mock.patch.object(a, "boot_time", return_value=NOW - timedelta(minutes=2)):
            r = self.run_once(NOW + timedelta(minutes=1))
        self.assertEqual(r, "보냄: [PLC 알림] 파이 재시작")
        self.assertIn("파이 재시작: 12/12 11:58 켜짐 (그 전 마지막 확인 12/12 12:00)", self.sent[-1][1])
        self.assertIn("지금 확인된 문제는 없습니다", self.sent[-1][1])

    def test_broken_state_file(self):
        self.state.write_text("{", encoding="utf-8")
        self.assertEqual(self.run_once(), "변화 없음")
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8"))["notified"], {})


class MailTest(unittest.TestCase):
    def test_send_mail_uses_ssl_and_strips_spaces(self):
        with mock.patch.object(a.smtplib, "SMTP_SSL") as smtp:
            a.send_mail({"from": "a@x", "to": "b@x", "password": "ab cd"}, "제목", "본문")
        args, kw = smtp.call_args
        self.assertEqual((args, kw["timeout"]), (("smtp.gmail.com", 465), 30))
        s = smtp.return_value.__enter__.return_value
        s.login.assert_called_once_with("a@x", "abcd")
        msg = s.send_message.call_args[0][0]
        self.assertEqual((msg["To"], msg["Subject"]), ("b@x", "제목"))


if __name__ == "__main__":
    unittest.main()
