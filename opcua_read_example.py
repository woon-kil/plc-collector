"""파이 OPC UA 서버에 인증서로 접속해 plc1 아래 값을 한 번 읽어 출력하는 예제 (읽기 전용).

서버는 Basic256Sha256 서명·암호화(SignAndEncrypt)와 익명 신원만 받는다. 클라이언트 인증서를
먼저 서버에 등록해야 한다(README "OPC UA로 받기"의 등록 순서).

사용법 (asyncua 2.2.0이 있는 파이썬):
    python opcua_read_example.py --url opc.tcp://<파이 주소>:4840/plc-demo/ \\
        --cert my_cert.der --key my_key.pem --server-cert server_cert.der

출력: 한 줄에 노드 하나. "plc1.state.phase = normal", 값이 Good이 아니면 "plc1.state.phase = (BadNoCommunication)".
종료 코드: 0 정상, 1 접속·인증서 문제, 2 인자 빠짐.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path

from asyncua import Client, ua
from asyncua.crypto.security_policies import SecurityPolicyBasic256Sha256
from cryptography import x509

NAMESPACE_URI = "urn:plc-demo:plc1"
ROOT = "plc1"
TIMEOUT_SEC = 10

HINTS = {   # 자주 나오는 거절에 붙이는 할 일
    "BadCertificateUntrusted": "서버가 이 인증서를 신뢰하지 않습니다. 인증서 파일(.der)을 파이 "
                               "~/.config/plc-opcua/trusted/에 복사하고 ./pi_service.sh restart opcua 하세요.",
    "BadCertificateUriInvalid": "인증서 안의 앱 URI가 맞지 않습니다. 인증서를 만들 때 넣은 앱 URI를 확인하세요.",
}


def app_uri_from_cert(path: Path) -> str | None:
    """인증서 SubjectAltName의 앱 URI. 서버는 접속할 때의 앱 URI가 이 값과 같아야 받는다."""
    data = path.read_bytes()
    cert = x509.load_pem_x509_certificate(data) if data.startswith(b"-----BEGIN") else x509.load_der_x509_certificate(data)
    try:
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return None
    uris = names.get_values_for_type(x509.UniformResourceIdentifier)
    return uris[0] if uris else None


async def read_all(url: str, cert: Path, key: Path, server_cert: Path, app_uri: str) -> list[tuple[str, object, str]]:
    """plc1 아래 변수 노드를 모두 찾아 (경로, 값, 상태 이름) 목록으로 돌려준다. 쓰기는 하지 않는다."""
    client = Client(url, timeout=TIMEOUT_SEC)
    client.application_uri = app_uri
    await client.set_security(SecurityPolicyBasic256Sha256, str(cert), str(key),
                              server_certificate=str(server_cert), mode=ua.MessageSecurityMode.SignAndEncrypt)
    async with client:
        ns = await client.get_namespace_index(NAMESPACE_URI)
        rows = []
        await _read_tree(client.get_node(ua.NodeId(ROOT, ns)), rows)
        return rows


async def _read_tree(node, rows: list) -> None:
    """노드 이름을 코드에 적지 않고 찾아보며 읽는다. 서버에 노드가 늘어도 예제를 고칠 필요가 없다."""
    for child in await node.get_children():
        if await child.read_node_class() == ua.NodeClass.Variable:
            dv = await child.read_data_value(raise_on_bad_status=False)
            value = dv.Value.Value if dv.Value is not None else None
            rows.append((child.nodeid.Identifier, value, dv.StatusCode.name))
        else:
            await _read_tree(child, rows)


def format_line(path: str, value, status: str) -> str:
    if status != "Good":
        return f"{path} = ({status})"
    if isinstance(value, datetime):
        value = value.astimezone().isoformat(timespec="seconds")
    return f"{path} = {value}"


def describe_failure(error: Exception) -> str:
    if isinstance(error, ua.UaStatusCodeError):
        name = ua.StatusCode(error.code).name
        return f"접속 거절 {name}. {HINTS.get(name, '')}".strip()
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):   # OSError의 하위라 먼저 본다
        # 서버 인증서가 다르면 서버가 암호문을 풀지 못해 답하지 않으므로 시간 초과로 끝난다(12/26 실측)
        return (f"서버가 {TIMEOUT_SEC}초 안에 답하지 않습니다. 주소와 포트, "
                "그리고 --server-cert가 이 서버의 인증서인지 확인하세요.")
    if isinstance(error, OSError):
        return "서버에 닿지 않습니다(주소, 포트 4840, 내부 네트워크인지 확인하세요)."
    return f"접속 실패 {type(error).__name__}: {error}"


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="파이 OPC UA 서버의 plc1 값을 한 번 읽어 출력한다(읽기 전용).")
    parser.add_argument("--url", required=True, help="opc.tcp://<파이 주소>:4840/plc-demo/")
    parser.add_argument("--cert", required=True, type=Path, help="클라이언트 인증서 (DER 또는 PEM, 서버에 등록한 것)")
    parser.add_argument("--key", required=True, type=Path, help="클라이언트 개인 키 (PEM, 이 PC에만 둔다)")
    parser.add_argument("--server-cert", required=True, type=Path, help="서버 인증서 (파이 ~/.config/plc-opcua/server_cert.der)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    # 파일 없음(FileNotFoundError)도 OSError라, 접속 전에 따로 봐야 "서버에 닿지 않습니다"로 잘못 안내하지 않는다
    for option, path in (("--cert", args.cert), ("--key", args.key), ("--server-cert", args.server_cert)):
        if not path.is_file():
            print(f"{option} 파일이 없습니다: {path}")
            return 1
    try:
        app_uri = app_uri_from_cert(args.cert)
    except ValueError:
        print("--cert를 인증서로 읽지 못했습니다(DER 또는 PEM 형식인지 확인하세요).")
        return 1
    if not app_uri:
        print("인증서에 앱 URI(SAN URI)가 없습니다. asyncua의 setup_self_signed_certificate처럼 앱 URI를 넣어 만드세요.")
        return 1

    try:
        rows = asyncio.run(read_all(args.url, args.cert, args.key, args.server_cert, app_uri))
    except Exception as error:   # 접속 단계의 실패는 종류가 많아 한 줄 안내로 모은다
        print(describe_failure(error))
        return 1

    for path, value, status in rows:
        print(format_line(path, value, status))
    return 0


if __name__ == "__main__":
    sys.exit(main())
