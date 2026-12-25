"""
PLC 문제 알림 메일 (라즈베리파이에서 plc-alert.timer가 5분마다 실행)

수집 멈춤, PLC 무응답·정지·에러·경고, 원격 제어(plc-remote) 읽기 실패, 백업 실패, USB 메모리, 온도, 저장 공간, 파이 재시작을 확인해
상태가 바뀔 때만 Gmail로 본인에게 메일을 보낸다. 수집기·대시보드와 따로 돌아간다.

  python3 alert.py           한 번 확인하고, 바뀐 것이 있으면 메일
  python3 alert.py --test    시험 메일 1통

메일 계정은 ~/.config/plc-alert/smtp.json (권한 600, 사용자가 직접 작성):
  {"from": "보내는 주소", "to": "받는 주소", "password": "Gmail 앱 비밀번호"}
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import logging.handlers
import os
import shutil
import smtplib
import ssl
import sys
import urllib.request
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import dashboard as d
from site_config import load_site

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR, LOGS_DIR = BASE_DIR / "data", BASE_DIR / "logs"
CONFIG = Path.home() / ".config" / "plc-alert" / "smtp.json"
STATE = LOGS_DIR / "alert_state.json"
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465
STALE_SEC = 180                 # 이 시간 넘게 새 행이 없으면 수집 멈춤
FAIL_MIN_ROWS = 10              # 최근 STALE_SEC 동안 FAIL 행이 이만큼 넘고 모두 FAIL이면 PLC 무응답
TAIL_BYTES = 256 * 1024         # CSV 끝부분만 읽음(3분치는 약 20KB)
MAX_PER_HOUR = 6
REMOTE_STATE_URL = "http://127.0.0.1:8767/api/state"   # 같은 파이의 plc-remote(채널 1). urllib가 보내는 Host(127.0.0.1:8767)를 허용함
REMOTE_TIMEOUT_SEC = 3
REMOTE_STALE_SEC = 300          # plc-remote가 이 시간 넘게 못 읽으면 알림. 수집기 무응답 기준(STALE_SEC)보다 넉넉히
COLLECTOR_FRESH_SEC = 10        # 수집기 가장 최근 행이 이 시간 안의 OK일 때만 원격을 본다(PLC 전원을 끄는 순간 오알림 방지)
USB_DEVICES = Path("/sys/bus/usb/devices")
CH340_ID = ("1a86", "7523")     # USB-RS485 변환기 (collector.py의 CH340_ID와 같은 값)
SITE = load_site()              # 파이 ssh 접속 이름, 집 안 대시보드 주소(저장소 밖 값)

log = logging.getLogger("alert")


def on_pi(command: str) -> str:
    """노트북에서 그대로 붙여 넣을 명령. ssh 접속 이름을 모르면 파이에서 실행하라고 쓴다."""
    return f"ssh {SITE['pi_ssh']} {command}" if SITE.get("pi_ssh") else f"파이에서 {command}"


def adapter_msg() -> str:
    return ("USB 변환기 안 보임: 파이에 CH340(1a86:7523)이 없음\n"
            "  ① 변환기 USB 커넥터를 확인하고 다시 꽂기\n"
            f"  ② 1분 뒤에도 수집이 안 되면 파이 재부팅: {on_pi('sudo reboot')}\n"
            "     (12/15 사례: 다시 꽂아도 파이 USB 허브가 새 장치를 못 받음 → 재부팅으로 해결)")


def footer_lines() -> list:
    """메일 끝에 붙는 대시보드 주소와 상태 확인 명령."""
    lines = [f"대시보드: {SITE['dash_url']}"] if SITE.get("dash_url") else []
    return lines + [f"상태 확인: {on_pi('./plc-collector/pi_service.sh status')}"]


class ConfigError(Exception):
    pass


# ---------------------------------------------------------------- 확인
def read_tail(path: Path) -> tuple[list[str], list[list[str]]]:
    """(마지막 헤더, 그 헤더 뒤의 끝부분 행들). 헤더가 파일 중간에 바뀌어도 마지막 것을 쓴다."""
    data = path.read_bytes()
    at = data.rfind(b"\ntimestamp,") + 1
    if not at:
        at = 3 if data.startswith(b"\xef\xbb\xbftimestamp,") else 0
    head_end = data.find(b"\n", at)
    if head_end < 0:
        return [], []
    header = next(csv.reader([data[at:head_end].decode("utf-8", errors="replace").rstrip("\r")]))
    start = max(head_end + 1, len(data) - TAIL_BYTES)
    lines = data[start:].decode("utf-8", errors="replace").splitlines()
    if start > head_end + 1:
        lines = lines[1:]                                   # 잘린 첫 줄 버림
    rows = [r for r in csv.reader(lines) if r and r[0] != "timestamp"]
    return header, rows


def _csv_problems(now: datetime, data_dir: Path) -> tuple[dict, tuple | None]:
    """CSV로 본 문제와, 수집기의 가장 최근 행 (시각, status). 행이 없으면 None."""
    out = {}
    path = data_dir / f"plc_{now:%Y%m%d}.csv"
    if not path.exists() and now - now.replace(hour=0, minute=0, second=0, microsecond=0) < timedelta(seconds=STALE_SEC):
        path = data_dir / f"plc_{now - timedelta(days=1):%Y%m%d}.csv"     # 자정 직후
    try:
        header, rows = read_tail(path)
    except (OSError, csv.Error):
        header, rows = [], []
    parsed = []
    for r in rows:
        try:
            parsed.append((datetime.fromisoformat(r[0]), dict(zip(header, r))))
        except (ValueError, IndexError):
            continue
    if not parsed:
        out["collect"] = ("", "수집 멈춤: 오늘 기록 없음")
        return out, None
    last_ts = parsed[-1][0]
    latest = (last_ts, parsed[-1][1].get("status"))
    age = (now - last_ts).total_seconds()
    if age > STALE_SEC:
        out["collect"] = ("", f"수집 멈춤: 마지막 기록 {last_ts:%H:%M:%S} ({d._dur(age)} 전)")
        return out, latest

    recent = [v for ts, v in parsed if (now - ts).total_seconds() <= STALE_SEC]
    if len(recent) >= FAIL_MIN_ROWS and all(v.get("status") == "FAIL" for v in recent):
        out["plc_fail"] = ("", f"PLC 무응답: {STALE_SEC // 60}분 넘게 응답 없음 (전원, 배선 확인)")
        return out, latest

    ok = [v for v in recent if v.get("status") == "OK"]
    if not ok:
        return out, latest
    last = ok[-1]
    mode = last.get("mode", "")
    if mode in ("STOP", "ERROR"):
        out["plc_mode"] = (mode, f"PLC 운전 상태: {mode}")
    try:
        words = tuple(int(last[w]) for w in d.ALARM_WORDS)
    except (KeyError, ValueError):
        return out, latest
    alarms = d.decode_alarms(words)
    if alarms["errors"]:
        out["plc_error"] = ("|".join(alarms["errors"]), "PLC 에러: " + ", ".join(alarms["errors"]))
    if alarms["warnings"]:
        out["plc_warn"] = ("|".join(alarms["warnings"]), "PLC 경고: " + ", ".join(alarms["warnings"]))
    return out, latest


def fetch_remote_state() -> dict | None:
    """plc-remote의 /api/state. 답하지 않거나 JSON이 아니면 None."""
    try:
        with urllib.request.urlopen(REMOTE_STATE_URL, timeout=REMOTE_TIMEOUT_SEC) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        return None


def remote_problem(now: datetime, state: dict | None) -> tuple | None:
    """plc-remote(채널 1)가 REMOTE_STALE_SEC 넘게 PLC를 못 읽으면 (비교값, 설명)."""
    if not isinstance(state, dict):
        return ("", "원격 제어 응답 없음: plc-remote 서비스가 답하지 않음 (pi_service.sh status로 확인)")
    if state.get("conn"):
        return None
    last = _last_read_at(now, state.get("lastRead"))
    if last and (now - last).total_seconds() <= REMOTE_STALE_SEC:
        return None                                   # 잠깐 실패(plc-remote가 30초마다 포트를 다시 열어 복구)
    when = f"{last:%H:%M:%S}" if last else "없음"
    return ("", f"원격 제어 PLC 읽기 실패: 마지막 읽기 {when} (채널 1 배선·변환기 확인. 수집기는 정상)")


def _last_read_at(now: datetime, hms: str | None) -> datetime | None:
    """lastRead는 날짜 없는 "HH:MM:SS". 지금보다 뒤면 어제 시각이다(자정 경계)."""
    try:
        t = datetime.strptime(hms, "%H:%M:%S").time()
    except (TypeError, ValueError):
        return None
    at = datetime.combine(now.date(), t)
    return at - timedelta(days=1) if at > now else at


def _collector_reading(now: datetime, latest: tuple | None) -> bool:
    """수집기(채널 2)의 가장 최근 행이 COLLECTOR_FRESH_SEC 안의 OK인가."""
    if latest is None:
        return False
    ts, status = latest
    return status == "OK" and (now - ts).total_seconds() <= COLLECTOR_FRESH_SEC


def count_ch340(usb_devices: Path) -> int | None:
    """파이에 연결된 CH340 개수. 장치 목록 폴더가 없으면(윈도우 등) None = 모름."""
    if not usb_devices.is_dir():
        return None
    n = 0
    try:
        devs = list(usb_devices.iterdir())
    except OSError:
        return None
    for dev in devs:
        try:
            vid = (dev / "idVendor").read_text().strip()
            pid = (dev / "idProduct").read_text().strip()
        except OSError:                                     # 인터페이스 폴더(1-1.3:1.0 등)나 읽는 중 분리
            continue
        n += (vid, pid) == CH340_ID
    return n


def check(now: datetime, data_dir: Path = DATA_DIR, logs_dir: Path = LOGS_DIR,
          usb_dir: Path = d.USB_DIR, thermal: Path = d.THERMAL, usb_devices: Path = USB_DEVICES) -> dict:
    """지금 있는 문제 {키: (비교값, 설명)}. 비교값이 바뀌면 새 문제로 본다."""
    out, latest = _csv_problems(now, data_dir)
    if "collect" in out and count_ch340(usb_devices) == 0:
        out["adapter"] = ("", adapter_msg())
    if _collector_reading(now, latest):               # PLC가 켜져 답하는데 채널 1만 못 읽는 경우(12/19~23 SG 선 빠짐)
        problem = remote_problem(now, fetch_remote_state())
        if problem:
            out["remote"] = problem

    last_ok, failed = d.read_backup_log(logs_dir)
    limit = d.BACKUP_LIMIT_SEC[True]
    if last_ok is None:
        out["backup"] = ("", "백업: 성공 기록 없음")
    elif failed:
        out["backup"] = ("", f"백업 실패: 마지막 시도 실패 (마지막 성공 {last_ok:%m/%d %H:%M})")
    elif (now - last_ok).total_seconds() > limit:
        out["backup"] = ("", f"백업 실패: {limit // 3600}시간 넘게 성공 못 함 (마지막 성공 {last_ok:%m/%d %H:%M})")

    if not os.path.ismount(usb_dir):
        out["usb"] = ("", f"USB 메모리가 연결되지 않음 ({usb_dir})")
    try:
        temp = int(thermal.read_text()) / 1000
        if temp >= d.TEMP_BAD:
            out["temp"] = ("", f"파이 온도 {temp:.0f}°C (기준 {d.TEMP_BAD}°C)")
    except (OSError, ValueError):
        pass
    try:
        u = shutil.disk_usage(data_dir)
        used = u.used / u.total * 100
        if used >= d.DISK_BAD:
            out["disk"] = ("", f"저장 공간 {used:.0f}% 사용 (기준 {d.DISK_BAD}%)")
    except OSError:
        pass
    return out


# ---------------------------------------------------------------- 상태
def load_state(path: Path) -> dict:
    try:
        s = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(s, dict):
            return s
    except (OSError, ValueError):
        pass
    return {}


def save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def boot_id() -> str:
    try:
        return BOOT_ID.read_text().strip()
    except OSError:
        return ""


def boot_time(now: datetime) -> datetime | None:
    try:
        up = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return now - timedelta(seconds=up)


def compose(now: datetime, problems: dict, notified: dict, events: list) -> tuple[str, str] | None:
    """보낼 메일 (제목, 본문). 보낼 것이 없으면 None."""
    new = [k for k in problems if notified.get(k) != problems[k][0]]
    resolved = [k for k in notified if k not in problems]
    if not new and not resolved and not events:
        return None
    if new:
        first = problems[new[0]][1].split(":")[0]
        subject = f"[PLC 알림] {first}" + (f" 외 {len(new) - 1}건" if len(new) > 1 else "")
    elif resolved and not problems:
        subject = "[PLC 알림] 모두 해결"
    elif resolved:
        subject = f"[PLC 알림] 일부 해결 (남은 문제 {len(problems)}건)"
    else:
        subject = "[PLC 알림] " + events[0].split(":")[0]
    lines = [f"{now:%Y-%m-%d %H:%M} 확인", ""]
    if new:
        lines += ["■ 새 문제"] + [f"- {problems[k][1]}" for k in new] + [""]
    still = [k for k in problems if k not in new]
    if still:
        lines += ["■ 계속되는 문제"] + [f"- {problems[k][1]}" for k in still] + [""]
    if resolved:
        lines += ["■ 해결됨"] + [f"- {NAMES.get(k, k)}" for k in resolved] + [""]
    if events:
        lines += ["■ 알림"] + [f"- {e}" for e in events] + [""]
    if not problems:
        lines += ["지금 확인된 문제는 없습니다.", ""]
    lines += footer_lines()
    return subject, "\n".join(lines) + "\n"


NAMES = {"collect": "수집 멈춤", "plc_fail": "PLC 무응답", "plc_mode": "PLC 운전 상태", "plc_error": "PLC 에러",
         "plc_warn": "PLC 경고", "adapter": "USB 변환기", "remote": "원격 제어 읽기", "backup": "백업", "usb": "USB 메모리", "temp": "파이 온도", "disk": "저장 공간"}


# ---------------------------------------------------------------- 메일
def load_config(path: Path = CONFIG) -> dict:
    try:
        st = path.stat()
    except FileNotFoundError:
        raise ConfigError(f"설정 없음: {path}") from None
    if os.name != "nt" and st.st_mode & 0o077:
        raise ConfigError(f"설정 파일 권한이 넓음(다른 사용자가 읽을 수 있음): chmod 600 {path}")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"설정 파일을 읽을 수 없음: {type(e).__name__}") from None
    if not isinstance(cfg, dict) or not all(isinstance(cfg.get(k), str) and cfg[k] for k in ("from", "to", "password")):
        raise ConfigError("설정 파일에 from, to, password가 모두 있어야 함")
    return cfg


def send_mail(cfg: dict, subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = cfg["from"], cfg["to"], subject
    msg.set_content(body)
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ssl.create_default_context(), timeout=30) as s:
        s.login(cfg["from"], cfg["password"].replace(" ", ""))
        s.send_message(msg)


# ---------------------------------------------------------------- 한 번 실행
def run(now: datetime, state_path: Path = STATE, config_path: Path = CONFIG, sender=send_mail, **paths) -> str:
    """확인 → 바뀐 것이 있으면 메일. 결과 한 줄을 돌려준다(로그용)."""
    state = load_state(state_path)
    problems = check(now, **paths)
    events = list(state.get("events", []))

    bid = boot_id()
    if bid and state.get("boot_id") and bid != state["boot_id"]:
        bt = boot_time(now)
        prev = state.get("last_check", "")
        events.append(f"파이 재시작: {bt:%m/%d %H:%M} 켜짐" if bt else "파이 재시작")
        if prev:
            events[-1] += f" (그 전 마지막 확인 {prev[5:16].replace('-', '/').replace('T', ' ')})"
    state["boot_id"] = bid or state.get("boot_id", "")
    state["last_check"] = now.isoformat(timespec="seconds")

    notified = state.get("notified")
    first_run = notified is None
    notified = notified or {}
    mail = None if first_run and not problems and not events else compose(now, problems, notified, events)
    result = "변화 없음"
    if mail:
        sent = [t for t in state.get("sent", []) if now - datetime.fromisoformat(t) < timedelta(hours=1)]
        if len(sent) >= MAX_PER_HOUR:
            result = f"보류: 1시간에 {MAX_PER_HOUR}통을 넘음"
        else:
            subject, body = mail
            if len(sent) == MAX_PER_HOUR - 1:
                body += "\n알림이 많아 1시간 동안 메일을 멈춥니다. 그 사이 변화는 다음 메일에 합쳐 보냅니다.\n"
            try:
                sender(load_config(config_path), subject, body)
            except ConfigError as e:
                result = f"보내지 않음: {e}"
            except (OSError, smtplib.SMTPException) as e:
                result = f"보내기 실패(다음 확인 때 다시): {type(e).__name__}: {e}"
            else:
                sent.append(now.isoformat(timespec="seconds"))
                notified = {k: v[0] for k, v in problems.items()}
                events = []
                result = f"보냄: {subject}"
        state["sent"] = sent
    elif first_run:
        notified = {}
    state["notified"] = notified
    state["events"] = events
    state["problems"] = {k: v[1] for k, v in problems.items()}
    save_state(state_path, state)
    return result


def setup_logging() -> None:
    LOGS_DIR.mkdir(exist_ok=True)
    h = logging.handlers.RotatingFileHandler(LOGS_DIR / "alert.log", maxBytes=256 * 1024, backupCount=1, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    log.addHandler(logging.StreamHandler())
    log.setLevel(logging.INFO)


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="PLC 문제 알림 메일")
    ap.add_argument("--test", action="store_true", help="시험 메일 1통 보내기")
    args = ap.parse_args(argv)
    setup_logging()
    now = datetime.now()
    if args.test:
        try:
            send_mail(load_config(), "[PLC 알림] 시험 메일",
                      f"{now:%Y-%m-%d %H:%M} 파이에서 보낸 시험 메일입니다.\n"
                      f"문제가 생기거나 해결되면 이 주소로 알립니다.\n\n" + "\n".join(footer_lines()) + "\n")
        except ConfigError as e:
            log.error("시험 메일 보내지 않음: %s", e)
            return 2
        except (OSError, smtplib.SMTPException) as e:
            log.error("시험 메일 실패: %s: %s", type(e).__name__, e)
            return 1
        log.info("시험 메일 보냄")
        return 0
    result = run(now)
    (log.warning if result.startswith(("보내기 실패", "보내지 않음", "보류")) else log.info)("%s", result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
