"""LS XGT 전용 프로토콜(Cnet) 읽기 전용 클라이언트.

실측 검증(2026-12-11, XBC-DR32H 내장 RS-485, XGT 서버):
- 요청: ENQ + 국번(HEX 2) + 'R' + 'SS'|'SB' + ... + EOT + BCC(HEX 2)
  * BCC = ENQ~EOT 바이트 합의 하위 1바이트. 대문자 R + BCC 조합만 ACK 응답.
- 응답: ACK|NAK + 국번 + 'R' + 'SS'|'SB' + ... + ETX (응답에는 BCC 없음)
- RSS(개별 읽기) 최대 16블록, RSB(연속 읽기) 최대 60워드 (61워드 → NAK 1232).
- 쓰기 명령(W)은 의도적으로 구현하지 않는다.
"""
from __future__ import annotations

import re
import time

import serial

try:
    import termios                    # 리눅스: 변환기를 뽑으면 reset_input_buffer가 termios.error를 그대로 냄
    _PORT_ERRORS = (OSError, termios.error)
except ImportError:                   # Windows
    _PORT_ERRORS = (OSError,)

ENQ, EOT, ACK, NAK, ETX = 0x05, 0x04, 0x06, 0x15, 0x03

MAX_RSS_BLOCKS = 16
MAX_RSB_WORDS = 60

# 개별 읽기용 디바이스명 (비트 주소의 마지막 자리는 HEX)
DEVICE_RE = re.compile(r"^%[PMKFTCLND][XBWDL][0-9A-F]+$")
# 연속 읽기용 워드 디바이스명 (워드 주소는 10진수)
WORD_DEVICE_RE = re.compile(r"^%([PMKFTCLND])W(\d+)$")


class XgtError(Exception):
    """프로토콜 오류 (응답 형식 불일치, 길이 오류 등)."""


class XgtTimeout(XgtError):
    """응답 없음 또는 ETX 미수신."""


class XgtNak(XgtError):
    """PLC가 NAK로 응답."""

    def __init__(self, code: str):
        super().__init__(f"NAK 에러코드 {code}")
        self.code = code


def bcc(data: bytes) -> bytes:
    return f"{sum(data) & 0xFF:02X}".encode("ascii")


def build_frame(station: int, body: str) -> bytes:
    if not 0 <= station <= 31:
        raise ValueError(f"국번 범위 오류: {station}")
    if not body.isascii() or any(ord(c) < 0x20 for c in body):
        raise ValueError("본문에 제어문자/비ASCII 문자 포함")
    frame = bytes([ENQ]) + f"{station:02X}".encode("ascii") + body.encode("ascii") + bytes([EOT])
    return frame + bcc(frame)


def _validate_device(name: str) -> None:
    if not DEVICE_RE.match(name):
        raise ValueError(f"잘못된 디바이스명: {name!r}")


def build_rss(station: int, devices: list[str]) -> bytes:
    if not 1 <= len(devices) <= MAX_RSS_BLOCKS:
        raise ValueError(f"RSS 블록 수는 1~{MAX_RSS_BLOCKS}: {len(devices)}")
    for d in devices:
        _validate_device(d)
    body = f"RSS{len(devices):02X}" + "".join(f"{len(d):02X}{d}" for d in devices)
    return build_frame(station, body)


def build_rsb(station: int, device: str, count: int) -> bytes:
    if not WORD_DEVICE_RE.match(device):
        raise ValueError(f"RSB는 워드 디바이스만 허용(예: %MW0): {device!r}")
    if not 1 <= count <= MAX_RSB_WORDS:
        raise ValueError(f"RSB 워드 수는 1~{MAX_RSB_WORDS}: {count}")
    return build_frame(station, f"RSB{len(device):02X}{device}{count:02X}")


def _parse_header(resp: bytes, station: int, cmd: str) -> str:
    """ACK/NAK 판별 + 국번·명령 에코 검증. ACK이면 명령 뒤 본문(ETX 제외)을 반환."""
    if len(resp) < 7 or resp[-1] != ETX:
        raise XgtError(f"응답 형식 오류: {resp!r}")
    head = resp[0]
    try:
        text = resp[1:-1].decode("ascii")
    except UnicodeDecodeError as e:
        raise XgtError(f"응답 디코딩 실패: {resp!r}") from e
    prefix = f"{station:02X}R{cmd}"
    if not text.startswith(prefix):
        raise XgtError(f"국번/명령 에코 불일치 (기대 {prefix}): {resp!r}")
    rest = text[len(prefix):]
    if head == NAK:
        raise XgtNak(rest[:4])
    if head != ACK:
        raise XgtError(f"ACK/NAK 아님: {resp!r}")
    return rest


def _hex_int(s: str, what: str) -> int:
    try:
        return int(s, 16)
    except ValueError as e:
        raise XgtError(f"{what} HEX 해석 실패: {s!r}") from e


def parse_rss(resp: bytes, station: int, n_blocks: int) -> list[int]:
    rest = _parse_header(resp, station, "SS")
    if _hex_int(rest[:2], "블록 수") != n_blocks:
        raise XgtError(f"블록 수 불일치: {resp!r}")
    i, values = 2, []
    for _ in range(n_blocks):
        nbytes = _hex_int(rest[i:i + 2], "데이터 길이")
        i += 2
        data = rest[i:i + nbytes * 2]
        if len(data) != nbytes * 2:
            raise XgtError(f"데이터 길이 불일치: {resp!r}")
        values.append(_hex_int(data, "데이터"))
        i += nbytes * 2
    if i != len(rest):
        raise XgtError(f"응답 잔여 데이터: {resp!r}")
    return values


def parse_rsb(resp: bytes, station: int, count: int) -> list[int]:
    rest = _parse_header(resp, station, "SB")
    if _hex_int(rest[:2], "블록 수") != 1:
        raise XgtError(f"블록 수 불일치: {resp!r}")
    nbytes = _hex_int(rest[2:4], "데이터 길이")
    data = rest[4:]
    if nbytes != count * 2 or len(data) != nbytes * 2:
        raise XgtError(f"데이터 길이 불일치 (기대 {count}워드): {resp!r}")
    return [_hex_int(data[k:k + 4], "워드") for k in range(0, len(data), 4)]


class XgtClient:
    """시리얼 포트 위의 XGT 읽기 전용 클라이언트."""

    def __init__(self, port: str, baudrate: int = 9600, parity: str = "N",
                 bytesize: int = 8, stopbits: int = 1, station: int = 1,
                 response_timeout: float = 1.0, ser=None):
        self.port = port
        self.station = station
        self.response_timeout = response_timeout
        self._ser = ser
        # exclusive: 리눅스는 같은 포트를 여러 프로그램이 열 수 있어 요청이 섞이므로 막는다 (Windows는 원래 하나만 가능)
        self._ser_args = dict(port=port, baudrate=baudrate, parity=parity,
                              bytesize=bytesize, stopbits=stopbits, timeout=0.05, exclusive=True)

    def open(self) -> None:
        if self._ser is None:
            self._ser = serial.Serial(**self._ser_args)

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            finally:
                self._ser = None

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    def _transact(self, frame: bytes) -> bytes:
        """포트 입출력 오류는 모두 SerialException으로 바꿔 낸다(수집기가 재연결로 처리)."""
        if self._ser is None:
            raise serial.SerialException("포트가 열려 있지 않음")
        try:
            return self._exchange(frame)
        except serial.SerialException:
            raise
        except _PORT_ERRORS as e:
            raise serial.SerialException(f"포트 입출력 오류: {e}") from e

    def _exchange(self, frame: bytes) -> bytes:
        self._ser.reset_input_buffer()
        self._ser.write(frame)
        buf = bytearray()
        deadline = time.monotonic() + self.response_timeout
        while time.monotonic() < deadline:
            chunk = self._ser.read(self._ser.in_waiting or 1)
            if chunk:
                buf += chunk
                if ETX in chunk:
                    break
        if not buf:
            raise XgtTimeout("응답 없음")
        if buf[-1] != ETX:
            raise XgtTimeout(f"ETX 미수신: {bytes(buf)!r}")
        return bytes(buf)

    def read_block(self, device: str, count: int) -> list[int]:
        """RSB 연속 읽기: 워드 디바이스 device부터 count워드."""
        resp = self._transact(build_rsb(self.station, device, count))
        return parse_rsb(resp, self.station, count)

    def read_individual(self, devices: list[str]) -> list[int]:
        """RSS 개별 읽기: 최대 16개 디바이스."""
        resp = self._transact(build_rss(self.station, devices))
        return parse_rss(resp, self.station, len(devices))
