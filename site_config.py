"""
집마다 다른 값(파이 ssh 접속 이름, 집 안 대시보드 주소, 방화벽 대역 등)을 site.json에서 읽는다.

site.json은 저장소 폴더에 두지만 .gitignore에 있어 커밋되지 않는다. 항목 설명은 site.example.json.
파일이 없거나 깨져도 멈추지 않는다. 그 값을 쓰는 안내나 기능만 빠진다.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

SITE_FILE = Path(__file__).resolve().parent / "site.json"
TEXT_KEYS = ("pi_ssh", "dash_url", "lan", "public_host", "remote_url")
# pi_ssh는 ssh 명령의 접속 이름 자리에 들어간다. "-"로 시작하면 ssh가 옵션(-oProxyCommand 등)으로 읽으므로 막는다
SSH_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._@-]*")

log = logging.getLogger("site_config")


def load_site(path: Path = SITE_FILE) -> dict:
    """비어 있지 않은 글자 값만 돌려준다. 없는 항목은 키가 없으므로 .get()으로 꺼낸다."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("%s를 읽지 못함(%s): 집마다 다른 값 없이 동작", path.name, e)
        return {}
    if not isinstance(raw, dict):
        log.warning("%s가 {...} 모양이 아님: 집마다 다른 값 없이 동작", path.name)
        return {}

    site = {key: raw[key] for key in TEXT_KEYS if isinstance(raw.get(key), str) and raw[key]}
    if "pi_ssh" in site and not SSH_NAME.fullmatch(site["pi_ssh"]):
        log.warning("%s의 pi_ssh가 ssh 접속 이름 모양이 아니어서 쓰지 않음", path.name)
        del site["pi_ssh"]
    words = raw.get("private_words")
    if isinstance(words, list):
        site["private_words"] = [w for w in words if isinstance(w, str) and w]
    return site
