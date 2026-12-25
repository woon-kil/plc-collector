"""LS iG5A 인버터 상태 수집기 (읽기 전용, Modbus RTU / RS-485).

사용법:
    python inverter.py                 # inverter.json 기준 주기 수집 → data/inv_YYYYMMDD.csv
    python inverter.py --once          # 1회 읽어 콘솔 출력 (CSV 미기록)

인버터 전원은 자주 꺼지므로 응답이 없어도 끝내지 않고 FAIL 행을 남기며 기다린다.
쓰기 명령은 만들지 않는다. 보내는 함수 코드는 03(읽기) 하나뿐이다.
"""
from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import serial

try:
    from termios import error as TermiosError     # 리눅스에서 USB가 뽑히면 버퍼를 비울 때 난다(OSError가 아님)
except ImportError:
    TermiosError = OSError

import collector
from collector import BASE_DIR, ConfigError, CsvWriter, DailyCsv

log = logging.getLogger("inverter")
FUNC_READ = 0x03
FIRST, COUNT = 0x0009, 8      # 0h0009~0h0010. 이 인버터는 한 번에 8워드까지만 답한다(9워드는 예외 3, 실측)
QUIET_SEC = 0.02              # 요청 전 선로를 쉬게 하는 시간 (9600bps에서 3.5글자 = 약 4ms 이상)
ATTEMPTS = 3                  # 응답 맨 앞 1~3바이트가 깨지는 일이 잦아(실측 약 20%) 세 번까지 읽는다
COLUMNS = ["current_a", "freq_hz", "volt_v", "dc_v", "power_kw", "state", "trip", "inputs"]
DIGITS = (1, 2, 1, 1, 1)      # 앞 5개 값의 소수 자릿수. 나머지 3개는 비트 값 그대로 적는다
STATE_BITS = ((3, "고장"), (7, "직류 제동"), (4, "가속"), (5, "감속"), (1, "정방향 운전"), (2, "역방향 운전"), (0, "정지"))
TRIP_BITS = ("OCT", "OVT", "EXT-A", "EST", "COL", "GFT", "OHT", "ETH",
             "OLT", "HW-Diag", "EXT-B", "EEP", "FAN", "POT", "IOLT", "LVT")    # 비트 0부터


class InverterError(Exception):
    """인버터가 요청을 거부함(예외 응답)."""


class InverterTimeout(InverterError):
    """시간 안에 올바른 응답이 없음."""


# ---------------------------------------------------------------- Modbus RTU
def crc16(data: bytes) -> bytes:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc.to_bytes(2, "little")


def read_request(station: int, address: int, count: int) -> bytes:
    """매뉴얼 표의 주소로 읽기 요청을 만든다. 실제로는 표의 주소보다 1 작은 값을 보내야 한다(실측)."""
    body = bytes([station, FUNC_READ]) + (address - 1).to_bytes(2, "big") + count.to_bytes(2, "big")
    return body + crc16(body)


def find_reply(buf: bytes, station: int, count: int) -> list[int] | None:
    """받은 바이트에서 CRC가 맞는 응답을 찾는다. 선로가 쉴 때 생기는 잡음(FF)이 앞뒤에 붙을 수 있다."""
    size = 5 + 2 * count
    for i in range(len(buf) - 4):
        head = buf[i:i + 3]
        if head == bytes([station, FUNC_READ, 2 * count]):
            frame = buf[i:i + size]
            if len(frame) == size and crc16(frame[:-2]) == frame[-2:]:
                return [int.from_bytes(frame[k:k + 2], "big") for k in range(3, size - 2, 2)]
        elif head[:2] == bytes([station, FUNC_READ | 0x80]) and crc16(head) == buf[i + 3:i + 5]:
            raise InverterError(f"인버터가 요청을 거부함 (예외 코드 {head[2]})")
    return None


def read_words(ser, station: int, timeout: float, address: int = FIRST, count: int = COUNT) -> list[int]:
    time.sleep(QUIET_SEC)
    ser.reset_input_buffer()
    ser.write(read_request(station, address, count))
    buf, end = b"", time.monotonic() + timeout
    while time.monotonic() < end:
        buf += ser.read(max(1, ser.in_waiting))
        words = find_reply(buf, station, count)
        if words is not None:
            return words
    raise InverterTimeout(f"응답 없음 (받은 바이트 {len(buf)}개)")


# ---------------------------------------------------------------- 값 해석
def scale(words: list[int]) -> list:
    """레지스터 8개를 CSV에 적을 값으로 바꾼다."""
    return [f"{w / 10 ** d:.{d}f}" for w, d in zip(words, DIGITS)] + words[len(DIGITS):]


def state_name(state: int) -> str:
    return next((name for bit, name in STATE_BITS if state >> bit & 1), f"알 수 없음(0x{state:04X})")


def trip_names(trip: int) -> str:
    return ", ".join(name for bit, name in enumerate(TRIP_BITS) if trip >> bit & 1) or "없음"


# ---------------------------------------------------------------- 설정
def load_config(path: Path) -> dict:
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"설정 파일 읽기 실패: {path}: {e}") from e
    if not isinstance(cfg, dict) or not isinstance(cfg.get("port"), str) or not cfg["port"]:
        raise ConfigError("port 누락")
    if cfg.get("baudrate") not in (1200, 2400, 4800, 9600, 19200):
        raise ConfigError(f"baudrate 값 오류: {cfg.get('baudrate')}")
    if type(cfg.get("station")) is not int or not 1 <= cfg["station"] <= 250:
        raise ConfigError(f"station(1~250) 값 오류: {cfg.get('station')}")
    for key, low, high in (("interval_sec", 0.5, 60), ("response_timeout_sec", 0.1, 5), ("reconnect_sec", 1, 60)):
        v = cfg.get(key)
        if type(v) not in (int, float) or not low <= v <= high:
            raise ConfigError(f"{key}는 {low}~{high}: {v}")
    return cfg


# ---------------------------------------------------------------- 수집
def open_port(cfg: dict):
    """8N1. 같은 포트를 다른 프로그램이 함께 열지 못하게 한다."""
    return serial.Serial(cfg["port"], cfg["baudrate"], timeout=0.02, write_timeout=1, exclusive=True)


def read_once(ser, cfg: dict) -> tuple[list[int], int]:
    """(값, 재시도 횟수). 올바른 응답이 없을 때만 다시 읽고, 거부 응답은 그대로 올린다."""
    for retry in range(ATTEMPTS):
        try:
            return read_words(ser, cfg["station"], cfg["response_timeout_sec"]), retry
        except InverterTimeout:
            if retry == ATTEMPTS - 1:
                raise


def run_once(cfg: dict) -> int:
    with open_port(cfg) as ser:
        try:
            words, retry = read_once(ser, cfg)
        except InverterError as e:
            print(f"status=FAIL {e}")
            return 1
    print(f"status=OK state={state_name(words[5])} trip={trip_names(words[6])} retry={retry}")
    for name, v in zip(COLUMNS, scale(words)):
        print(f"  {name:10s} = {v}")
    return 0


def wait_port(cfg: dict):
    """포트를 열 때까지 기다린다. 실패는 처음 한 번만 적는다."""
    failed = False
    while True:
        collector.feed_watch(cfg["reconnect_sec"])
        try:
            ser = open_port(cfg)
            log.info("포트 열림: %s", cfg["port"])
            return ser
        except serial.SerialException as e:
            if not failed:
                log.warning("포트를 열 수 없음: %s → %.0f초마다 다시 시도", e, cfg["reconnect_sec"])
                failed = True
            time.sleep(cfg["reconnect_sec"])


class Changes:
    """상태가 바뀔 때만 로그를 남긴다."""

    def __init__(self):
        self.error = self.state = self.trip = None
        self.reopened = 0             # 이번 무응답에서 포트를 다시 연 횟수

    def fail(self, e: InverterError) -> None:
        kind = type(e)
        if kind is not self.error:
            log.warning("인버터 읽기 실패: %s — 복구될 때까지 FAIL 행 기록", e)
        self.error = kind

    def reopen(self) -> None:
        if not self.reopened:
            log.info("무응답 %.0f초 → 포트를 다시 엽니다 (복구될 때까지 %.0f초마다)",
                     collector.REOPEN_SEC, collector.REOPEN_SEC)
        self.reopened += 1

    def ok(self, words: list[int]) -> None:
        if self.error:
            log.info("인버터 응답 복구%s", f" (포트를 {self.reopened}번 다시 연 뒤)" if self.reopened else "")
        self.error, self.reopened = None, 0
        state, trip = state_name(words[5]), words[6]
        if state != self.state:
            log.info("인버터 상태: %s", state)
        if trip != self.trip and (trip or self.trip):
            log.log(logging.WARNING if trip else logging.INFO, "인버터 고장: %s", trip_names(trip))
        self.state, self.trip = state, trip


def run_loop(cfg: dict) -> int:
    interval = float(cfg["interval_sec"])
    out = CsvWriter(DailyCsv(BASE_DIR / "data", ["timestamp", "status"] + COLUMNS + ["read_ms", "retry"], prefix="inv"))
    changes, ser = Changes(), None
    try:
        ser = wait_port(cfg)
        log.info("수집 시작: 주기 %.1fs", interval)
        next_t = heard = time.monotonic()         # heard: 마지막으로 응답을 받았거나 포트를 연 시각
        while True:
            collector.feed_watch(interval)
            t0 = time.monotonic()
            try:
                words, retry = read_once(ser, cfg)
                status, values = "OK", scale(words)
                changes.ok(words)
                heard = time.monotonic()
            except InverterError as e:
                status, values, retry = "FAIL", [""] * len(COLUMNS), ATTEMPTS - 1 if isinstance(e, InverterTimeout) else 0
                changes.fail(e)
                if not isinstance(e, InverterTimeout):    # 거부 응답도 듣고 있다는 뜻
                    heard = time.monotonic()
            except (serial.SerialException, OSError, TermiosError) as e:
                log.error("시리얼 오류(USB 분리 등): %s", e)
                ser.close()
                time.sleep(cfg["reconnect_sec"])
                ser = wait_port(cfg)
                next_t = heard = time.monotonic()
                continue
            now = datetime.now()
            out.write(now, [now.isoformat(timespec="milliseconds"), status, *values,
                            round((time.monotonic() - t0) * 1000), retry])
            if status == "FAIL" and time.monotonic() - heard >= collector.REOPEN_SEC:
                changes.reopen()
                collector.feed_watch(interval)
                try:
                    ser.close()
                    ser = open_port(cfg)
                except (serial.SerialException, OSError, TermiosError) as e:
                    log.warning("포트 다시 열기 실패: %s", e)
                    ser = wait_port(cfg)
                heard = time.monotonic()
            next_t = max(next_t + interval, time.monotonic())     # 늦어져도 밀린 주기를 몰아서 읽지 않음
            time.sleep(max(0.0, next_t - time.monotonic()))
    except KeyboardInterrupt:
        log.info("사용자 중단(Ctrl+C) → 종료")
    finally:
        out.close()
        if ser:
            ser.close()
    return 0


def setup_logging() -> None:
    (BASE_DIR / "logs").mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = logging.handlers.RotatingFileHandler(BASE_DIR / "logs" / "inverter.log", encoding="utf-8",
                                              maxBytes=1_000_000, backupCount=3)
    for h in (fh, logging.StreamHandler()):
        h.setFormatter(fmt)
        for logger in (log, collector.log):       # CSV 저장 쪽 로그는 collector 이름으로 나온다
            logger.addHandler(h)
    log.setLevel(logging.INFO)
    collector.log.setLevel(logging.INFO)


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="iG5A 인버터 상태 수집기 (읽기 전용)")
    ap.add_argument("--config", default=str(BASE_DIR / "inverter.json"))
    ap.add_argument("--once", action="store_true", help="1회 읽어 콘솔 출력 (CSV 미기록)")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(Path(args.config))
        if args.once:
            return run_once(cfg)
        setup_logging()
        collector.start_watch()
        log.info("프로세스 시작 pid=%d", os.getpid())
        return run_loop(cfg)
    except ConfigError as e:
        print(f"설정 오류: {e}", file=sys.stderr)
        return 2
    except serial.SerialException as e:
        print(f"시리얼 포트 오류: {e}", file=sys.stderr)
        return 2
    except Exception:
        log.exception("예상하지 못한 오류 → 종료")
        return 1
    finally:
        collector.stop_watch()


if __name__ == "__main__":
    sys.exit(main())
