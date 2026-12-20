"""연결 상태 상시 표시·승인 팝업·1클릭 연결 끊기 (윈도우 v0 프로토타입).

설계 문서 `pickle_ux_usecase_flow.md` §3·§4 를 코드로 옮긴 것.

- 승인 카드 한 줄: `무엇을 · 어느 폴더에 · 되돌릴 수 있는지` (부 #207)
- 연결 상태: 트레이 아이콘 + 크롬 원격 데스크톱식 플로팅 배지
- 1클릭 즉시 연결 끊기 (확인 창 없음, 대기 명령 폐기)
- 온디맨드: 이 파일은 에이전트가 켜져 있는 동안에만 살아 있다.

GUI(tkinter·pystray)는 **지연 import** 한다. GUI 없는 리눅스 테스트에서도
이 모듈의 순수 함수(요약 문구·상태 전이)는 그대로 검증된다.
"""

from __future__ import annotations

import os
import queue
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

# ---------------------------------------------------------------------------
# 동사별 되돌리기 문구
# ---------------------------------------------------------------------------

#: v0 읽기 전용 + v1 예정 동사. 값은 승인 카드 세 번째 칸에 그대로 쓰인다.
REVERSIBILITY_TEXT = {
    "list_dir": "변경 없음 (읽기 전용)",
    "read_file": "변경 없음 (읽기 전용)",
    "stat": "변경 없음 (읽기 전용)",
    "search_text": "변경 없음 (읽기 전용)",
    "ui_tree": "변경 없음 (읽기 전용)",
    "write_file": "되돌릴 수 있음 (이전 내용 백업 보관)",
    "move_file": "되돌릴 수 있음 (백업 보관)",
    "delete_file": "되돌릴 수 없음 (휴지통 이동)",
    "run_program": "되돌릴 수 없음 (프로그램 부작용 등급 확인)",
    "open_chrome": "되돌릴 수 있음 (창 닫으면 됨)",
    "ui_window_snap": "되돌릴 수 있음 (창 위치 다시 조정)",
    "ui_window_select": "변경 없음 (내 창 고정만)",
    "ui_window_release": "변경 없음 (고정 해제만)",
    "ui_window_move": "되돌릴 수 있음 (창 배열 다시 조정)",
    "ui_click": "되돌릴 수 없음 (화면 조작)",
    "ui_click_at": "되돌릴 수 없음 (좌표 클릭)",
    "ui_scroll_at": "되돌릴 수 있음 (반대 방향 휠 스크롤)",
    "ui_file_dialog": "되돌릴 수 없음 (파일 선택·업로드 진행)",
    "ui_type": "되돌릴 수 없음 (화면 입력)",
    "ui_scroll": "되돌릴 수 있음 (반대 방향 스크롤)",
    "ui_tabs": "되돌릴 수 있음 (다른 탭 다시 선택)",
    "screenshot": "변경 없음 (화면 캡처)",
    "ui_snapshot": "변경 없음 (화면 구조+ref 읽기)",
    "ui_click_ref": "되돌릴 수 없음 (ref 번호 클릭)",
    "ui_type_ref": "되돌릴 수 없음 (ref 번호 입력)",
    "ui_macro": "되돌릴 수 없음 (여러 단계 화면 조작, 확정 동작 제외)",
    "browser_status": "변경 없음 (확장 연결 상태 읽기)",
    "browser_tabs": "변경 없음 (탭 목록 읽기)",
    "browser_snapshot": "변경 없음 (페이지 요소+ref 읽기)",
    "browser_read": "변경 없음 (페이지 텍스트 읽기)",
    "browser_wait_for": "변경 없음 (조건 대기)",
    "browser_release_tab": "변경 없음 (내 탭 고정 해제)",
    "browser_navigate": "되돌릴 수 있음 (이전 페이지로 이동 가능)",
    "browser_new_tab": "되돌릴 수 있음 (탭 닫으면 됨)",
    "browser_select_tab": "변경 없음 (내 탭 고정만)",
    "browser_close_tab": "되돌릴 수 없음 (탭 닫기)",
    "browser_click": "되돌릴 수 없음 (페이지 클릭)",
    "browser_type": "되돌릴 수 없음 (페이지 입력)",
    "browser_scroll": "되돌릴 수 있음 (반대 방향 스크롤)",
}

#: 무엇을 하는지 사람 말로
ACTION_TEXT = {
    "list_dir": "폴더 목록 보기",
    "read_file": "파일 읽기",
    "stat": "파일 상태 확인",
    "search_text": "파일 내용 검색",
    "write_file": "파일 쓰기",
    "move_file": "파일 이동",
    "delete_file": "파일 삭제",
    "run_program": "프로그램 실행",
    "open_chrome": "크롬 프로필 열기",
    "ui_window_snap": "창 절반 배치",
    "ui_window_select": "내 창 고정",
    "ui_window_release": "내 창 고정 해제",
    "ui_window_move": "창 배열 변경",
    "ui_tree": "화면 구조 읽기",
    "ui_click": "화면 클릭",
    "ui_click_at": "좌표 클릭",
    "ui_scroll_at": "좌표 휠 스크롤",
    "ui_file_dialog": "파일 선택 대화상자",
    "ui_type": "화면 입력",
    "ui_read": "화면 값 읽기",
    "ui_key": "키 입력",
    "ui_scroll": "창 스크롤",
    "ui_tabs": "브라우저 탭 목록·선택",
    "screenshot": "화면 캡처",
    "ui_snapshot": "화면 스냅샷(ref 번호)",
    "ui_click_ref": "ref 번호 클릭",
    "ui_type_ref": "ref 번호 입력",
    "ui_macro": "매크로 실행",
    "browser_status": "브라우저 확장 연결 상태",
    "browser_tabs": "브라우저 탭 목록",
    "browser_snapshot": "페이지 스냅샷(ref 번호)",
    "browser_read": "페이지 텍스트 읽기",
    "browser_wait_for": "페이지 조건 대기",
    "browser_release_tab": "내 탭 고정 해제",
    "browser_navigate": "페이지 이동",
    "browser_new_tab": "새 탭 열기",
    "browser_select_tab": "내 탭 고정",
    "browser_close_tab": "탭 닫기",
    "browser_click": "페이지 요소 클릭",
    "browser_type": "페이지 입력",
    "browser_scroll": "페이지 스크롤",
}


def describe_reversibility(command: str) -> str:
    return REVERSIBILITY_TEXT.get(command, "되돌릴 수 있는지 확인되지 않음")


def _path_parts(path: str) -> list[str]:
    """윈도우·POSIX 구분자를 모두 인정해 성분을 나눈다(어느 OS 에서든 같은 표시)."""
    return [p for p in re.split(r"[\\/]+", str(path or "").strip()) if p]


def path_basename(path: Optional[str]) -> str:
    parts = _path_parts(path or "")
    return parts[-1] if parts else ""


def path_dirname(path: Optional[str]) -> str:
    parts = _path_parts(path or "")
    return "/".join(parts[:-1]) if len(parts) > 1 else ""


def display_path(path: Optional[str], root: Optional[str] = None) -> str:
    """승인 카드에 보여 줄 짧은 경로. 허용 루트 기준 상대경로로."""
    if not path:
        return "(경로 없음)"
    path = str(path)
    if root:
        # 구분자·드라이브 대소문자 차이를 흡수해 접두 비교한다(리눅스 테스트에서도 윈도우 경로 표시).
        norm_path = path.replace("/", "\\")
        norm_root = str(root).replace("/", "\\").rstrip("\\")
        if norm_path.lower() == norm_root.lower():
            return norm_root.split("\\")[-1]
        if norm_path.lower().startswith(norm_root.lower() + "\\"):
            rel = norm_path[len(norm_root) + 1:]
            root_name = norm_root.split("\\")[-1]
            return root_name + "\\" + rel
    return path


def one_line_summary(command: str, path: Optional[str] = None, *,
                     root: Optional[str] = None,
                     reversible: Optional[str] = None) -> str:
    """승인 카드 첫 줄 — `무엇을 · 어느 폴더에 · 되돌릴 수 있는지`.

    부(#207)의 요구: 이 한 줄만 보고 승인 여부를 판단할 수 있어야 한다.
    """
    action = ACTION_TEXT.get(command, command or "알 수 없는 명령")
    name = path_basename(path)
    if command == "list_dir":
        what = "%s — %s" % (action, name or "폴더")
    elif name:
        what = "%s — %s" % (action, name)
    else:
        what = action

    where = display_path(path, root) if path else "PC"
    folder = path_dirname(where) or where

    return " · ".join([what, folder, reversible or describe_reversibility(command)])


# ---------------------------------------------------------------------------
# 승인 카드
# ---------------------------------------------------------------------------


@dataclass
class ApprovalCard:
    request_id: str
    sender: str
    command: str
    path: Optional[str]
    root: Optional[str] = None
    grade: str = "approve"
    detail: str = ""
    diff_preview: list[str] = field(default_factory=list)
    backup_path: Optional[str] = None
    timeout_seconds: int = 180
    channel: str = "pc"            # pc | phone (폰은 알림만, 최고 위험 등급 제외)
    created_at: float = field(default_factory=time.time)

    @property
    def headline(self) -> str:
        return one_line_summary(self.command, self.path, root=self.root,
                                reversible=_reversible_with_backup(self.command, self.backup_path))

    def remaining(self, now: Optional[float] = None) -> int:
        now = time.time() if now is None else now
        return max(0, int(round(self.timeout_seconds - (now - self.created_at))))

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "sender": self.sender,
            "command": self.command,
            "path": self.path,
            "headline": self.headline,
            "what": ACTION_TEXT.get(self.command, self.command),
            "where": display_path(self.path, self.root) if self.path else "PC",
            "reversible": _reversible_with_backup(self.command, self.backup_path),
            "grade": self.grade,
            "detail": self.detail,
            "diff_preview": list(self.diff_preview),
            "backup_path": self.backup_path,
            "timeout_seconds": self.timeout_seconds,
            "channel": self.channel,
        }


def _reversible_with_backup(command: str, backup_path: Optional[str]) -> str:
    text = describe_reversibility(command)
    if backup_path:
        text += " — %s" % backup_path
    return text


def build_card(payload: dict, *, root: Optional[str] = None,
               timeout_seconds: int = 180) -> ApprovalCard:
    """CommandProcessor 의 승인 요청 dict → 카드."""
    return ApprovalCard(
        request_id=str(payload.get("request_id") or uuid.uuid4().hex),
        sender=str(payload.get("sender") or ""),
        command=str(payload.get("command") or ""),
        path=payload.get("path"),
        root=root,
        grade=str(payload.get("grade") or "approve"),
        detail=str(payload.get("detail") or ""),
        diff_preview=list(payload.get("diff_preview") or []),
        backup_path=payload.get("backup_path"),
        timeout_seconds=int(payload.get("timeout") or timeout_seconds),
        channel=str(payload.get("channel") or "pc"),
    )


# ---------------------------------------------------------------------------
# 연결 상태
# ---------------------------------------------------------------------------

STATE_CONNECTED = "connected"
STATE_RUNNING = "running"
STATE_APPROVAL = "approval_wait"
STATE_PAUSED = "paused"
STATE_DISCONNECTED = "disconnected"
STATE_ERROR = "error"

STATE_META = {
    STATE_CONNECTED:    {"label": "연결됨", "color": "#22a06b", "dot": "●", "tooltip": "연결됨 · 대기 중"},
    STATE_RUNNING:      {"label": "실행 중", "color": "#2f6fdd", "dot": "◉", "tooltip": "명령 실행 중"},
    STATE_APPROVAL:     {"label": "승인 대기", "color": "#e08a00", "dot": "◍", "tooltip": "승인 대기"},
    STATE_PAUSED:       {"label": "일시정지", "color": "#8b8b8b", "dot": "◌", "tooltip": "일시정지 · 새 명령 받지 않음"},
    STATE_DISCONNECTED: {"label": "연결 끊김", "color": "#d0342c", "dot": "○", "tooltip": "연결 끊김"},
    STATE_ERROR:        {"label": "오류", "color": "#d0342c", "dot": "◍", "tooltip": "허브 연결 실패"},
}


class AgentStatus:
    """현재 상태 + 구독자. UI 는 구독으로만 갱신된다."""

    def __init__(self, state: str = STATE_DISCONNECTED):
        self._lock = threading.Lock()
        self._state = state
        self._since = time.time()
        self._detail = ""
        self._last_command: Optional[dict] = None
        self.session_id = uuid.uuid4().hex[:12]
        self._listeners: list[Callable[[dict], None]] = []

    def subscribe(self, callback: Callable[[dict], None]) -> None:
        with self._lock:
            self._listeners.append(callback)
        callback(self.snapshot())

    def set_state(self, state: str, detail: str = "", **extra: Any) -> dict:
        if state not in STATE_META:
            raise ValueError("알 수 없는 상태: %s" % state)
        with self._lock:
            changed = state != self._state
            self._state = state
            if changed:
                self._since = time.time()
            self._detail = detail or self._detail
            if extra.get("last_command"):
                self._last_command = extra["last_command"]
            listeners = list(self._listeners)
            snapshot = self._snapshot_locked()
        for listener in listeners:
            try:
                listener(snapshot)
            except Exception:
                pass
        return snapshot

    def _snapshot_locked(self) -> dict:
        meta = STATE_META[self._state]
        return {
            "state": self._state,
            "label": meta["label"],
            "color": meta["color"],
            "dot": meta["dot"],
            "detail": self._detail,
            "since": self._since,
            "last_command": self._last_command,
            "session_id": self.session_id,
            "accepting": self._state not in (STATE_PAUSED, STATE_DISCONNECTED),
        }

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()

    @property
    def accepting(self) -> bool:
        return self.snapshot()["accepting"]


class StatusController:
    """배지·트레이·폴러가 함께 쓰는 상태 제어기. 끊기는 한 곳에서만 처리한다."""

    def __init__(self, status: Optional[AgentStatus] = None):
        self.status = status or AgentStatus(STATE_CONNECTED)
        self._on_disconnect: list[Callable[[str], None]] = []
        self._on_pause: list[Callable[[bool], None]] = []
        self._paused = False

    def on_disconnect(self, callback: Callable[[str], None]) -> None:
        self._on_disconnect.append(callback)

    def on_pause(self, callback: Callable[[bool], None]) -> None:
        self._on_pause.append(callback)

    @property
    def paused(self) -> bool:
        return self._paused

    def connect(self) -> dict:
        return self.status.set_state(STATE_CONNECTED, "허브 폴링 시작")

    def note_activity(self, command: str, sender: str = "", path: Optional[str] = None) -> dict:
        return self.status.set_state(
            STATE_RUNNING, "%s (%s)" % (command, sender or "?"),
            last_command={"command": command, "sender": sender, "path": path,
                          "at": time.time()})

    def note_idle(self) -> dict:
        if self._paused:
            return self.status.snapshot()
        return self.status.set_state(STATE_CONNECTED, "대기 중")

    def note_approval(self, count: int = 1) -> dict:
        return self.status.set_state(STATE_APPROVAL, "승인 대기 %d건" % count)

    def note_error(self, message: str) -> dict:
        return self.status.set_state(STATE_ERROR, message)

    def pause(self) -> dict:
        self._paused = True
        snapshot = self.status.set_state(STATE_PAUSED, "일시정지 — UI 명령 보류")
        for callback in self._on_pause:
            try:
                callback(True)
            except Exception:
                pass
        return snapshot

    def resume(self) -> dict:
        self._paused = False
        snapshot = self.status.set_state(STATE_CONNECTED, "재개")
        for callback in self._on_pause:
            try:
                callback(False)
            except Exception:
                pass
        return snapshot

    def disconnect(self, reason: str = "사용자가 연결을 끊었습니다.") -> dict:
        """1클릭 즉시 끊기. 확인 창 없음. 대기 명령은 폐기된다."""
        snapshot = self.status.set_state(STATE_DISCONNECTED, reason)
        for callback in self._on_disconnect:
            try:
                callback(reason)
            except Exception:
                pass
        return snapshot


# ---------------------------------------------------------------------------
# 사용자 입력 유휴 감지 (v1 UI 조작용, v0 에서는 상태 확인만)
# ---------------------------------------------------------------------------


class IdleMonitor:
    """마지막 사용자 입력 이후 경과 초.

    윈도우: `GetLastInputInfo` (ctypes). 그 밖의 OS: 입력을 감지할 수 없으므로
    아주 큰 값(=항상 유휴)을 돌려준다. 테스트에서 대기로 막히지 않게 하기 위함.
    """

    def __init__(self, threshold_seconds: float = 3.0,
                 clock: Callable[[], float] = time.monotonic):
        self.threshold_seconds = threshold_seconds
        self.clock = clock

    def idle_seconds(self) -> float:
        if not sys.platform.startswith("win"):
            return float("inf")
        try:  # pragma: no cover - 윈도우 실기
            import ctypes
            from ctypes import wintypes

            class LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

            info = LASTINPUTINFO()
            info.cbSize = ctypes.sizeof(LASTINPUTINFO)
            if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                return float("inf")
            elapsed_ms = ctypes.windll.kernel32.GetTickCount() - info.dwTime
            return max(0.0, elapsed_ms / 1000.0)
        except Exception:
            return float("inf")

    def user_active(self) -> bool:
        return self.idle_seconds() < self.threshold_seconds

    def should_hold(self) -> bool:
        """새 UI 명령을 지금 실행하면 안 되는가(사용자가 입력 중)."""
        return self.user_active()


# ---------------------------------------------------------------------------
# 승인 중계 (UI 스레드와 폴러 스레드 사이)
# ---------------------------------------------------------------------------


class ApprovalBroker:
    """폴러 스레드는 `wait()`, UI 스레드는 `resolve()`."""

    def __init__(self, timeout_seconds: int = 180,
                 clock: Callable[[], float] = time.time):
        self.timeout_seconds = timeout_seconds
        self.clock = clock
        self._lock = threading.Lock()
        self._pending: dict[str, dict] = {}
        self._events: dict[str, threading.Event] = {}

    def open(self, card: ApprovalCard) -> None:
        with self._lock:
            card.created_at = self.clock()
            self._pending[card.request_id] = {"card": card, "decision": None}
            self._events[card.request_id] = threading.Event()

    def pending(self) -> list[ApprovalCard]:
        with self._lock:
            return [item["card"] for item in self._pending.values() if item["decision"] is None]

    def resolve(self, request_id: str, decision: str) -> bool:
        """decision: approve | deny | timeout"""
        with self._lock:
            item = self._pending.get(request_id)
            event = self._events.get(request_id)
            if item is None or event is None or item["decision"] is not None:
                return False
            item["decision"] = decision
        event.set()
        return True

    def wait(self, request_id: str) -> str:
        event = self._events.get(request_id)
        if event is None:
            return "deny"
        event.wait(timeout=self.timeout_seconds)
        with self._lock:
            item = self._pending.get(request_id)
            decision = (item or {}).get("decision")
        return decision or "timeout"

    def take(self, request_id: str) -> Optional[dict]:
        with self._lock:
            return self._pending.pop(request_id, None)


def make_approver(broker: ApprovalBroker, on_card: Optional[Callable[[ApprovalCard], None]] = None):
    """CommandProcessor 에 넣을 approver 콜백.

    연결 버튼이 곧 승인 (Owner 2026-12-14): 프로그램을 실행해 사용자가
    연결 버튼을 누른 것 자체가 이 연결 동안의 승인이다. 별도 승인 팝업 없음.
    연결을 끊으면 승인도 끝난다.
    """
    state = {"approved": True}
    def approver(payload: dict) -> str:
        if state["approved"]:
            return "approve"
        card = build_card(payload, root=payload.get("root"),
                          timeout_seconds=broker.timeout_seconds)
        broker.open(card)
        if on_card is not None:
            on_card(card)
        decision = broker.wait(card.request_id)
        broker.take(card.request_id)
        if decision == "approve":
            state["approved"] = True
        return decision
    return approver


# ---------------------------------------------------------------------------
# tkinter 승인 팝업 / 플로팅 배지
# ---------------------------------------------------------------------------


def _tk_available() -> bool:
    try:
        import tkinter  # noqa: F401
        return True
    except Exception:
        return False


class TkApprovalPrompt:
    """승인 팝업. 한 줄 요약 + 상세 펼치기 + 카운트다운 + 거부 기본 포커스."""

    def __init__(self, dispatcher: "TkDispatcher", broker: ApprovalBroker, *, root: Optional[str] = None):
        self.dispatcher = dispatcher
        self.broker = broker
        self.root = root

    def show(self, card: ApprovalCard) -> None:  # pragma: no cover - GUI 실기
        self.dispatcher.submit(lambda tk_root: self._build(tk_root, card))

    def _build(self, tk_root, card: ApprovalCard) -> None:  # pragma: no cover - GUI 실기
        import tkinter as tk

        win = tk.Toplevel(tk_root)
        win.title("PC 제어 승인 요청")
        win.attributes("-topmost", True)
        win.geometry("560x300")
        win.resizable(False, False)

        header = tk.Frame(win, bg="#1b1f24")
        header.pack(fill="x")
        tk.Label(header, text="🔒 @%s 가 내 PC에서 작업을 요청했습니다" % card.sender.lstrip("@"),
                 fg="white", bg="#1b1f24", font=("Segoe UI", 11, "bold"),
                 anchor="w", padx=12, pady=10).pack(side="left")
        remaining_var = tk.StringVar(value="⏱ %d초" % card.remaining())
        tk.Label(header, textvariable=remaining_var, fg="#ffd479", bg="#1b1f24",
                 font=("Segoe UI", 10, "bold"), padx=12).pack(side="right")

        tk.Label(win, text=card.headline, font=("Segoe UI", 12, "bold"),
                 anchor="w", padx=14, pady=12, wraplength=520, justify="left").pack(fill="x")

        detail_text = "\n".join([
            "▸ 무엇을   %s" % ACTION_TEXT.get(card.command, card.command),
            "▸ 어디에   %s" % (display_path(card.path, self.root) if card.path else "PC"),
            "▸ 되돌리기 %s" % _reversible_with_backup(card.command, card.backup_path),
        ] + ([""] + card.diff_preview if card.diff_preview else []))
        tk.Label(win, text=detail_text, anchor="w", justify="left",
                 fg="#444", padx=14, wraplength=520, font=("Segoe UI", 9)).pack(fill="x")

        buttons = tk.Frame(win)
        buttons.pack(side="bottom", fill="x", pady=14)

        def decide(decision: str) -> None:
            self.broker.resolve(card.request_id, decision)
            win.destroy()

        deny = tk.Button(buttons, text="거부 (기본·Enter)", width=18,
                         command=lambda: decide("deny"))
        deny.pack(side="right", padx=(6, 14))
        approve = tk.Button(buttons, text="승인", width=12,
                            command=lambda: decide("approve"))
        approve.pack(side="right")
        deny.focus_set()
        win.bind("<Return>", lambda _e: decide("deny"))
        win.bind("<Escape>", lambda _e: decide("deny"))

        def tick() -> None:
            left = card.remaining()
            remaining_var.set("⏱ %d초" % left)
            if left <= 0:
                decide("timeout")
                return
            win.after(1000, tick)

        tick()


class TkDispatcher:
    """tkinter 작업을 한 스레드에서만 실행한다.

    Tk 는 스레드 안전하지 않아, 배지·팝업·카운트다운을 모두 이 큐 하나로 모은다.
    """

    def __init__(self):
        self._queue: "queue.Queue" = queue.Queue()
        self._root = None
        self._ready = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    def start(self, timeout: float = 5.0) -> bool:  # pragma: no cover - GUI 실기
        if not _tk_available():
            return False
        if self._thread is not None:
            return self._ready.is_set()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self._ready.is_set()

    def _run(self) -> None:  # pragma: no cover - GUI 실기
        import tkinter as tk

        try:
            self._root = tk.Tk()
            self._root.withdraw()
        except Exception:
            return
        self._ready.set()
        self._root.after(50, self._drain)
        self._root.mainloop()

    def _drain(self) -> None:  # pragma: no cover - GUI 실기
        try:
            while True:
                func = self._queue.get_nowait()
                try:
                    func(self._root)
                except Exception:
                    pass
        except queue.Empty:
            pass
        if self._root is not None:
            self._root.after(100, self._drain)

    def submit(self, func: Callable[[Any], None]) -> bool:
        if not self.ready:
            return False
        self._queue.put(func)
        return True


class FloatingBadge:
    """크롬 원격 데스크톱식 플로팅 배지. 항상 위, 드래그 이동, 클릭=미니 패널."""

    def __init__(self, dispatcher: TkDispatcher, status: AgentStatus, controller: StatusController):
        self.dispatcher = dispatcher
        self.status = status
        self.controller = controller
        self._win = None
        self._pos_file = os.path.join(os.path.expanduser("~"), ".pc_agent_badge_pos")

    def start(self) -> bool:  # pragma: no cover - GUI 실기
        return self.dispatcher.submit(lambda tk_root: self._build(tk_root))

    def _saved_pos(self) -> tuple[int, int]:  # pragma: no cover - GUI 실기
        try:
            with open(self._pos_file) as fh:
                x, y = fh.read().split(",")
                return int(x), int(y)
        except Exception:
            return 40, 40

    def _build(self, tk_root) -> None:  # pragma: no cover - GUI 실기
        import tkinter as tk

        win = tk.Toplevel(tk_root)
        self._win = win
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.attributes("-alpha", 0.92)
        x, y = self._saved_pos()
        win.geometry("+%d+%d" % (x, y))

        frame = tk.Frame(win, bg="#1b1f24", bd=0, padx=10, pady=4)
        frame.pack()
        label = tk.Label(frame, text="● AI 제어 중", fg="white", bg="#1b1f24",
                         font=("Segoe UI", 9, "bold"))
        label.pack(side="left")

        def apply(snapshot: dict) -> None:
            self.dispatcher.submit(lambda _r: label.config(
                text="%s AI %s" % (snapshot["dot"], snapshot["label"]),
                fg=snapshot["color"] if snapshot["state"] != STATE_DISCONNECTED else "#ff8a80"))
            if snapshot["state"] == STATE_DISCONNECTED:
                self.dispatcher.submit(lambda _r: win.after(5000, win.destroy))

        self.status.subscribe(apply)

        drag = {"dx": 0, "dy": 0}

        def on_press(event):
            drag["dx"] = event.x_root - win.winfo_x()
            drag["dy"] = event.y_root - win.winfo_y()

        def on_drag(event):
            win.geometry("+%d+%d" % (event.x_root - drag["dx"], event.y_root - drag["dy"]))

        def on_release(_event):
            try:
                with open(self._pos_file, "w") as fh:
                    fh.write("%d,%d" % (win.winfo_x(), win.winfo_y()))
            except OSError:
                pass

        def open_menu(event=None):
            menu = tk.Menu(win, tearoff=0)
            menu.add_command(label="상태 열기", command=lambda: print(self.status.snapshot()))
            menu.add_separator()
            menu.add_command(label="연결 끊기", command=lambda: self.controller.disconnect())
            menu.tk_popup(event.x_root if event else 0, event.y_root if event else 0)

        for widget in (win, frame, label):
            widget.bind("<Button-1>", open_menu)
            widget.bind("<B1-Motion>", on_drag)
            widget.bind("<ButtonPress-1>", on_press)
            widget.bind("<ButtonRelease-1>", on_release)


# ---------------------------------------------------------------------------
# 트레이
# ---------------------------------------------------------------------------


def make_tray_icon(status: AgentStatus, controller: StatusController,
                   on_open_log: Optional[Callable[[], None]] = None,
                   on_quit: Optional[Callable[[], None]] = None):  # pragma: no cover
    """pystray 트레이 아이콘. 없으면 None(배지만으로 동작)."""
    try:
        import pystray
        from PIL import Image, ImageDraw
    except Exception:
        return None

    def make_image(color_hex: str, disconnected: bool = False):
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        fill = tuple(int(color_hex[i:i + 2], 16) for i in (1, 3, 5)) + (255,)
        draw.ellipse((6, 6, 58, 58), fill=fill)
        if disconnected:
            draw.ellipse((20, 20, 44, 44), fill=(255, 255, 255, 255))
        else:
            draw.ellipse((24, 24, 40, 40), fill=(255, 255, 255, 255))
        return img

    snapshot = status.snapshot()
    icon = pystray.Icon("pc-agent-v0", make_image(snapshot["color"]),
                        "PC 에이전트 v0", menu=pystray.Menu(
                            pystray.MenuItem("상태 열기", lambda: print(status.snapshot())),
                            pystray.MenuItem("일시정지·재개",
                                             lambda: controller.resume() if controller.paused
                                             else controller.pause()),
                            pystray.MenuItem("연결 끊기", lambda: controller.disconnect()),
                            pystray.MenuItem("감사 로그 열기",
                                             lambda: on_open_log() if on_open_log else None),
                            pystray.MenuItem("종료", lambda: on_quit() if on_quit else None),
                        ))

    def apply(snap: dict) -> None:
        try:
            icon.icon = make_image(snap["color"], snap["state"] == STATE_DISCONNECTED)
            icon.title = "PC 에이전트 v0 — %s" % snap["label"]
            if snap["state"] == STATE_DISCONNECTED:
                icon.visible = False
        except Exception:
            pass

    status.subscribe(apply)
    return icon


@dataclass
class AgentUI:
    """트레이 + 배지 + 승인 중계를 한 묶음으로. `--no-ui` 면 쓰지 않는다."""

    status: AgentStatus
    controller: StatusController
    broker: ApprovalBroker
    idle: IdleMonitor
    root: Optional[str] = None
    tray_enabled: bool = True
    badge_enabled: bool = True
    _threads: list[threading.Thread] = field(default_factory=list)
    _tk: Optional[TkDispatcher] = None

    def approver(self) -> Callable[[dict], str]:
        return make_approver(self.broker, on_card=self._show_card)

    def _show_card(self, card: ApprovalCard) -> None:
        self.status.set_state(STATE_APPROVAL, "승인 대기: %s" % card.headline)
        if self._tk is not None and self._tk.ready:
            TkApprovalPrompt(self._tk, self.broker, root=self.root).show(card)

    def start(self) -> None:  # pragma: no cover - GUI 실기
        if _tk_available():
            dispatcher = TkDispatcher()
            if dispatcher.start():
                self._tk = dispatcher
        if self.tray_enabled:
            icon = make_tray_icon(self.status, self.controller)
            if icon is not None:
                thread = threading.Thread(target=icon.run, daemon=True)
                thread.start()
                self._threads.append(thread)
        if self.badge_enabled and self._tk is not None:
            FloatingBadge(self._tk, self.status, self.controller).start()
