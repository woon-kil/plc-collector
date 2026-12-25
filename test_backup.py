"""backup.py 단위 테스트 (임시 폴더만 사용. OneDrive와 실제 데이터는 건드리지 않음)."""
import gzip
import logging
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import backup as b
import site_config

HEAD = "timestamp,status\r\n".encode("utf-8-sig")


class BackupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.base, self.dest = Path(tmp.name) / "원본", Path(tmp.name) / "백업"
        (self.base / "data").mkdir(parents=True)
        (self.base / "logs").mkdir()
        (self.base / "logs" / "phone_access.json").write_text('{"pin": "000000"}')
        (self.base / ".gitignore").write_text("data/\nlogs/\n")
        (self.base / "a.py").write_text("print(1)\n")
        for args in (["init", "-q"], ["add", "."],
                     ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "첫 커밋"]):
            b.git(*args, cwd=self.base)
        self.csv = self.base / "data" / "plc_20261211.csv"
        self.csv.write_bytes(HEAD + b"1,OK\r\n")
        self.gz = self.dest / "data" / "plc_20261211.csv.gz"

    def run_backup(self):
        x = b.Backup(self.base, self.dest)
        return x, x.run()

    def check(self):
        return b.Backup(self.base, self.dest).check()

    def kept(self):
        return sorted((self.dest / "data").glob("*_보존_*"))

    def test_first_backup_and_restore(self):
        x, ok = self.run_backup()
        self.assertEqual((ok, x.warnings), (True, 0))
        self.assertEqual(gzip.decompress(self.gz.read_bytes()), self.csv.read_bytes())
        bundle, = (self.dest / "code").iterdir()
        b.git("clone", "-q", bundle, "복원", cwd=self.dest.parent)
        self.assertEqual((self.dest.parent / "복원" / "a.py").read_text(), "print(1)\n")
        self.assertTrue(self.check())
        names = {p.name for p in self.dest.rglob("*") if p.is_file()}
        self.assertEqual(names, {bundle.name, self.gz.name, "manifest.json"})     # PIN 파일과 임시 파일 없음

    def test_append_only_updates(self):
        self.run_backup()
        other = self.base / "data" / "plc_20261210.csv"
        other.write_bytes(HEAD)
        self.run_backup()
        before = (self.dest / "data" / "plc_20261210.csv.gz").stat().st_mtime_ns
        with open(self.csv, "ab") as f:
            f.write(b"2,OK\r\n3,O")                     # 마지막 줄은 쓰는 중
            f.flush()
            x, ok = self.run_backup()                  # 수집기처럼 파일이 열려 있는 상태
        self.assertEqual((ok, x.warnings, self.kept()), (True, 0, []))
        self.assertEqual(gzip.decompress(self.gz.read_bytes()), HEAD + b"1,OK\r\n2,OK\r\n")
        self.assertEqual((self.dest / "data" / "plc_20261210.csv.gz").stat().st_mtime_ns, before)
        with open(self.csv, "ab") as f:
            f.write(b"K\r\n")
        self.run_backup()
        self.assertEqual(gzip.decompress(self.gz.read_bytes()), self.csv.read_bytes())

    def test_damaged_source_keeps_old(self):
        good = self.csv.read_bytes()
        for n, data in enumerate((HEAD, HEAD + b"9,XX\r\n9,XX\r\n", b""), 1):
            with self.subTest(data=data):
                self.csv.write_bytes(good)
                self.run_backup()
                count = len(self.kept())
                self.csv.write_bytes(data)
                x, ok = self.run_backup()
                self.assertEqual((ok, x.warnings, len(self.kept())), (True, 1, count + 1))
                self.assertIn(good, [gzip.decompress(p.read_bytes()) for p in self.kept()])
        self.assertTrue(self.check())

    def test_deleted_source_keeps_backup(self):
        self.run_backup()
        self.csv.unlink()
        self.assertTrue(self.run_backup()[1])
        self.assertTrue(self.gz.exists() and self.check())

    def test_broken_manifest_keeps_old(self):
        self.run_backup()
        for text in ("{", "[]", '{"files": {"data/a": 1}}'):
            with self.subTest(text=text):
                count = len(self.kept())
                (self.dest / "manifest.json").write_text(text)
                x, ok = self.run_backup()
                self.assertTrue(ok)
                self.assertEqual(len(self.kept()), count + 1)

    def test_failure_keeps_old_and_continues(self):
        self.run_backup()
        old = self.gz.read_bytes()
        with open(self.csv, "ab") as f:
            f.write(b"2,OK\r\n")
        with mock.patch.object(b.os, "replace", side_effect=PermissionError("잠김")), mock.patch.object(b.time, "sleep"):
            with self.assertRaises(PermissionError):    # 목록까지 저장하지 못하면 전체 실패
                self.run_backup()
        self.assertEqual(self.gz.read_bytes(), old)
        self.assertFalse(list(self.dest.rglob("*.tmp")))
        with mock.patch.object(b.Backup, "test_bundle", side_effect=b.BackupError("손상")):
            x, ok = self.run_backup()
        self.assertEqual((ok, x.errors), (False, 1))     # 코드가 실패해도 데이터는 저장
        self.assertEqual(gzip.decompress(self.gz.read_bytes()), self.csv.read_bytes())

    def test_check_finds_damage(self):
        self.run_backup()
        bundle, = (self.dest / "code").iterdir()
        for path in (self.gz, bundle):
            data = path.read_bytes()
            for bad in (data[:len(data) // 2], data[:-30] + b"\0" * 30):
                path.write_bytes(bad)
                self.assertFalse(self.check(), path.name)
            path.write_bytes(data)
        self.assertTrue(self.check())
        self.gz.unlink()
        self.assertFalse(self.check())

    def test_bundle_damage_detected(self):
        self.run_backup()
        bundle, = (self.dest / "code").iterdir()
        data = bytearray(bundle.read_bytes())
        data[-40] ^= 0xFF
        bundle.write_bytes(data)
        with self.assertRaises(b.BackupError):
            b.Backup.test_bundle(bundle)

    def test_bundle_retention(self):
        code = self.dest / "code"
        code.mkdir(parents=True)
        for i in range(1, 21):
            (code / f"plc-collector-202601{i:02}.bundle").write_bytes(b"x")
        (code / "내가 둔 파일.bundle").write_bytes(b"x")
        self.run_backup()
        left = sorted(p.name for p in code.iterdir() if b.BUNDLE_RE.fullmatch(p.name))
        self.assertEqual((len(left), left[0]), (14, "plc-collector-20260108.bundle"))
        self.assertTrue((code / "내가 둔 파일.bundle").exists())

    def test_uncommitted_change_warns(self):
        (self.base / "a.py").write_text("print(2)\n")
        x, ok = self.run_backup()
        self.assertEqual((ok, x.warnings), (True, 1))

    @unittest.skipIf(b.WINDOWS, "파이 전용")
    def test_usb_not_mounted(self):
        with mock.patch.object(b, "USB_DIR", self.base):          # 폴더는 있지만 연결되지 않음
            self.assertRaises(b.BackupError, b.default_dest)

    def test_only_one_runs(self):
        with mock.patch.object(b, "BASE_DIR", self.base), mock.patch.object(b, "setup_logging"), \
                open(self.base / "logs" / "backup.lock", "w") as other:
            b.lock_file(other)
            self.assertEqual(b.main(["--check", "--dest", str(self.dest)]), 3)

    @unittest.skipUnless(b.WINDOWS, "Windows 전용")
    def test_no_onedrive(self):
        with mock.patch.dict(os.environ, {"OneDrive": str(self.base / "없음")}):
            self.assertRaises(b.BackupError, b.default_dest)
        with mock.patch.dict(os.environ):
            os.environ.pop("OneDrive", None)
            self.assertRaises(b.BackupError, b.default_dest)


def xgwx(text: str) -> bytes:
    return b"HEAD" * 30 + gzip.compress(f"<P><ProgramData a='1'>{text}</ProgramData></P>".encode(), mtime=0) + b"TAIL"


class PullTest(unittest.TestCase):
    """노트북이 파이의 CSV를 가져온다. ssh 대신 폴더에서 읽는다."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        root = Path(tmp.name)
        self.pi, self.base, self.dest = root / "pi", root / "base", root / "dest"
        self.pi.mkdir()
        self.local = self.base / "data"
        self.local.mkdir(parents=True)
        self.name = "plc_20261212.csv"
        (self.pi / self.name).write_bytes(HEAD + b"1,OK\r\n2,OK\r\n")
        self.commands = []
        for p in (mock.patch.object(b, "ssh", self.ssh),
                  mock.patch.object(b.Backup, "backup_code", return_value=0)):
            p.start()
            self.addCleanup(p.stop)

    def ssh(self, host, cmd):
        self.commands.append(cmd)
        if "stat" in cmd:
            return "".join(f"{p.stat().st_size} {int(p.stat().st_mtime)} {p.name}\n"
                           for p in sorted(self.pi.iterdir())).encode()
        return (self.pi / re.search(r"(?:plc|inv)_\d{8}\.csv", cmd)[0]).read_bytes()

    def run_backup(self):
        x = b.Backup(self.base, self.dest, pi="pi")
        return x, x.run()

    def test_pull_append_and_skip(self):
        src, dst = self.pi / self.name, self.local / self.name
        dst.write_bytes(HEAD + b"1,O")                            # 앞부분만 있는 파일에 이어짐
        x, ok = self.run_backup()
        self.assertEqual((ok, x.warnings, dst.read_bytes()), (True, 0, src.read_bytes()))
        gz = self.dest / "data" / f"{self.name}.gz"
        self.assertEqual(gzip.decompress(gz.read_bytes()), src.read_bytes())
        self.commands.clear()
        self.run_backup()
        self.assertEqual(len(self.commands), 1)                   # 바뀌지 않으면 목록만 조회
        with open(src, "ab") as f:
            f.write(b"3,OK\r\n")
        x, ok = self.run_backup()
        self.assertEqual((ok, x.warnings), (True, 0))
        self.assertEqual(gzip.decompress(gz.read_bytes()), src.read_bytes())
        self.assertEqual([p.name for p in self.local.iterdir()], [self.name])

    def test_different_local_file_is_kept(self):
        mine = HEAD + b"9,OK\r\n"
        (self.local / self.name).write_bytes(mine)
        x, ok = self.run_backup()
        self.assertEqual((ok, x.warnings), (True, 1))
        self.assertEqual((self.local / self.name).read_bytes(), (self.pi / self.name).read_bytes())
        kept, = self.local.glob("plc_20261212_노트북보존_*.csv")
        self.assertEqual(kept.read_bytes(), mine)
        self.assertEqual(len(list((self.dest / "data").glob("*.gz"))), 2)      # 둘 다 백업

    def test_cut_transfer_is_discarded(self):
        mine = HEAD + b"1,OK\r\n"
        (self.local / self.name).write_bytes(mine)
        with mock.patch.object(b, "ssh", lambda h, c: self.ssh(h, c)[:None if "stat" in c else -5]):
            x, ok = self.run_backup()
        self.assertEqual((ok, x.errors, (self.local / self.name).read_bytes()), (False, 1, mine))

    def test_pi_offline_keeps_others(self):
        (self.local / "plc_20261211.csv").write_bytes(HEAD)
        with mock.patch.object(b, "ssh", side_effect=b.BackupError("연결 실패")):
            x, ok = self.run_backup()
        self.assertEqual((ok, x.errors), (False, 1))
        self.assertTrue((self.dest / "data" / "plc_20261211.csv.gz").exists())

    def test_pull_inverter_files(self):
        inv = "inv_20261212.csv"
        (self.pi / inv).write_bytes(HEAD + b"1,OK\r\n")
        x, ok = self.run_backup()
        self.assertEqual((ok, x.warnings), (True, 0))
        self.assertEqual((self.local / inv).read_bytes(), (self.pi / inv).read_bytes())
        gz = self.dest / "data" / f"{inv}.gz"
        self.assertEqual(gzip.decompress(gz.read_bytes()), (self.pi / inv).read_bytes())

    def test_unexpected_names_are_ignored(self):
        (self.pi / "plc_20261212.csv; rm x").write_bytes(b"x")
        (self.pi / "inv_20261212.csv; rm x").write_bytes(b"x")
        (self.pi / "plc_20261212_a.csv").write_bytes(b"x")
        self.assertTrue(self.run_backup()[1])
        self.assertEqual([p.name for p in self.local.iterdir()], [self.name])


class SshTest(unittest.TestCase):
    def test_failure_and_timeout(self):
        done = subprocess.CompletedProcess([], 255, b"", b"Connection timed out")
        with mock.patch.object(b.subprocess, "run", return_value=done):
            with self.assertRaisesRegex(b.BackupError, "Connection timed out"):
                b.ssh("pi", "true")
        done = subprocess.CompletedProcess([], 0, b"ok", b"")
        with mock.patch.object(b.subprocess, "run", return_value=done) as run:
            self.assertEqual(b.ssh("pi", "true"), b"ok")
        self.assertEqual(run.call_args.args[0][-2:], ["pi", "true"])
        self.assertIn("timeout", run.call_args.kwargs)


class LadderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        patch = mock.patch.object(b, "SETTLE_SEC", 0)
        patch.start()
        self.addCleanup(patch.stop)
        root = Path(tmp.name)
        self.src, self.dest = root / "Projects", root / "dest"
        (self.src / "docs").mkdir(parents=True)
        (root / "base" / "data").mkdir(parents=True)
        self.base = root / "base"
        self.v1 = self.src / "신호등_v1.xgwx"
        self.v1.write_bytes(xgwx("1"))
        (self.src / "docs" / "플랜.md").write_bytes("내용".encode())
        for name in ("신호등_v1.xgwx_bkx0", "신호등_v1.state", "docs/그림.png"):
            (self.src / name).write_bytes(b"x")
        (self.src / "~tmp1").mkdir()
        (self.src / "~tmp1" / "a.xgwx").write_bytes(xgwx("t"))

    def run_backup(self):
        x = b.Backup(self.base, self.dest, self.src)
        with mock.patch.object(b.Backup, "backup_code", return_value=0):
            return x, x.run()

    def saved(self):
        d = self.dest / "ladder"
        return {p.relative_to(d).as_posix(): p.read_bytes() for p in d.rglob("*") if p.is_file()}

    def check(self):
        return b.Backup(self.base, self.dest, self.src).check()

    def test_copy_and_skip(self):
        self.assertEqual((self.run_backup()[1], self.saved()),
                         (True, {"신호등_v1.xgwx": xgwx("1"), "docs/플랜.md": "내용".encode()}))
        self.assertTrue(self.check())
        with mock.patch.object(b, "write", wraps=b.write) as w:
            self.run_backup()
        self.assertEqual([c.args[0].name for c in w.call_args_list], ["manifest.json"])
        os.utime(self.v1, (1, 1))                                 # 시각만 바뀐 것은 새 버전이 아님
        self.run_backup()
        self.assertEqual(len(self.saved()), 2)

    def test_change_keeps_versions(self):
        self.run_backup()
        for text in ("22", "333"):
            self.v1.write_bytes(xgwx(text))
            self.assertTrue(self.run_backup()[1])
        (self.src / "docs" / "플랜.md").write_bytes(b"new")
        self.run_backup()
        s = self.saved()
        self.assertEqual((s["신호등_v1.xgwx"], s["docs/플랜.md"]), (xgwx("333"), b"new"))
        kept = [k for k in s if "_보존_" in k]
        self.assertEqual({s[k] for k in kept}, {xgwx("1"), xgwx("22"), "내용".encode()})
        self.assertEqual(sorted(Path(k).suffix for k in kept), [".md", ".xgwx", ".xgwx"])
        self.assertTrue(self.check())

    def test_damaged_or_deleted_source(self):
        self.run_backup()
        good = self.saved()
        (self.src / "a_새파일.xgwx").write_bytes(xgwx("new"))
        bad = bytearray(xgwx("1"))
        bad[150] ^= 0xFF
        for data in (bytes(bad), xgwx("1")[:140], b"", gzip.compress(b"other")):
            with self.subTest(data=data):
                self.v1.write_bytes(data)
                x, ok = self.run_backup()
                self.assertEqual((ok, x.errors), (False, 1))
                self.assertEqual(self.saved(), {**good, "a_새파일.xgwx": xgwx("new")})
        self.v1.unlink()
        self.assertTrue(self.run_backup()[1])
        self.assertIn("신호등_v1.xgwx", self.saved())

    def test_missing_folder_and_broken_manifest(self):
        self.run_backup()
        (self.dest / "manifest.json").write_text("{", encoding="utf-8")
        self.run_backup()                                         # 내용이 같으면 보존본을 만들지 않고 목록만 복구
        self.assertEqual(len(self.saved()), 2)
        self.assertTrue(self.check())
        self.src.rename(self.src.with_name("옮김"))
        (self.base / "data" / "plc_1.csv").write_bytes(b"a\r\n")
        x, ok = self.run_backup()
        self.assertEqual((ok, x.errors, len(self.saved())), (False, 1, 2))
        self.assertTrue((self.dest / "data" / "plc_1.csv.gz").exists())

    def test_check_finds_damage(self):
        self.run_backup()
        p = self.dest / "ladder" / "docs" / "플랜.md"
        p.write_bytes(b"?")
        self.assertFalse(self.check())
        p.unlink()
        self.assertFalse(self.check())

    def test_file_being_saved(self):
        with mock.patch.object(b, "SETTLE_SEC", 10), mock.patch.object(b.time, "sleep") as sleep:
            self.run_backup()
        self.assertTrue(sleep.call_args_list and all(0 < c.args[0] <= 10 for c in sleep.call_args_list))
        self.v1.write_bytes(xgwx("2"))
        real = Path.read_bytes

        def grow(p):
            data = real(p)
            if p == self.v1:
                p.write_bytes(data + b"more")
            return data
        with mock.patch.object(Path, "read_bytes", grow):
            self.assertFalse(self.run_backup()[1])
        self.assertEqual(self.saved()["신호등_v1.xgwx"], xgwx("1"))


class SiteTest(unittest.TestCase):
    """site.json 읽기(site_config)와 노트북 백업이 파이 접속 이름을 쓰는 방식."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.file = self.dir / "site.json"
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    def test_missing_or_broken_file_gives_empty(self):
        self.assertEqual(site_config.load_site(self.file), {})
        for text in ("{깨짐", "[1, 2]", ""):
            self.file.write_text(text, encoding="utf-8")
            self.assertEqual(site_config.load_site(self.file), {}, text)

    def test_keeps_only_non_empty_text_values(self):
        self.file.write_text('{"pi_ssh": "pi-test", "dash_url": "", "lan": 24, "모름": "x", '
                             '"private_words": ["a", 3, ""]}', encoding="utf-8")
        self.assertEqual(site_config.load_site(self.file), {"pi_ssh": "pi-test", "private_words": ["a"]})

    def test_pi_ssh_that_looks_like_an_option_is_dropped(self):
        """ssh가 옵션으로 읽을 값(-o...)이나 공백이 든 값은 버린다."""
        for bad in ("-oProxyCommand=calc", "pi test", "pi;ls", ""):
            self.file.write_text('{"pi_ssh": "%s"}' % bad, encoding="utf-8")
            self.assertEqual(site_config.load_site(self.file), {}, bad)
        for good in ("pi-test-lan", "user@pi.local", "pi_2"):
            self.file.write_text('{"pi_ssh": "%s"}' % good, encoding="utf-8")
            self.assertEqual(site_config.load_site(self.file), {"pi_ssh": good}, good)

    def run_main_on_laptop(self, site, *args):
        with mock.patch.object(b, "WINDOWS", True), mock.patch.object(b, "BASE_DIR", self.dir), \
                mock.patch.object(b, "setup_logging"), mock.patch.object(b, "load_site", return_value=site), \
                mock.patch.object(b, "Backup") as backup:
            (self.dir / "logs").mkdir(exist_ok=True)
            b.main([*args, "--dest", str(self.dir / "백업")])
        return backup

    def test_laptop_uses_pi_ssh_from_site(self):
        backup = self.run_main_on_laptop({"pi_ssh": "pi-test"})
        self.assertEqual(backup.call_args.args[3], "pi-test")
        backup.return_value.warn.assert_not_called()

    def test_laptop_without_pi_ssh_skips_pull_with_warning(self):
        """코드와 래더 백업은 계속하고, 파이 데이터만 건너뛰며 경고 수에 넣는다."""
        backup = self.run_main_on_laptop({})
        self.assertIsNone(backup.call_args.args[3])
        backup.return_value.warn.assert_called_once()
        backup.return_value.run.assert_called_once()

    def test_check_without_pi_ssh_does_not_count_warning(self):
        """--check는 경고 수를 판정에 쓰므로, 가져오지 않는다는 경고를 남기지 않는다."""
        backup = self.run_main_on_laptop({}, "--check")
        backup.return_value.warn.assert_not_called()
        backup.return_value.check.assert_called_once()


if __name__ == "__main__":
    unittest.main()
