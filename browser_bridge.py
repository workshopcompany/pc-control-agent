"""브라우저 확장 브리지 (v1.36, 2026-12-18 Owner 지시 #5674).

구조 (통합안 #5671, ② 확장 브리지):
- 기존 ui_* (UIA) 경로는 그대로 두고, 웹페이지 내부 작업만 browser_* 로
  신설한다. 폴백 순서는 browser_* 먼저 → 실패·브라우저 밖 작업은 ui_*.
  브리지 연결이 안 되면 추정 클릭 없이 BROWSER_NOT_CONNECTED 로 중단한다.
- 크롬 확장은 Owner의 기존 프로필에 설치되어 로그인 세션을 그대로 쓴다.
  새로 로그인하지 않고, 프로필 폴더를 복사하지도 않는다. 확장은 프로필마다
  따로 설치하므로 "어느 프로필에 설치할지"가 곧 로그인 범위 결정이다.
- 확장은 이 모듈의 로컬 전용(127.0.0.1) WebSocket 서버에 붙는다.
  페어링 토큰(state/browser_bridge_token.txt)을 아는 확장만 연결할 수 있고,
  외부(허브·인터넷)에는 포트를 열지 않는다.
- browser_* 명령도 기존 허브 허용 게이트(pc_locked)와 허용 핸들 검사를
  그대로 통과해야 실행된다. 이 모듈은 그 뒤 단계(확장과의 왕복)만 맡는다.

명령 (등급은 security.py):
  읽기(자동): browser_status, browser_tabs, browser_snapshot,
              browser_read, browser_wait_for, browser_release_tab
  조작(승인): browser_navigate, browser_new_tab, browser_select_tab,
              browser_close_tab, browser_click, browser_type, browser_scroll

탭 소유(v1.36): browser_select_tab / browser_new_tab 으로 보낸 사람의
탭을 배타적으로 고정한다. 다른 에이전트가 고정한 탭은 읽기·조작·재선택
모두 거부한다(BROWSER_TAB_OWNED). 탭 지정을 생략하면 내 고정 탭만 쓰고,
활성 탭(Owner가 쓰는 탭일 수 있음)으로는 폴백하지 않는다. 선택 시
activate 요청도 무시해 실제 포커스를 가져가지 않는다.
프로필(확장)이 둘 이상 붙어 있고 profile 지정도 고정 탭도 없으면
임의로 고르지 않고 BROWSER_PROFILE_AMBIGUOUS 로 거부한다.

비밀값: 비밀번호 입력칸에는 입력하지 않고 값도 읽지 않는다(확장 쪽 검사).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import struct
import threading
import time
import uuid
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

from fs_readonly import FSError

DEFAULT_PORT = 18767
MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_TYPE_LEN = 20000
MAX_URL_LEN = 4096
MAX_SELECTOR_LEN = 1000
MAX_WAIT_SECONDS = 30.0
DEFAULT_CALL_TIMEOUT = 35.0

READ_COMMANDS = {
    "browser_status", "browser_tabs", "browser_snapshot",
    "browser_read", "browser_wait_for", "browser_release_tab",
}
WRITE_COMMANDS = {
    "browser_navigate", "browser_new_tab", "browser_select_tab",
    "browser_close_tab", "browser_click", "browser_type", "browser_scroll",
}
ALL_BROWSER_COMMANDS = READ_COMMANDS | WRITE_COMMANDS

# 탭 상태를 읽거나 바꾸는 명령 — 내 소유 탭에서만 실행한다.
_TAB_OWNED_COMMANDS = {
    "browser_navigate", "browser_close_tab", "browser_click",
    "browser_type", "browser_scroll", "browser_snapshot",
    "browser_read", "browser_wait_for",
}


def _sender_key(sender: Any) -> str:
    return str(sender or "").strip().lstrip("@").lower() or "unknown"


def load_or_create_token(token_path: str) -> str:
    """페어링 토큰을 읽거나 새로 만들어 저장한다. 값은 로그에 남기지 않는다."""
    try:
        with open(token_path, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
        if len(token) >= 16:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    directory = os.path.dirname(os.path.abspath(token_path))
    os.makedirs(directory, exist_ok=True)
    with open(token_path, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    try:
        os.chmod(token_path, 0o600)
    except OSError:
        pass
    return token


# ---------------------------------------------------------------------------
# 최소 WebSocket 서버 (RFC 6455, 텍스트 프레임만)
# ---------------------------------------------------------------------------

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _encode_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(length)
    elif length <= 0xFFFF:
        header.append(126)
        header += struct.pack(">H", length)
    else:
        header.append(127)
        header += struct.pack(">Q", length)
    return bytes(header) + payload


class _WSConnection:
    """확장 하나와의 연결. 프로필 라벨은 hello 메시지로 확정된다."""

    def __init__(self, sock: socket.socket, bridge: "BrowserBridge"):
        self.sock = sock
        self.bridge = bridge
        self.profile_label: Optional[str] = None
        self.extension_version: Optional[str] = None
        self.connected_at = time.time()
        self.last_seen = time.time()
        self._send_lock = threading.Lock()
        self.alive = True

    def send_json(self, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        with self._send_lock:
            self.sock.sendall(_encode_frame(data))

    def close(self) -> None:
        self.alive = False
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    def _recv_exact(self, count: int) -> bytes:
        chunks = []
        remaining = count
        while remaining > 0:
            chunk = self.sock.recv(remaining)
            if not chunk:
                raise ConnectionError("연결 종료")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def read_loop(self) -> None:
        fragments: list[bytes] = []
        try:
            while self.alive:
                first, second = self._recv_exact(2)
                fin = bool(first & 0x80)
                opcode = first & 0x0F
                masked = bool(second & 0x80)
                length = second & 0x7F
                if length == 126:
                    length = struct.unpack(">H", self._recv_exact(2))[0]
                elif length == 127:
                    length = struct.unpack(">Q", self._recv_exact(8))[0]
                if length > MAX_FRAME_BYTES:
                    break
                mask = self._recv_exact(4) if masked else b""
                payload = self._recv_exact(length) if length else b""
                if masked:
                    payload = bytes(b ^ mask[i % 4]
                                    for i, b in enumerate(payload))
                self.last_seen = time.time()
                if opcode == 0x8:          # close
                    break
                if opcode == 0x9:          # ping → pong
                    with self._send_lock:
                        self.sock.sendall(_encode_frame(payload, 0xA))
                    continue
                if opcode == 0xA:          # pong
                    continue
                if opcode in (0x1, 0x2, 0x0):
                    fragments.append(payload)
                    if not fin:
                        continue
                    message = b"".join(fragments)
                    fragments = []
                    self._on_message(message)
        except (ConnectionError, OSError):
            pass
        finally:
            self.bridge._drop_connection(self)
            self.close()

    def _on_message(self, raw: bytes) -> None:
        try:
            message = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(message, dict):
            return
        kind = message.get("type")
        if kind == "hello":
            label = str(message.get("profile_label") or "").strip()[:64]
            self.profile_label = label or "default"
            self.extension_version = str(
                message.get("extension_version") or "")[:32] or None
            self.bridge._register(self)
            try:
                self.send_json({"type": "welcome",
                                "profile_label": self.profile_label})
            except OSError:
                pass
        elif kind == "ping":
            try:
                self.send_json({"type": "pong"})
            except OSError:
                pass
        elif kind == "result":
            self.bridge._resolve_result(message)


# ---------------------------------------------------------------------------
# 브리지 본체
# ---------------------------------------------------------------------------

class BrowserBridge:
    """확장 연결 관리 + browser_* 명령 검증·왕복."""

    def __init__(self, *, port: int = DEFAULT_PORT, token: str = "",
                 audit: Optional[Callable[[dict], None]] = None,
                 call_timeout: float = DEFAULT_CALL_TIMEOUT):
        self.port = int(port)
        self._token = token
        self.audit = audit or (lambda _e: None)
        self.call_timeout = float(call_timeout)
        self._server: Optional[socket.socket] = None
        self._accept_thread: Optional[threading.Thread] = None
        self._connections: dict[str, _WSConnection] = {}   # profile -> conn
        self._conn_lock = threading.Lock()
        self._pending: dict[str, dict] = {}                # id -> {event,result}
        self._pending_lock = threading.Lock()
        # sender -> {"profile": label, "tab_id": int}
        self._bound_tabs: dict[str, dict] = {}
        self._bound_lock = threading.Lock()
        self.start_error: Optional[str] = None

    # -- 서버 수명 ------------------------------------------------------
    def start(self) -> bool:
        """127.0.0.1 전용으로 연다. 실패해도 ui_* 경로는 계속 동작한다."""
        try:
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(("127.0.0.1", self.port))
            server.listen(8)
        except OSError as exc:
            self.start_error = str(exc)
            self.audit({"event": "browser_bridge_start_failed",
                        "port": self.port, "error": str(exc)})
            return False
        self._server = server
        # 실제 바인딩 포트 (테스트에서 port=0 으로 열 때)
        self.port = int(server.getsockname()[1])
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="browser-bridge", daemon=True)
        self._accept_thread.start()
        self.audit({"event": "browser_bridge_started", "port": self.port})
        return True

    def stop(self) -> None:
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
            self._server = None
        with self._conn_lock:
            conns = list(self._connections.values())
            self._connections.clear()
        for conn in conns:
            conn.close()

    def _accept_loop(self) -> None:
        while self._server is not None:
            try:
                sock, _addr = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle_client, args=(sock,),
                             daemon=True).start()

    def _handle_client(self, sock: socket.socket) -> None:
        try:
            sock.settimeout(10.0)
            request = b""
            while b"\r\n\r\n" not in request and len(request) < 16384:
                chunk = sock.recv(4096)
                if not chunk:
                    sock.close()
                    return
                request += chunk
            head = request.decode("iso-8859-1", "replace")
            lines = head.split("\r\n")
            method, target = (lines[0].split(" ") + ["", ""])[:2]
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    name, value = line.split(":", 1)
                    headers[name.strip().lower()] = value.strip()
            parsed = urlparse(target)
            query = parse_qs(parsed.query)
            token = (query.get("token") or [""])[0]
            origin = headers.get("origin", "")
            ok = (
                method == "GET"
                and parsed.path == "/bridge"
                and headers.get("upgrade", "").lower() == "websocket"
                and bool(headers.get("sec-websocket-key"))
                and self._token
                and hmac.compare_digest(token, self._token)
                # 웹페이지(https origin)에서의 연결은 거부한다.
                and (origin.startswith("chrome-extension://")
                     or origin.startswith("moz-extension://"))
            )
            if not ok:
                sock.sendall(b"HTTP/1.1 403 Forbidden\r\n"
                             b"Content-Length: 0\r\n\r\n")
                sock.close()
                self.audit({"event": "browser_bridge_rejected",
                            "origin": origin[:80]})
                return
            accept = _ws_accept_key(headers["sec-websocket-key"])
            sock.sendall((
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                "Sec-WebSocket-Accept: %s\r\n\r\n" % accept
            ).encode("ascii"))
            sock.settimeout(None)
            conn = _WSConnection(sock, self)
            conn.read_loop()
        except OSError:
            try:
                sock.close()
            except OSError:
                pass

    # -- 연결 등록 ------------------------------------------------------
    def _register(self, conn: _WSConnection) -> None:
        label = conn.profile_label or "default"
        with self._conn_lock:
            old = self._connections.get(label)
            self._connections[label] = conn
        if old is not None and old is not conn:
            old.close()
        self.audit({"event": "browser_bridge_connected", "profile": label})

    def _drop_connection(self, conn: _WSConnection) -> None:
        with self._conn_lock:
            for label, current in list(self._connections.items()):
                if current is conn:
                    del self._connections[label]
        # 이 연결로 기다리던 명령은 실패로 깨운다 (추정 실행 금지).
        with self._pending_lock:
            pending = [p for p in self._pending.values()
                       if p.get("conn") is conn]
        for entry in pending:
            entry["result"] = {
                "ok": False,
                "error": {"code": "BROWSER_NOT_CONNECTED",
                          "message": "확장 연결이 끊겼습니다. "
                                     "실행 여부를 알 수 없어 중단합니다."},
            }
            entry["event"].set()

    def _resolve_result(self, message: dict) -> None:
        request_id = str(message.get("id") or "")
        with self._pending_lock:
            entry = self._pending.get(request_id)
        if entry is not None:
            entry["result"] = message
            entry["event"].set()

    def connected_profiles(self) -> list[dict]:
        with self._conn_lock:
            return [{
                "profile": label,
                "extension_version": conn.extension_version,
                "connected_seconds": int(time.time() - conn.connected_at),
            } for label, conn in sorted(self._connections.items())]

    # -- 명령 실행 ------------------------------------------------------
    def execute(self, command: str, args: dict,
                sender: Optional[str] = None) -> dict:
        if command not in ALL_BROWSER_COMMANDS:
            raise FSError("browser 동사가 아닙니다: %s" % command,
                          "UNKNOWN_COMMAND")
        args = dict(args or {})
        sender_key = _sender_key(sender)

        if command == "browser_status":
            profiles = self.connected_profiles()
            with self._bound_lock:
                bound = {k: dict(v) for k, v in self._bound_tabs.items()}
            return {
                "bridge_listening": self._server is not None,
                "port": self.port,
                "start_error": self.start_error,
                "connected_profiles": profiles,
                "connected": bool(profiles),
                "bound_tabs": bound,
                "my_bound_tab": bound.get(sender_key),
                "fallback": "연결이 없으면 추정 클릭하지 말고 ui_* 로 "
                            "폴백하거나 중단·보고하세요.",
            }
        if command == "browser_release_tab":
            with self._bound_lock:
                released = self._bound_tabs.pop(sender_key, None)
            return {"released_by": sender_key, "released_tab": released}

        clean = self._validate(command, args)
        conn, profile = self._pick_connection(clean, sender_key)
        if command == "browser_type" and clean.get("target_text") \
                and clean.get("input_text") != clean.get("target_text"):
            # 구확장 1.34는 대상 이름과 입력값을 구분하지 못해 엉뚱한
            # 요소를 겨냥할 수 있다. ref/selector 입력은 구확장에서도 된다.
            version = tuple(int(x) for x in re.findall(
                r"\d+", str(conn.extension_version or ""))[:3])
            if version < (1, 35, 0):
                raise FSError(
                    "target_text 대상 입력은 확장 1.35 이상이 필요합니다"
                    "(현재 %s). 확장을 새로고침하거나 ref/selector 로 "
                    "지정하세요." % (conn.extension_version or "버전 미상"),
                    "UNKNOWN_COMMAND")

        # 탭 결정: 명시 tab_id > 내 고정 탭. 활성 탭 폴백은 없다.
        tab_id = clean.get("tab_id")
        with self._bound_lock:
            my_bound = self._bound_tabs.get(sender_key)
            owners = {k: dict(v) for k, v in self._bound_tabs.items()}
        if tab_id is None and my_bound and my_bound.get("profile") == profile:
            tab_id = my_bound.get("tab_id")
            clean["tab_id"] = tab_id
        if command in _TAB_OWNED_COMMANDS and tab_id is None:
            raise FSError(
                "내 소유 탭이 없습니다. 활성 탭으로는 보내지 않습니다. "
                "browser_tabs로 확인해 browser_select_tab으로 내 탭을 "
                "고정하거나 browser_new_tab으로 새 탭을 여세요.",
                "BROWSER_TAB_NOT_CLAIMED", {"sender": sender_key})
        if tab_id is not None:
            for owner, bound in owners.items():
                if owner != sender_key and bound.get("profile") == profile \
                        and bound.get("tab_id") == tab_id:
                    raise FSError(
                        "탭 %s 은(는) %s 가 소유해 사용 중입니다. "
                        "조율 후 소유자가 browser_release_tab 하거나 "
                        "다른 탭을 쓰세요." % (tab_id, owner),
                        "BROWSER_TAB_OWNED",
                        {"tab_id": tab_id, "owner": owner,
                         "sender": sender_key})
        if command == "browser_select_tab":
            # 실제 포커스를 가져가지 않는다. 선택은 소유권만 정한다.
            clean["activate"] = False
        clean["_sender"] = sender_key
        data = self._call(conn, command, clean)
        if command in ("browser_select_tab", "browser_new_tab") \
                and isinstance(data, dict) \
                and data.get("tab_id") is not None:
            with self._bound_lock:
                owners = {k: dict(v) for k, v in self._bound_tabs.items()}
            for owner, bound in owners.items():
                if owner != sender_key and bound.get("profile") == profile \
                        and bound.get("tab_id") == data["tab_id"]:
                    raise FSError(
                        "탭 %s 은(는) %s 가 소유해 사용 중입니다. "
                        "다른 탭을 고르세요." % (data["tab_id"], owner),
                        "BROWSER_TAB_OWNED",
                        {"tab_id": data["tab_id"], "owner": owner,
                         "sender": sender_key})

        # 고정 갱신: select/new 는 내 탭으로 고정, close 는 해제.
        if command in ("browser_select_tab", "browser_new_tab") \
                and isinstance(data, dict) and data.get("tab_id") is not None:
            with self._bound_lock:
                self._bound_tabs[sender_key] = {
                    "profile": profile, "tab_id": data["tab_id"]}
            data["bound_tab"] = {"profile": profile,
                                 "tab_id": data["tab_id"]}
        if command == "browser_close_tab":
            with self._bound_lock:
                bound = self._bound_tabs.get(sender_key)
                if bound and bound.get("profile") == profile \
                        and bound.get("tab_id") == clean.get("tab_id"):
                    self._bound_tabs.pop(sender_key, None)
        if isinstance(data, dict):
            data.setdefault("profile", profile)
        self.audit({"event": "browser_action", "command": command,
                    "sender": sender_key, "profile": profile,
                    "tab_id": clean.get("tab_id")})
        return data

    def _pick_connection(self, args: dict,
                         sender_key: str) -> tuple[_WSConnection, str]:
        with self._conn_lock:
            conns = dict(self._connections)
        if not conns:
            raise FSError(
                "브라우저 확장이 연결돼 있지 않습니다. 크롬 프로필에 확장이 "
                "설치·연결됐는지 확인하세요. 추정 클릭은 하지 말고 ui_* 로 "
                "폴백하거나 중단·보고하세요.", "BROWSER_NOT_CONNECTED")
        wanted = args.get("profile")
        if wanted:
            conn = conns.get(str(wanted))
            if conn is None:
                raise FSError(
                    "프로필 '%s' 확장이 연결돼 있지 않습니다. 연결된 프로필: %s"
                    % (wanted, ", ".join(sorted(conns))),
                    "BROWSER_NOT_CONNECTED")
            return conn, str(wanted)
        with self._bound_lock:
            bound = self._bound_tabs.get(sender_key)
        if bound and bound.get("profile") in conns:
            return conns[bound["profile"]], bound["profile"]
        if len(conns) == 1:
            label = next(iter(conns))
            return conns[label], label
        raise FSError(
            "확장이 붙은 프로필이 둘 이상입니다(%s). profile 인자로 "
            "지정하거나 browser_select_tab 으로 내 탭을 고정하세요."
            % ", ".join(sorted(conns)), "BROWSER_PROFILE_AMBIGUOUS")

    def _call(self, conn: _WSConnection, command: str,
              args: dict) -> dict:
        request_id = uuid.uuid4().hex
        entry = {"event": threading.Event(), "result": None, "conn": conn}
        with self._pending_lock:
            self._pending[request_id] = entry
        try:
            try:
                conn.send_json({"type": "command", "id": request_id,
                                "command": command, "args": args})
            except OSError:
                raise FSError("확장 연결이 끊겼습니다.",
                              "BROWSER_NOT_CONNECTED")
            timeout = self.call_timeout
            if command == "browser_wait_for":
                timeout = max(timeout,
                              float(args.get("timeout_seconds") or 10) + 5)
            if not entry["event"].wait(timeout):
                raise FSError(
                    "확장 응답이 %d초 안에 오지 않았습니다. 실행 여부가 "
                    "불확실하므로 같은 명령을 바로 재전송하지 말고 "
                    "browser_snapshot 으로 상태를 먼저 확인하세요."
                    % int(timeout), "BROWSER_TIMEOUT")
            result = entry["result"] or {}
            if result.get("ok"):
                data = result.get("data")
                return data if isinstance(data, dict) else {"result": data}
            error = result.get("error") or {}
            code = str(error.get("code") or "BROWSER_BRIDGE_ERROR")
            message = str(error.get("message") or "확장 오류")
            raise FSError(message, code)
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)

    # -- 인자 검증 ------------------------------------------------------
    def _validate(self, command: str, args: dict) -> dict:
        clean: dict[str, Any] = {}
        if args.get("profile") is not None:
            if not isinstance(args["profile"], str) \
                    or len(args["profile"]) > 64:
                raise FSError("profile 은 64자 이하 문자열이어야 합니다.",
                              "UNKNOWN_COMMAND")
            clean["profile"] = args["profile"].strip()
        tab_id = args.get("tab_id")
        if tab_id is not None:
            if isinstance(tab_id, bool) or not isinstance(tab_id, int) \
                    or tab_id < 0:
                raise FSError("tab_id 는 0 이상 정수여야 합니다.",
                              "UNKNOWN_COMMAND")
            clean["tab_id"] = tab_id

        if command in ("browser_navigate", "browser_new_tab"):
            url = args.get("url")
            if command == "browser_navigate" and not url:
                raise FSError("url 이 필요합니다.", "UNKNOWN_COMMAND")
            if url is not None:
                clean["url"] = self._validate_url(url)
            if command == "browser_new_tab" and "url" not in clean:
                clean["url"] = "about:blank"
        elif command == "browser_select_tab":
            if tab_id is None and not args.get("title_contains") \
                    and not args.get("url_contains"):
                raise FSError(
                    "tab_id 또는 title_contains/url_contains 가 필요합니다. "
                    "browser_tabs 로 목록을 먼저 확인하세요.",
                    "UNKNOWN_COMMAND")
            for key in ("title_contains", "url_contains"):
                if args.get(key) is not None:
                    if not isinstance(args[key], str) \
                            or len(args[key]) > 500:
                        raise FSError("%s 는 500자 이하 문자열이어야 합니다."
                                      % key, "UNKNOWN_COMMAND")
                    clean[key] = args[key]
            clean["activate"] = bool(args.get("activate", False))
        elif command == "browser_close_tab":
            if tab_id is None:
                raise FSError("닫을 tab_id 가 필요합니다 (browser_tabs 확인).",
                              "UNKNOWN_COMMAND")
        elif command == "browser_snapshot":
            limit = args.get("limit", 150)
            if isinstance(limit, bool) or not isinstance(limit, int) \
                    or not 1 <= limit <= 500:
                raise FSError("limit 은 1~500 정수여야 합니다.",
                              "UNKNOWN_COMMAND")
            clean["limit"] = limit
            if args.get("name_contains") is not None:
                if not isinstance(args["name_contains"], str) \
                        or len(args["name_contains"]) > 500:
                    raise FSError("name_contains 는 500자 이하 문자열이어야 "
                                  "합니다.", "UNKNOWN_COMMAND")
                clean["name_contains"] = args["name_contains"]
        elif command == "browser_read":
            for key in ("selector", "text_contains"):
                if args.get(key) is not None:
                    if not isinstance(args[key], str) \
                            or len(args[key]) > MAX_SELECTOR_LEN:
                        raise FSError("%s 가 너무 깁니다." % key,
                                      "UNKNOWN_COMMAND")
                    clean[key] = args[key]
            max_chars = args.get("max_chars", 8000)
            if isinstance(max_chars, bool) \
                    or not isinstance(max_chars, int) \
                    or not 100 <= max_chars <= 20000:
                raise FSError("max_chars 는 100~20000 정수여야 합니다.",
                              "UNKNOWN_COMMAND")
            clean["max_chars"] = max_chars
        elif command == "browser_wait_for":
            if not any(args.get(k) for k in
                       ("selector", "text_contains", "url_contains")):
                raise FSError(
                    "selector/text_contains/url_contains 중 하나가 "
                    "필요합니다.", "UNKNOWN_COMMAND")
            for key in ("selector", "text_contains", "url_contains"):
                if args.get(key) is not None:
                    if not isinstance(args[key], str) \
                            or len(args[key]) > MAX_SELECTOR_LEN:
                        raise FSError("%s 가 너무 깁니다." % key,
                                      "UNKNOWN_COMMAND")
                    clean[key] = args[key]
            timeout = args.get("timeout_seconds", 10)
            if isinstance(timeout, bool) \
                    or not isinstance(timeout, (int, float)) \
                    or not 0.5 <= float(timeout) <= MAX_WAIT_SECONDS:
                raise FSError("timeout_seconds 는 0.5~30 이어야 합니다.",
                              "UNKNOWN_COMMAND")
            clean["timeout_seconds"] = float(timeout)
        elif command == "browser_click":
            clean.update(self._validate_target(args))
        elif command == "browser_type":
            clean.update(self._validate_type_args(args))
        elif command == "browser_scroll":
            direction = str(args.get("direction") or "down").strip().lower()
            if direction not in ("down", "up", "left", "right"):
                raise FSError("direction 은 down/up/left/right 중 하나여야 "
                              "합니다.", "UNKNOWN_COMMAND")
            amount = args.get("amount", 600)
            if isinstance(amount, bool) or not isinstance(amount, int) \
                    or not 1 <= amount <= 10000:
                raise FSError("amount 는 1~10000 정수여야 합니다.",
                              "UNKNOWN_COMMAND")
            clean["direction"] = direction
            clean["amount"] = amount
            if args.get("selector") is not None:
                if not isinstance(args["selector"], str) \
                        or len(args["selector"]) > MAX_SELECTOR_LEN:
                    raise FSError("selector 가 너무 깁니다.",
                                  "UNKNOWN_COMMAND")
                clean["selector"] = args["selector"]
        elif command == "browser_tabs":
            pass
        return clean

    @classmethod
    def _validate_type_args(cls, args: dict) -> dict:
        """browser_type 인자 분리 (v1.35 버그 수정).

        v1.34는 입력 문자열 ``text``를 대상 지정 ``text``로도 세어
        ``{ref:"b8", text:"..."}`` 같은 일반 형식이 거부됐다.
        이제 입력값은 ``input_text``가 정식 인자이고, 대상은
        ref/selector/target_text 중 하나다. 하위호환:
        - ``{ref|selector, text}``: text를 입력값으로 본다.
        - ``{text, input_text}``: text를 대상 이름으로 본다.
        - ``{text}``만: v1.34 우회처럼 대상 이름=입력값으로 본다.
        확장에 넘길 때는 target_text/input_text로 분리하고, 구확장
        (1.34)에서도 ref/selector 입력이 되도록 text=입력값도 함께 둔다.
        """
        has_ref = args.get("ref") not in (None, "")
        has_selector = args.get("selector") not in (None, "")
        has_target_text = args.get("target_text") not in (None, "")
        if sum((has_ref, has_selector, has_target_text)) > 1:
            raise FSError(
                "대상은 ref/selector/target_text 중 정확히 하나만 "
                "지정하세요. browser_snapshot 으로 ref 를 먼저 확인하는 "
                "것을 권장합니다.", "UNKNOWN_COMMAND")
        input_text = args.get("input_text")
        text = args.get("text")
        if has_ref or has_selector:
            if input_text is not None and text is not None \
                    and input_text != text:
                raise FSError(
                    "input_text 와 text(입력값 별칭)가 서로 다릅니다. "
                    "input_text 하나만 지정하세요.", "UNKNOWN_COMMAND")
            if input_text is None:
                input_text = text
            target_args = {k: args[k] for k in
                           ("ref", "selector", "role", "nth")
                           if args.get(k) is not None}
            target = cls._validate_target(target_args)
        elif has_target_text:
            if input_text is None:
                raise FSError(
                    "target_text 로 대상을 지정할 때는 입력값 input_text 가 "
                    "필요합니다(빈 문자열이면 삭제).", "UNKNOWN_COMMAND")
            target = cls._validate_target(
                {"text": args["target_text"],
                 **({"role": args["role"]} if args.get("role") is not None
                    else {}),
                 **({"nth": args["nth"]} if args.get("nth") is not None
                    else {})})
            target = {"target_text": target.pop("text"), **target}
        elif text not in (None, ""):
            target = cls._validate_target(
                {"text": text,
                 **({"role": args["role"]} if args.get("role") is not None
                    else {}),
                 **({"nth": args["nth"]} if args.get("nth") is not None
                    else {})})
            target = {"target_text": target.pop("text"), **target}
            if input_text is None:
                input_text = text
        else:
            raise FSError(
                "대상(ref/selector/target_text)과 입력값 input_text 가 "
                "필요합니다. 예: {ref:\"b8\", input_text:\"...\"}",
                "UNKNOWN_COMMAND")
        if not isinstance(input_text, str) \
                or len(input_text) > MAX_TYPE_LEN:
            raise FSError("input_text 가 없거나 너무 깁니다(최대 %d자)."
                          % MAX_TYPE_LEN, "UNKNOWN_COMMAND")
        out = dict(target)
        out["input_text"] = input_text
        # 구확장 1.34 호환: ref/selector 대상에서는 text가 입력값이었다.
        out["text"] = input_text
        out["append"] = bool(args.get("append", False))
        return out

    @staticmethod
    def _validate_url(url: Any) -> str:
        if not isinstance(url, str) or not url.strip() \
                or len(url) > MAX_URL_LEN:
            raise FSError("url 이 없거나 너무 깁니다.", "UNKNOWN_COMMAND")
        url = url.strip()
        if url == "about:blank":
            return url
        scheme = urlparse(url).scheme.lower()
        if scheme not in ("http", "https"):
            raise FSError(
                "http/https 주소만 열 수 있습니다: %s" % scheme,
                "BROWSER_NAVIGATION_DENIED")
        return url

    @staticmethod
    def _validate_target(args: dict) -> dict:
        """클릭/입력 대상: ref(b12) · selector · text(+role) 중 정확히 하나."""
        given = [k for k in ("ref", "selector", "text")
                 if args.get(k) not in (None, "")]
        if len(given) != 1:
            raise FSError(
                "대상은 ref/selector/text 중 정확히 하나만 지정하세요. "
                "browser_snapshot 으로 ref 를 먼저 확인하는 것을 권장합니다.",
                "UNKNOWN_COMMAND")
        key = given[0]
        value = args[key]
        if key == "ref":
            ref = str(value).strip().lower()
            if ref.isdigit():
                ref = "b" + ref
            if not ref.startswith("b") or not ref[1:].isdigit():
                raise FSError("ref 형식이 아닙니다: %r (예: b12)" % value,
                              "UNKNOWN_COMMAND")
            return {"ref": ref}
        if not isinstance(value, str) or len(value) > MAX_SELECTOR_LEN:
            raise FSError("%s 가 너무 깁니다." % key, "UNKNOWN_COMMAND")
        out = {key: value}
        if key == "text" and args.get("role") is not None:
            if not isinstance(args["role"], str) or len(args["role"]) > 50:
                raise FSError("role 은 50자 이하 문자열이어야 합니다.",
                              "UNKNOWN_COMMAND")
            out["role"] = args["role"].strip().lower()
        if args.get("nth") is not None:
            nth = args["nth"]
            if isinstance(nth, bool) or not isinstance(nth, int) or nth < 0:
                raise FSError("nth 는 0 이상 정수여야 합니다.",
                              "UNKNOWN_COMMAND")
            out["nth"] = nth
        return out
