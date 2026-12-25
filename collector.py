"""XBC-DR32H PLC 데이터 주기 수집기 (읽기 전용, XGT 서버 / RS-485).

사용법:
    python collector.py                 # config.json 기준 주기 수집 → data/plc_YYYYMMDD.csv
    python collector.py --once          # 1회 읽어 콘솔 출력 (CSV 미기록)
    python collector.py --config x.json
"""
from __future__ import annotations

import argparse
import csv
import faulthandler
import json
import logging
import logging.handlers
import os
import queue
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import serial
from serial.tools import list_ports

from xgt_client import _PORT_ERRORS, MAX_RSB_WORDS, WORD_DEVICE_RE, XgtClient, XgtError, XgtTimeout

BASE_DIR = Path(__file__).resolve().parent
log = logging.getLogger("collector")
STATE_COLUMN = "FW0"             # PLC 운전 상태(_SYS_STATE) 열
CH340_ID = (0x1A86, 0x7523)      # USB-RS485 변환기의 VID, PID
SAVE_QUEUE_MAX = 600             # 저장이 막혔을 때 쌓아 둘 최대 행 수 (1초 주기로 10분)
REOPEN_SEC = 30.0    # 무응답이 이만큼 이어지면 포트를 다시 연다(USB 오류로 커널이 읽기를 멈추면 예외 없이 무응답만 이어짐)
HANG_SEC = 60.0      # 정상 대기(최장 약 14초)보다 충분히 긴 멈춤 판정 시간
_hang_fp = None


# ---------------------------------------------------------------- 멈춤 감시
def start_watch() -> None:
    """감시 시작. 시간 안에 feed_watch가 다시 불리지 않으면 멈춘 위치를 남기고 종료(exit 1)한다."""
    global _hang_fp
    _hang_fp = open(BASE_DIR / "logs" / "hang.log", "a", encoding="utf-8")
    feed_watch()


def feed_watch(extra_sec: float = 0.0) -> None:
    """감시 시간을 처음부터 다시 잰다. 감시 중이 아니면 아무것도 하지 않는다."""
    if _hang_fp:
        faulthandler.dump_traceback_later(HANG_SEC + extra_sec, exit=True, file=_hang_fp)


def stop_watch() -> None:
    global _hang_fp
    faulthandler.cancel_dump_traceback_later()
    if _hang_fp:
        _hang_fp.close()
        _hang_fp = None


# ---------------------------------------------------------------- 설정
class ConfigError(Exception):
    pass


def load_config(path: Path) -> dict:
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ConfigError(f"설정 파일 읽기 실패: {path}: {e}") from e

    s = cfg.get("serial", {})
    if not isinstance(s.get("port"), str) or not s["port"]:
        raise ConfigError("serial.port 누락")
    if s.get("baudrate") not in (1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200):
        raise ConfigError(f"serial.baudrate 값 오류: {s.get('baudrate')}")
    if s.get("parity") not in ("N", "E", "O"):
        raise ConfigError(f"serial.parity 값 오류: {s.get('parity')}")
    if s.get("bytesize") not in (7, 8) or s.get("stopbits") not in (1, 2):
        raise ConfigError("serial.bytesize(7/8) 또는 stopbits(1/2) 값 오류")
    if not isinstance(cfg.get("station"), int) or not 0 <= cfg["station"] <= 31:
        raise ConfigError(f"station(0~31) 값 오류: {cfg.get('station')}")
    for key, minimum in (("interval_sec", 0.5), ("response_timeout_sec", 0.1), ("reconnect_sec", 1.0)):
        v = cfg.get(key)
        if not isinstance(v, (int, float)) or v < minimum:
            raise ConfigError(f"{key}는 {minimum} 이상이어야 함: {v}")

    items = cfg.get("items")
    if not isinstance(items, list) or not items:
        raise ConfigError("items 누락")
    seen = set()
    for it in items:
        dev, cnt = it.get("device"), it.get("count")
        if not isinstance(dev, str) or not WORD_DEVICE_RE.match(dev):
            raise ConfigError(f"items.device는 워드 디바이스(예: %MW0): {dev!r}")
        if not isinstance(cnt, int) or not 1 <= cnt <= MAX_RSB_WORDS:
            raise ConfigError(f"items.count는 1~{MAX_RSB_WORDS}: {dev} {cnt!r}")
        for col in item_columns(it):
            if col in seen:
                raise ConfigError(f"수집 주소 중복: {col}")
            seen.add(col)
    return cfg


def item_columns(item: dict) -> list[str]:
    """%MW10, count 2 → ['MW10', 'MW11'] (워드 주소는 10진수)."""
    area, start = WORD_DEVICE_RE.match(item["device"]).groups()
    return [f"{area}W{int(start) + i}" for i in range(item["count"])]


# ---------------------------------------------------------------- 수집
def _read_block_retry(client: XgtClient, item: dict, retried: list) -> list[int]:
    """블록 읽기. 무응답(XgtTimeout)일 때만 즉시 1회 재시도한다.

    NAK·형식 오류는 재시도하지 않고, 시리얼 예외(USB 분리 등)는 그대로 전파한다.
    재시도에 성공하면 retried에 디바이스명을 추가한다.
    """
    try:
        return client.read_block(item["device"], item["count"])
    except XgtTimeout:
        values = client.read_block(item["device"], item["count"])
        retried.append(item["device"])
        return values


def read_all(client: XgtClient, items: list[dict], retried: list | None = None) -> tuple[list, str]:
    """전 항목 1회 읽기. 블록 실패는 격리(None), 시리얼 예외는 상위로 전파.

    무응답 블록은 1회 재시도한다. 첫 블록이 재시도 후에도 무응답이면 PLC 무응답으로 보고
    나머지 블록은 시도하지 않는다 (블록마다 타임아웃을 기다려 주기가 늘어나는 것을 방지).
    retried를 주면 재시도에 성공한 블록 이름이 거기에 쌓인다(통신 품질 기록용).
    """
    if retried is None:
        retried = []
    values, failed, errors = [], 0, []
    for idx, it in enumerate(items):
        try:
            values += _read_block_retry(client, it, retried)
        except XgtTimeout as e:
            if idx == 0:
                for rest in items:
                    values += [None] * rest["count"]
                return values, "FAIL"
            failed += 1
            values += [None] * it["count"]
            errors.append(f"{it['device']}: {e}")
        except XgtError as e:
            failed += 1
            values += [None] * it["count"]
            errors.append(f"{it['device']}: {e}")
    if retried:
        log.info("타임아웃 후 재시도 성공: %s", ", ".join(retried))
    if errors:
        log.warning("블록 읽기 실패 %d/%d: %s", failed, len(items), " | ".join(errors))
    if failed == 0:
        status = "OK"
    elif failed == len(items):
        status = "FAIL"
    else:
        status = "PARTIAL"
    return values, status


def plc_mode(state: int | None) -> str:
    """%FW0 값을 운전 상태 이름으로 바꾼다. 읽지 못했으면 빈 문자열.

    비트 0 RUN, 1 STOP, 2 ERROR, 3 DEBUG. 상위 비트는 운전 모드를 바꾼 방법 등이라 보지 않는다.
    """
    if state is None:
        return ""
    if state & 0b0100:
        return "ERROR"
    return {0b0001: "RUN", 0b0010: "STOP", 0b1000: "DEBUG"}.get(state & 0b1011, "UNKNOWN")


class DailyCsv:
    """날짜별 CSV 파일. 행 기록 직전 날짜로 파일을 결정한다."""

    def __init__(self, data_dir: Path, header: list[str], prefix: str = "plc"):
        self.data_dir = data_dir
        self.prefix = prefix
        self.header = header
        self._date = None
        self._fp = None
        self._writer = None

    def write(self, ts: datetime, row: list) -> bool:
        """행 기록. 파일 잠김(Excel 등) 등 OSError 시 False 반환 → 다음 행에서 재시도."""
        try:
            date = ts.strftime("%Y%m%d")
            if date != self._date:
                self.close()
                self.data_dir.mkdir(parents=True, exist_ok=True)
                path = self.data_dir / f"{self.prefix}_{date}.csv"
                new = not path.exists() or path.stat().st_size == 0
                cut, same = (False, False) if new else self._existing(path)
                self._fp = open(path, "a", newline="", encoding="utf-8-sig")
                self._writer = csv.writer(self._fp)
                if cut:
                    self._fp.write("\r\n")       # 정전 등으로 줄 중간에서 끝난 파일
                if not same:
                    if not new:
                        log.info("CSV 열 구성이 달라 같은 파일에 새 헤더를 추가: %s", path.name)
                    self._writer.writerow(self.header)
                self._date = date
                log.info("CSV 파일: %s", path)
            self._writer.writerow(row)
            self._fp.flush()
            return True
        except OSError as e:
            log.error("CSV 기록 실패(파일이 Excel 등에서 열려 있는지 확인): %s", e)
            self.close()
            return False

    def _existing(self, path: Path) -> tuple[bool, bool]:
        """(줄 중간에서 끝났는지, 마지막 헤더 줄이 지금 헤더와 같은지). 열 구성이 바뀐 날에는
        파일을 나누지 않고 중간에 새 헤더 줄을 쓴다. 대시보드는 중간 헤더를 따라 열을 바꾼다."""
        data = path.read_bytes()
        at = data.rfind(b"\ntimestamp,") + 1
        if not at:
            at = 3 if data.startswith(b"\xef\xbb\xbftimestamp,") else 0 if data.startswith(b"timestamp,") else -1
        same = False
        if at >= 0:
            line = data[at:].split(b"\n", 1)[0].decode("utf-8", errors="replace").rstrip("\r")
            same = next(csv.reader([line])) == [str(h) for h in self.header]
        return not data.endswith(b"\n"), same

    def close(self) -> None:
        try:
            if self._fp:
                self._fp.close()
        except OSError:
            pass
        self._fp = self._writer = self._date = None


class SaveError(Exception):
    """CSV를 더 저장할 수 없어 수집기를 다시 시작해야 하는 상태."""


class CsvWriter:
    """CSV를 별도 스레드에서 저장한다. SD 카드 쓰기가 몇 초 막혀도 읽기가 밀리지 않는다."""

    def __init__(self, out: DailyCsv, limit: int = SAVE_QUEUE_MAX):
        self._out = out
        self._error = None
        self._q = queue.Queue(limit)
        self._thread = threading.Thread(target=self._run, name="csv", daemon=True)
        self._thread.start()

    def write(self, ts: datetime, row: list) -> None:
        if self._error:
            raise SaveError("CSV 저장 스레드 오류") from self._error
        try:
            self._q.put_nowait((ts, row))
        except queue.Full:
            raise SaveError(f"CSV 저장이 막혀 {self._q.maxsize}행이 밀림") from None

    def _run(self) -> None:
        try:
            while (item := self._q.get()) is not None:
                self._out.write(*item)
        except Exception as e:
            self._error = e            # 다음 write에서 알린다
        finally:
            self._out.close()

    def close(self, timeout: float = 5.0) -> None:
        """밀린 행을 저장하고 끝낸다. timeout 안에 끝나지 않으면 포기한다."""
        deadline = time.monotonic() + timeout
        if self._thread.is_alive():
            try:
                self._q.put(None, timeout=timeout)
            except queue.Full:
                pass
            self._thread.join(max(0.0, deadline - time.monotonic()))
        if self._thread.is_alive() or self._error:
            log.error("저장하지 못한 행 약 %d개", self._q.qsize(), exc_info=self._error)


def find_port(port: str) -> str:
    """port가 "auto"면 꽂혀 있는 CH340 변환기의 COM 포트를 찾고, 아니면 지정한 이름을 그대로 돌려준다.

    찾지 못하거나 2개 이상이면 SerialException (다른 장비의 변환기로 요청을 보내지 않도록 임의로 고르지 않음).
    """
    if port.lower() != "auto":
        return port
    found = sorted(p.device for p in list_ports.comports() if (p.vid, p.pid) == CH340_ID)
    if not found:
        raise serial.SerialException("USB-RS485 변환기(CH340)를 찾을 수 없음")
    if len(found) > 1:
        raise serial.SerialException(f"변환기(CH340)가 {len(found)}개 있음: {', '.join(found)} "
                                     "→ config.json의 serial.port에 사용할 포트를 지정")
    log.info("포트 자동 선택: %s", found[0])
    return found[0]


def make_client(cfg: dict) -> XgtClient:
    s = cfg["serial"]
    return XgtClient(port=find_port(s["port"]), baudrate=s["baudrate"], parity=s["parity"],
                     bytesize=s["bytesize"], stopbits=s["stopbits"],
                     station=cfg["station"], response_timeout=cfg["response_timeout_sec"])


def run_once(cfg: dict) -> int:
    columns = [c for it in cfg["items"] for c in item_columns(it)]
    with make_client(cfg) as client:
        values, status = read_all(client, cfg["items"])
    print(f"status={status} mode={plc_mode(dict(zip(columns, values)).get(STATE_COLUMN)) or '-'}")
    for col, v in zip(columns, values):
        print(f"  {col:6s} = {'-' if v is None else f'{v:5d} (0x{v:04X})'}")
    return 0 if status == "OK" else 1


def run_loop(cfg: dict) -> int:
    items = cfg["items"]
    interval = float(cfg["interval_sec"])
    columns = [c for it in items for c in item_columns(it)]
    client = make_client(cfg)
    wait_max = max(interval, float(cfg["reconnect_sec"]))

    # 시작 시 테스트 읽기 (설정 오류 조기 발견)
    try:
        client.open()
        client.read_block(items[0]["device"], items[0]["count"])
    except (serial.SerialException, XgtError) as e:
        log.error("시작 테스트 읽기 실패: %s", e)
        log.error("확인: COM 포트(%s) / PLC 내장 Cnet = XGT 서버 / 국번 %d / %d bps",
                  client.port, cfg["station"], cfg["serial"]["baudrate"])
        client.close()
        return 2

    log.info("수집 시작: 주기 %.1fs, 항목 %d개(%d워드)", interval, len(items), len(columns))
    # 통신 품질 열은 맨 끝에 둔다(기존 열 위치 유지)
    out = CsvWriter(DailyCsv(BASE_DIR / "data", ["timestamp", "status", "mode"] + columns + ["read_ms", "retry"]))
    next_t = time.monotonic()
    prev_status, prev_mode = "OK", ""
    heard, reopened = time.monotonic(), 0        # 마지막으로 응답을 받았거나 포트를 연 시각, 이번 무응답에서 다시 연 횟수
    try:
        while True:
            t0 = time.monotonic()
            feed_watch(wait_max)
            retried, r0 = [], time.monotonic()
            try:
                values, status = read_all(client, items, retried)
            except serial.SerialException as e:
                log.error("시리얼 오류(USB 분리 등): %s → %.0f초 후 재연결", e, cfg["reconnect_sec"])
                client.close()
                while True:
                    feed_watch(wait_max)
                    time.sleep(cfg["reconnect_sec"])
                    try:
                        client = make_client(cfg)      # 다른 USB 포트로 옮겼을 수 있으므로 다시 탐색
                        client.open()
                        log.info("재연결 성공")
                        break
                    except serial.SerialException as e2:
                        log.warning("재연결 실패: %s", e2)
                next_t = heard = time.monotonic()
                continue

            read_ms = round((time.monotonic() - r0) * 1000)     # 이번 주기 읽기 시간(재시도·타임아웃 포함)

            # PLC 무응답 상태 전환만 기록 (매 주기 로그 폭주 방지)
            if status == "FAIL" and prev_status != "FAIL":
                log.warning("PLC 무응답 (전원/배선/내장 Cnet 설정 확인) — 복구될 때까지 FAIL 행 기록")
            elif status != "FAIL" and prev_status == "FAIL":
                log.info("PLC 응답 복구%s", f" (포트를 {reopened}번 다시 연 뒤)" if reopened else "")
            if status != "FAIL":
                heard, reopened = time.monotonic(), 0
            prev_status = status

            mode = plc_mode(dict(zip(columns, values)).get(STATE_COLUMN))
            if mode and mode != prev_mode:       # 읽지 못한 주기는 상태 변화로 보지 않음
                log.log(logging.WARNING if mode in ("STOP", "ERROR") else logging.INFO,
                        "PLC 운전 상태: %s", f"{prev_mode} → {mode}" if prev_mode else mode)
                prev_mode = mode

            now = datetime.now()
            out.write(now, [now.isoformat(timespec="milliseconds"), status, mode]
                      + ["" if v is None else v for v in values] + [read_ms, len(retried)])

            if status == "FAIL" and time.monotonic() - heard >= REOPEN_SEC:
                if not reopened:
                    log.info("무응답 %.0f초 → 포트를 다시 엽니다 (복구될 때까지 %.0f초마다)", REOPEN_SEC, REOPEN_SEC)
                reopened += 1
                feed_watch(wait_max)
                try:
                    client.close()
                    client.open()
                except _PORT_ERRORS as e:              # 다음 읽기가 시리얼 오류를 내어 위의 재연결로 넘어간다
                    log.warning("포트 다시 열기 실패: %s", e)
                heard = time.monotonic()

            elapsed = time.monotonic() - t0
            next_t += interval
            delay = next_t - time.monotonic()
            if delay < 0:
                if status != "FAIL":  # FAIL은 타임아웃 대기로 인한 지연이므로 중복 경고 생략
                    log.warning("주기 초과: 읽기 %.0fms > 주기 %.0fms", elapsed * 1000, interval * 1000)
                next_t = time.monotonic()
            else:
                time.sleep(delay)
    except KeyboardInterrupt:
        log.info("사용자 중단(Ctrl+C) → 종료")
    finally:
        out.close()
        client.close()
    return 0


def setup_logging() -> logging.handlers.QueueListener:
    """로그도 별도 스레드에서 저장해 읽기를 막지 않는다. 끝낼 때 돌려준 listener의 stop()으로 밀린 로그를 저장한다."""
    (BASE_DIR / "logs").mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.handlers.RotatingFileHandler(BASE_DIR / "logs" / "collector.log", encoding="utf-8",
                                              maxBytes=1_000_000, backupCount=5)
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    log.setLevel(logging.INFO)
    q = queue.SimpleQueue()
    log.addHandler(logging.handlers.QueueHandler(q))
    listener = logging.handlers.QueueListener(q, fh, sh)
    listener.start()
    return listener


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="XBC-DR32H PLC 데이터 수집기 (읽기 전용)")
    ap.add_argument("--config", default=str(BASE_DIR / "config.json"))
    ap.add_argument("--once", action="store_true", help="1회 읽어 콘솔 출력 (CSV 미기록)")
    args = ap.parse_args(argv)

    log_listener = setup_logging()
    start_watch()
    log.info("프로세스 시작 pid=%d", os.getpid())
    try:
        cfg = load_config(Path(args.config))
        return run_once(cfg) if args.once else run_loop(cfg)
    except ConfigError as e:
        log.error("%s", e)
        return 2
    except serial.SerialException as e:
        log.error("시리얼 포트 오류: %s", e)
        return 2
    except Exception:
        log.exception("예상하지 못한 오류 → 종료")     # pythonw는 콘솔이 없어 로그로 남김
        return 1
    finally:
        log_listener.stop()
        stop_watch()


if __name__ == "__main__":
    sys.exit(main())
