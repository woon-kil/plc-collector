"""터널 진입 신호와 환기팬 실시간 대시보드 서버 (읽기 전용).

수집기(collector.py)가 쓰는 CSV를 읽어 화면에 제공한다. COM 포트와 PLC에는 접근하지 않는다.

사용법:
    python dashboard.py                 # http://127.0.0.1:8765
    python dashboard.py --port 9000
    python dashboard.py --lan           # 같은 공유기의 휴대폰에서도 접속 (PIN 필요)
    python dashboard.py --public        # PIN 없이 누구나 보기 (공유기 안 + 공개 주소, 파이 포트폴리오용)
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
from collections import OrderedDict, deque
from datetime import date, datetime, timedelta
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from inverter import TRIP_BITS, state_name, trip_names    # 이름 풀이만 쓴다. 포트는 열지 않는다
from site_config import load_site

BASE_DIR = Path(__file__).resolve().parent
TRIP_LVT = 1 << TRIP_BITS.index("LVT")      # 저전압 트립 비트

# 상태 시간은 래더(터널_환기_v6)가 쓰는 D00100~D00102를 수집한 값으로 계산한다. 단위 0.1초
SETTINGS = {"normal": "DW100",     # 평상 유지(팬이 돌 때만 셈)
            "boost": "DW101",      # 환기 강화
            "recovery": "DW102"}   # 복구
# MW0의 상태 비트(M0000A~M0000D)와 PW2 출력 비트. 0x400이 두 워드에 다 있어 이름에 워드를 붙인다
M_NORMAL, M_BOOST, M_EMERGENCY, M_RECOVERY = 0x400, 0x800, 0x1000, 0x2000
STATE_BITS = ((M_NORMAL, "normal"), (M_BOOST, "boost"), (M_EMERGENCY, "emergency"), (M_RECOVERY, "recovery"))
OUT_RED, OUT_BLUE = 0x20, 0x40                  # P00025 빨간(진입 금지), P00026 파란(진입 가능)
OUT_FX, OUT_LOW, OUT_MID = 0x100, 0x200, 0x400  # P00028 운전, P00029 저속(St1), P0002A 중속(St2)
# 수집기는 P → M → T 순서로 읽어, 상태가 바뀌는 행에서는 나중에 읽은 타이머가 더 새롭다(E-2a 플랜 2장)
PHASE_TIMERS = (("TW3", "recovery"), ("TW2", "boost"), ("TW1", "normal"))
TIMER_OF = {name: col for col, name in PHASE_TIMERS}
RED_PHASES = ("emergency", "recovery")
# 인버터 입력 단자(inputs 열) 비트: P1 운전, P6 저속(St1), P7 중속(St2). 12/24 CSV에서 33 = P1+P6, 65 = P1+P7
IN_P1, IN_P6, IN_P7 = 0x01, 0x20, 0x40
# 래더 v7(12/25 16:25~): PW0의 3단 전환 스위치(둘 다 꺼지면 끔), MW1의 원격 비상 표시와 스위치 끔
SW_REMOTE, SW_LOCAL = 0x01, 0x20                    # P00000 원격(REMOTE), P00005 현장(LOCAL)
M1_REMOTE_EMERGENCY = 0x10                          # M00014 원격 요청으로 걸린 비상(비상인 동안 유지)
FAN_CHECK_PAIR_SEC = 1.0    # 인버터 행과 짝지을 PLC 행의 최대 시각 차(두 CSV는 읽는 시각이 다르다)
FAN_CHECK_WARN_SEC = 3.0    # 지령과 단자가 이만큼 계속 다르면 경고. 12/24 18:13:33처럼 1초만 다른 것은 무시
FAN_CHECK_KEEP_SEC = 15.0   # 대조에 쓰려고 남겨 두는 최근 행 길이
SINCE = datetime(2026, 12, 11, 14, 31, 30)      # 수집 통계를 세기 시작한 시각. 이전 행은 무시
# v6 값이 처음 읽힌 시각. 이전 행은 상태를 풀지 않는다. RUN은 18:03:16.958 행부터지만,
# 그 행은 아직 v5 값(MW0 386, TW3 38)이라 복구로 잘못 풀린다
LADDER_V6_SINCE = datetime(2026, 12, 24, 18, 3, 17)

GAP_SEC = 3.0        # 행 간격이 이보다 크면 이어진 데이터로 보지 않음
STALE_SEC = 5.0      # 마지막 행이 이보다 오래되면 수집 중단
HALTED = ("STOP", "ERROR")    # 프로그램이 멈춘 PLC 운전 상태
EARLY_SEC = 0.5      # 평상 시간이 다 되기보다 이만큼 넘게 일찍 강화가 되면 버튼으로 판정
FAULT_ROWS = 3       # 이상 판정에 필요한 연속 행 수
WINDOW_SEC = 600     # 타임라인 길이
FIELDS = ("PW2", "MW0", "TW1", "TW2", "TW3")
ALARM_WORDS = ("FW2", "FW3", "FW4", "FW5")      # F0002~F0003 에러, F0004~F0005 경고
# XG5000 XGK(B) 도움말의 플래그 표. 고속링크와 P2P는 번호를 모아 한 줄로 쓴다
ALARM_BITS = {
    "FW2": {0: "CPU 구성 에러", 1: "모듈 타입 불일치", 2: "모듈 착탈", 3: "퓨즈 단선", 4: "모듈 입출력 에러",
            5: "모듈 인터페이스 에러", 6: "외부기기 중고장", 8: "기본 파라미터 이상", 9: "IO 파라미터 이상",
            10: "특수모듈 파라미터 이상", 11: "통신모듈 파라미터 이상", 12: "프로그램 에러", 13: "코드 에러",
            14: "시스템 워치독", 15: "베이스 전원 에러"},
    "FW3": {0: "스캔 워치독"},
    "FW4": {0: "RTC 데이터 이상", 1: "데이터 백업 이상", 2: "핫 리스타트 불가", 3: "운전 이상 정지", 4: "태스크 충돌",
            5: "배터리 이상", 6: "외부기기 경고", 7: "로그 메모리 꽉 참",
            **{b: ("고속링크", b - 7) for b in range(8, 16)}},
    "FW5": {**{b: ("고속링크", b + 9) for b in range(4)}, **{b: ("P2P", b - 3) for b in range(4, 12)},
            12: "고정주기 오류"},
}
HISTORY_DAYS = 14                # 날짜별 기록에 보여 줄 날 수(오늘 포함)
HISTORY_VERSION = 4              # 계산 방식을 바꾸면 올린다 → 저장된 지난 날 결과를 모두 다시 계산
HISTORY_SCAN_SEC = 600           # 지난 날 파일을 확인하는 간격
DAY_FILE = re.compile(r"plc_(\d{8})\.csv")
MAX_ROW_SEC = 30.0   # PLC 응답을 기다린 행도 이보다 길지는 않다. 넘으면 수집 공백
RECENT_SEC = 3600   # 이 시간 안에 끝난 공백과 PLC 무응답만 상태 칸에 주의로 표시
TUNNEL_PEER = "127.0.0.1"
CF_HEADERS = ("Cf-Connecting-IP", "Cf-Ray")      # Cloudflare를 거친 요청에 붙는 헤더
OFF_CONNS = ("plc_fail", "stopped", "nodata")    # 장비(PLC나 수집기)가 꺼진 상태
HOST_NAME = re.compile(r"[A-Za-z0-9.-]+")        # Host 헤더와 그대로 비교한다
# CSP frame-src와 HTML 속성에 그대로 들어간다. 공백·";"가 들어가면 CSP 규칙을 끼워 넣을 수 있어 주소 모양만 받는다
REMOTE_ORIGIN = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?")
STATUS_CMD = "./plc-collector/pi_service.sh status"
DEMO_VIDEO_ORIGIN = "https://www.youtube-nocookie.com"   # 소개 탭 데모 영상(재생 전에는 YouTube 쿠키를 두지 않는 주소)


def public_host_from(site: dict) -> str:
    """공개 대시보드 도메인. 없거나 도메인 모양이 아니면 ""(공개 주소 요청은 403)."""
    host = site.get("public_host", "")
    if host and not HOST_NAME.fullmatch(host):
        print("site.json의 public_host가 도메인 모양이 아니어서 쓰지 않음", file=sys.stderr)
        return ""
    return host


def frame_sources():
    """CSP frame-src에 허용할 주소. 원격 제어 주소가 없으면 데모 영상만."""
    return " ".join(src for src in (REMOTE_URL, DEMO_VIDEO_ORIGIN) if src)


def remote_url_from(site: dict) -> str:
    """원격 제어 탭에 띄울 주소(https://호스트[:포트]). 없거나 모양이 다르면 ""(탭을 숨김)."""
    url = site.get("remote_url", "").removesuffix("/")
    if url and not REMOTE_ORIGIN.fullmatch(url):
        print("site.json의 remote_url이 https://주소 모양이 아니어서 쓰지 않음", file=sys.stderr)
        return ""
    return url


def status_cmd_from(site: dict) -> str:
    """운영자 화면에만 보내는 복구 명령. 노트북에서 파이에 접속하는 이름을 모르면 파이에서 치라고 안내한다."""
    pi = site.get("pi_ssh")
    return f"ssh {pi} {STATUS_CMD}" if pi else f"파이에서 {STATUS_CMD}"


SITE = load_site()
PUBLIC_HOST = public_host_from(SITE)       # Cloudflare 터널로 공개하는 주소. 터널은 파이 안에서 127.0.0.1로 접속한다
REMOTE_URL = remote_url_from(SITE)         # 원격 제어 탭에 iframe으로 띄우는 plc-remote 공개 주소
CMD_PI = status_cmd_from(SITE)

# 장치 상태 줄
ON_PI = os.name != "nt"
USB_DIR = Path("/mnt/plc-backup")
THERMAL = Path("/sys/class/thermal/thermal_zone0/temp")
STATUS_CACHE_SEC = 10            # 1초마다 오는 요청마다 파일을 읽지 않는다
MAX_PIN_FORM_BYTES = 100         # 로그인 폼 본문 한도
MAX_DRAIN_BYTES = 1024           # 거절할 때도 이만큼까지는 본문을 읽고 닫는다
BACKUP_LOG_TAIL = 64 * 1024
BACKUP_LIMIT_SEC = {True: 3 * 3600, False: 7 * 3600}   # 파이는 매시간, 노트북은 6시간마다 백업
TEMP_WARN, TEMP_BAD = 70, 80     # °C
DISK_WARN, DISK_BAD = 80, 90     # 사용률 %
BACKUP_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ [A-Z]+ 백업 (완료|일부 실패|실패)", re.M)


def read_settings(row: dict):
    """행의 상태 시간 설정. 열이 없거나 올바르지 않으면 None (래더가 범위 밖 값을 초기값으로 고친다)."""
    try:
        s = {k: int(row[col]) for k, col in SETTINGS.items()}
    except (KeyError, TypeError, ValueError):
        return None
    return s if min(s.values()) > 0 else None


def phase_of(v: dict):
    """평상·강화·비상·복구 중 하나. 판정할 수 없으면 None.

    상태가 바뀌는 행에서는 MW0가 타이머보다 먼저 읽혀 한 행 늦으므로 타이머를 먼저 본다.
    비상에는 타이머가 없어 MW0로만 안다.
    """
    for col, name in PHASE_TIMERS:
        if v[col] > 0:
            return name
    on = [name for bit, name in STATE_BITS if v["MW0"] & bit]
    return on[0] if len(on) == 1 else None    # RUN 직후 첫 행은 넷 다 꺼져 있었다(12/24 18:03:16)


def switch_of(pw0: int | None):
    """3단 전환 스위치 자리. 원격·현장이 함께 켜지는 것은 스위치로는 불가능하므로 배선 이상(unknown)."""
    if pw0 is None:
        return None
    remote, local = bool(pw0 & SW_REMOTE), bool(pw0 & SW_LOCAL)
    if remote and local:
        return "unknown"
    return "remote" if remote else "local" if local else "off"


def optional_word(row: dict, col: str):
    """상태 계산에 꼭 필요하지 않은 열. 못 읽었으면 None (이 값 때문에 행을 버리지 않는다)."""
    try:
        return int(row[col])
    except (KeyError, TypeError, ValueError):
        return None


def fan_stage(pw2: int) -> str:
    """PLC가 인버터에 낸 지령. 속도 단자가 없으면 인버터 기본 주파수(Frq 40Hz)로 돈다."""
    if not pw2 & OUT_FX:
        return "stop"
    if pw2 & OUT_LOW and pw2 & OUT_MID:
        return "low2"          # 평상 2단(래더 v8): 인버터 다단속 3속 St3 20Hz
    if pw2 & OUT_LOW:
        return "low"
    if pw2 & OUT_MID:
        return "mid"
    return "high"


def expected_inputs(pw2: int) -> int:
    """PLC 출력(P28 운전, P29 저속, P2A 중속)이 릴레이를 거쳐 켜야 할 인버터 단자."""
    return ((IN_P1 if pw2 & OUT_FX else 0) | (IN_P6 if pw2 & OUT_LOW else 0)
            | (IN_P7 if pw2 & OUT_MID else 0))


def fan_check(plc_rows, inv_rows):
    """PLC 지령과 인버터가 받은 단자를 맞춰 본다(E-2a 플랜 3-1, 리더 W1).

    plc_rows: (시각, PW2), inv_rows: (시각, inputs). 둘 다 시각 순서.
    인버터 행마다 가장 가까운 PLC 행(1초 안)과 짝짓고, 짝이 없으면 연속을 끊는다.
    대조할 짝이 하나도 없으면 None.
    """
    plc_rows = list(plc_rows)
    run_start = last = None
    paired = same = False
    for ts, inputs in inv_rows:
        pw2 = _nearest(plc_rows, ts)
        if pw2 is None:
            run_start = None
            continue
        paired, last = True, (ts, pw2, inputs)
        same = inputs & (IN_P1 | IN_P6 | IN_P7) == expected_inputs(pw2)
        run_start = None if same else run_start or ts
    if not paired:
        return None
    ts, pw2, inputs = last
    warn = run_start is not None and (ts - run_start).total_seconds() >= FAN_CHECK_WARN_SEC
    return {"ok": not warn, "same": same, "plc": expected_inputs(pw2), "inv": inputs,
            "since": _ms(run_start) if warn else None}


def _nearest(rows, ts):
    best = min(rows, key=lambda r: abs((r[0] - ts).total_seconds()), default=None)
    if best is None or abs((best[0] - ts).total_seconds()) > FAN_CHECK_PAIR_SEC:
        return None
    return best[1]


class Tracker:
    """행을 순서대로 받아 현재 상태, 타임라인, 오늘 통계를 계산한다.

    LADDER_V6_SINCE 앞 행은 수집 통계(공백, 무응답, 통신)에만 넣는다. 그때는 v5 신호등이라 상태 뜻이 다르다.
    """

    def __init__(self):
        self.last_ts = None          # 마지막 행 시각 (FAIL 포함)
        self.last_status = None
        self.prev = None             # 마지막 정상 v6 행 (ts, 값)
        self.phase = None
        self.mode = None             # 강화가 시작된 방법: timer / button / None(강화 아님, 알 수 없음)
        self.segments = deque()      # [시작, 끝, 상태]
        self.commands = deque()      # 최근 (시각, PW2). 인버터 단자 대조에 쓴다
        self.presses = deque()       # 최근 강화 버튼으로 판정한 시각
        self.day = None
        self._reset_day()
        self._mismatch = self._frozen = 0
        self._emergency_start = None
        self.last_row = None         # 마지막으로 받은 행(FAIL 포함). 원본 값 칸에 쓴다
        self.comm = deque()          # 최근 통신 기록 (시각, 읽기 ms, 재시도 수, status)

    def _reset_day(self):
        self.gaps, self.gap_sec, self.fail_sec = 0, 0.0, 0.0
        self.last_gap = None                 # 오늘 마지막 공백 (끝 시각, 길이 초)
        self.last_fail = None                # 오늘 마지막 PLC 무응답 구간 [끝 시각, 길이 초]
        self.retry_today = 0                 # 오늘 재시도한 블록 수
        self._failing = False                # 직전 행이 무응답 구간 안인가
        self.first_ts = None                 # 오늘 첫 행 시각
        self.hour_emergency, self.hour_boost = [0] * 24, [0] * 24
        self.hour_sec = [[0.0, 0.0, 0.0] for _ in range(24)]   # 시간대별 파란(평상·강화), 빨간(비상·복구), 무응답·정지 초
        self.emergency = self.boost = self.boost_button = 0
        self.emergency_sec = 0.0
        self.events = deque(maxlen=10)

    def feed(self, row: dict) -> None:
        try:
            ts = datetime.fromisoformat(row["timestamp"])
        except (KeyError, TypeError, ValueError):
            return
        if ts < SINCE or (self.last_ts and ts <= self.last_ts):
            return
        before, self.last_ts, self.last_status = self.last_ts, ts, row.get("status")
        self.last_row = row
        if ts.date() != self.day:
            self.day = ts.date()
            self._reset_day()
            inc = 1.0
        else:
            inc = self._count_gap(ts, (ts - before).total_seconds(), row.get("status"))
        if self.first_ts is None:
            self.first_ts = ts
        self._feed_comm(ts, row)
        if ts < LADDER_V6_SINCE:
            return
        try:
            v = {k: int(row[k]) for k in FIELDS}
        except (KeyError, TypeError, ValueError):    # FAIL/PARTIAL 행의 빈 값
            self.hour_sec[ts.hour][2] += inc
            return

        joined = self.prev is not None and (ts - self.prev[0]).total_seconds() <= GAP_SEC
        plc = row.get("mode")
        if plc == "" and joined:             # 상태만 읽지 못한 행
            plc = self.prev[1]["plc"]
        v["plc"] = plc or None
        try:
            v["alarm"] = tuple(int(row[k]) for k in ALARM_WORDS)
        except (KeyError, TypeError, ValueError):       # 경고 열이 없는 옛 행, 일부만 읽힌 행
            v["alarm"] = None
        v["halt"] = plc in HALTED            # 운전 상태 열이 없는 이전 CSV는 운전 중으로 봄
        v["set"] = read_settings(row)
        v["PW0"], v["MW1"] = optional_word(row, "PW0"), optional_word(row, "MW1")
        phase = "stop" if v["halt"] else phase_of(v)
        self.hour_sec[ts.hour][2 if phase in ("stop", None) else 1 if phase in RED_PHASES else 0] += inc

        if joined and not v["halt"] and not self.prev[1]["halt"]:
            self._edges(ts, v, phase)
            self._check_fault(v, phase)
        else:
            self._mismatch = self._frozen = 0
            self._emergency_start = None     # 끊긴 뒤에는 비상이 언제 시작됐는지 모른다
            self.mode = None
        self._extend(ts, phase or "none", joined)
        self.commands.append((ts, v["PW2"]))
        while (ts - self.commands[0][0]).total_seconds() > FAN_CHECK_KEEP_SEC:
            self.commands.popleft()
        while self.presses and (ts - self.presses[0]).total_seconds() > WINDOW_SEC:
            self.presses.popleft()
        self.phase, self.prev = phase, (ts, v)

    def _feed_comm(self, ts, row):
        """수집기가 기록한 읽기 시간과 재시도 수. 열이 없는 옛 행은 건너뛴다."""
        try:
            ms, retry = int(row["read_ms"]), int(row["retry"])
        except (KeyError, TypeError, ValueError):
            return
        self.comm.append((ts, ms, retry, row.get("status")))
        self.retry_today += retry

    def _comm_state(self, now):
        while self.comm and (now - self.comm[0][0]).total_seconds() > WINDOW_SEC:
            self.comm.popleft()
        if not self.comm:
            return None
        ok = [ms for _, ms, _, st in self.comm if st == "OK"]      # 무응답 행의 대기 시간은 평균에서 뺀다
        return {"rows": len(self.comm), "avgMs": round(sum(ok) / len(ok)) if ok else None,
                "maxMs": max(ok) if ok else None, "retry": sum(x[2] for x in self.comm),
                "fail": sum(1 for x in self.comm if x[3] == "FAIL"),
                "retryToday": self.retry_today if self.day == now.date() else 0}

    def _count_gap(self, ts, sec, status) -> float:
        """오늘 수집 공백(수집기가 기록하지 않은 시간)과 PLC 무응답 시간을 더한다.

        이 행이 차지하는 시간(초)을 돌려준다. 공백이면 1초만이고, 나머지는 데이터 없음이 된다.
        """
        if sec <= MAX_ROW_SEC and status != "OK":
            self.fail_sec += sec              # PLC 응답을 기다리느라 걸린 시간
            if self._failing:                 # 이어지는 무응답은 한 구간으로
                self.last_fail = [ts, self.last_fail[1] + sec]
            else:
                self.last_fail, self._failing = [ts, sec], True
            return sec
        self._failing = False                 # 정상 행이나 공백이 오면 구간이 끝남
        if sec > GAP_SEC:
            self.gaps += 1
            self.gap_sec += sec - 1           # 수집 주기 1초를 뺀 시간
            self.last_gap = (ts, sec - 1)
            return 1.0
        return sec

    def _edges(self, ts, v, phase):
        """상태가 바뀐 행에서 횟수, 이력, 강화 방법을 기록한다."""
        old = self.phase
        if phase == old or phase in (None, "stop") or old in (None, "stop"):
            return
        if old == "emergency":
            self._close_emergency(ts)
        by = None
        if phase == "emergency":
            self.emergency += 1
            self.hour_emergency[ts.hour] += 1
            self._emergency_start = ts
        elif phase == "boost":
            by = self._boost_cause(ts, old)
            self.boost += 1
            self.hour_boost[ts.hour] += 1
            if by == "button":
                self.boost_button += 1
                self.presses.append(ts)
        self.mode = by
        self.events.appendleft({"t": _ms(ts), "to": phase, "by": by, "sec": None})

    def _boost_cause(self, ts, old):
        """직전 행의 T0001로 평상 시간이 다 찼는지 계산한다. 일찍 강화가 되었으면 강화 버튼(P00004)이다."""
        prev_ts, p = self.prev
        s = p["set"]
        if old != "normal" or not s:
            return None
        if not p["PW2"] & OUT_FX:            # 팬이 멈춘 평상은 시간이 흐르지 않으므로 버튼밖에 없다
            return "button"
        left = (s["normal"] - p["TW1"]) / 10 - (ts - prev_ts).total_seconds()
        return "timer" if left <= EARLY_SEC else "button"

    def _close_emergency(self, ts):
        if self._emergency_start is None:
            return
        sec = round((ts - self._emergency_start).total_seconds(), 1)
        self.emergency_sec += sec
        for e in self.events:                # 가장 최근의 비상 시작 기록에 지속 시간을 채운다
            if e["to"] == "emergency":
                e["sec"] = sec
                break
        self._emergency_start = None

    def _check_fault(self, v, phase):
        # 빨간불은 비상·복구에서만 켜진다. 출력은 M보다 먼저 읽혀 바뀌는 행에서 한 행 늦을 수 있다(3행 기준)
        known = phase not in (None, "stop")
        bad = known and bool(v["PW2"] & OUT_RED) != (phase in RED_PHASES)
        self._mismatch = self._mismatch + 1 if bad else 0
        # 타이머가 있는 상태에서는 그 타이머가 늘어야 한다. 평상은 팬이 돌 때만 센다. 비상은 타이머가 없다
        timer = TIMER_OF.get(phase)
        counting = timer and (phase != "normal" or v["PW2"] & OUT_FX)
        same = bool(counting) and self.phase == phase and v[timer] == self.prev[1][timer]
        self._frozen = self._frozen + 1 if same else 0

    def _extend(self, ts, phase, joined):
        if joined and self.segments:
            self.segments[-1][1] = ts
        if not joined or not self.segments or self.segments[-1][2] != phase:
            self.segments.append([ts, ts, phase])
        while self.segments and (ts - self.segments[0][1]).total_seconds() > WINDOW_SEC:
            self.segments.popleft()

    def _remaining(self):
        """지금 상태가 저절로 끝나기까지 남은 초. 비상(복구 버튼까지)과 팬이 멈춘 평상은 None."""
        v = self.prev[1]
        s = v["set"]
        timer = TIMER_OF.get(self.phase)
        if not s or not timer:
            return None
        if self.phase == "normal" and not v["PW2"] & OUT_FX:
            return None
        return max(0, s[self.phase] - v[timer]) / 10

    def _remote_emergency(self, v: dict):
        """원격으로 걸린 비상인가. 수집기가 PW·MW를 다른 순간에 읽어 한 줄 어긋날 수 있어 phase와 함께 본다."""
        if v["MW1"] is None:
            return None
        return self.phase == "emergency" and bool(v["MW1"] & M1_REMOTE_EMERGENCY)

    def state(self, now: datetime) -> dict:
        age = (now - self.last_ts).total_seconds() if self.last_ts else None
        if age is None:
            conn = "nodata"
        elif age > STALE_SEC:
            conn = "stopped"
        elif (self.last_status == "FAIL" or self.prev is None
              or (now - self.prev[0]).total_seconds() > STALE_SEC):   # PARTIAL만 계속되는 경우 포함
            conn = "plc_fail"
        else:
            conn = "ok"
        ok = conn == "ok"
        today = self.day == now.date()
        v = self.prev[1] if self.prev else None
        return {
            "now": _ms(now), "conn": conn,
            "last": _ms(self.last_ts) if self.last_ts else None,
            "plc": v["plc"] if ok else None,
            "phase": self.phase if ok else None,
            "mode": self.mode if ok and self.phase == "boost" else None,
            "fan": fan_stage(v["PW2"]) if ok else None,
            "switch": switch_of(v["PW0"]) if ok else None,
            "remoteEmergency": self._remote_emergency(v) if ok else None,
            "settings": {k: x / 10 for k, x in v["set"].items()} if ok and v["set"] else None,
            "remaining": self._remaining() if ok else None,
            "valueAt": _ms(self.prev[0]) if self.prev else None,
            "fault": ok and max(self._mismatch, self._frozen) >= FAULT_ROWS,
            "stats": {"emergency": self.emergency if today else 0,
                      "emergencySec": round(self.emergency_sec, 1) if today else 0.0,
                      "boost": self.boost if today else 0, "boostButton": self.boost_button if today else 0},
            "segments": [{"s": _ms(a), "e": _ms(b), "p": p} for a, b, p in self.segments],
            "presses": [_ms(t) for t in self.presses],
            "events": list(self.events) if today else [],
            "windowSec": WINDOW_SEC,
            "alarms": decode_alarms(v["alarm"]) if ok else None,
            "raw": raw_values(self.last_row),
            "comm": self._comm_state(now),
            "collect": {"gaps": self.gaps if today else 0, "gapSec": round(self.gap_sec, 1) if today else 0.0,
                        "failSec": round(self.fail_sec, 1) if today else 0.0,
                        "lastGap": ({"at": self.last_gap[0].strftime("%H:%M"), "sec": round(self.last_gap[1], 1),
                                     "ago": round((now - self.last_gap[0]).total_seconds())}
                                    if today and self.last_gap else None),
                        "lastFail": ({"at": self.last_fail[0].strftime("%H:%M"), "sec": round(self.last_fail[1], 1),
                                      "ago": round((now - self.last_fail[0]).total_seconds())}
                                     if today and self.last_fail else None)},
        }


RAW_META = ("timestamp", "status", "mode", "read_ms", "retry")   # 레지스터가 아닌 열


def raw_values(row: dict | None) -> dict | None:
    """원본 값 칸: 행의 레지스터 값을 CSV 헤더 순서대로. 읽지 못한 값은 None."""
    if row is None:
        return None
    values = []
    for k, x in row.items():
        if k in RAW_META:
            continue
        try:
            values.append([k, int(x)])
        except (TypeError, ValueError):
            values.append([k, None])
    return {"ts": row["timestamp"][11:23], "status": row.get("status") or "", "mode": row.get("mode") or "",
            "values": values}


HOUR_STATES = ("blue", "red", "down", "none")   # 파란(진입 가능), 빨간(진입 금지), 무응답·정지, 데이터 없음. 동점이면 앞쪽


def hour_states(t: Tracker, day: date, now: datetime | None = None) -> list:
    """시간대별 운영 상태(분)와 주된 상태. 오늘이면 아직 오지 않은 시간은 None."""
    ok = t.day == day
    out = []
    for h in range(24):
        if now is not None and now.date() == day and h > now.hour:
            out.append(None)
            continue
        span = now.minute * 60 + now.second if now is not None and now.date() == day and h == now.hour else 3600
        sec = t.hour_sec[h] if ok else [0.0, 0.0, 0.0]
        vals = [*sec, max(0.0, span - sum(sec))]
        main = HOUR_STATES[max(range(4), key=lambda i: (vals[i], -i))]
        out.append({**{k: round(x / 60) for k, x in zip(HOUR_STATES, vals)}, "main": main})
    return out


def day_summary(t: Tracker, day: date, now: datetime | None = None) -> dict:
    """하루 통계. 오늘 줄과 지난 날 줄이 같은 계산을 쓴다. now는 오늘 줄에만 준다."""
    ok = t.day == day
    gaps, gap_sec, fail_sec = (t.gaps, t.gap_sec, t.fail_sec) if ok else (0, 0.0, 0.0)
    v6_day = LADDER_V6_SINCE.date()
    return {"day": day.isoformat(), "label": day.strftime("%m/%d"),
            "v5": day < v6_day,                     # 하루 내내 v5 신호등이던 날: 상태 칸을 비운다
            "v6From": LADDER_V6_SINCE.strftime("%H:%M") if day == v6_day else None,   # 섞인 날: 이 시각부터 상태를 풀었다
            "emergency": t.emergency if ok else 0, "boost": t.boost if ok else 0,
            "boostButton": t.boost_button if ok else 0,
            "emergencySec": round(t.emergency_sec, 1) if ok else 0.0,
            "gaps": gaps, "gapSec": round(gap_sec, 1), "failSec": round(fail_sec, 1),
            "gapText": f"{gaps}회 · {_dur(gap_sec)}" if gaps else "없음",
            "failText": _dur(fail_sec) if fail_sec else "없음",
            "first": t.first_ts.strftime("%H:%M") if ok and t.first_ts else None,
            "last": t.last_ts.strftime("%H:%M") if ok and t.last_ts else None,
            "lastOk": t.prev[0].strftime("%H:%M") if t.prev and t.prev[0].date() == day else None,   # 마지막 정상 행
            "hourEmergency": list(t.hour_emergency) if ok else [0] * 24,
            "hourBoost": list(t.hour_boost) if ok else [0] * 24,
            "hourState": hour_states(t, day, now)}


def load_day(path: Path) -> Tracker:
    """날짜별 CSV 하나를 처음부터 계산한다(파일당 1~4초)."""
    t = Tracker()
    f = CsvFeed(path.parent, t)
    f.path = path
    f._read()
    return t


class DayHistory:
    """지난 날 통계. 별도 스레드가 계산해 파일에 저장하므로 화면 요청은 기다리지 않는다."""

    def __init__(self, data_dir: Path, store: Path):
        self.data_dir, self.store = data_dir, store
        self.lock = threading.Lock()
        self.days = self._load()
        self._thread = None

    def _load(self) -> dict:
        try:
            saved = json.loads(self.store.read_text(encoding="utf-8"))
            if saved["version"] != HISTORY_VERSION:
                return {}
            return {k: {"key": list(v["key"]), "stats": dict(v["stats"])} for k, v in saved["days"].items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}                         # 없거나 깨졌으면 다시 계산

    def _save(self) -> None:
        with self.lock:
            text = json.dumps({"version": HISTORY_VERSION, "days": self.days}, ensure_ascii=False)
        tmp = self.store.with_suffix(".tmp")
        try:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self.store)
        except OSError:
            pass                              # 저장하지 못하면 다음 시작 때 다시 계산

    def _files(self, today: date) -> dict:
        """오늘을 뺀 최근 날짜 파일. 이름 형식이 맞는 것만(보존 파일 제외)."""
        first = today - timedelta(days=HISTORY_DAYS - 1)
        try:
            names = os.listdir(self.data_dir)
        except OSError:
            return {}
        out = {}
        for n in names:
            m = DAY_FILE.fullmatch(n)
            if not m:
                continue
            try:
                day = datetime.strptime(m[1], "%Y%m%d").date()
            except ValueError:
                continue
            if first <= day < today:
                out[m[1]] = self.data_dir / n
        return out

    def update(self, today: date) -> bool:
        """바뀐 지난 날 파일을 다시 계산한다. 바뀐 것이 있으면 True."""
        files, changed = self._files(today), False
        for name, path in sorted(files.items()):
            try:
                st = path.stat()
            except OSError:
                continue
            key = [st.st_size, st.st_mtime_ns]
            with self.lock:
                cur = self.days.get(name)
            if cur and cur["key"] == key:
                continue
            stats = day_summary(load_day(path), datetime.strptime(name, "%Y%m%d").date())
            with self.lock:
                self.days[name] = {"key": key, "stats": stats}
            changed = True
        with self.lock:
            for name in [n for n in self.days if n not in files]:
                del self.days[name]
                changed = True
        if changed:
            self._save()
        return changed

    def get(self, today: date) -> list:
        out = []
        with self.lock:
            for name in sorted(self._files(today), reverse=True):
                entry = self.days.get(name)
                if entry:
                    out.append(entry["stats"])
                else:
                    day = datetime.strptime(name, "%Y%m%d").date()
                    out.append({"day": day.isoformat(), "label": day.strftime("%m/%d"), "pending": True})
        return out

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="day-history", daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while True:
            try:
                self.update(date.today())
            except Exception:                 # 계산이 실패해도 화면은 계속 동작
                pass
            time.sleep(HISTORY_SCAN_SEC)


def _numbers(nums: list) -> str:
    """[1, 2] → "1, 2", [1, 2, 3] → "1~3" (이어진 번호가 3개 이상이면 줄임)."""
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out += [f"{nums[i]}~{nums[j]}"] if j - i >= 2 else [str(n) for n in nums[i:j + 1]]
        i = j + 1
    return ", ".join(out)


def decode_alarms(words):
    """FW2~FW5 값을 에러·경고 이름 목록으로. 값이 없으면 None."""
    if words is None:
        return None
    result = {}
    for kind, label, cols in (("errors", "에러", ALARM_WORDS[:2]), ("warnings", "경고", ALARM_WORDS[2:])):
        names, groups, bits = [], {}, 0
        for col, word in zip(cols, words[:2] if kind == "errors" else words[2:]):
            for b in range(16):
                if not word >> b & 1:
                    continue
                bits += 1
                name = ALARM_BITS[col].get(b, f"알 수 없는 {label}(F000{col[2]} 비트 {b:X})")
                if isinstance(name, tuple):          # 고속링크·P2P 번호
                    if name[0] not in groups:
                        groups[name[0]] = []
                        names.append(name[0])
                    groups[name[0]].append(name[1])
                else:
                    names.append(name)
        result[kind] = [f"{n} {_numbers(groups[n])} 파라미터 이상" if n in groups else n for n in names]
        result["errorBits" if kind == "errors" else "warningBits"] = bits
    return result


def _ms(ts: datetime) -> int:
    return int(ts.timestamp() * 1000)


class CsvFeed:
    """날짜별 CSV에서 추가된 줄만 읽어 tracker(Tracker 또는 MotorTracker)에 전달한다."""

    def __init__(self, data_dir: Path, tracker, prefix: str = "plc"):
        self.data_dir, self.tracker, self.prefix = data_dir, tracker, prefix
        self.path, self.offset, self.header = None, 0, None

    def refresh(self, now: datetime) -> None:
        today = self.data_dir / f"{self.prefix}_{now:%Y%m%d}.csv"
        if self.path is not None and self.path != today:
            self._read()                      # 자정 직전에 남은 줄
        if self.path != today and today.exists():
            self.path, self.offset, self.header = today, 0, None
        if self.path is not None:
            self._read()

    def _read(self) -> None:
        try:
            if self.path.stat().st_size < self.offset:   # 파일이 새로 만들어짐
                self.offset, self.header = 0, None
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read()
        except OSError:
            return                            # 잠김·삭제 → 다음 요청에서 재시도
        end = data.rfind(b"\n") + 1           # 쓰다 만 마지막 줄은 남겨 둔다
        if not end:
            return
        self.offset += end
        lines = data[:end].decode("utf-8-sig", errors="replace").splitlines()
        for cells in csv.reader(lines):
            if not cells:
                continue
            if cells[0] == "timestamp":
                self.header = cells
            elif self.header and len(cells) == len(self.header):
                self.tracker.feed(dict(zip(self.header, cells)))


def run_direction(state: int):
    """인버터 상태 비트 1 정방향, 2 역방향(inverter.STATE_BITS). 가속·감속 중에도 함께 켜진다."""
    if state >> 2 & 1:
        return "reverse"
    if state >> 1 & 1:
        return "forward"
    return None


class MotorTracker:
    """인버터 기록(inv_*.csv)으로 모터의 지금 값과 최근 10분 주파수를 만든다.

    그래프 점은 값이 바뀔 때만 넣는다. 1초마다 보내는 응답이 정속 운전 중에 커지지 않게 하려는 것이다.
    값이 없는 곳(FAIL 행, 행이 끊긴 곳)에는 None을 넣어 선을 끊는다.
    """

    def __init__(self):
        self.points = deque()             # (시각, Hz 또는 None)
        self.last_ts = None
        self.last_ok = None               # (시각, 값 dict)
        self.last_failed = False
        self.inputs = deque()             # 최근 (시각, 입력 단자). PLC 지령 대조에 쓴다

    def feed(self, row: dict) -> None:
        try:
            ts = datetime.fromisoformat(row["timestamp"])
            ok = row["status"] == "OK"
            values = self._parse(row) if ok else None
        except (KeyError, ValueError):
            return                        # 깨진 행은 건너뛴다

        if self.last_ts and (ts - self.last_ts).total_seconds() > GAP_SEC:
            self._add_point(self.last_ts, None)       # 수집이 끊긴 곳에서 선을 끊는다
        self._add_point(ts, values["freqHz"] if ok else None)
        self.last_ts, self.last_failed = ts, not ok
        if ok:
            self.last_ok = (ts, values)
            if values["inputs"] is not None:
                self.inputs.append((ts, values["inputs"]))
        while self.inputs and (ts - self.inputs[0][0]).total_seconds() > FAN_CHECK_KEEP_SEC:
            self.inputs.popleft()

    @staticmethod
    def _parse(row: dict) -> dict:
        return {"freqHz": float(row["freq_hz"]), "currentA": float(row["current_a"]),
                "state": int(row["state"]), "trip": int(row["trip"]),
                "inputs": int(row["inputs"]) if row.get("inputs") else None}   # 입력 열이 비면 대조만 하지 않는다

    def _add_point(self, ts: datetime, hz) -> None:
        if self.points and self.points[-1][1] == hz:
            return
        self.points.append((ts, hz))

    def _window_points(self, now: datetime) -> list:
        """창 안의 점. 창 시작 전의 마지막 점은 창 시작 시각으로 당겨 남긴다(정속 운전이 10분을 넘어도 선이 있게)."""
        start = now - timedelta(seconds=WINDOW_SEC)
        while len(self.points) > 1 and self.points[1][0] <= start:
            self.points.popleft()
        return [[_ms(max(ts, start)), hz] for ts, hz in self.points]

    def state(self, now: datetime) -> dict:
        stale = self.last_ts is None or (now - self.last_ts).total_seconds() > STALE_SEC
        is_on = not stale and not self.last_failed
        points = self._window_points(now)
        if not is_on:
            if self.last_ts is None or (now - self.last_ts).total_seconds() > WINDOW_SEC:
                points = []                            # 창 안에 기록이 하나도 없음
            elif points and points[-1][1] is not None:
                points.append([_ms(self.last_ts), None])   # 꺼진 뒤의 값은 화면이 지어내지 않게 선을 닫는다

        result = {"conn": "ok" if is_on else "off", "freqHz": None, "currentA": None, "state": None,
                  "dir": None, "trip": None, "level": "none", "points": points,
                  "valueAt": _ms(self.last_ok[0]) if self.last_ok else None}
        if is_on:
            v = self.last_ok[1]
            result.update(freqHz=v["freqHz"], currentA=v["currentA"], state=state_name(v["state"]),
                          dir=run_direction(v["state"]),
                          trip=trip_names(v["trip"]) if v["trip"] else None, level=trip_level(v["trip"]))
        return result


def trip_level(trip: int) -> str:
    """저전압(LVT)만 있으면 주의. 인버터 전원을 끌 때 몇 초 나오는 값이라 고장처럼 보이지 않게 한다."""
    if not trip:
        return "good"
    return "warn" if trip == TRIP_LVT else "bad"


def read_backup_log(logs: Path):
    """(마지막 성공 시각, 마지막 시도가 실패인지). 기록 파일의 끝부분만 읽는다."""
    last_ok, failed = None, False
    for name in ("backup.log.1", "backup.log"):           # 회전된 이전 파일부터
        try:
            with open(logs / name, "rb") as f:
                f.seek(max(0, f.seek(0, os.SEEK_END) - BACKUP_LOG_TAIL))
                text = f.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        for m in BACKUP_LINE.finditer(text):
            if m[2] == "완료":
                last_ok, failed = datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S"), False
            else:
                failed = True
    return last_ok, failed


class SystemStatus:
    """백업, USB 메모리, 온도, 저장 공간. 위치는 모두 고정이며 요청 값으로 고르지 않는다."""

    def __init__(self, data_dir: Path, logs_dir: Path, on_pi: bool = ON_PI):
        self.data_dir, self.logs_dir, self.on_pi = data_dir, logs_dir, on_pi
        self.value, self.at = None, 0.0

    def get(self) -> dict:
        t = time.monotonic()
        if self.value is None or t - self.at >= STATUS_CACHE_SEC:
            self.value, self.at = self._read(), t
        return self.value

    def _read(self) -> dict:
        last_ok, failed = read_backup_log(self.logs_dir)
        temp = None
        if self.on_pi:
            try:
                temp = round(int(THERMAL.read_text()) / 1000, 1)
            except (OSError, ValueError):
                pass
        try:
            u = shutil.disk_usage(self.data_dir)
            disk = round(u.used / u.total * 100, 1)
        except (OSError, ZeroDivisionError):
            disk = None
        return {"onPi": self.on_pi, "backup": last_ok, "backupFailed": failed,
                "usb": os.path.ismount(USB_DIR) if self.on_pi else None, "temp": temp, "disk": disk}


def _dur(sec: float) -> str:
    sec = int(round(sec))
    if sec < 60:
        return f"{sec}초"
    if sec < 3600:
        return f"{sec // 60}분 {sec % 60}초"
    return f"{sec // 3600}시간 {sec % 3600 // 60}분"


def _card(name, main, sub, level):
    return {"name": name, "main": main, "sub": sub, "level": level}


def build_cards(st: dict, info: dict, now: datetime, public: bool = False) -> list:
    """상태 줄의 칸 4개. level: good(정상), warn(주의), bad(이상), none(알 수 없음).
    public(방문자)이고 장비가 꺼져 있으면 PLC·수집 칸을 고장처럼 보이지 않게 회색(none)으로 둔다."""
    conn, c = st["conn"], st["collect"]
    no_resp = f"오늘 무응답 {_dur(c['failSec'])}" if c["failSec"] else "오늘 무응답 없음"
    if conn == "ok":
        plc, alarms = st["plc"], st.get("alarms")
        level = "bad" if plc == "ERROR" else "warn" if plc == "STOP" else "good"
        lf = c.get("lastFail")
        if lf and lf["ago"] <= RECENT_SEC:       # 다시 켠 직후 1시간: 마지막 무응답 구간을 알림
            sub = f"{lf['at']} 복구 · {_dur(lf['sec'])} 무응답"
            level = "warn" if level == "good" else level
        elif c["failSec"]:                       # 지난 무응답은 날짜별 기록에서 본다(외출 때 전원을 끄는 운영)
            sub = "최근 1시간 무응답 없음"
        else:
            sub = no_resp
        if alarms and (alarms["errorBits"] or alarms["warningBits"]):
            sub = " · ".join(f"{name} {n}개" for name, n in (("에러", alarms["errorBits"]), ("경고", alarms["warningBits"])) if n)
            level = "bad" if alarms["errorBits"] or level == "bad" else "warn"
        plc_card = _card("PLC", plc or "운전 중", sub, level)
    elif conn == "plc_fail":
        plc_card = _card("PLC", "무응답", no_resp, "bad")
    else:
        plc_card = _card("PLC", "확인 불가", no_resp, "none")

    gaps = f"오늘 공백 {c['gaps']}회 · {_dur(c['gapSec'])}" if c["gaps"] else "오늘 공백 없음"
    lg = c.get("lastGap")
    if conn in ("ok", "plc_fail"):                # PLC가 답하지 않아도 수집기는 기록 중
        if lg and lg["ago"] <= RECENT_SEC:   # 지난 공백은 합계로만 보여 준다
            collect = _card("수집", "정상", f"{lg['at']} 공백 {_dur(lg['sec'])}", "warn")
        else:
            collect = _card("수집", "정상", gaps, "good")
    else:
        collect = _card("수집", "중단" if conn == "stopped" else "데이터 없음", gaps, "bad")

    on_pi, last = info["onPi"], info["backup"]
    if last is None:
        backup = _card("백업", "기록 없음", "백업이 실행된 적 없음", "bad")
    else:
        when = last.strftime("%H:%M" if last.date() == now.date() else "%m/%d %H:%M")
        limit = BACKUP_LIMIT_SEC[on_pi]
        if on_pi and info["usb"] is False:
            backup = _card("백업", when, "USB 메모리 없음", "bad")
        elif (now - last).total_seconds() > limit:
            backup = _card("백업", when, f"{limit // 3600}시간 넘게 성공 없음", "bad")
        elif info["backupFailed"]:
            backup = _card("백업", when, "마지막 시도 실패", "warn")
        else:
            backup = _card("백업", when, "USB 메모리 연결됨" if on_pi else "OneDrive", "good")

    temp, disk = info["temp"], info["disk"]
    t_lv = None if temp is None else "bad" if temp >= TEMP_BAD else "warn" if temp >= TEMP_WARN else "good"
    d_lv = None if disk is None else "bad" if disk >= DISK_BAD else "warn" if disk >= DISK_WARN else "good"
    order = ("good", "warn", "bad")
    levels = [x for x in (t_lv, d_lv) if x]
    device = _card("파이" if on_pi else "노트북",
                   "-" if temp is None else f"{temp:.0f}°C" + (" 높음" if t_lv != "good" else ""),
                   "저장 공간 -" if disk is None else f"저장 공간 {disk:.0f}%" + (" 부족" if d_lv != "good" else ""),
                   max(levels, key=order.index) if levels else "none")
    if public and conn in OFF_CONNS:
        plc_card, collect = {**plc_card, "level": "none"}, {**collect, "level": "none"}
    return [plc_card, collect, backup, device]


# 장비가 꺼져 있을 때 화면에서 다시 보여 줄 지난 운전 구간. 공개 화면이라 날짜·시각 입력은 받지 않고,
# 클라이언트는 이 목록의 번호(0부터)만 보낸다(N-2 플랜, 리더 결정 12/26)
REPLAY_CLIPS = (
    {"label": "12/26 16:07 현장 시험 (평상 1·2단, 원격)", "day": "20261226",
     "start": "16:07:30", "end": "16:24:00", "ladder": "v8"},
    {"label": "12/24 18:03 첫 v6 시험 (비상·강화·정지 버튼)", "day": "20261224",
     "start": "18:03:17", "end": "18:17:30", "ladder": "v6"},
)
REPLAY_CLIP_PARAM = re.compile(r"\d{1,2}")


def replay_paths(data_dir: Path, clip: dict) -> tuple[Path, Path]:
    return data_dir / f"plc_{clip['day']}.csv", data_dir / f"inv_{clip['day']}.csv"


def read_clip_rows(path: Path, clip: dict) -> list[dict]:
    """날짜별 CSV에서 구간(시작~끝, 초까지) 안의 행만 읽는다. 헤더와 칸 수가 다른 행은 건너뛴다."""
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        for cells in reader:
            if not header or len(cells) != len(header):
                continue
            if clip["start"] <= cells[0][11:19] <= clip["end"]:
                rows.append(dict(zip(header, cells)))
    return rows


def replay_frames(data_dir: Path, clip: dict) -> list[dict]:
    """지난 CSV를 실시간과 같은 계산(Tracker, MotorTracker)에 차례로 넣어 PLC 행마다 화면 상태 하나를 만든다."""
    plc_path, inv_path = replay_paths(data_dir, clip)
    plc_rows, inv_rows = read_clip_rows(plc_path, clip), read_clip_rows(inv_path, clip)
    plc, motor = Tracker(), MotorTracker()
    frames, next_inv = [], 0
    for row in plc_rows:
        plc.feed(row)
        while next_inv < len(inv_rows) and inv_rows[next_inv]["timestamp"] <= row["timestamp"]:
            motor.feed(inv_rows[next_inv])
            next_inv += 1
        try:
            ts = datetime.fromisoformat(row["timestamp"])
        except ValueError:
            continue
        frame = plc.state(ts)
        frame["motor"] = motor.state(ts)
        both_live = frame["conn"] == "ok" and frame["motor"]["conn"] == "ok"
        frame["fanCheck"] = fan_check(plc.commands, motor.inputs) if both_live else None
        frames.append(frame)
    return frames


class ReplayCache:
    """구간마다 처음 요청 때 한 번 계산해 gzip 바이트로 둔다(구간당 약 50KB, 목록 길이만큼만).

    구간마다 잠금을 따로 둔다. 실시간 화면의 Dashboard.lock은 잡지 않으므로 계산하는 몇 초 동안에도
    /api/state는 기다리지 않고, 같은 구간을 동시에 처음 요청하면 한 번만 계산한다.
    """

    def __init__(self, data_dir: Path, clips=REPLAY_CLIPS, build=replay_frames):
        self.data_dir, self.clips, self.build = data_dir, clips, build
        self.locks = [threading.Lock() for _ in clips]
        self.gz = [None] * len(clips)

    def available(self) -> list[dict]:
        """CSV가 둘 다 있는 구간만 화면 목록에 낸다(데이터가 없는 공개본·개발 폴더에서는 빈 목록)."""
        return [{"clip": n, "label": c["label"], "ladder": c["ladder"]}
                for n, c in enumerate(self.clips) if all(p.exists() for p in replay_paths(self.data_dir, c))]

    def get(self, n: int) -> bytes | None:
        """gzip으로 줄인 프레임 목록 JSON. 번호가 범위 밖이거나 파일·행이 없으면 None."""
        if not 0 <= n < len(self.clips):
            return None
        with self.locks[n]:
            if self.gz[n] is None:
                self.gz[n] = self._compute(self.clips[n])
            return self.gz[n] or None

    def _compute(self, clip: dict) -> bytes:
        try:
            frames = self.build(self.data_dir, clip)
        except OSError:
            return b""                        # 파일이 없거나 잠김 → 빈 값으로 기억(다음 재시작 때 다시 봄)
        if not frames:
            return b""
        body = json.dumps({**clip, "frames": frames}, ensure_ascii=False).encode()
        return gzip.compress(body, 6)


class Dashboard:
    def __init__(self, data_dir: Path, logs_dir: Path | None = None):
        self.lock = threading.Lock()
        self.tracker = Tracker()
        self.feed = CsvFeed(data_dir, self.tracker)
        self.motor = MotorTracker()
        self.motor_feed = CsvFeed(data_dir, self.motor, prefix="inv")
        logs_dir = logs_dir or data_dir.parent / "logs"
        self.system = SystemStatus(data_dir, logs_dir)
        self.days = DayHistory(data_dir, logs_dir / "day_stats.json")
        self.replays = ReplayCache(data_dir)

    def state(self, viewer: str = "operator") -> dict:
        """viewer: public(공개 주소 방문자) 또는 operator(내부·이 PC). 복구 명령은 운영자에게만 보낸다."""
        with self.lock:
            now = datetime.now()
            self.feed.refresh(now)
            st = self.tracker.state(now)
            st["cards"] = build_cards(st, self.system.get(), now, public=viewer == "public")
            self.motor_feed.refresh(now)
            st["motor"] = self.motor.state(now)
            both_live = st["conn"] == "ok" and st["motor"]["conn"] == "ok"
            st["fanCheck"] = fan_check(self.tracker.commands, self.motor.inputs) if both_live else None
            st["onPi"] = self.system.on_pi
            st["viewer"] = viewer
            st["replays"] = self.replays.available()
            if viewer == "operator":
                st["cmd"] = CMD_PI if self.system.on_pi else f"cd {BASE_DIR}; python collector.py"
            return st

    def history(self) -> dict:
        with self.lock:
            now = datetime.now()
            self.feed.refresh(now)
            today = {**day_summary(self.tracker, now.date(), now), "today": True}
        self.days.start()
        return {"days": [today] + self.days.get(now.date())}


class PhoneAccess:
    """휴대폰 접속용 PIN과 쿠키 값. 처음 실행할 때 무작위로 만들어 파일에 보관한다."""

    MAX_FAIL = 5         # 한 접속자가 연속으로 이만큼 틀리면
    LOCK_SEC = 60.0      # 그 접속자는 이 시간 동안 입력을 받지 않음
    MAX_CLIENTS = 1024   # 실패 기록을 기억할 접속자 수(넘으면 오래된 것부터 잊음)
    COOKIE = "plc_dash"
    COOKIE_SEC = 30 * 24 * 3600

    def __init__(self, path: Path):
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.pin, self.token = str(saved["pin"]), str(saved["token"])
            if len(self.pin) != 6 or len(self.token) < 32:
                raise ValueError("길이 오류")
        except (OSError, ValueError, KeyError, TypeError):
            self.pin, self.token = f"{secrets.randbelow(10 ** 6):06d}", secrets.token_hex(32)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"pin": self.pin, "token": self.token}), encoding="utf-8")
        self._lock = threading.Lock()
        self._clients = OrderedDict()   # 접속자 → [연속 실패 수, 잠금 끝(monotonic)]

    def check_pin(self, pin: str, client: str = "") -> str:
        """ok / wrong / locked. 잠금은 접속자(client)마다 따로 센다."""
        with self._lock:
            now = time.monotonic()
            rec = self._clients.pop(client, None) or [0, 0.0]
            if now < rec[1]:
                self._remember(client, rec)
                return "locked"
            if hmac.compare_digest(pin.encode(), self.pin.encode()):
                return "ok"                           # 성공하면 그 접속자 기록을 지움
            rec[0] += 1
            if rec[0] < self.MAX_FAIL:
                self._remember(client, rec)
                return "wrong"
            self._remember(client, [0, now + self.LOCK_SEC])
            return "locked"

    def _remember(self, client: str, rec: list) -> None:
        self._clients[client] = rec                   # 가장 최근 접속자로 맨 뒤에 둔다
        while len(self._clients) > self.MAX_CLIENTS:
            self._clients.popitem(last=False)

    def check_cookie(self, header) -> bool:
        try:
            morsel = SimpleCookie(header or "").get(self.COOKIE)
        except CookieError:
            return False
        return morsel is not None and hmac.compare_digest(morsel.value.encode(), self.token.encode())


PIN_PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>신호등 대시보드</title>
<style>:root{color-scheme:light dark}body{font:18px system-ui,sans-serif;max-width:320px;margin:20vh auto;padding:0 20px}
h1{font-size:22px}input,button{font:inherit;width:100%%;box-sizing:border-box;padding:12px;margin-top:12px}</style></head>
<body><h1>신호등 대시보드</h1><form method="post" action="/login"><label for="pin">PIN 6자리</label>
<input id="pin" name="pin" type="password" inputmode="numeric" maxlength="6" autocomplete="off" required autofocus>
<button>확인</button></form><p role="alert">%s</p></body></html>"""


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # Windows에서는 켜면 같은 포트로 중복 실행되고, 리눅스에서는 꺼 두면 재시작 직후 포트를 열지 못한다
    allow_reuse_address = os.name != "nt"


def is_public_host(host: str | None) -> bool:
    """공개 주소로 온 요청인가. public_host가 비어 있으면 Host가 빈 요청도 공개 주소로 치지 않는다."""
    return bool(PUBLIC_HOST) and host == PUBLIC_HOST


def render_page() -> bytes:
    """dashboard.html의 자리표시에 원격 제어 주소를 넣는다. 주소가 없으면 원격 제어 탭을 숨긴다."""
    page = (BASE_DIR / "dashboard.html").read_text(encoding="utf-8")
    page = page.replace("__REMOTE_URL__", html.escape(REMOTE_URL, quote=True))   # 정규식으로 이미 거르지만 한 번 더
    page = page.replace("__REMOTE_HIDDEN__", "" if REMOTE_URL else " hidden")
    return page.encode()


def make_server(port: int, data_dir: Path, access: PhoneAccess | None = None, host: str | None = None,
                public: bool = False) -> Server:
    """access도 public도 없으면 이 PC에서만 열린다. public이면 PIN 없이 누구나 본다(포트폴리오 공개)."""
    dash = Dashboard(data_dir)

    class Handler(BaseHTTPRequestHandler):
        timeout = 10                          # 요청을 보내지 않는 연결 정리

        def _check_host(self) -> bool:
            """Host가 실제 접속된 주소이거나, PIN 모드·공개 모드일 때 공개 주소(터널)인지 확인한다."""
            ip, port = self.connection.getsockname()[:2]
            names = (ip, "localhost") if ip == "127.0.0.1" else (ip,)
            host = self.headers.get("Host")
            return host in [f"{n}:{port}" for n in names] or ((access is not None or public) and is_public_host(host))

        def _viewer(self) -> str:
            """공개 주소이거나 Cloudflare를 거친 요청이면 방문자. 내부 사용자가 헤더를 넣어도 자기 화면만 낮아진다."""
            if self.headers.get("Host") == PUBLIC_HOST or any(self.headers.get(h) is not None for h in CF_HEADERS):
                return "public"
            return "operator"

        def _tunnel(self) -> bool:
            """파이 안의 cloudflared가 공개 주소로 받아 넘긴 요청인가."""
            return self.client_address[0] == TUNNEL_PEER and is_public_host(self.headers.get("Host"))

        def _client(self) -> str:
            """PIN 잠금을 셀 접속자. 터널(127.0.0.1)에서 온 요청만 Cloudflare가 넣은 실제 주소를 믿는다."""
            peer = self.client_address[0]
            if peer == TUNNEL_PEER:
                try:
                    ip = ipaddress.ip_address(self.headers.get("Cf-Connecting-IP", "").strip())
                except ValueError:
                    return peer               # 헤더가 없거나 이상하면 127.0.0.1 하나로 묶는다
                if ip.version == 6:           # IPv6는 한 집이 /64를 통째로 쓰므로 주소를 바꿔 가며 피하지 못하게 묶는다
                    return str(ipaddress.ip_network(f"{ip}/64", strict=False))
                return str(ip)
            return peer

        def do_GET(self):
            if not self._check_host():
                return self._send(403, "text/plain; charset=utf-8", b"forbidden")
            # PIN이 켜져 있으면 어디서 오든(파이 자신, 터널 포함) 쿠키가 있어야 한다
            allowed = access is None or access.check_cookie(self.headers.get("Cookie"))
            if self.path == "/":
                if not allowed:
                    return self._send_pin(200, "")
                return self._send(200, "text/html; charset=utf-8", render_page())
            if self.path == "/api/state":
                if not allowed:
                    return self._send(401, "text/plain; charset=utf-8", b"unauthorized")
                return self._send(200, "application/json; charset=utf-8",
                                  json.dumps(dash.state(self._viewer())).encode())
            if self.path == "/api/history":
                if not allowed:
                    return self._send(401, "text/plain; charset=utf-8", b"unauthorized")
                return self._send(200, "application/json; charset=utf-8",
                                  json.dumps(dash.history(), ensure_ascii=False).encode())
            if urlsplit(self.path).path == "/api/replay":
                if not allowed:
                    return self._send(401, "text/plain; charset=utf-8", b"unauthorized")
                return self._send_replay()
            self._send(404, "text/plain; charset=utf-8", b"not found")

        def _send_replay(self):
            """지난 운전 구간 하나의 프레임 목록. 입력은 목록 번호(clip=0부터) 하나뿐이다."""
            param = parse_qs(urlsplit(self.path).query).get("clip", [""])[0]
            body = dash.replays.get(int(param)) if REPLAY_CLIP_PARAM.fullmatch(param) else None
            if body is None:
                return self._send(404, "text/plain; charset=utf-8", b"not found")
            if "gzip" in self.headers.get("Accept-Encoding", ""):
                return self._send(200, "application/json; charset=utf-8", body,
                                  {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
            self._send(200, "application/json; charset=utf-8", gzip.decompress(body), {"Vary": "Accept-Encoding"})

        def do_POST(self):
            body = self._read_body()
            if not self._check_host():
                return self._send(403, "text/plain; charset=utf-8", b"forbidden")
            if access is None or self.path != "/login":
                return self._send(404, "text/plain; charset=utf-8", b"not found")
            origins = [None, f"http://{self.headers['Host']}"]
            if is_public_host(self.headers["Host"]):
                origins.append(f"https://{PUBLIC_HOST}")
            if self.headers.get("Origin") not in origins:
                return self._send(403, "text/plain; charset=utf-8", b"forbidden")
            if body is None:
                return self._send(400, "text/plain; charset=utf-8", b"bad request")
            form = parse_qs(body.decode("ascii", "replace"))
            result = access.check_pin(form.get("pin", [""])[0], self._client())
            if result == "ok":
                secure = "; Secure" if self._tunnel() else ""     # 내부 http 접속에 붙이면 쿠키가 저장되지 않음
                return self._send(303, "text/plain; charset=utf-8", b"", {
                    "Location": "/",
                    "Set-Cookie": f"{access.COOKIE}={access.token}; Max-Age={access.COOKIE_SEC}; "
                                  f"Path=/; HttpOnly; SameSite=Strict{secure}"})
            if result == "locked":
                return self._send_pin(429, "여러 번 틀려 잠겼습니다. 1분 뒤 다시 입력하세요.")
            self._send_pin(401, "PIN이 맞지 않습니다.")

        def _read_body(self):
            """거절할 요청이라도 본문을 먼저 읽는다. 받은 데이터를 남긴 채 닫으면 OS가 RST를 보내
            상대가 거절 응답을 읽기 전에 연결이 끊길 수 있다. 너무 길면 읽지 않는다(끊겨도 되는 요청)."""
            size = self.headers.get("Content-Length", "")
            if not (size.isascii() and size.isdigit()) or int(size) > MAX_DRAIN_BYTES:
                return None
            body = self.rfile.read(int(size))
            return body if len(body) <= MAX_PIN_FORM_BYTES else None

        def _send_pin(self, code, message):
            self._send(code, "text/html; charset=utf-8", (PIN_PAGE % message).encode())

        def _send(self, code, ctype, body, headers=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                             f"connect-src 'self'; frame-src {frame_sources()}; form-action 'self'; base-uri 'none'; "
                             "frame-ancestors 'none'")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
            except ConnectionError:
                pass                          # 브라우저가 먼저 닫음

        def log_message(self, *args):
            pass                              # 1초마다 찍히는 요청 로그 생략

    return Server((host or ("0.0.0.0" if access or public else "127.0.0.1"), port), Handler)


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="신호등 실시간 대시보드 (읽기 전용)")
    ap.add_argument("--port", type=int, default=8765)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--lan", action="store_true", help="같은 공유기의 휴대폰에서도 접속 (PIN 필요)")
    mode.add_argument("--public", action="store_true", help="PIN 없이 누구나 보기 (공유기 안 + 공개 주소, 포트폴리오용)")
    args = ap.parse_args(argv)
    if (args.public or args.lan) and not PUBLIC_HOST:
        print("site.json에 public_host가 없어 공개 주소(터널) 요청은 403이 됩니다", file=sys.stderr)
    try:
        access = PhoneAccess(BASE_DIR / "logs" / "phone_access.json") if args.lan else None
        srv = make_server(args.port, BASE_DIR / "data", access, public=args.public)
    except OSError as e:
        print(f"서버 시작 실패(포트 {args.port}이 이미 사용 중인지 확인): {e}", file=sys.stderr)
        return 2
    print(f"대시보드: http://127.0.0.1:{args.port}  (종료: Ctrl+C)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
