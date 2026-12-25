"""코드(git 이력), 수집 데이터, 래더 파일을 백업한다. 원본은 읽기만 한다.

노트북: 파이의 수집 데이터를 data 폴더로 가져온 뒤 OneDrive에 백업한다.
파이: USB 메모리에 백업한다.

사용법:
    python backup.py                 # OneDrive(파이는 USB 메모리)의 plc-collector-backup 에 백업
    python backup.py --check         # 모든 백업 파일이 온전한지 검사
    python backup.py --dest D:/백업  # 다른 위치 사용
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import logging.handlers
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zlib
from datetime import datetime
from pathlib import Path

from site_config import load_site

try:
    import msvcrt
except ImportError:                           # 파이(리눅스)
    msvcrt = None
    import fcntl

WINDOWS = msvcrt is not None
NO_WINDOW = subprocess.CREATE_NO_WINDOW if WINDOWS else 0
BASE_DIR = Path(__file__).resolve().parent
FOLDER = "plc-collector-backup"
USB_DIR = Path("/mnt/plc-backup")             # 파이에 꽂은 USB 메모리
PI_DATA = "plc-collector/data"
PI_LINE = re.compile(r"^(\d+) (\d+) ((?:plc|inv)_\d{8}\.csv)$", re.M)     # 크기, 수정 시각, 파일 이름
# 인버터 파일이 아직 없는 파이에서도 PLC 파일 목록은 받도록, 없는 패턴은 건너뛴다.
# { } 로 묶어야 cd 실패가 끝의 true에 가려지지 않는다.
PI_LIST = (f"cd {PI_DATA} && {{ for f in plc_????????.csv inv_????????.csv; do "
           "[ -e \"$f\" ] && stat -c '%s %Y %n' \"$f\"; done; true; }")
LADDER_DIR = Path(r"C:\XG5000\Projects")      # XG5000 프로젝트 폴더
SETTLE_SEC = 10      # 저장한 지 이만큼 지나지 않은 래더 파일은 기다렸다 읽음
KEEP_BUNDLES = 14
BUNDLE_RE = re.compile(r"plc-collector-\d{8}\.bundle")
log = logging.getLogger("backup")


class BackupError(Exception):
    pass


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def replace(tmp: Path, dst: Path) -> None:
    """임시 파일을 확정한다. OneDrive가 잠깐 잡고 있을 수 있어 몇 번 다시 시도한다."""
    for left in (4, 3, 2, 1, 0):
        try:
            return os.replace(tmp, dst)
        except PermissionError:
            if not left:
                raise
            time.sleep(0.5)


def write(dst: Path, data: bytes) -> None:
    tmp = dst.with_name(dst.name + ".tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if tmp.read_bytes() != data:
            raise BackupError(f"저장한 내용이 다름: {dst.name}")
        replace(tmp, dst)
    finally:
        tmp.unlink(missing_ok=True)


def git(*args, cwd: Path) -> str:
    exe = shutil.which("git") or r"C:\Program Files\Git\cmd\git.exe"
    r = subprocess.run([exe, *map(str, args)], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=300, creationflags=NO_WINDOW)
    if r.returncode:
        raise BackupError(f"git {args[0]} 실패: {r.stderr.strip()[-300:]}")
    return r.stdout.strip()


def ssh(host: str, cmd: str) -> bytes:
    exe = r"C:\Windows\System32\OpenSSH\ssh.exe" if WINDOWS else "ssh"
    r = subprocess.run([exe, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=10", host, cmd],
                       capture_output=True, stdin=subprocess.DEVNULL, timeout=300, creationflags=NO_WINDOW)
    if r.returncode:
        raise BackupError(f"ssh 실패: {r.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    return r.stdout


def check_xgwx(data: bytes) -> None:
    """XG5000 프로젝트 본문(gzip)을 끝까지 풀어 손상 여부를 확인한다."""
    d = zlib.decompressobj(31)
    try:
        ok = b"<ProgramData" in d.decompress(data[data.index(b"\x1f\x8b\x08"):]) and d.eof
    except (ValueError, zlib.error):
        ok = False
    if not ok:
        raise BackupError("래더 파일이 손상됨. 지난 백업을 유지")


class Backup:
    def __init__(self, base: Path, dest: Path, ladder: Path | None = None, pi: str | None = None):
        self.base, self.dest, self.ladder, self.pi = base, dest, ladder, pi
        self.manifest_path = dest / "manifest.json"
        self.warnings = 0
        self.errors = 0
        self.files = {}                       # 백업 파일 상대 경로 → 크기와 해시

    def warn(self, msg, *args):
        self.warnings += 1
        log.warning(msg, *args)

    def load_manifest(self):
        try:
            files = json.loads(self.manifest_path.read_text(encoding="utf-8"))["files"]
            if not all(isinstance(v, dict) and isinstance(v.get("file_sha256"), str) for v in files.values()):
                raise ValueError("형식이 다름")
            self.files = files
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            self.warn("목록 파일을 읽지 못함. 기존 백업은 보존하고 새로 저장: %s", e)

    def save_manifest(self):
        text = json.dumps({"updated": datetime.now().isoformat(timespec="seconds"), "files": self.files},
                          ensure_ascii=False, indent=1, sort_keys=True)
        write(self.manifest_path, text.encode("utf-8"))

    # ------------------------------------------------------------ 실행
    def run(self) -> bool:
        """백업한다. 한 항목이 실패해도 나머지는 계속한다. 모두 성공하면 True."""
        for d in ("code", "data"):
            (self.dest / d).mkdir(parents=True, exist_ok=True)
        self.load_manifest()
        if self.pi:                           # 아래에서 data 폴더를 조회하기 전에 먼저 가져온다
            self.attempt("파이 데이터", self.pull_pi)
        saved = 0
        jobs = [("코드", self.backup_code),
                *((p.name, lambda p=p: self.backup_csv(p)) for p in sorted((self.base / "data").glob("*.csv")))]
        if self.ladder:
            jobs += [("래더 폴더", self.find_ladder),
                     *((p.name, lambda p=p: self.backup_ladder(p))
                       for p in (*sorted(self.ladder.glob("*.xgwx")), *sorted(self.ladder.glob("docs/*.md"))))]
        for name, job in jobs:
            saved += self.attempt(name, job)
        self.save_manifest()
        log.info("백업 %s: 저장 %d개, 경고 %d개, 실패 %d개 (%s)", "일부 실패" if self.errors else "완료",
                 saved, self.warnings, self.errors, self.dest)
        return not self.errors

    def attempt(self, name: str, job) -> int:
        try:
            return job()
        except (OSError, BackupError, subprocess.SubprocessError) as e:
            self.errors += 1
            log.error("백업 실패 %s: %s", name, e)
            return 0

    def pull_pi(self) -> int:
        """파이의 PLC와 인버터 날짜별 CSV 중 바뀐 것을 data 폴더로 가져온다."""
        files = PI_LINE.findall(ssh(self.pi, PI_LIST).decode("utf-8", "replace"))
        count = sum(self.pull_file(name, int(size), int(mtime)) for size, mtime, name in files)
        if count:
            log.info("파이에서 %d개 가져옴", count)
        return count

    def pull_file(self, name: str, size: int, mtime: int) -> int:
        dst = self.base / "data" / name
        if dst.exists() and (dst.stat().st_size, int(dst.stat().st_mtime)) == (size, mtime):
            return 0
        data = ssh(self.pi, f"cat {PI_DATA}/{name}")
        if len(data) < size:
            raise BackupError(f"{name} 전송이 끊김 ({len(data)}/{size}바이트)")
        if dst.exists() and not data.startswith(dst.read_bytes()):
            kept = dst.with_name(f"{dst.stem}_노트북보존_{datetime.now():%y%m%d-%H%M%S}.csv")
            dst.rename(kept)
            self.warn("노트북의 %s이(가) 파이 파일과 이어지지 않아 %s(으)로 보존", name, kept.name)
        write(dst, data)
        os.utime(dst, (mtime, mtime))         # 다음에 바뀌었는지 비교할 시각
        return 1

    def backup_code(self) -> int:
        if git("status", "--porcelain", cwd=self.base):
            self.warn("커밋하지 않은 변경은 백업되지 않음")
        code = self.dest / "code"
        dst = code / f"plc-collector-{datetime.now():%Y%m%d}.bundle"
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
            tmp = Path(t) / "code.bundle"
            git("bundle", "create", tmp, "--all", cwd=self.base)
            self.test_bundle(tmp)
            data = tmp.read_bytes()
        write(dst, data)
        self.files[f"code/{dst.name}"] = {"file_sha256": sha256(data)}
        for old in sorted(p for p in code.iterdir() if BUNDLE_RE.fullmatch(p.name))[:-KEEP_BUNDLES]:
            old.unlink()
            self.files.pop(f"code/{old.name}", None)
        return 1

    @staticmethod
    def test_bundle(path: Path) -> None:
        """실제로 되살려 본다. (git bundle verify는 내용 손상을 찾지 못한다)"""
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as t:
            git("clone", "--quiet", "--bare", path, "r.git", cwd=Path(t))
            git("rev-parse", "HEAD^{commit}", cwd=Path(t) / "r.git")

    def backup_csv(self, src: Path) -> int:
        key = f"data/{src.name}.gz"
        dst = self.dest / key
        old = self.files.get(key)
        st = src.stat()
        mark = [st.st_size, st.st_mtime_ns]
        if old and old.get("source") == mark and dst.exists():
            return 0                          # 지난번 이후 바뀌지 않음
        data = src.read_bytes()
        data = data[:data.rfind(b"\n") + 1]   # 쓰는 중인 마지막 줄은 제외
        if not data and not dst.exists():
            return 0
        if dst.exists() and not (old and len(data) >= old.get("size", len(data) + 1)
                                 and sha256(data[:old["size"]]) == old.get("sha256")):
            self.warn("원본이 지난 백업과 이어지지 않음: %s", src.name)
            self.keep_old(dst, key)           # 뒤에 추가된 것이 아니면 지난 백업을 남겨 둔다
        packed = gzip.compress(data, 6, mtime=0)
        if gzip.decompress(packed) != data:
            raise BackupError("압축 결과가 원본과 다름")
        write(dst, packed)
        self.files[key] = {"size": len(data), "sha256": sha256(data), "file_sha256": sha256(packed), "source": mark}
        return 1

    def find_ladder(self) -> int:
        if not self.ladder.is_dir():
            raise BackupError(f"폴더가 없음: {self.ladder}")
        return 0

    def backup_ladder(self, src: Path) -> int:
        key = "ladder/" + src.relative_to(self.ladder).as_posix()
        dst = self.dest / key
        old = self.files.get(key)
        st = src.stat()
        if old and old.get("source") == [st.st_size, st.st_mtime_ns] and dst.exists():
            return 0
        wait = SETTLE_SEC - (time.time() - st.st_mtime)
        if wait > 0:
            time.sleep(min(wait, SETTLE_SEC))
            st = src.stat()
        mark = [st.st_size, st.st_mtime_ns]
        data = src.read_bytes()
        st = src.stat()
        if mark != [st.st_size, st.st_mtime_ns]:
            raise BackupError("읽는 동안 파일이 바뀜. 다음 백업 때 다시 시도")
        if src.suffix.lower() == ".xgwx":
            check_xgwx(data)
        same = dst.exists() and dst.read_bytes() == data
        if not same:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                self.keep_old(dst, key)
            write(dst, data)
        self.files[key] = {"file_sha256": sha256(data), "source": mark}
        return 0 if same else 1

    def keep_old(self, dst: Path, key: str) -> None:
        ext = ".csv.gz" if dst.name.endswith(".csv.gz") else dst.suffix
        stem = dst.name[:-len(ext)]
        stamp, n = f"{datetime.now():%y%m%d-%H%M%S}", 0
        while (kept := dst.with_name(f"{stem}_보존_{stamp}{f'-{n}' if n else ''}{ext}")).exists():
            n += 1
        digest = sha256(dst.read_bytes())
        replace(dst, kept)
        old = self.files.pop(key, None) or {"file_sha256": digest}
        old.pop("source", None)
        self.files[f"{key.rpartition('/')[0]}/{kept.name}"] = old
        log.info("지난 백업을 %s(으)로 보존", kept.name)

    # ------------------------------------------------------------ 검사
    def check(self) -> bool:
        self.load_manifest()
        bad = self.warnings
        found = {f"{d}/{p.name}" for d in ("code", "data") for p in (self.dest / d).glob("*")
                 if p.suffix in (".gz", ".bundle")}
        found |= {p.relative_to(self.dest).as_posix() for p in (self.dest / "ladder").rglob("*")
                  if p.suffix.lower() in (".xgwx", ".md")}
        for key in sorted(found | set(self.files)):
            try:
                if key not in found:
                    raise BackupError("파일이 없음")
                if key not in self.files:
                    raise BackupError("목록에 없음")
                info, path = self.files[key], self.dest / key
                raw = path.read_bytes()
                if sha256(raw) != info["file_sha256"]:
                    raise BackupError("내용이 바뀜")
                if key.startswith("data/"):
                    data = gzip.decompress(raw)
                    if "sha256" in info and sha256(data) != info["sha256"]:
                        raise BackupError("압축을 푼 내용이 다름")
                elif key.startswith("code/"):
                    self.test_bundle(path)
            except (OSError, EOFError, zlib.error, BackupError, subprocess.SubprocessError) as e:
                bad += 1
                log.error("손상 %s: %s", key, e)
        if not found:
            bad += 1
            log.error("백업 파일이 없음: %s", self.dest)
        log.info("검사 %s: 파일 %d개, 문제 %d개", "실패" if bad else "통과", len(found), bad)
        return not bad


def default_dest() -> Path:
    if not WINDOWS:
        if not os.path.ismount(USB_DIR):      # 연결되지 않은 폴더에 쓰면 SD 카드에 저장된다
            raise BackupError(f"USB 메모리가 연결되지 않음: {USB_DIR}")
        return USB_DIR / FOLDER
    root = os.environ.get("OneDrive")
    if not root or not Path(root).is_dir():
        raise BackupError("OneDrive 폴더를 찾을 수 없음. OneDrive에 로그인되어 있는지 확인")
    return Path(root) / FOLDER


def lock_file(f) -> None:
    """다른 백업이 이미 잠갔으면 OSError."""
    if WINDOWS:
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)


def setup_logging(base: Path) -> None:
    (base / "logs").mkdir(exist_ok=True)
    handlers = [logging.handlers.RotatingFileHandler(base / "logs" / "backup.log", maxBytes=1_000_000,
                                                     backupCount=2, encoding="utf-8")]
    if sys.stdout:                            # pythonw에서는 화면이 없음
        sys.stdout.reconfigure(encoding="utf-8")
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="코드, 수집 데이터, 래더 백업")
    ap.add_argument("--check", action="store_true", help="백업 파일이 온전한지 검사")
    ap.add_argument("--dest", type=Path, help="백업 폴더 (기본: OneDrive, 파이는 USB 메모리)")
    args = ap.parse_args(argv)
    setup_logging(BASE_DIR)
    try:
        with open(BASE_DIR / "logs" / "backup.lock", "w") as lock:
            try:
                lock_file(lock)
            except OSError:
                log.warning("다른 백업이 실행 중이라 건너뜀")
                return 3
            pi = load_site().get("pi_ssh") if WINDOWS else None      # 파이 데이터는 노트북만 가져온다
            b = Backup(BASE_DIR, args.dest or default_dest(), LADDER_DIR if WINDOWS else None, pi)
            if WINDOWS and pi is None and not args.check:      # check는 경고 수를 판정에 쓴다
                b.warn("site.json에 pi_ssh가 없어 파이 데이터 가져오기를 건너뜀")
            return 0 if (b.check() if args.check else b.run()) else 1
    except Exception as e:
        log.error("백업 실패: %s", e, exc_info=not isinstance(e, (BackupError, OSError)))
        return 1


if __name__ == "__main__":
    sys.exit(main())
