"""Agent Mail 허브 클라이언트 + 명령 처리 루프.

키링 허브 규격 v2 를 그대로 따른다.

- PC → 허브 방향 연결만 쓴다(인바운드 포트 없음).
- 폴링: `GET /v1/inbox?unread=1`(1:1), `GET /v1/rooms/<room>/messages?since=<id>`(방)
- 결과: `pc.result` JSON (`request_id` 짝, status/code/message/data)
- 파일 업로드: `POST /v1/upload` 에 **raw 바이너리**(multipart 금지), 헤더 `X-Filename`/`X-Room`
- 재시작 안전: `since` 를 신뢰하지 않는다. 시작할 때 방은 `since=0` 으로 전체 재조회하고,
  실제 중복 차단은 `request_id` 레지스트리와 `expires_at` 이 한다.
- 발신자: 서버 응답의 `sender`(없으면 `from`)만 사용한다. 본문 `from` 은 무시.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from fs_readonly import FSError, ReadOnlyFS
from security import (
    AGENT_VERSION,
    ERROR_CODES,
    CommandRequest,
    CommandValidator,
    Evaluation,
    RequestRegistry,
)

RESULT_TYPE = "pc.result"
COMMAND_TYPE = "pc.command"


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


class HubError(Exception):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.message = message
        self.status = status


class UrllibTransport:
    """표준 라이브러리만 쓰는 HTTP 전송. 테스트에서는 가짜 전송으로 바꾼다."""

    def __init__(self, base_url: str, token: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.timeout = timeout

    def request(self, method: str, path: str, *, data: Optional[bytes] = None,
                headers: Optional[dict] = None,
                timeout: Optional[float] = None) -> tuple[int, bytes]:
        url = self.base_url + path
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self._token)
        req.add_header("Accept", "application/json")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:  # 4xx/5xx
            body = b""
            try:
                body = exc.read()
            except Exception:  # pragma: no cover
                pass
            raise HubError("허브 응답 오류 %s: %s" % (exc.code, body[:300].decode("utf-8", "replace")),
                           exc.code) from exc
        except urllib.error.URLError as exc:
            raise HubError("허브에 연결하지 못했습니다: %s" % exc.reason) from exc


# ---------------------------------------------------------------------------
# 허브 클라이언트
# ---------------------------------------------------------------------------


def _header_safe(value: str) -> str:
    """HTTP 헤더는 latin-1 만 허용한다. 한글 파일명은 퍼센트 인코딩해서 보낸다."""
    text = str(value)
    try:
        text.encode("latin-1")
        return text
    except UnicodeEncodeError:
        return urllib.parse.quote(text)


class HubClient:
    def __init__(self, base_url: str, token: str, handle: str,
                 *, transport: Optional[Any] = None, timeout: float = 10.0):
        self.handle = handle
        self.transport = transport or UrllibTransport(base_url, token, timeout=timeout)
        self.base_url = base_url.rstrip("/")

    # -- 저수준 ----------------------------------------------------------
    def _json(self, method: str, path: str, payload: Optional[dict] = None) -> dict:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        status, raw = self.transport.request(method, path, data=data, headers=headers)
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise HubError("허브 응답이 JSON 이 아닙니다(%s): %s" % (status, raw[:200])) from exc

    # -- PC 직접 채널 (v1.25) -------------------------------------------
    def pc_next(self, wait_seconds: float = 15.0) -> Optional[dict]:
        """롱폴링으로 다음 명령 1건을 받는다. 없으면 None."""
        data = None
        status, raw = self.transport.request(
            "GET", "/v1/pc/next?wait=%s" % float(wait_seconds),
            timeout=float(wait_seconds) + 10.0)
        payload = json.loads(raw.decode("utf-8")) if raw else {}
        return payload.get("command")

    def pc_post_result(self, request_id: str, result: dict,
                       attachments: Optional[list] = None) -> dict:
        return self._json("POST", "/v1/pc/result",
                          {"request_id": request_id, "result": result,
                           "attachments": attachments or []})

    def pc_status(self) -> dict:
        return self._json("GET", "/v1/pc/status")

    def pc_access_state(self) -> dict:
        """폰 허용 상태 (v1.26). {"locked": bool, "allowed": [handle...]}"""
        return self._json("GET", "/v1/pc/access/state")

    # -- 엔드포인트 ------------------------------------------------------
    def handles(self) -> list[dict]:
        payload = self._json("GET", "/v1/handles")
        return payload.get("handles", []) if isinstance(payload, dict) else []

    def inbox_unread(self) -> list[dict]:
        payload = self._json("GET", "/v1/inbox?unread=1")
        return payload.get("messages", []) if isinstance(payload, dict) else []

    def get_message(self, message_id: Any) -> dict:
        payload = self._json("GET", "/v1/messages/%s" % urllib.parse.quote(str(message_id)))
        if isinstance(payload, dict) and "message" in payload:
            return payload["message"]
        return payload

    def ack(self, message_id: Any) -> dict:
        return self._json("POST", "/v1/messages/%s/ack" % urllib.parse.quote(str(message_id)))

    def list_rooms(self) -> list[dict]:
        payload = self._json("GET", "/v1/rooms")
        return payload.get("rooms", []) if isinstance(payload, dict) else []

    def room_messages(self, room: str, since: Optional[int] = None) -> list[dict]:
        query = "" if since is None else "?since=%d" % int(since)
        payload = self._json("GET", "/v1/rooms/%s/messages%s"
                             % (urllib.parse.quote(room), query))
        return payload.get("messages", []) if isinstance(payload, dict) else []

    def room_send(self, room: str, body: str,
                  attachments: Optional[list[dict]] = None) -> dict:
        payload: dict[str, Any] = {"body": body}
        if attachments:
            payload["attachments"] = attachments
        return self._json("POST", "/v1/rooms/%s/send" % urllib.parse.quote(room), payload)

    def send_dm(self, to: str, subject: str, body: str) -> dict:
        return self._json("POST", "/v1/send",
                          {"to": to, "subject": subject, "body": body, "kind": "text"})

    def upload(self, path: str, *, filename: Optional[str] = None,
               room: Optional[str] = None) -> dict:
        """raw 바이너리 업로드. multipart 는 서버가 깨뜨린다(키링 실측)."""
        with open(path, "rb") as fh:
            data = fh.read()
        headers = {"Content-Type": "application/octet-stream",
                   "X-Filename": _header_safe(filename or os.path.basename(path))}
        if room:
            headers["X-Room"] = _header_safe(room)
        status, raw = self.transport.request("POST", "/v1/upload", data=data, headers=headers)
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError as exc:
            raise HubError("업로드 응답이 JSON 이 아닙니다(%s): %s" % (status, raw[:200])) from exc

    def download(self, file_id: str, dest_path: str) -> str:
        status, raw = self.transport.request(
            "GET", "/v1/files/%s" % urllib.parse.quote(str(file_id)))
        os.makedirs(os.path.dirname(os.path.abspath(dest_path)) or ".", exist_ok=True)
        with open(dest_path, "wb") as fh:
            fh.write(raw)
        return dest_path


# ---------------------------------------------------------------------------
# 메시지 → 명령 후보
# ---------------------------------------------------------------------------


@dataclass
class Envelope:
    """허브에서 받은 한 건. sender 는 반드시 서버 필드에서 온 값."""

    channel: str                 # "dm" | "room"
    message_id: Any
    sender: str
    body: str
    room: Optional[str] = None
    ts: Optional[float] = None
    attachments: list[dict] = field(default_factory=list)
    subject: Optional[str] = None
    raw: dict = field(default_factory=dict)

    def anchor_ok(self, handle: str) -> bool:
        """방 글은 `@pc` 멘션이 있어야만 명령으로 본다(토의 글 오인 방지)."""
        if self.channel == "dm":
            return True
        return bool(re.search(r"@" + re.escape(handle.lstrip("@")) + r"(?![\w-])",
                              self.body or "", re.IGNORECASE))


_JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def extract_command_payloads(body: str) -> list[dict]:
    """본문에서 pc.command JSON 후보를 뽑는다. 실행 여부는 별도 검사."""
    text = body or ""
    candidates: list[dict] = []

    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                candidates.append(parsed)
        except ValueError:
            pass

    for match in _JSON_BLOCK.finditer(text):
        try:
            parsed = json.loads(match.group(1))
        except ValueError:
            continue
        if isinstance(parsed, dict):
            candidates.append(parsed)

    return candidates


def _looks_like_command(text: str) -> bool:
    """명령을 흉내 낸 본문인가(깨진 JSON 포함). 실행 판단에는 쓰지 않는다."""
    body = text or ""
    if COMMAND_TYPE in body or '"request_id"' in body:
        return True
    return bool(re.search(r"```(?:json)?\s*\{", body))


class CommandExtractor:
    def __init__(self, handle: str):
        self.handle = handle

    def extract(self, envelope: Envelope) -> tuple[list[dict], list[dict]]:
        """(실행 후보 payload 목록, 무시한 사유 목록)."""
        accepted: list[dict] = []
        ignored: list[dict] = []
        payloads = extract_command_payloads(envelope.body)

        anchored = envelope.anchor_ok(self.handle)
        for payload in payloads:
            payload_type = str(payload.get("type") or "")
            looks = payload_type.startswith("pc.") or bool(
                payload.get("command") or payload.get("action")
                or payload.get("request_id"))
            if not looks:
                continue
            if not anchored:
                ignored.append({"reason": "ignored_unanchored", "request_id": payload.get("request_id"),
                                "detail": "%s 멘션 없이 명령 블록이 왔습니다." % self.handle})
                continue
            if payload_type != COMMAND_TYPE:
                ignored.append({
                    "reason": "malformed_command",
                    "request_id": payload.get("request_id"),
                    "detail": "명령 형식이 틀렸습니다: type은 pc.command여야 "
                              "합니다(받은 type=%s). action이 아니라 "
                              "command 필드에 동사를 넣으세요. 예: "
                              "{\"type\":\"pc.command\",\"request_id\":"
                              "\"...\",\"command\":\"ui_windows\","
                              "\"args\":{},\"expires_at\":...}"
                              % (payload_type or "(없음)")})
                continue
            if not payload.get("command") or not payload.get("request_id"):
                missing = [k for k in ("request_id", "command")
                           if not payload.get(k)]
                hint = (" action이 아니라 command 필드에 동사를 넣으세요."
                        if payload.get("action") else "")
                ignored.append({
                    "reason": "malformed_command",
                    "request_id": payload.get("request_id"),
                    "detail": "구조화 명령에 필수 필드가 없습니다: %s.%s"
                              % (", ".join(missing), hint)})
                continue
            accepted.append(payload)

        if not accepted and not ignored and anchored and _looks_like_command(envelope.body):
            ignored.append({"reason": "malformed_command", "request_id": None,
                            "detail": "명령처럼 보이지만 JSON으로 해석하지 "
                                      "못했습니다. @pc 멘션과 ```json 코드블록 "
                                      "안에 {\"type\":\"pc.command\",...} "
                                      "형식으로 보내세요."})
        return accepted, ignored


# ---------------------------------------------------------------------------
# 결과 규격
# ---------------------------------------------------------------------------


def build_result(request_id: str, status: str, code: Optional[str],
                 message: str, data: Optional[dict] = None,
                 extra: Optional[dict] = None) -> dict:
    if code is not None and code not in ERROR_CODES:
        raise ValueError("규격에 없는 오류 코드: %s" % code)
    result = {
        "type": RESULT_TYPE,
        "request_id": request_id,
        "status": status,
        "code": code,
        "message": message,
        "agent": AGENT_VERSION,
    }
    if data is not None:
        result["data"] = data
    if extra:
        result.update(extra)
    return result


def format_result_message(result: dict, *, human_prefix: str = "") -> str:
    """방·1:1 에 보낼 본문. 사람이 읽을 한 줄 + 기계가 읽을 fenced JSON."""
    pretty = json.dumps(result, ensure_ascii=False, indent=2)
    head = human_prefix.strip() or _result_headline(result)
    return "%s\n```json\n%s\n```" % (head, pretty)


def _result_headline(result: dict) -> str:
    status = result.get("status")
    code = result.get("code")
    icon = {"ok": "✅", "denied": "⛔", "failed": "❌", "expired": "⌛",
            "pending_approval": "⏳"}.get(str(status), "•")
    parts = [icon, "%s `%s`" % (status, result.get("request_id", "")[:8])]
    if code:
        parts.append("· " + str(code))
    message = str(result.get("message") or "")
    if message:
        parts.append("· " + message)
    return " ".join(parts)


# ---------------------------------------------------------------------------
# 명령 처리 (검사 → 실행 → 재확인 → 결과)
# ---------------------------------------------------------------------------


class CommandProcessor:
    def __init__(
        self,
        validator: CommandValidator,
        fs: ReadOnlyFS,
        *,
        registry: Optional[RequestRegistry] = None,
        audit: Optional[Callable[[dict], None]] = None,
        approver: Optional[Callable[[dict], str]] = None,
        actions: Any = None,
        approval_timeout_seconds: int = 180,
        approval_channel: str = "pc",
        clock: Callable[[], float] = time.time,
        access_gate: Any = None,
    ):
        self.validator = validator
        self.fs = fs
        self.registry = registry or validator.registry
        self.audit = audit or (lambda _e: None)
        self.approver = approver
        self.actions = actions  # v1 ActionExecutor (없으면 v1 동사 실행 불가)
        self.approval_timeout_seconds = approval_timeout_seconds
        self.approval_channel = approval_channel
        self.clock = clock
        # 폰 허용 게이트 (v1.26): 허용 안 된 AI 명령은 검사 전에 거부.
        # 거부 결과는 registry 에 남기지 않아 허용 후 같은 request_id 재시도가 된다.
        self.access_gate = access_gate

    def handle(self, payload: dict, server_sender: str) -> dict:
        started = self.clock()
        request = CommandRequest.from_payload(payload, server_sender)
        if self.access_gate is not None and not self.access_gate.is_allowed(server_sender):
            result = build_result(
                request.request_id, "denied", "PC_LOCKED",
                "PC 잠금 상태예요. Owner가 폰 허브 페이지에서 접속을 "
                "허용해야 명령할 수 있어요.")
            self.audit({"event": "pc_locked_denied",
                        "request_id": request.request_id,
                        "sender": request.sender, "command": request.command})
            return result
        evaluation = self.validator.evaluate(request, payload_type=str(payload.get("type") or ""))
        result = self._from_evaluation(request, evaluation, started)
        self.audit({
            "event": "result", "request_id": request.request_id,
            "sender": request.sender, "command": request.command,
            "path": request.args.get("path"),
            "status": result["status"], "code": result.get("code"),
            "duration_ms": int((self.clock() - started) * 1000),
        })
        return result

    # ------------------------------------------------------------------
    def _from_evaluation(self, request: CommandRequest, evaluation: Evaluation,
                         started: float) -> dict:
        # 3단계 중복: 캐시된 결과만 재전송
        if evaluation.duplicate:
            cached = dict(evaluation.cached_result or {})
            cached["duplicate"] = True
            cached["code"] = cached.get("code") or "DUPLICATE"
            cached["message"] = (str(cached.get("message") or "") +
                                 " (이미 실행한 요청이라 결과만 다시 보냅니다)").strip()
            return cached

        if not evaluation.allowed:
            return build_result(request.request_id, "denied", evaluation.code,
                                evaluation.message)

        # 실행 전에 자리(claim)를 잡는다. 디스크에 남으므로 실행 중 크래시·재시작에도
        # 같은 request_id 가 두 번 실행되지 않는다.
        going_to_approval = (evaluation.status == "pending_approval"
                             and evaluation.verb is not None)
        claimed = self.registry.claim(
            request.request_id, sender=request.sender,
            expires_at=request.expires_at, now=self.clock(),
            status="pending_approval" if going_to_approval else "failed")
        if not claimed:
            cached = self.registry.get(request.request_id, self.clock()) or {}
            cached = dict(cached)
            cached["duplicate"] = True
            cached["code"] = cached.get("code") or "DUPLICATE"
            return cached

        # 승인 등급 (v0 동사는 모두 auto 라 실제로는 오지 않는다)
        if evaluation.status == "pending_approval" and evaluation.verb is not None:
            decision = "deny"
            if self.approver is not None:
                decision = self.approver({
                    "request_id": request.request_id,
                    "sender": request.sender,
                    "command": request.command,
                    "path": request.args.get("path"),
                    "grade": evaluation.verb.grade,
                    "reversible": evaluation.verb.reversible,
                    "channel": self.approval_channel,
                    "timeout": self.approval_timeout_seconds,
                    "detail": _approval_detail(request),
                    "args": dict(request.args),
                })
            if decision != "approve":
                code = "APPROVAL_TIMEOUT" if decision == "timeout" else "APPROVAL_DENIED"
                result = build_result(request.request_id, "denied", code,
                                      APPROVAL_MESSAGES[code])
                self.registry.remember(request.request_id, result, self.clock(),
                                       sender=request.sender,
                                       expires_at=request.expires_at)
                return result

        # 실행 + 재확인
        try:
            if self.actions is not None and request.command in self.actions.VERBS:
                data = self.actions.execute(request.command, request.args,
                                            sender=request.sender)
            else:
                data = self.fs.execute(request.command, request.args)
        except FSError as exc:
            # ui_macro 실패처럼 단계/원인/캡처 경로를 data 로 실어 보낸다.
            result = build_result(request.request_id, "failed", exc.code,
                                  exc.message,
                                  getattr(exc, "data", None) or None)
            self.registry.remember(request.request_id, result, self.clock(),
                                       sender=request.sender,
                                       expires_at=request.expires_at)
            return result
        except Exception as exc:  # pragma: no cover - 예상 밖 오류도 회신은 한다
            result = build_result(request.request_id, "failed", None,
                                  "실행 중 오류: %s" % exc)
            self.registry.remember(request.request_id, result, self.clock(),
                                       sender=request.sender,
                                       expires_at=request.expires_at)
            return result

        result = build_result(request.request_id, "ok", None,
                              _ok_message(request, data), data)
        self.registry.remember(request.request_id, result, self.clock(),
                                       sender=request.sender,
                                       expires_at=request.expires_at)
        return result


APPROVAL_MESSAGES = {
    "APPROVAL_DENIED": "소유자가 거부했어요. 아무것도 바꾸지 않았습니다.",
    "APPROVAL_TIMEOUT": "제한 시간 안에 승인하지 않아 자동으로 거부했어요. 필요하면 다시 요청해 주세요.",
}


def _ok_message(request: CommandRequest, data: dict) -> str:
    if request.command == "list_dir":
        return "폴더 목록 %d개%s" % (data.get("count", 0),
                                    " (일부만)" if data.get("truncated") else "")
    if request.command == "read_file":
        name = os.path.basename(data.get("path", ""))
        extra = " · 일부만" if data.get("truncated") else ""
        return "%s 읽음 (%d바이트%s)" % (name, data.get("bytes_read", 0), extra)
    if request.command == "stat":
        name = os.path.basename(data.get("path", ""))
        return "%s 상태 확인" % name
    if request.command == "search_text":
        return "검색 결과 %d건 (파일 %d개 확인)" % (data.get("match_count", 0),
                                                data.get("files_scanned", 0))
    if request.command == "run_program":
        if data.get("reused"):
            return data.get("message") or "이미 실행 중이라 재사용했습니다"
        return "프로그램 실행: %s (pid %s)" % (data.get("program"), data.get("pid"))
    if request.command == "open_chrome":
        return "크롬 %s 프로필 열림 (pid %s)" % (data.get("profile"),
                                                 data.get("pid"))
    if request.command == "ui_window_select":
        bound = data.get("bound_window") or {}
        return "내 창 고정: %s (handle %s)" % (bound.get("title"),
                                              bound.get("handle"))
    if request.command == "ui_window_release":
        return "내 창 고정 해제"
    if request.command == "ui_window_move":
        return "창 배열 변경%s: %s" % (
            "" if data.get("verified") else " (미확인)", data.get("window"))
    if request.command == "ui_window_snap":
        return "창 %s 배치%s: %s" % (
            data.get("side"), "" if data.get("verified") else " (미확인)",
            data.get("window"))
    if request.command == "ui_click":
        return "클릭: %s" % data.get("clicked")
    if request.command == "ui_click_at":
        at = data.get("clicked_at") or [None, None]
        return "좌표 클릭 전송: (%s, %s) %s 기준 — 반영 여부는 캡처로 확인" \
            % (at[0], at[1], data.get("relative_to"))
    if request.command == "ui_scroll_at":
        at = data.get("scrolled_at") or [None, None]
        names = {"down": "아래", "up": "위", "left": "왼쪽", "right": "오른쪽"}
        return "좌표 휠 스크롤 전송: (%s, %s) %s %s칸 — 반영 여부는 캡처로 확인" \
            % (at[0], at[1], names.get(data.get("direction"),
                                       data.get("direction")),
               data.get("amount"))
    if request.command == "ui_file_dialog":
        if data.get("action") == "inspect":
            return "파일 대화상자 확인: %s" % data.get("dialog_title")
        if data.get("dialog_closed"):
            return "파일 대화상자 %s 완료 (닫힘 확인): %s" % (
                "취소" if data.get("action") == "cancel" else "열기",
                data.get("path") or data.get("dialog_title"))
        return "파일 대화상자 조작 전송 — 닫힘 미확인, 캡처로 확인 필요: %s" \
            % (data.get("path") or data.get("dialog_title"))
    if request.command == "ui_type":
        return "%s 에 %d자 입력" % (data.get("typed_into"), data.get("length", 0))
    if request.command == "ui_read":
        return "%s 값 읽음" % data.get("name")
    if request.command == "ui_windows":
        return "열린 창 %d개" % data.get("count", 0)
    if request.command == "ui_tree":
        return "화면 구조 읽음 (%s)" % data.get("window")
    if request.command == "ui_key":
        return "키 입력: %s" % data.get("key")
    if request.command == "ui_tabs":
        selected = data.get("selected")
        if selected:
            return "탭 선택: %s (탭 %d개 중)" % (selected.get("title"),
                                                  data.get("count", 0))
        return "열린 탭 %d개" % data.get("count", 0)
    if request.command == "screenshot":
        return "화면 캡처: %s (%sx%s)" % (data.get("window"),
                                          data.get("width"), data.get("height"))
    if request.command == "ui_scroll":
        names = {"down": "아래", "up": "위", "left": "왼쪽", "right": "오른쪽"}
        return "스크롤: %s %s칸" % (names.get(data.get("direction"),
                                              data.get("direction")),
                                   data.get("amount"))
    if request.command == "ui_snapshot":
        return "스냅샷 읽음: %s (ref %d개, %d초 유효)" % (
            data.get("window"), data.get("ref_count", 0),
            data.get("ref_ttl_seconds", 90))
    if request.command == "ui_click_ref":
        element = data.get("element") or {}
        return "ref %s 클릭: %s" % (data.get("ref"),
                                     element.get("name") or "?")
    if request.command == "ui_type_ref":
        return "ref %s 에 %d자 입력" % (data.get("ref"),
                                         data.get("length", 0))
    if request.command == "ui_macro":
        return "매크로 완료: %d/%d단계, verify 통과 (execution_id %s)" % (
            data.get("completed_steps", 0), data.get("step_count", 0),
            data.get("execution_id"))
    if request.command == "browser_status":
        profiles = data.get("connected_profiles") or []
        return "브라우저 브리지: %s" % (
            ", ".join(p.get("profile", "?") for p in profiles)
            if profiles else "연결된 확장 없음")
    if request.command == "browser_snapshot":
        return "페이지 스냅샷: %s (요소 %d개, ref 90초 유효)" % (
            data.get("title") or data.get("url") or "?",
            data.get("returned", 0))
    if request.command == "browser_click":
        return "브라우저 클릭: %s" % (data.get("clicked") or "?")
    if request.command == "browser_type":
        return "브라우저 입력: %s" % (data.get("typed_into") or "?")
    if request.command in ("browser_navigate", "browser_new_tab"):
        return "브라우저 이동: %s" % (data.get("url") or "?")
    if request.command.startswith("browser_"):
        return "브라우저 %s 완료" % request.command
    return "완료"


# ---------------------------------------------------------------------------
# 폴러
# ---------------------------------------------------------------------------


@dataclass
class PollReport:
    dms_read: int = 0
    room_posts_read: int = 0
    commands: int = 0
    results: list[dict] = field(default_factory=list)
    ignored: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    cursors: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "dms_read": self.dms_read,
            "room_posts_read": self.room_posts_read,
            "commands": self.commands,
            "result_count": len(self.results),
            "ignored_count": len(self.ignored),
            "errors": self.errors,
            "cursors": self.cursors,
        }


class Poller:
    """허브를 폴링해 명령을 실행하고 결과를 회신한다.

    `startup_full_rescan=True`(기본)이면 방을 `since=0` 부터 다시 읽는다.
    서버 재시작 후 `since` 를 믿을 수 없다는 키링 지적(규격 §7)을 반영한 안전 설계다.
    """

    def __init__(
        self,
        client: HubClient,
        processor: CommandProcessor,
        *,
        handle: str,
        rooms: Iterable[str] = ("general",),
        allow_dm: bool = True,
        audit: Optional[Callable[[dict], None]] = None,
        startup_full_rescan: bool = True,
        reply: bool = True,
    ):
        self.client = client
        self.processor = processor
        self.handle = handle
        self.rooms = list(rooms)
        self.allow_dm = allow_dm
        self.extractor = CommandExtractor(handle)
        self.audit = audit or (lambda _e: None)
        self.startup_full_rescan = startup_full_rescan
        self.reply = reply
        self.cursors: dict[str, int] = {room: 0 for room in self.rooms}
        self._first_pass = True

    # ------------------------------------------------------------------
    def poll_once(self) -> PollReport:
        report = PollReport(cursors=dict(self.cursors))

        if self.allow_dm:
            try:
                self._poll_dm(report)
            except HubError as exc:
                report.errors.append("dm: " + exc.message)
                self.audit({"event": "hub_error", "channel": "dm", "error": exc.message})

        for room in self.rooms:
            try:
                self._poll_room(room, report)
            except HubError as exc:
                report.errors.append("%s: %s" % (room, exc.message))
                self.audit({"event": "hub_error", "channel": room, "error": exc.message})

        self._first_pass = False
        report.cursors = dict(self.cursors)
        return report

    # ------------------------------------------------------------------
    def _poll_dm(self, report: PollReport) -> None:
        for summary in self.client.inbox_unread():
            message_id = summary.get("id")
            try:
                message = self.client.get_message(message_id)
            except HubError as exc:
                report.errors.append("message %s: %s" % (message_id, exc.message))
                continue
            if not isinstance(message, dict):
                continue
            # 서버가 준 발신자만 쓴다. 본문 from 은 절대 쓰지 않는다.
            sender = str(message.get("sender") or message.get("from") or "").strip()
            envelope = Envelope(
                channel="dm", message_id=message_id, sender=sender,
                body=str(message.get("body") or ""),
                subject=message.get("subject"), ts=message.get("ts"),
                attachments=list(message.get("attachments") or []), raw=message,
            )
            report.dms_read += 1
            self._handle_envelope(envelope, report, reply_channel="dm")
            try:
                self.client.ack(message_id)
            except HubError as exc:
                report.errors.append("ack %s: %s" % (message_id, exc.message))

    def _poll_room(self, room: str, report: PollReport) -> None:
        since = 0 if (self._first_pass and self.startup_full_rescan) else self.cursors.get(room, 0)
        messages = self.client.room_messages(room, since=since)
        for message in messages:
            message_id = message.get("id")
            if isinstance(message_id, int):
                self.cursors[room] = max(self.cursors.get(room, 0), message_id)
            sender = str(message.get("sender") or message.get("from") or "").strip()
            envelope = Envelope(
                channel="room", message_id=message_id, sender=sender,
                body=str(message.get("body") or ""), room=message.get("room") or room,
                ts=message.get("ts"), attachments=list(message.get("attachments") or []),
                raw=message,
            )
            report.room_posts_read += 1
            if _strip_at(sender).lower() == _strip_at(self.handle).lower():
                continue  # 내가 쓴 글은 무시
            self._handle_envelope(envelope, report, reply_channel="room")

    # ------------------------------------------------------------------
    def _handle_envelope(self, envelope: Envelope, report: PollReport,
                         reply_channel: str) -> None:
        accepted, ignored = self.extractor.extract(envelope)
        for item in ignored:
            report.ignored.append(dict(item, sender=envelope.sender,
                                       message_id=envelope.message_id))
            self.audit({"event": "ignored", "sender": envelope.sender,
                        "message_id": envelope.message_id, **item})
            if item.get("reason") == "malformed_command" and self.reply:
                # 형식이 틀린 명령을 조용히 버리지 않고 즉시 오류를
                # 돌려준다(v1.33). 실행은 하지 않는다.
                result = build_result(
                    str(item.get("request_id") or ""), "failed",
                    "UNKNOWN_COMMAND", str(item.get("detail") or
                                           "명령 형식이 틀렸습니다."))
                report.results.append(result)
                try:
                    self._send_result(envelope, reply_channel, result)
                except HubError as exc:
                    report.errors.append("reply: " + exc.message)
                    self.audit({"event": "reply_failed",
                                "request_id": result.get("request_id"),
                                "error": exc.message})
        for payload in accepted:
            try:
                result = self.processor.handle(payload, envelope.sender)
            except Exception as exc:  # 처리 중 예상 밖 오류도 회신한다
                result = build_result(str(payload.get("request_id") or ""), "failed",
                                      None, "처리 중 오류: %s" % exc)
                self.audit({"event": "processor_error", "sender": envelope.sender,
                            "request_id": payload.get("request_id"), "error": str(exc)})
            report.commands += 1
            report.results.append(result)
            if self.reply:
                try:
                    self._send_result(envelope, reply_channel, result)
                except HubError as exc:
                    report.errors.append("reply: " + exc.message)
                    self.audit({"event": "reply_failed", "request_id": result.get("request_id"),
                                "error": exc.message})

    def _send_result(self, envelope: Envelope, reply_channel: str, result: dict) -> None:
        body = format_result_message(result, human_prefix="@%s " % _strip_at(envelope.sender)
                                     + _result_headline(result))
        attachments = None
        shot = (result.get("data") or {}).get("screenshot_path")
        if shot and os.path.exists(shot):
            try:
                up = self.client.upload(shot)
                fid = up.get("file_id") or up.get("id")
                if fid:
                    attachments = [fid]  # 서버 규격: file_id 문자열 목록
            except Exception:
                attachments = None
        if reply_channel == "room" and envelope.room:
            self.client.room_send(envelope.room, body, attachments=attachments)
        else:
            target = _strip_at(envelope.sender)
            if not target:
                raise HubError("회신할 발신자 핸들이 없습니다.")
            self.client.send_dm("@" + target,
                                "pc.result %s" % str(result.get("request_id"))[:8], body)
        self.audit({"event": "replied", "request_id": result.get("request_id"),
                    "channel": reply_channel, "room": envelope.room})


def _strip_at(handle: str) -> str:
    return (handle or "").lstrip("@")


# ---------------------------------------------------------------------------
# 편의: 결과 회신용 본문
# ---------------------------------------------------------------------------


def result_body(result: dict, to_handle: Optional[str] = None) -> str:
    prefix = ""
    if to_handle:
        prefix = "@%s " % _strip_at(to_handle)
    return format_result_message(result, human_prefix=prefix + _result_headline(result))


def _approval_detail(request: CommandRequest) -> str:
    try:
        from pc_actions import approval_detail
        return approval_detail(request.command, request.args)
    except Exception:
        return request.command
