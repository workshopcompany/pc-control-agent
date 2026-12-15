"""v1 동사 구현 — run_program / ui_tree / ui_read / ui_click / ui_click_at / ui_scroll_at / ui_file_dialog / ui_type / ui_key / ui_scroll / ui_tabs / screenshot.

원칙 (Owner 결정 2026-12-13, ui_click_at 은 2026-12-14 추가):
- 프로그램 실행은 가능하되 **실행 전 반드시 사용자 승인** (등급 approve).
- 허용 프로그램: 우선 모두 허용, 시작 시 UI에서 선택. `allowed_programs` 가
  비어 있으면 전부 허용(승인은 여전히 필수), 채워져 있으면 목록 안만 허용.
- 화면 조작은 UIA(Windows UI Automation) 기본. 커서를 움직이지 않는
  invoke/set_value 우선. InvokePattern 없는 요소(유튜브 채널 행 같은
  일반 div)는 `ui_click_at` 좌표 클릭으로: 대상 창에 WM_LBUTTONDOWN/UP 을
  PostMessage 로 직접 보내고, 실제 마우스 커서는 움직이지 않는다.
- 셸 없음: subprocess shell=False, 인자는 문자열 리스트만. 셸 인터프리터
  (cmd/powershell 등)는 목록 허용과 무관하게 거부한다 — 자유 셸 금지 원칙.

UIA 백엔드는 pywinauto(윈도우 전용)를 지연 임포트한다. 리눅스/테스트에서는
FakeUIABackend 로 흐름만 검증하고, 실제 UIA 동작은 윈도우 실기에서 확인한다.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat as stat_module
import subprocess
import sys
from typing import Any, Callable, Optional

from fs_readonly import FSError

# 셸 인터프리터 — 허용 프로그램 목록에 있어도 거부 (자유 셸 금지)
SHELL_PROGRAMS = {
    "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
    "bash", "bash.exe", "sh", "wsl", "wsl.exe", "cscript", "cscript.exe",
    "wscript", "wscript.exe", "mshta", "mshta.exe", "rundll32", "rundll32.exe",
}

MAX_ARGS = 32
MAX_ARG_LEN = 2048
MAX_TYPE_LEN = 20000
MAX_WRITE_BYTES = 1048576  # write_file 1회 최대 1MiB (텍스트)
BACKUP_CHUNK_BYTES = 1048576  # 백업 복사 청크 (원본 전체를 메모리에 올리지 않음)
MAX_TREE_NODES = 2000

ALLOWED_KEYS = {
    "enter", "tab", "esc", "space", "backspace", "delete",
    "up", "down", "left", "right", "home", "end", "pageup", "pagedown",
}

#: ui_key 이름 별칭 (pagedown 을 page_down/pgdn 으로 보내도 동작하게)
KEY_ALIASES = {
    "page_down": "pagedown", "pgdn": "pagedown", "pg_down": "pagedown",
    "page_up": "pageup", "pgup": "pageup", "pg_up": "pageup",
    "return": "enter", "escape": "esc", "del": "delete",
}

#: ui_scroll 방향·양 제한
SCROLL_DIRECTIONS = {"down", "up", "left", "right"}
MAX_SCROLL_AMOUNT = 50
DEFAULT_SCROLL_AMOUNT = 3

#: ui_tabs 제한 (탭 제목/URL 부분 일치 검색어 길이, 한 번에 모으는 탭 수)
MAX_TAB_QUERY_LEN = 500
MAX_TABS = 200

#: ui_click_at 제한 (좌표 클릭, Owner 2026-12-14)
#: relative_to="window" 면 스크린샷 픽셀 = 창 왼쪽 위 기준 좌표,
#: "screen" 이면 화면 절대 좌표. 창을 지정하면 기본 window, 아니면 screen.
CLICK_AT_RELATIVE = {"window", "screen"}
CLICK_AT_BUTTONS = {"left", "right"}
MAX_CLICK_COORD = 32767  # lParam 16비트 부호 있는 좌표 범위

# PostMessage 마우스 메시지 (실제 커서는 움직이지 않는다)
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN, WM_LBUTTONUP = 0x0201, 0x0202
WM_RBUTTONDOWN, WM_RBUTTONUP = 0x0204, 0x0205
WM_MOUSEWHEEL, WM_MOUSEHWHEEL = 0x020A, 0x020E
MK_LBUTTON, MK_RBUTTON = 0x0001, 0x0002
WHEEL_DELTA = 120  # 휠 1칸


def _wheel_message(direction: str) -> tuple:
    """방향 → (메시지, 1칸 delta). WM_MOUSEWHEEL 양수=위, 음수=아래.
    WM_MOUSEHWHEEL 양수=오른쪽, 음수=왼쪽."""
    return {
        "down": (WM_MOUSEWHEEL, -WHEEL_DELTA),
        "up": (WM_MOUSEWHEEL, WHEEL_DELTA),
        "right": (WM_MOUSEHWHEEL, WHEEL_DELTA),
        "left": (WM_MOUSEHWHEEL, -WHEEL_DELTA),
    }[direction]


def _pack_lparam(x: int, y: int) -> int:
    """클라이언트 좌표를 WM_*BUTTON lParam 으로 패킹 (각 16비트)."""
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def _click_messages(button: str) -> list:
    """버튼별 (메시지, wParam) 순서 — move → down → up."""
    if button == "right":
        return [(WM_MOUSEMOVE, 0), (WM_RBUTTONDOWN, MK_RBUTTON),
                (WM_RBUTTONUP, 0)]
    return [(WM_MOUSEMOVE, 0), (WM_LBUTTONDOWN, MK_LBUTTON),
            (WM_LBUTTONUP, 0)]


def _click_at_screen_point(x: int, y: int, relative_to: str,
                           window_rect) -> list:
    """클릭 좌표를 화면 절대 좌표로 변환하고 창 범위 안인지 검증한다.

    window_rect=(left, top, right, bottom). 창 밖 좌표는 거부한다 —
    화면 밖/다른 창 요소를 눌러놓고 성공으로 보고하는 일을 막기 위해서다.
    """
    left, top, right, bottom = (int(v) for v in window_rect)
    if relative_to == "window":
        sx, sy = left + int(x), top + int(y)
    else:
        sx, sy = int(x), int(y)
    if not (left <= sx < right and top <= sy < bottom):
        raise FSError(
            "클릭 좌표(%d, %d, %s 기준 → 화면 %d, %d)가 창 범위"
            "(%d, %d)-(%d, %d) 밖입니다. 스크린샷 좌표인지 화면 좌표인지"
            "(relative_to)와 창 지정을 확인하세요."
            % (x, y, relative_to, sx, sy, left, top, right, bottom),
            "UI_CLICK_FAILED")
    return [sx, sy]


#: 파일 선택 대화상자 (Owner 2026-12-14 추가 수정)
#: 크롬 업로드의 네이티브 "열기" 대화상자는 클래스 #32770 인 별도 최상위
#: 창이라 UIA Desktop.window(title_re=...) 검색에서 빠지는 경우가 있어
#: ui_tree window_title="열기" 가 UI_ELEMENT_NOT_FOUND 로 실패했다
#: (단톡방 #3688/#3689). Win32 EnumWindows 로 직접 열거해 찾는다.
FILE_DIALOG_CLASS = "#32770"
FILE_DIALOG_TITLES = {
    "열기", "open", "파일 열기", "파일 선택", "select file", "choose file",
    "파일 업로드", "upload", "업로드", "다른 이름으로 저장", "save as",
}
FILE_DIALOG_ACTIONS = {"open", "cancel", "inspect"}
MAX_FILE_DIALOG_TIMEOUT = 30
MAX_FILE_DIALOG_PATH = 1024
# 공통 파일 대화상자 컨트롤 ID: 파일 이름 콤보 1148, 열기 IDOK, 취소 IDCANCEL
DLG_FILENAME_ID = 1148
DLG_OK_ID = 1
DLG_CANCEL_ID = 2
WM_SETTEXT = 0x000C
WM_COMMAND = 0x0111
BM_CLICK = 0x00F5


def _is_file_dialog_window(win: dict) -> bool:
    title = str(win.get("title") or "").strip().lower()
    return (win.get("class_name") == FILE_DIALOG_CLASS
            or title in FILE_DIALOG_TITLES)


def _pick_file_dialog(windows: list, window_title=None,
                      window_handle=None) -> Optional[dict]:
    # 열거된 최상위 창 목록에서 파일 대화상자 하나를 고른다.
    # EnumWindows 순서는 z-order(맨 앞부터)라 모달 대화상자가 먼저 온다.
    # window_handle 지정 시 그 창만, window_title 지정 시 부분 일치 중
    # 대화상자 클래스/정확 제목 우선, 미지정 시 #32770·알려진 제목만.
    cands = [w for w in windows if w.get("visible") is not False]
    if window_handle:
        for w in cands:
            if int(w.get("handle") or 0) == int(window_handle):
                return w
        return None
    if window_title:
        needle = str(window_title).strip().lower()
        cands = [w for w in cands
                 if needle in str(w.get("title") or "").lower()]
    else:
        cands = [w for w in cands if _is_file_dialog_window(w)]
    if not cands:
        return None

    def score(w):
        title = str(w.get("title") or "").strip().lower()
        return (
            0 if title in FILE_DIALOG_TITLES else 1,
            0 if w.get("class_name") == FILE_DIALOG_CLASS else 1,
            0 if window_title and title == str(window_title).strip().lower()
            else 1,
        )
    # 동점이면 열거 순서(z-order 맨 앞) 유지
    return sorted(cands, key=score)[0]


def _file_dialog_args(args: dict) -> dict:
    # ui_file_dialog 인자 검증·정규화.
    action = str(args.get("action") or "open").strip().lower()
    if action not in FILE_DIALOG_ACTIONS:
        raise FSError("action 은 open/cancel/inspect 중 하나여야 합니다: %s"
                      % action, "UNKNOWN_COMMAND")
    path = args.get("path")
    if action == "open":
        if not isinstance(path, str) or not path.strip() \
                or len(path) > MAX_FILE_DIALOG_PATH \
                or "\x00" in path or "\n" in path or "\r" in path:
            raise FSError("path(선택할 파일 전체 경로)가 필요합니다.",
                          "UNKNOWN_COMMAND")
        path = path.strip()
    elif path is not None and not isinstance(path, str):
        raise FSError("path 는 문자열이어야 합니다.", "UNKNOWN_COMMAND")
    timeout = args.get("timeout_seconds", 5)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
            or not 0 <= timeout <= MAX_FILE_DIALOG_TIMEOUT:
        raise FSError("timeout_seconds 는 0~%d 숫자여야 합니다."
                      % MAX_FILE_DIALOG_TIMEOUT, "UNKNOWN_COMMAND")
    submit = args.get("submit", True)
    if not isinstance(submit, bool):
        raise FSError("submit 은 true/false 여야 합니다.", "UNKNOWN_COMMAND")
    return {"path": path, "action": action,
            "window_title": args.get("window_title"),
            "window_handle": args.get("window_handle"),
            "timeout_seconds": timeout, "submit": submit}


def _tab_matches(tab: dict, title_contains=None, url_contains=None) -> bool:
    """탭 dict 가 제목/URL 부분 일치(대소문자 무시) 조건을 모두 만족하는지."""
    if title_contains:
        if title_contains.lower() not in str(tab.get("title") or "").lower():
            return False
    if url_contains:
        # URL 은 UIA 로 활성 탭 주소창에서만 읽힌다. 모르는 탭(url=None)은
        # URL 조건에 걸리지 않는다 — 제목으로 고르는 게 기본 경로다.
        if url_contains.lower() not in str(tab.get("url") or "").lower():
            return False
    return True


def _pick_tab(tabs: list, title_contains=None, url_contains=None,
              index=None) -> Optional[dict]:
    """선택 조건으로 탭 하나를 고른다. 조건이 없으면 None(목록만).

    index 는 반환 목록 순서(0부터). 제목/URL 조건과 함께 주면 그 탭이
    조건도 만족해야 한다. 맞는 탭이 없으면 UI_TAB_NOT_FOUND, 둘 이상이면
    임의로 고르지 않고 UI_TAB_AMBIGUOUS (후보를 메시지에 담아 index 로
    다시 고르게 한다).
    """
    if title_contains is None and url_contains is None and index is None:
        return None
    if index is not None:
        if index >= len(tabs):
            raise FSError("탭 index %d 가 범위를 벗어났습니다(탭 %d개)."
                          % (index, len(tabs)), "UI_TAB_NOT_FOUND")
        chosen = tabs[index]
        if not _tab_matches(chosen, title_contains, url_contains):
            raise FSError("탭 index %d(%s)가 제목/URL 조건과 맞지 않습니다."
                          % (index, chosen.get("title") or "?"),
                          "UI_TAB_NOT_FOUND")
        return chosen
    hits = [t for t in tabs if _tab_matches(t, title_contains, url_contains)]
    if not hits:
        raise FSError(
            "조건에 맞는 탭이 없습니다(제목=%r, URL=%r). ui_tabs 로 목록을 "
            "먼저 확인하세요. 비활성 탭 URL 은 UIA 로 읽히지 않아 URL "
            "조건은 활성 탭에만 걸립니다."
            % (title_contains, url_contains), "UI_TAB_NOT_FOUND")
    if len(hits) > 1:
        cand = ", ".join("[%d] %s" % (t.get("index"), t.get("title") or "?")
                         for t in hits[:10])
        raise FSError("조건에 맞는 탭이 %d개입니다. index 로 골라 주세요: %s"
                      % (len(hits), cand), "UI_TAB_AMBIGUOUS")
    return hits[0]


def _norm_program(name: str) -> str:
    return os.path.basename(str(name or "")).strip().lower()


#: 브라우저 — 창 제목에 브라우저 이름이 항상 붙으므로 창 제목만으로
#: 재사용하면 다른 사이트를 열려던 명령까지 삼킨다. 탭 제목/URL 로 본다.
BROWSER_PROGRAMS = {
    "chrome", "chrome.exe", "msedge", "msedge.exe", "firefox",
    "firefox.exe", "brave", "brave.exe", "opera", "opera.exe",
    "arc", "arc.exe",
}


def _reuse_terms(args: dict) -> tuple[list[str], list[str]]:
    """중복 실행 방지용 (제목 검색어, URL 검색어) 목록.

    명시 인자(window_title_contains/title_contains/reuse_title_contains,
    url_contains)를 우선하고, 없으면 인자 URL 의 호스트·경로, cwd 폴더명,
    파일 인자 이름에서 끌어낸다. 예: chrome + http://127.0.0.1:8560 에
    title_contains="likesuno" 를 주면 열린 likesuno 탭을 재사용한다.
    """
    titles: list[str] = []
    urls: list[str] = []

    def add(bucket, value):
        if isinstance(value, str):
            value = value.strip()
            if value and value.lower() not in [b.lower() for b in bucket]:
                bucket.append(value)
        elif isinstance(value, list):
            for v in value:
                add(bucket, v)

    for key in ("window_title_contains", "title_contains",
                "reuse_title_contains"):
        add(titles, args.get(key))
    add(urls, args.get("url_contains"))
    argv = args.get("args") if isinstance(args.get("args"), list) else []
    for a in argv:
        if not isinstance(a, str):
            continue
        if "://" in a:
            from urllib.parse import urlparse
            u = urlparse(a)
            if u.hostname and u.hostname not in ("127.0.0.1", "localhost"):
                add(urls, u.hostname)
                add(titles, u.hostname.split(".")[0])
            for seg in (u.path or "").split("/"):
                if len(seg) > 2:
                    add(titles, seg)
                    add(urls, seg)
        elif (os.sep in a or "/" in a) and "." in os.path.basename(a):
            add(titles, os.path.splitext(os.path.basename(a))[0])
    cwd = args.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        add(titles, os.path.basename(cwd.rstrip("/\\")))
    return titles, urls


class ProgramRunner:
    """run_program — 승인 통과 후에만 호출된다 (등급 검사는 validator 몫)."""

    def __init__(self, allowed_programs: Optional[list[str]] = None, *,
                 popen: Callable[..., Any] = subprocess.Popen,
                 which: Callable[[str], Optional[str]] = shutil.which):
        # 비어 있으면 전부 허용 (Owner: 우선 모두 허용, 시작 시 선택)
        self.allowed = {_norm_program(p) for p in (allowed_programs or []) if str(p).strip()}
        self._popen = popen
        self._which = which

    def check(self, program: Any, args: Any = None) -> tuple[str, list[str]]:
        """실행 전 검사. (해결된 경로, 인자 리스트) 반환, 문제면 FSError."""
        if not isinstance(program, str) or not program.strip():
            raise FSError("program 이 없습니다.", "UNKNOWN_COMMAND")
        program = program.strip()
        base = _norm_program(program)
        if base in SHELL_PROGRAMS:
            raise FSError("셸 인터프리터는 실행할 수 없습니다: %s" % base,
                          "PROGRAM_NOT_ALLOWED")
        if self.allowed and base not in self.allowed and program.lower() not in self.allowed:
            raise FSError("허용 프로그램 목록에 없습니다: %s" % base,
                          "PROGRAM_NOT_ALLOWED")
        if args is None:
            args = []
        if not isinstance(args, list) or len(args) > MAX_ARGS:
            raise FSError("args 는 최대 %d개 문자열 리스트여야 합니다." % MAX_ARGS,
                          "UNKNOWN_COMMAND")
        clean_args: list[str] = []
        for a in args:
            if not isinstance(a, str) or len(a) > MAX_ARG_LEN or "\x00" in a:
                raise FSError("args 항목이 올바르지 않습니다.", "UNKNOWN_COMMAND")
            clean_args.append(a)
        # 경로 해결: 절대/상대 경로면 존재 확인, 이름만이면 PATH 탐색
        if os.sep in program or (os.altsep and os.altsep in program):
            resolved = os.path.abspath(program)
            if not os.path.isfile(resolved):
                raise FSError("프로그램 파일을 찾을 수 없습니다: %s" % program,
                              "PROGRAM_NOT_FOUND")
        else:
            found = self._which(program)
            if not found:
                raise FSError("프로그램을 찾을 수 없습니다: %s" % program,
                              "PROGRAM_NOT_FOUND")
            resolved = found
        return resolved, clean_args

    def run_program(self, program: Any, args: Any = None,
                    cwd: Any = None) -> dict:
        resolved, clean_args = self.check(program, args)
        workdir = None
        if cwd is not None:
            if not isinstance(cwd, str) or not os.path.isdir(cwd):
                raise FSError("작업 폴더가 없습니다: %s" % cwd, "PATH_OUTSIDE_ALLOWED")
            workdir = cwd
        try:
            proc = self._popen([resolved] + clean_args, cwd=workdir,
                               shell=False, close_fds=True)
        except OSError as exc:
            raise FSError("실행 실패: %s" % exc, "PROGRAM_LAUNCH_FAILED")
        return {
            "program": resolved,
            "args": clean_args,
            "pid": getattr(proc, "pid", None),
            "cwd": workdir,
        }


# ---------------------------------------------------------------------------
# UIA 백엔드
# ---------------------------------------------------------------------------

class FakeUIABackend:
    """테스트용 가짜 UIA 트리. 윈도우 없이 흐름 검증."""

    def __init__(self, tree: Optional[dict] = None,
                 tabs: Optional[list] = None):
        # 가짜 브라우저 탭 (ui_tabs 테스트용). url 은 활성 탭만 안다는
        # 실제 UIA 제약을 흉내 내 비활성 탭은 None 으로 둔다.
        self.tabs_data = tabs if tabs is not None else [
            {"title": "YouTube", "url": "https://www.youtube.com/",
             "selected": True},
            {"title": "likesuno - AI 음악 만들기", "url": None,
             "selected": False},
            {"title": "likesuno 이미지", "url": None, "selected": False},
        ]
        self.tree = tree or {
            "name": "Suno", "control_type": "Window", "automation_id": "main",
            "children": [
                {"name": "Lyrics", "control_type": "Edit",
                 "automation_id": "lyrics", "value": "", "children": []},
                {"name": "Create", "control_type": "Button",
                 "automation_id": "create", "children": []},
            ],
        }
        self.actions: list[tuple] = []

    def _find(self, node: dict, name=None, automation_id=None,
              control_type=None) -> Optional[dict]:
        if ((name is None or node.get("name") == name)
                and (automation_id is None or node.get("automation_id") == automation_id)
                and (control_type is None or node.get("control_type") == control_type)
                and (name is not None or automation_id is not None)):
            return node
        for child in node.get("children", []):
            hit = self._find(child, name, automation_id, control_type)
            if hit is not None:
                return hit
        return None

    def _find_near(self, name, automation_id, control_type, near_text, nth):
        hits=[]
        def walk(node, ancestors):
            if ((name is None or node.get("name")==name)
                and (automation_id is None or node.get("automation_id")==automation_id)
                and (control_type is None or node.get("control_type")==control_type)
                and (name is not None or automation_id is not None)):
                hits.append((node, ancestors))
            for c in node.get("children",[]):
                walk(c, ancestors+[node])
        walk(self.tree, [])
        if near_text:
            hits=[h for h in hits if any(near_text in str(a.get("name") or "") for a in h[1])
                  or any(near_text in str(c.get("name") or "") for a in h[1] for c in a.get("children",[]))]
        if not hits: return None
        idx=nth or 0
        return hits[idx][0] if idx < len(hits) else None

    windows_data = None  # 테스트에서 열린 창 목록 주입용

    def windows(self) -> list:
        if self.windows_data is not None:
            return list(self.windows_data)
        return [{"title": self.tree.get("name"), "handle": 1001,
                 "class_name": "FakeWindow", "process_id": 4242,
                 "process_name": "fake.exe", "active": True}]

    def tree_snapshot(self, window_title=None, window_handle=None,
                      max_nodes=MAX_TREE_NODES) -> dict:
        return {"window": self.tree.get("name"), "tree": self.tree}

    def read(self, name=None, automation_id=None, control_type=None,
             window_title=None, window_handle=None, near_text=None, nth=None) -> dict:
        node = self._find_near(name, automation_id, control_type, near_text, nth)
        if node is None:
            raise FSError("UI 요소를 찾을 수 없습니다.", "UI_ELEMENT_NOT_FOUND")
        return {"name": node.get("name"), "control_type": node.get("control_type"),
                "automation_id": node.get("automation_id"),
                "value": node.get("value", "")}

    def click(self, name=None, automation_id=None, control_type=None,
              window_title=None, window_handle=None, near_text=None, nth=None) -> dict:
        node = self._find_near(name, automation_id, control_type, near_text, nth)
        if node is None:
            raise FSError("UI 요소를 찾을 수 없습니다.", "UI_ELEMENT_NOT_FOUND")
        self.actions.append(("click", node.get("name")))
        return {"clicked": node.get("name"), "center": [120, 80]}

    # 가짜 창 범위 (ui_click_at 범위 검증용). 테스트에서 바꿀 수 있다.
    window_rect = (0, 0, 1920, 1080)

    def click_at(self, x, y, window_title=None, window_handle=None,
                 relative_to="window", button="left") -> dict:
        screen = _click_at_screen_point(x, y, relative_to, self.window_rect)
        self.actions.append(("click_at", x, y, button, relative_to))
        return {"clicked_at": [x, y], "center": screen, "button": button,
                "relative_to": relative_to, "method": "post_message_click",
                "window": window_title or self.tree.get("name"),
                "sent": True, "verified": False}

    def scroll_at(self, x, y, direction="down",
                  amount=DEFAULT_SCROLL_AMOUNT, window_title=None,
                  window_handle=None, relative_to="window") -> dict:
        screen = _click_at_screen_point(x, y, relative_to, self.window_rect)
        self.actions.append(("scroll_at", x, y, direction, amount))
        return {"scrolled_at": [x, y], "center": screen,
                "direction": direction, "amount": amount,
                "relative_to": relative_to, "method": "post_message_wheel",
                "window": window_title or self.tree.get("name"),
                "sent": True, "verified": False}

    def type_text(self, text, name=None, automation_id=None, control_type=None,
                  window_title=None, window_handle=None, append=False, near_text=None, nth=None) -> dict:
        node = self._find_near(name, automation_id, control_type, near_text, nth)
        if node is None:
            raise FSError("UI 요소를 찾을 수 없습니다.", "UI_ELEMENT_NOT_FOUND")
        node["value"] = (node.get("value", "") + text) if append else text
        self.actions.append(("type", node.get("name"), len(text)))
        return {"typed_into": node.get("name"), "length": len(text),
                "center": [120, 80]}

    def key(self, key, window_title=None, window_handle=None) -> dict:
        self.actions.append(("key", key))
        return {"key": key, "method": "post_message"}

    def scroll(self, direction="down", amount=DEFAULT_SCROLL_AMOUNT,
               name=None, automation_id=None, control_type=None,
               window_title=None, window_handle=None, near_text=None, nth=None) -> dict:
        if name is not None or automation_id is not None:
            node = self._find(self.tree, name, automation_id, control_type)
            if node is None:
                raise FSError("UI 요소를 찾을 수 없습니다.", "UI_ELEMENT_NOT_FOUND")
            target = node.get("name")
        else:
            target = self.tree.get("name")
        self.actions.append(("scroll", direction, amount, target))
        return {"scrolled": target, "direction": direction,
                "amount": amount, "method": "scroll_pattern",
                "center": [120, 80]}

    def tabs(self, title_contains=None, url_contains=None, index=None,
             window_title=None, window_handle=None) -> dict:
        tabs = [{"index": i, "title": t.get("title"), "url": t.get("url"),
                 "selected": bool(t.get("selected")),
                 "window_title": self.tree.get("name"),
                 "window_handle": 1001}
                for i, t in enumerate(self.tabs_data)]
        chosen = _pick_tab(tabs, title_contains, url_contains, index)
        selected = None
        method = None
        if chosen is not None:
            for t in self.tabs_data:
                t["selected"] = False
            self.tabs_data[chosen["index"]]["selected"] = True
            for t in tabs:
                t["selected"] = t["index"] == chosen["index"]
            self.actions.append(("tab_select", chosen["title"]))
            selected = dict(chosen, selected=True)
            method = "selection_item"
        return {"tabs": tabs, "count": len(tabs), "selected": selected,
                "method": method,
                "center": [120, 40] if selected else None}


    # 가짜 파일 대화상자. None 이면 기본 "열기" 대화상자가 있는 것으로,
    # False 면 없는 것으로 흉내 낸다 (테스트에서 주입).
    file_dialog_data = None

    def file_dialog(self, path=None, action="open", window_title=None,
                    window_handle=None, timeout_seconds=5,
                    submit=True) -> dict:
        dlg = self.file_dialog_data
        if dlg is False:
            raise FSError("파일 선택 대화상자를 찾을 수 없습니다. "
                          "파일 선택 버튼을 먼저 눌렀는지 확인하세요.",
                          "UI_ELEMENT_NOT_FOUND")
        dlg = dlg or {"title": "열기", "handle": 2002,
                      "class_name": FILE_DIALOG_CLASS}
        self.actions.append(("file_dialog", action, path))
        data = {"action": action, "path": path,
                "dialog_title": dlg.get("title"),
                "dialog_handle": dlg.get("handle"),
                "class_name": dlg.get("class_name"),
                "method": "fake", "center": [640, 400]}
        if action == "inspect":
            data.update({"controls": [
                {"id": DLG_FILENAME_ID, "class_name": "ComboBox",
                 "text": ""},
                {"id": DLG_OK_ID, "class_name": "Button", "text": "열기"},
                {"id": DLG_CANCEL_ID, "class_name": "Button",
                 "text": "취소"}],
                "dialog_closed": False, "verified": True})
            return data
        data.update({"filled": action == "open",
                     "submitted": bool(submit),
                     "dialog_closed": bool(submit),
                     "verified": bool(submit)})
        return data

    def screenshot(self, window_title=None, window_handle=None) -> dict:
        import tempfile
        fd, path = tempfile.mkstemp(prefix="pc-shot-", suffix=".png")
        os.close(fd)
        # 1x1 PNG (테스트용)
        import base64
        with open(path, "wb") as fh:
            fh.write(base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII="))
        self.actions.append(("screenshot", window_title))
        return {"screenshot_path": path, "window": window_title or self.tree.get("name"),
                "width": 1, "height": 1}

class PywinautoBackend:
    """실제 UIA 백엔드 (윈도우 전용, pywinauto 지연 임포트)."""

    def __init__(self):
        if sys.platform != "win32":
            raise FSError("UIA 조작은 윈도우에서만 됩니다.", "UI_UNAVAILABLE")
        try:
            from pywinauto import Desktop  # noqa: F401
        except ImportError:
            raise FSError("pywinauto 가 설치되지 않았습니다. install.ps1 을 다시 실행하세요.",
                          "UI_UNAVAILABLE")
        self._desktop = Desktop(backend="uia")

    def _win32_windows(self) -> list:
        # Win32 EnumWindows 로 최상위 창을 직접 열거한다.
        # 네이티브 파일 대화상자(#32770 "열기")처럼 UIA 창 검색에서
        # 빠지는 창도 잡기 위한 폴백 (단톡방 #3689 실패 원인).
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        out = []
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                       wintypes.LPARAM)

        def _cb(hwnd, _lparam):
            try:
                length = user32.GetWindowTextLengthW(hwnd)
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                cls = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(hwnd, cls, len(cls))
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                GW_OWNER = 4
                owner = user32.GetWindow(hwnd, GW_OWNER)
                out.append({
                    "title": buf.value,
                    "handle": int(hwnd),
                    "class_name": cls.value,
                    "process_id": int(pid.value) or None,
                    "visible": bool(user32.IsWindowVisible(hwnd)),
                    "owner_handle": int(owner) if owner else None,
                    "is_dialog": cls.value == FILE_DIALOG_CLASS,
                })
            except Exception:
                pass
            return True

        user32.EnumWindows(enum_proc(_cb), 0)
        return out

    def _window(self, window_title=None, window_handle=None):
        # 창을 맨 앞으로 가져오지 않는다 — set_focus/포그라운드 호출 없음.
        # UIA 패턴(Invoke/Value)은 백그라운드 창에서도 동작한다.
        if window_handle:
            win = self._desktop.window(handle=int(window_handle))
            if not win.exists(timeout=5):
                raise FSError("창을 찾을 수 없습니다: %s" % window_handle,
                              "UI_ELEMENT_NOT_FOUND")
            return win
        if window_title:
            # 정확 제목 일치(특히 "열기" 대화상자)는 Win32 열거로 먼저
            # 잡는다 — UIA title_re 검색이 #32770 대화상자를 놓치는
            # 경우가 있고, exists(timeout=5) 대기 낭비도 막는다.
            try:
                needle = str(window_title).strip().lower()
                exact = [w for w in self._win32_windows()
                         if w.get("visible")
                         and str(w.get("title") or "").strip().lower()
                         == needle]
                if exact:
                    exact.sort(key=lambda w: 0 if w.get("is_dialog") else 1)
                    return self._desktop.window(handle=exact[0]["handle"])
            except Exception:
                pass
            win = self._desktop.window(
                title_re=".*%s.*" % _escape_re(window_title))
            if win.exists(timeout=5):
                return win
            # UIA 로 못 찾으면 Win32 열거 부분 일치 폴백
            try:
                cand = _pick_file_dialog(self._win32_windows(),
                                         window_title=window_title)
                if cand is None:
                    needle = str(window_title).strip().lower()
                    hits = [w for w in self._win32_windows()
                            if w.get("visible") and needle
                            in str(w.get("title") or "").lower()]
                    cand = hits[0] if hits else None
                if cand is not None:
                    return self._desktop.window(handle=cand["handle"])
            except Exception:
                pass
            raise FSError("창을 찾을 수 없습니다: %s" % window_title,
                          "UI_ELEMENT_NOT_FOUND")
        win = self._desktop.window(active_only=True)
        if not win.exists(timeout=5):
            raise FSError("창을 찾을 수 없습니다: (활성 창)",
                          "UI_ELEMENT_NOT_FOUND")
        return win

    def screenshot(self, window_title=None, window_handle=None) -> dict:
        """창 캡처 PNG 저장. 스크롤로도 요소 못 찾을 때 화면 확인용.

        모니터가 꺼져 있으면(HDMI 신호 상실) 캡처가 검은 화면으로 나올 수
        있다. 그걸 정상 캡처인 척 보내지 않고, 검은 화면이면 그 사실을
        오류로 알린다 (UIA 조작 자체는 모니터 off에서도 계속 시도한다).
        """
        import tempfile
        win = self._window(window_title, window_handle)
        try:
            img = win.capture_as_image()
        except Exception as exc:
            raise FSError("캡처 실패: %s (모니터가 꺼져 있으면 캡처가 안 될 수 있습니다)"
                          % exc, "UI_SCREENSHOT_FAILED")
        if img is None or not getattr(img, "width", 0) or not getattr(img, "height", 0):
            raise FSError("캡처 결과가 비어 있습니다. 모니터가 꺼져 있을 수 있습니다.",
                          "UI_SCREENSHOT_FAILED")
        try:
            extrema = img.convert("L").getextrema()
        except Exception:
            extrema = None
        if extrema is not None and extrema[1] <= 2:
            raise FSError("캡처가 검은 화면입니다. 모니터가 꺼져 있어 화면을 "
                          "볼 수 없습니다. UIA 조작은 계속 가능합니다.",
                          "UI_SCREENSHOT_FAILED")
        fd, path = tempfile.mkstemp(prefix="pc-shot-", suffix=".png")
        os.close(fd)
        img.save(path, format="PNG")
        return {"screenshot_path": path, "window": _safe(win.window_text),
                "width": img.width, "height": img.height,
                "display_count": _display_count()}

    def windows(self) -> list:
        """열린 창 목록 (제목·핸들·클래스·pid·활성 여부). 창 선택용."""
        out = []
        try:
            wins = self._desktop.windows()
        except Exception as exc:
            raise FSError("창 목록을 읽을 수 없습니다: %s" % exc,
                          "UI_UNAVAILABLE")
        for w in wins:
            try:
                title = w.window_text()
                if not title:
                    continue
                info = w.element_info
                out.append({
                    "title": title,
                    "handle": getattr(info, "handle", None),
                    "class_name": _safe(lambda: info.class_name),
                    "process_id": getattr(info, "process_id", None),
                    "process_name": _process_name(
                        getattr(info, "process_id", None)),
                    "active": bool(w.is_active()) if hasattr(w, "is_active") else False,
                })
            except Exception:
                continue
        # UIA 목록에 없는 창(네이티브 파일 대화상자 #32770 등)을
        # Win32 열거로 보탠다 — ui_windows 에서 "열기"가 보여야
        # handle 로 바로 지정할 수 있다.
        try:
            seen = {w.get("handle") for w in out}
            for w in self._win32_windows():
                if not w.get("visible") or w.get("handle") in seen:
                    continue
                if not w.get("title") and not w.get("is_dialog"):
                    continue
                out.append({
                    "title": w.get("title") or "",
                    "handle": w.get("handle"),
                    "class_name": w.get("class_name"),
                    "process_id": w.get("process_id"),
                    "process_name": _process_name(w.get("process_id")),
                    "active": False,
                    "is_dialog": bool(w.get("is_dialog")),
                })
        except Exception:
            pass
        for w in out:
            w.setdefault("is_dialog",
                         w.get("class_name") == FILE_DIALOG_CLASS)
        return out

    def _find(self, window_title, name, automation_id, control_type,
              window_handle=None, near_text=None, nth=None):
        win = self._window(window_title, window_handle)
        criteria: dict[str, Any] = {}
        if name:
            criteria["title"] = name
        if automation_id:
            criteria["auto_id"] = automation_id
        if control_type:
            criteria["control_type"] = control_type
        if not criteria:
            raise FSError("name 또는 automation_id 가 필요합니다.", "UNKNOWN_COMMAND")
        if near_text is None and nth is None:
            elem = win.child_window(**criteria)
            if not elem.exists(timeout=5):
                raise FSError("UI 요소를 찾을 수 없습니다.", "UI_ELEMENT_NOT_FOUND")
            return elem
        # 중복 요소(곡마다 같은 버튼 등): near_text(곡 제목) 근처/같은 부모
        # 항목 안의 것만, 또는 nth 번째를 고른다.
        try:
            hits = win.descendants(**criteria)
        except Exception:
            hits = []
        if not hits:
            # descendants(criteria)가 빈 결과인 경우 수동 필터 폴백
            try:
                hits = [e for e in win.descendants()
                        if (not name or _safe(e.window_text) == name)
                        and (not automation_id or _safe(lambda e=e: e.element_info.automation_id) == automation_id)
                        and (not control_type or _safe(lambda e=e: e.element_info.control_type) == control_type)]
            except Exception:
                hits = []
        if not hits:
            raise FSError("UI 요소를 찾을 수 없습니다.", "UI_ELEMENT_NOT_FOUND")
        if near_text:
            anchors = []
            try:
                anchors = [e for e in win.descendants()
                           if near_text in _safe(e.window_text)]
            except Exception:
                anchors = []
            def score(elem):
                # 같은 부모 항목 안에 앵커가 있으면 최우선, 아니면 거리
                try:
                    parent = elem.parent()
                    sib_texts = [_safe(c.window_text) for c in parent.children()]
                    if any(near_text in t for t in sib_texts):
                        return 0
                    gp = parent.parent()
                    if gp is not None:
                        texts = [_safe(c.window_text) for c in gp.descendants()]
                        if any(near_text in t for t in texts):
                            return 1
                except Exception:
                    pass
                c = _center(elem)
                best = 10**9
                for a in anchors:
                    ac = _center(a)
                    if c[0] is not None and ac[0] is not None:
                        best = min(best, abs(c[1]-ac[1]) + abs(c[0]-ac[0])//4)
                return 2 + best
            hits = sorted(hits, key=score)
            if score(hits[0]) >= 2 + 10**9:
                raise FSError("near_text 근처 요소를 찾을 수 없습니다: %s" % near_text,
                              "UI_ELEMENT_NOT_FOUND")
        idx = nth or 0
        if idx >= len(hits):
            raise FSError("nth=%d 요소가 없습니다(총 %d개)." % (idx, len(hits)),
                          "UI_ELEMENT_NOT_FOUND")
        return hits[idx]

    def tree_snapshot(self, window_title=None, window_handle=None,
                      max_nodes=MAX_TREE_NODES) -> dict:
        win = self._window(window_title, window_handle)
        count = [0]

        def walk(elem, depth=0):
            count[0] += 1
            node = {"name": _safe(elem.window_text),
                    "control_type": _safe(lambda: elem.element_info.control_type),
                    "automation_id": _safe(lambda: elem.element_info.automation_id),
                    "children": []}
            if depth < 25 and count[0] < max_nodes:
                for child in elem.children():
                    if count[0] >= max_nodes:
                        break
                    node["children"].append(walk(child, depth + 1))
            return node

        return {"window": _safe(win.window_text), "tree": walk(win),
                "nodes": count[0], "truncated": count[0] >= max_nodes}

    def read(self, name=None, automation_id=None, control_type=None,
             window_title=None, window_handle=None, near_text=None, nth=None) -> dict:
        elem = self._find(window_title, name, automation_id, control_type, window_handle, near_text, nth)
        value = ""
        try:
            value = elem.get_value()
        except Exception:
            value = _safe(elem.window_text)
        return {"name": _safe(elem.window_text),
                "control_type": _safe(lambda: elem.element_info.control_type),
                "automation_id": _safe(lambda: elem.element_info.automation_id),
                "value": value or ""}

    def click(self, name=None, automation_id=None, control_type=None,
              window_title=None, window_handle=None, near_text=None, nth=None) -> dict:
        elem = self._find(window_title, name, automation_id, control_type,
                          window_handle, near_text, nth)
        # InvokePattern만 사용 — 마우스 커서·포커스에 의존하지 않는다.
        # 모니터가 꺼져 있어도(활성 데스크톱이 없어도) 동작해야 하므로
        # click_input 같은 커서 폴백은 쓰지 않는다.
        errors = []
        try:
            elem.iface_invoke.Invoke()
            method = "invoke_pattern"
        except Exception as exc:
            errors.append("InvokePattern: %s" % exc)
            try:
                elem.invoke()
                method = "invoke"
            except Exception as exc2:
                errors.append("invoke: %s" % exc2)
                # 콤보박스/펼치기 요소: ExpandCollapse, 선택 항목: SelectionItem
                try:
                    elem.iface_expand_collapse.Expand()
                    method = "expand_collapse"
                except Exception:
                    try:
                        elem.iface_selection_item.Select()
                        method = "selection_item"
                    except Exception:
                        raise FSError(
                    "클릭 실패 — 이 요소가 InvokePattern을 지원하지 않거나 "
                    "PC 화면이 잠겨 있습니다. 모니터를 켜고 화면 잠금을 "
                    "푼 뒤 다시 시도해 주세요. (%s)" % "; ".join(errors),
                    "UI_CLICK_FAILED")
        return {"clicked": _safe(elem.window_text), "method": method,
                "center": _center(elem)}

    def _point_target(self, x, y, window_title, window_handle, relative_to):
        """좌표가 가리키는 대상 창의 자식 HWND 를 찾는다 (클릭/휠 공용).

        창 범위 밖 좌표, 다른 창에 가려진 지점은 거부한다 — 엉뚱한 창을
        조작해놓고 성공으로 보고하는 일을 막기 위해서다.
        반환: (win, target_hwnd, screen_point, client_point, user32)
        """
        import ctypes
        from ctypes import wintypes
        win = self._window(window_title, window_handle)
        hwnd = getattr(win.element_info, "handle", None)
        if not hwnd:
            raise FSError("조작할 창 핸들을 찾을 수 없습니다.",
                          "UI_CLICK_FAILED")
        user32 = ctypes.windll.user32

        class _RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        rect = _RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            raise FSError("창 위치를 읽을 수 없습니다.", "UI_CLICK_FAILED")
        screen = _click_at_screen_point(
            x, y, relative_to,
            (rect.left, rect.top, rect.right, rect.bottom))

        # 그 지점에서 실제로 보이는 최상위 자식 창을 찾는다.
        user32.WindowFromPoint.restype = wintypes.HWND
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        target = user32.WindowFromPoint(wintypes.POINT(screen[0], screen[1]))
        if not target:
            raise FSError("좌표(%d, %d)에 창이 없습니다." % tuple(screen),
                          "UI_CLICK_FAILED")
        GA_ROOT = 2
        if user32.GetAncestor(target, GA_ROOT) != \
                user32.GetAncestor(hwnd, GA_ROOT):
            raise FSError(
                "좌표(%d, %d)는 대상 창이 아니라 다른 창에 가려져 "
                "있습니다. 창을 앞으로 가져오지 않으므로 조작을 "
                "보내지 않았습니다. 창 지정과 좌표를 확인하세요."
                % tuple(screen), "UI_CLICK_FAILED")

        # 화면 좌표 → 대상 자식 창의 클라이언트 좌표
        pt = wintypes.POINT(screen[0], screen[1])
        if not user32.ScreenToClient(target, ctypes.byref(pt)):
            raise FSError("클라이언트 좌표 변환에 실패했습니다.",
                          "UI_CLICK_FAILED")
        return win, target, screen, pt, user32

    @staticmethod
    def _target_class(user32, target) -> str:
        import ctypes
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(target, buf, len(buf))
        return buf.value

    def click_at(self, x, y, window_title=None, window_handle=None,
                 relative_to="window", button="left") -> dict:
        """좌표 클릭 — 대상 창에 WM_LBUTTONDOWN/UP 을 직접 보낸다.

        InvokePattern 없는 요소(유튜브 채널 행·카드 같은 일반 div)용
        (Owner 2026-12-14). 실제 마우스 커서는 움직이지 않고 창을
        앞으로 가져오지도 않는다.

        좌표: relative_to="window" 면 스크린샷 픽셀(창 왼쪽 위 기준),
        "screen" 이면 화면 절대 좌표.

        한계: 메시지 전송까지만 확인한다. 일부 앱(비활성 크롬 등)은
        PostMessage 마우스를 무시할 수 있어, 클릭 반영 여부는 이후
        캡처/ui_tree 로 확인해야 한다 (verified=False 로 표시).
        """
        win, target, screen, pt, user32 = self._point_target(
            x, y, window_title, window_handle, relative_to)
        lparam = _pack_lparam(pt.x, pt.y)
        import time as _t
        for msg, wparam in _click_messages(button):
            if not user32.PostMessageW(target, msg, wparam, lparam):
                raise FSError(
                    "클릭 메시지 전송 실패(0x%04X). 화면이 잠겨 있을 수 "
                    "있습니다." % msg, "UI_CLICK_FAILED")
            if msg in (WM_LBUTTONDOWN, WM_RBUTTONDOWN):
                _t.sleep(0.05)  # down/up 사이 간격 (앱이 클릭으로 인식하게)
        return {"clicked_at": [x, y], "center": screen, "button": button,
                "relative_to": relative_to, "method": "post_message_click",
                "window": _safe(win.window_text),
                "target_class": self._target_class(user32, target),
                "client": [pt.x, pt.y], "sent": True, "verified": False,
                "note": "클릭 메시지 전송까지만 확인했습니다. 반영 여부는 "
                        "캡처나 ui_tree 로 확인하세요."}

    def scroll_at(self, x, y, direction="down",
                  amount=DEFAULT_SCROLL_AMOUNT, window_title=None,
                  window_handle=None, relative_to="window") -> dict:
        """좌표 휠 스크롤 — 그 지점 창에 WM_MOUSEWHEEL 을 직접 보낸다.

        마우스 휠 스크롤 (Owner 2026-12-14 추가 요청). 실제 커서는
        움직이지 않고 창을 앞으로 가져오지도 않는다. amount 는 휠 칸 수
        (1칸=delta 120), direction down/up/left/right.
        좌표 규칙은 click_at 과 같다. 전송까지만 확인한다(verified=False).
        """
        win, target, screen, pt, user32 = self._point_target(
            x, y, window_title, window_handle, relative_to)
        # 휠이 그 지점 위에 있는 것처럼 먼저 move 를 보낸다 (클라이언트 좌표)
        user32.PostMessageW(target, WM_MOUSEMOVE, 0, _pack_lparam(pt.x, pt.y))
        msg, delta = _wheel_message(direction)
        # WM_MOUSEWHEEL lParam 은 화면 좌표다 (클라이언트 좌표 아님)
        lparam = _pack_lparam(screen[0], screen[1])
        wparam = (delta & 0xFFFF) << 16
        import time as _t
        for _ in range(amount):
            if not user32.PostMessageW(target, msg, wparam, lparam):
                raise FSError(
                    "휠 메시지 전송 실패(0x%04X). 화면이 잠겨 있을 수 "
                    "있습니다." % msg, "UI_SCROLL_FAILED")
            _t.sleep(0.03)
        return {"scrolled_at": [x, y], "center": screen,
                "direction": direction, "amount": amount,
                "relative_to": relative_to, "method": "post_message_wheel",
                "window": _safe(win.window_text),
                "target_class": self._target_class(user32, target),
                "client": [pt.x, pt.y], "sent": True, "verified": False,
                "note": "휠 메시지 전송까지만 확인했습니다. 반영 여부는 "
                        "캡처나 ui_tree 로 확인하세요."}

    # -- ui_file_dialog --------------------------------------------------
    def _dialog_controls(self, hwnd) -> list:
        # 대화상자 자식 컨트롤 목록 (id·클래스·텍스트). inspect/디버그용.
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        out = []
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                       wintypes.LPARAM)

        def _cb(child, _lparam):
            if len(out) >= 100:
                return False
            try:
                cls = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(child, cls, len(cls))
                length = user32.GetWindowTextLengthW(child)
                buf = ctypes.create_unicode_buffer(min(length, 512) + 1)
                user32.GetWindowTextW(child, buf, len(buf))
                out.append({"id": int(user32.GetDlgCtrlID(child)),
                            "handle": int(child),
                            "class_name": cls.value,
                            "text": buf.value[:200]})
            except Exception:
                pass
            return True

        user32.EnumChildWindows(hwnd, enum_proc(_cb), 0)
        return out

    def _fill_filename(self, hwnd, path) -> tuple:
        # 파일 이름 칸에 전체 경로를 넣는다. (성공 여부, 방법, 읽은 값)
        # 1) Win32: GetDlgItem(1148) 콤보/에디트에 WM_SETTEXT + 읽어 대조
        # 2) UIA: Edit/ComboBox 중 파일 이름 칸에 ValuePattern.SetValue
        # 실제 커서·포커스는 건드리지 않는다.
        import ctypes
        user32 = ctypes.windll.user32
        errors = []
        ctrl = user32.GetDlgItem(hwnd, DLG_FILENAME_ID)
        if ctrl:
            targets = [ctrl]
            # 콤보박스면 안쪽 Edit 자식이 실제 입력칸이다
            for c in self._dialog_controls(ctrl):
                if c.get("class_name") == "Edit":
                    targets.insert(0, c["handle"])
                    break
            for target in targets:
                try:
                    user32.SendMessageW(target, WM_SETTEXT, 0, path)
                    buf = ctypes.create_unicode_buffer(2048)
                    user32.GetWindowTextW(target, buf, len(buf))
                    if buf.value.strip().lower() == path.strip().lower():
                        return True, "win32_settext", buf.value
                    errors.append("win32 읽은 값 불일치: %r" % buf.value[:120])
                except Exception as exc:
                    errors.append("win32: %s" % exc)
        else:
            errors.append("파일 이름 컨트롤(id=%d) 없음" % DLG_FILENAME_ID)
        # UIA 폴백
        try:
            win = self._desktop.window(handle=int(hwnd))
            cands = []
            for ctype in ("Edit", "ComboBox"):
                try:
                    cands.extend(win.descendants(control_type=ctype))
                except Exception:
                    pass
            def _score(elem):
                aid = str(_safe(lambda: elem.element_info.automation_id)
                          or "")
                name = _safe(elem.window_text)
                if aid in (str(DLG_FILENAME_ID), "FileNameEdit",
                           "FileNameControlHost", "1148"):
                    return 0
                if "파일 이름" in name or "file name" in name.lower():
                    return 1
                return 2
            for elem in sorted(cands, key=_score):
                if _score(elem) >= 2:
                    continue
                try:
                    elem.iface_value.SetValue(path)
                    value = ""
                    try:
                        value = elem.get_value() or ""
                    except Exception:
                        value = _safe(lambda: elem.iface_value.CurrentValue)
                    if str(value).strip().lower() == path.strip().lower():
                        return True, "uia_value_pattern", value
                    errors.append("uia 읽은 값 불일치: %r"
                                  % str(value)[:120])
                except Exception as exc:
                    errors.append("uia: %s" % exc)
        except Exception as exc:
            errors.append("uia 창 열기: %s" % exc)
        return False, "; ".join(errors), ""

    def _click_dialog_button(self, hwnd, action) -> str:
        # 열기(IDOK)/취소(IDCANCEL) 버튼 클릭. 방법 문자열 반환, 실패 시 예외.
        import ctypes
        user32 = ctypes.windll.user32
        btn_id = DLG_CANCEL_ID if action == "cancel" else DLG_OK_ID
        btn = user32.GetDlgItem(hwnd, btn_id)
        if btn and user32.PostMessageW(btn, BM_CLICK, 0, 0):
            return "win32_bm_click"
        # UIA 버튼 이름 폴백
        names = ("취소", "Cancel") if action == "cancel" else ("열기", "Open")
        try:
            win = self._desktop.window(handle=int(hwnd))
            for name in names:
                elem = win.child_window(title=name, control_type="Button")
                if elem.exists(timeout=1):
                    elem.iface_invoke.Invoke()
                    return "uia_invoke"
        except Exception:
            pass
        # 마지막: 대화상자에 WM_COMMAND(IDOK/IDCANCEL)
        if user32.PostMessageW(hwnd, WM_COMMAND, btn_id, 0):
            return "win32_wm_command"
        raise FSError("대화상자 버튼 클릭 메시지를 보내지 못했습니다. "
                      "화면이 잠겨 있을 수 있습니다.", "UI_CLICK_FAILED")

    def file_dialog(self, path=None, action="open", window_title=None,
                    window_handle=None, timeout_seconds=5,
                    submit=True) -> dict:
        # 파일 선택 대화상자 한 번에 처리 (Owner 2026-12-14 추가 수정).
        # 배경: 크롬 "파일 선택" 뒤 뜨는 네이티브 "열기" 대화상자(#32770)를
        # UIA 창 검색이 못 찾아 ui_tree 가 실패했다(단톡방 #3689).
        # Win32 EnumWindows 로 대화상자를 찾아(뜰 때까지 timeout 대기),
        # 파일 이름 칸에 전체 경로 입력 → 열기 버튼 → 닫힘까지 확인한다.
        # action: open(경로 입력+열기) / cancel(취소) / inspect(상태만).
        # submit=false 면 입력만 하고 열기는 누르지 않는다.
        # 실제 커서는 움직이지 않고 창을 앞으로 가져오지도 않는다.
        import ctypes
        import time as _t
        if action == "open" and path and not os.path.exists(path):
            raise FSError("선택할 파일이 없습니다: %s" % path,
                          "FILE_NOT_FOUND")
        user32 = ctypes.windll.user32
        deadline = _t.time() + float(timeout_seconds)
        dlg = None
        while True:
            dlg = _pick_file_dialog(self._win32_windows(),
                                    window_title=window_title,
                                    window_handle=window_handle)
            if dlg is not None or _t.time() >= deadline:
                break
            _t.sleep(0.25)
        if dlg is None:
            raise FSError(
                "파일 선택 대화상자를 찾을 수 없습니다. 파일 선택 버튼을 "
                '먼저 눌렀는지, ui_windows 에 열기 창이 보이는지 '
                "확인하세요.", "UI_ELEMENT_NOT_FOUND")
        hwnd = int(dlg["handle"])
        data = {"action": action, "path": path,
                "dialog_title": dlg.get("title"),
                "dialog_handle": hwnd,
                "class_name": dlg.get("class_name"),
                "owner_handle": dlg.get("owner_handle"),
                "center": None}
        # 가상마우스 마커용 중심 좌표
        try:
            class _RECT(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                            ("right", ctypes.c_long),
                            ("bottom", ctypes.c_long)]
            rect = _RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                data["center"] = [(rect.left + rect.right) // 2,
                                  (rect.top + rect.bottom) // 2]
        except Exception:
            pass
        if action == "inspect":
            data.update({"controls": self._dialog_controls(hwnd),
                         "dialog_closed": False, "verified": True,
                         "method": "win32_enum"})
            return data
        filled, fill_method, readback = (False, None, "")
        if action == "open":
            filled, fill_method, readback = self._fill_filename(hwnd, path)
            data.update({"filled": filled, "fill_method": fill_method,
                         "readback": readback})
            if not filled:
                raise FSError(
                    "파일 이름 칸에 경로를 넣지 못했습니다: %s. "
                    "ui_file_dialog action=inspect 로 컨트롤을 확인하세요."
                    % fill_method, "UI_TYPE_FAILED")
        if not submit:
            data.update({"submitted": False, "dialog_closed": False,
                         "verified": filled,
                         "note": "경로 입력까지만 했습니다. 열기는 "
                                 "submit=true 로 다시 보내거나 ui_click "
                                 "으로 누르세요."})
            return data
        data["click_method"] = self._click_dialog_button(hwnd, action)
        data["submitted"] = True
        # 닫힘 확인 (최대 3초) — 안 닫히면 성공인 척하지 않는다
        closed = False
        wait_until = _t.time() + 3
        while _t.time() < wait_until:
            if not user32.IsWindow(hwnd) \
                    or not user32.IsWindowVisible(hwnd):
                closed = True
                break
            _t.sleep(0.2)
        data.update({"dialog_closed": closed, "verified": closed})
        if not closed:
            data["note"] = ("버튼 클릭은 보냈지만 대화상자가 아직 열려 "
                            "있습니다. 경로가 틀렸거나 확인 팝업이 떴을 수 "
                            "있으니 캡처/inspect 로 확인하세요.")
        return data

    def type_text(self, text, name=None, automation_id=None, control_type=None,
                  window_title=None, window_handle=None, append=False, near_text=None, nth=None) -> dict:
        elem = self._find(window_title, name, automation_id, control_type,
                          window_handle, near_text, nth)
        try:
            current = elem.get_value() or ""
        except Exception:
            current = ""
        new_value = (current + text) if append else text
        # 콤보박스(select): 값 설정이 안 먹으므로 펼친 뒤 항목을 선택한다.
        if _safe(lambda: elem.element_info.control_type) == "ComboBox":
            try:
                elem.iface_expand_collapse.Expand()
            except Exception:
                pass
            import time as _t; _t.sleep(0.5)
            try:
                options = elem.descendants(control_type="ListItem")
            except Exception:
                options = []
            for opt in options:
                name = _safe(opt.window_text)
                if text in name or name in text:
                    try:
                        opt.iface_selection_item.Select()
                    except Exception:
                        opt.iface_invoke.Invoke()
                    return {"typed_into": name, "length": len(text),
                            "method": "combobox_select", "center": _center(elem)}
            # 못 찾으면 아래 값 설정으로 폴백
        errors = []
        # 1) ValuePattern 직접 사용 (커서·포커스 불필요, 잠긴 화면에서도 시도)
        try:
            elem.iface_value.SetValue(new_value)
            method = "value_pattern"
        except Exception as exc:
            errors.append("ValuePattern: %s" % exc)
            # 2) pywinauto set_value
            try:
                elem.set_value(new_value)
                method = "set_value"
            except Exception as exc2:
                errors.append("set_value: %s" % exc2)
                # 커서·포커스 폴백(click_input/type_keys)은 쓰지 않는다 —
                # 모니터 꺼짐/활성 데스크톱 없음에서 실패하기 때문이다.
                raise FSError(
                    "입력 실패 — 입력칸이 ValuePattern 값 설정을 지원하지 "
                    "않거나 PC 화면이 잠겨 있습니다. 모니터를 켜고 화면 "
                    "잠금을 푼 뒤 다시 시도해 주세요. (%s)"
                    % "; ".join(errors),
                    "UI_TYPE_FAILED")
        return {"typed_into": _safe(elem.window_text), "length": len(text),
                "method": method, "center": _center(elem)}

    def key(self, key, window_title=None, window_handle=None) -> dict:
        # 포그라운드로 가져오지 않고 PostMessage 로 키를 보낸다.
        # (일부 앱은 PostMessage 키를 무시할 수 있다 — 그 경우 ui_click/
        #  ui_type 패턴 조작을 쓴다.)
        win = self._window(window_title, window_handle)
        hwnd = getattr(win.element_info, "handle", None)
        vk = _VK.get(key.lower())
        if not hwnd or vk is None:
            raise FSError("키를 보낼 창/키를 찾을 수 없습니다.", "UI_CLICK_FAILED")
        import ctypes
        WM_KEYDOWN, WM_KEYUP = 0x0100, 0x0101
        user32 = ctypes.windll.user32
        if not user32.PostMessageW(hwnd, WM_KEYDOWN, vk, 0):
            raise FSError("키 전송 실패(PostMessage). 화면이 잠겨 있을 수 있습니다.",
                          "UI_CLICK_FAILED")
        user32.PostMessageW(hwnd, WM_KEYUP, vk, 0)
        return {"key": key, "method": "post_message"}


    def scroll(self, direction="down", amount=DEFAULT_SCROLL_AMOUNT,
               name=None, automation_id=None, control_type=None,
               window_title=None, window_handle=None, near_text=None, nth=None) -> dict:
        """창/요소 스크롤 — 커서·포커스 없이, 창을 앞으로 가져오지 않는다.

        순서: 1) 대상 요소가 있으면 ScrollItemPattern.ScrollIntoView,
        2) ScrollPattern.Scroll(작은 증분 반복),
        3) PostMessage WM_MOUSEWHEEL/WM_MOUSEHWHEEL,
        4) PostMessage WM_VSCROLL/WM_HSCROLL.
        화면 아래 요소가 UIA 트리에 안 보일 때(likesuno 이미지 단계)
        먼저 ui_scroll 로 내린 뒤 ui_tree/ui_click 을 다시 시도한다.
        """
        win = self._window(window_title, window_handle)
        elem = None
        if name or automation_id:
            elem = self._find(window_title, name, automation_id,
                              control_type, window_handle)
        target = elem if elem is not None else win
        errors = []

        # 1) 요소 지정 시: 그 요소가 보이게 스크롤
        if elem is not None:
            try:
                elem.iface_scroll_item.ScrollIntoView()
                return {"scrolled": _safe(elem.window_text),
                        "direction": direction, "amount": amount,
                        "method": "scroll_into_view", "center": _center(elem)}
            except Exception as exc:
                errors.append("ScrollIntoView: %s" % exc)

        # 2) ScrollPattern (ScrollAmount: NoAmount=0, LargeDecrement=1,
        #    SmallDecrement=2, LargeIncrement=3, SmallIncrement=4)
        for cand in ([elem, win] if elem is not None else [win]):
            try:
                iface = cand.iface_scroll
                horiz = vert = 0
                step = 4 if direction in ("down", "right") else 1
                if direction in ("down", "up"):
                    if not iface.CurrentVerticallyScrollable:
                        raise RuntimeError("세로 스크롤 불가 요소")
                    vert = step
                else:
                    if not iface.CurrentHorizontallyScrollable:
                        raise RuntimeError("가로 스크롤 불가 요소")
                    horiz = step
                for _ in range(amount):
                    iface.Scroll(horiz, vert)
                return {"scrolled": _safe(cand.window_text),
                        "direction": direction, "amount": amount,
                        "method": "scroll_pattern", "center": _center(cand)}
            except Exception as exc:
                errors.append("ScrollPattern: %s" % exc)

        # 3) PostMessage 휠 — 실제 커서는 움직이지 않는다.
        #    WM_MOUSEWHEEL delta 양수=위, 음수=아래 (1칸=120).
        #    WM_MOUSEHWHEEL delta 양수=오른쪽, 음수=왼쪽.
        import ctypes
        user32 = ctypes.windll.user32
        hwnd = getattr(target.element_info, "handle", None) \
            or getattr(win.element_info, "handle", None)
        center = _center(win) or [0, 0]
        lparam = (int(center[1]) << 16) | (int(center[0]) & 0xFFFF)
        if direction in ("down", "up"):
            msg = 0x020A  # WM_MOUSEWHEEL
            delta = -120 * amount if direction == "down" else 120 * amount
        else:
            msg = 0x020E  # WM_MOUSEHWHEEL
            delta = 120 * amount if direction == "right" else -120 * amount
        wparam = (delta & 0xFFFF) << 16
        if hwnd and user32.PostMessageW(hwnd, msg, wparam, lparam):
            return {"scrolled": _safe(target.window_text),
                    "direction": direction, "amount": amount,
                    "method": "post_message_wheel", "center": center}
        errors.append("PostMessage 휠 전송 실패")

        # 4) PostMessage WM_VSCROLL/WM_HSCROLL (SB_LINE* 반복)
        if direction in ("down", "up"):
            msg, code = 0x0115, (1 if direction == "down" else 0)
        else:
            msg, code = 0x0114, (1 if direction == "right" else 0)
        sent = 0
        if hwnd:
            for _ in range(amount):
                if user32.PostMessageW(hwnd, msg, code, 0):
                    sent += 1
        if sent:
            return {"scrolled": _safe(target.window_text),
                    "direction": direction, "amount": amount,
                    "method": "post_message_vscroll", "center": center}
        raise FSError(
            "스크롤 실패 — 이 창/요소가 ScrollPattern을 지원하지 않거나 "
            "PC 화면이 잠겨 있습니다. (%s)" % "; ".join(errors),
            "UI_SCROLL_FAILED")

    # -- ui_tabs -----------------------------------------------------------
    def _tab_items(self, win) -> list:
        """창의 탭 스트립 TabItem 들. 웹페이지 안 ARIA 탭은 제외한다.

        탭 스트립(Tab 컨트롤)은 창 바로 아래~한 단계 아래에 있다. 그
        범위에서 Tab 을 찾아 직계 TabItem 만 모으고, 못 찾으면(브라우저가
        아닌 앱 등) TabItem 전체 탐색으로 폴백한다.
        """
        tab_controls = []
        try:
            tab_controls.extend(win.children(control_type="Tab"))
            for child in win.children():
                try:
                    tab_controls.extend(child.children(control_type="Tab"))
                except Exception:
                    continue
        except Exception:
            tab_controls = []
        items, seen = [], set()
        for tab in tab_controls:
            try:
                found = tab.children(control_type="TabItem")
            except Exception:
                found = []
            for elem in found:
                rid = _safe(lambda: str(elem.element_info.runtime_id))
                if rid and rid in seen:
                    continue
                seen.add(rid)
                items.append(elem)
        if not items:
            try:
                items = list(win.descendants(control_type="TabItem"))[:MAX_TABS]
            except Exception:
                items = []
        return items[:MAX_TABS]

    def _address_bar_url(self, win) -> Optional[str]:
        """활성 탭 URL (주소창 값). 비활성 탭 URL 은 UIA 로 읽히지 않는다."""
        candidates = [
            {"auto_id": "addressEditBox"},          # Edge
            {"control_type": "Edit", "title_re": ".*(주소|Address).*"},
        ]
        for criteria in candidates:
            try:
                elem = win.child_window(**criteria)
                if elem.exists(timeout=1):
                    value = ""
                    try:
                        value = elem.get_value() or ""
                    except Exception:
                        value = _safe(lambda: elem.iface_value.CurrentValue)
                    if value:
                        return value
            except Exception:
                continue
        return None

    @staticmethod
    def _tab_is_selected(elem) -> bool:
        try:
            return bool(elem.iface_selection_item.CurrentIsSelected)
        except Exception:
            pass
        try:
            return bool(elem.is_selected())
        except Exception:
            return False

    def tabs(self, title_contains=None, url_contains=None, index=None,
             window_title=None, window_handle=None) -> dict:
        """열린 브라우저 탭 목록 + 제목/URL/index 로 탭 선택.

        창을 지정하지 않으면 열린 모든 창에서 탭을 모아 한 목록으로 준다
        (어느 크롬 창에 likesuno 탭이 있는지 몰라도 됨). 선택은
        SelectionItemPattern.Select() 우선, InvokePattern 폴백 — 실제
        커서·포커스는 건드리지 않고 창을 맨 앞으로 가져오지도 않는다.
        """
        if window_handle or window_title:
            wins = [self._window(window_title, window_handle)]
        else:
            try:
                wins = [w for w in self._desktop.windows()
                        if _safe(w.window_text)]
            except Exception as exc:
                raise FSError("창 목록을 읽을 수 없습니다: %s" % exc,
                              "UI_UNAVAILABLE")
        tabs: list[dict] = []
        elems: list = []          # tabs 와 같은 순서의 UIA 요소
        win_of: list = []         # tabs 와 같은 순서의 소속 창
        for win in wins:
            if len(tabs) >= MAX_TABS:
                break
            try:
                items = self._tab_items(win)
            except Exception:
                continue
            if not items:
                continue
            url = self._address_bar_url(win)
            for elem in items:
                if len(tabs) >= MAX_TABS:
                    break
                is_selected = self._tab_is_selected(elem)
                tabs.append({
                    "index": len(tabs),
                    "title": _safe(elem.window_text),
                    "url": url if is_selected else None,
                    "selected": is_selected,
                    "window_title": _safe(win.window_text),
                    "window_handle": getattr(win.element_info, "handle", None),
                })
                elems.append(elem)
                win_of.append(win)
        chosen = _pick_tab(tabs, title_contains, url_contains, index)
        selected = None
        method = None
        center = None
        if chosen is not None:
            elem = elems[chosen["index"]]
            errors = []
            for name, fn in (
                    ("selection_item",
                     lambda: elem.iface_selection_item.Select()),
                    ("invoke_pattern", lambda: elem.iface_invoke.Invoke()),
                    ("select", lambda: elem.select())):
                try:
                    fn()
                    method = name
                    break
                except Exception as exc:
                    errors.append("%s: %s" % (name, exc))
            if method is None:
                raise FSError(
                    "탭 선택 실패 — 이 탭이 SelectionItemPattern을 지원하지 "
                    "않거나 PC 화면이 잠겨 있습니다. (%s)"
                    % "; ".join(errors), "UI_TAB_SELECT_FAILED")
            # 선택 반영 확인 (브라우저가 비동기일 수 있어 한 번 쉬고 재확인)
            if not self._tab_is_selected(elem):
                import time as _t
                _t.sleep(0.3)
                if not self._tab_is_selected(elem):
                    raise FSError(
                        "탭 선택을 보냈지만 활성 탭이 바뀌지 않았습니다: %s"
                        % (chosen.get("title") or "?"),
                        "UI_TAB_SELECT_FAILED")
            for t in tabs:
                if t["window_handle"] == chosen["window_handle"]:
                    t["selected"] = t["index"] == chosen["index"]
            # 이제 활성 탭이 됐으니 주소창에서 URL 을 읽어 채운다.
            new_url = self._address_bar_url(win_of[chosen["index"]])
            if new_url:
                chosen["url"] = new_url
            selected = dict(chosen, selected=True)
            center = _center(elem)
        return {"tabs": tabs, "count": len(tabs), "selected": selected,
                "method": method, "center": center}


_VK = {"enter": 0x0D, "tab": 0x09, "esc": 0x1B, "space": 0x20,
       "backspace": 0x08, "delete": 0x2E, "up": 0x26, "down": 0x28,
       "left": 0x25, "right": 0x27, "home": 0x24, "end": 0x23,
       "pageup": 0x21, "pagedown": 0x22}


def _process_name(pid) -> str:
    """pid 의 실행 파일 이름 (중복 실행 방지용). 실패하면 빈 문자열."""
    if not pid:
        return ""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            if k32.QueryFullProcessImageNameW(handle, 0, buf,
                                              ctypes.byref(size)):
                return os.path.basename(buf.value)
            return ""
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return ""


def _center(elem):
    """요소 중심 좌표 (가상 마우스 마커용). 실패하면 None."""
    try:
        r = elem.rectangle()
        return [(r.left + r.right) // 2, (r.top + r.bottom) // 2]
    except Exception:
        return None


def _escape_re(text: str) -> str:
    import re
    return re.escape(str(text))


def _safe(fn) -> str:
    try:
        return str(fn() or "")
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# 연결 중 화면 켜두기 (모니터 꺼짐·절전 방지)
# ---------------------------------------------------------------------------

def _display_count():
    """연결된 모니터 수 (윈도우 전용). 알 수 없으면 None."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        return int(ctypes.windll.user32.GetSystemMetrics(80))  # SM_CMONITORS
    except Exception:
        return None


ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
ES_AWAYMODE_REQUIRED = 0x00000040

# PowerSetRequest 요청 종류 (winnt.h POWER_REQUEST_TYPE)
POWER_REQUEST_DISPLAY_REQUIRED = 0
POWER_REQUEST_SYSTEM_REQUIRED = 1
POWER_REQUEST_AWAY_MODE_REQUIRED = 2
POWER_REQUEST_EXECUTION_REQUIRED = 3


def _default_execution_state(flags: int) -> int:
    """SetThreadExecutionState 호출 (윈도우 전용). 리눅스에서는 0 반환."""
    if sys.platform != "win32":
        return 0
    import ctypes
    return int(ctypes.windll.kernel32.SetThreadExecutionState(flags))


class _PowerRequest:
    """PowerCreateRequest/PowerSetRequest 래퍼 (윈도우 전용).

    Modern Standby(S0ix) 기기에서는 SetThreadExecutionState만으로 프로세스가
    suspend 될 수 있어, PowerRequestExecutionRequired까지 걸어 폴링 스레드가
    모니터 off 상태에서도 계속 돌게 한다. 실패하면 조용히 비활성화되고
    SetThreadExecutionState 쪽만으로 동작한다.
    """

    def __init__(self, reason="PC agent connected"):
        self._handle = None
        self._kernel32 = None
        self.active_types = []
        if sys.platform != "win32":
            return
        try:
            import ctypes
            from ctypes import wintypes

            class _ReasonContext(ctypes.Structure):
                class _Reason(ctypes.Union):
                    _fields_ = [("simple_string", wintypes.LPWSTR),
                                ("resource", ctypes.c_void_p)]
                _fields_ = [("version", wintypes.ULONG),
                            ("flags", wintypes.DWORD),
                            ("reason", _Reason)]

            kernel32 = ctypes.windll.kernel32
            kernel32.PowerCreateRequest.restype = wintypes.HANDLE
            kernel32.PowerCreateRequest.argtypes = [ctypes.POINTER(_ReasonContext)]
            kernel32.PowerSetRequest.argtypes = [wintypes.HANDLE, ctypes.c_int]
            kernel32.PowerClearRequest.argtypes = [wintypes.HANDLE, ctypes.c_int]
            ctx = _ReasonContext()
            ctx.version = 0  # POWER_REQUEST_CONTEXT_VERSION
            ctx.flags = 1    # POWER_REQUEST_CONTEXT_SIMPLE_STRING
            ctx.reason.simple_string = reason
            handle = kernel32.PowerCreateRequest(ctypes.byref(ctx))
            # INVALID_HANDLE_VALUE(-1) 또는 NULL 이면 실패
            if not handle or handle == wintypes.HANDLE(-1).value:
                return
            self._kernel32 = kernel32
            self._handle = handle
        except Exception:
            self._handle = None
            self._kernel32 = None

    def set(self, request_types) -> list:
        done = []
        if self._handle is None:
            return done
        for t in request_types:
            try:
                if self._kernel32.PowerSetRequest(self._handle, int(t)):
                    done.append(int(t))
            except Exception:
                pass
        self.active_types = done
        return done

    def clear(self) -> None:
        if self._handle is None:
            return
        for t in list(self.active_types):
            try:
                self._kernel32.PowerClearRequest(self._handle, int(t))
            except Exception:
                pass
        self.active_types = []
        try:
            self._kernel32.CloseHandle(self._handle)
        except Exception:
            pass
        self._handle = None


class KeepAwake:
    """연결 중 시스템 절전·프로세스 suspend를 막는다. 모니터는 꺼도 된다.

    v1.21 변경 (Owner 2026-12-14 "모니터 off 시 연결 끊김 수정"):
    - ES_DISPLAY_REQUIRED를 빼서 화면을 강제로 켜두지 않는다. 모니터 전원을
      직접 꺼도(HDMI 신호 상실) 시스템·폴링은 계속 돌아야 한다.
    - ES_AWAYMODE_REQUIRED 추가: 화면이 꺼진 상태에서도 시스템이 작업을
      계속하는 away mode를 요청한다.
    - PowerRequest(System/AwayMode/Execution) 병행: Modern Standby에서
      프로세스가 suspend 되는 것을 막는다.
    - 전용 스레드가 25초마다 재요청한다. SetThreadExecutionState는 호출
      스레드 기준이라, 요청한 스레드가 살아 있어야 하고 해제도 같은
      스레드에서 해야 한다.
    - setter 반환값 0(실패)이면 active로 치지 않는다 (기존에는 무조건
      active=True라 실패해도 켜진 줄 알았다).

    한계: Win+L 잠금, 전원 버튼 절전, 노트북 덮개 닫기(설정에 따라)는
    막을 수 없다. 모니터가 꺼진 동안 캡처는 검은 화면일 수 있고, 그 경우
    screenshot이 그 사실을 오류로 알려준다.
    """

    FLAGS = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED
    POWER_TYPES = (POWER_REQUEST_SYSTEM_REQUIRED,
                   POWER_REQUEST_AWAY_MODE_REQUIRED,
                   POWER_REQUEST_EXECUTION_REQUIRED)

    def __init__(self, setter=None, power_request=None,
                 reassert_seconds: float = 25.0):
        self._setter = setter or _default_execution_state
        # 테스트 주입용. None이면 start()에서 실제 _PowerRequest 생성 시도.
        self._power_request = power_request
        self._power_injected = power_request is not None
        self.reassert_seconds = max(0.05, float(reassert_seconds))
        self.active = False
        self.last_error = None
        self._thread = None
        self._stop = None

    def _apply_once(self) -> bool:
        try:
            result = self._setter(self.FLAGS)
        except Exception as exc:
            self.last_error = str(exc)
            return False
        if not result:
            self.last_error = "SetThreadExecutionState returned 0"
            return False
        self.last_error = None
        return True

    def start(self) -> bool:
        if self.active:
            return True
        if not self._power_injected:
            try:
                self._power_request = _PowerRequest()
            except Exception:
                self._power_request = None
        if self._power_request is not None:
            try:
                self._power_request.set(self.POWER_TYPES)
            except Exception:
                pass
        import threading
        self._stop = threading.Event()
        started = threading.Event()
        outcome = {}

        def _run():
            outcome["ok"] = self._apply_once()
            started.set()
            while not self._stop.wait(self.reassert_seconds):
                self._apply_once()
            try:
                self._setter(ES_CONTINUOUS)
            except Exception:
                pass

        self._thread = threading.Thread(target=_run, daemon=True,
                                        name="pc-keep-awake")
        self._thread.start()
        started.wait(timeout=5)
        self.active = bool(outcome.get("ok"))
        if not self.active:
            # 요청 실패: 스레드·PowerRequest 정리하고 실패로 보고한다.
            self.stop()
        return self.active

    def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=5)
        self._thread = None
        self._stop = None
        if self._power_request is not None:
            try:
                self._power_request.clear()
            except Exception:
                pass
            if not self._power_injected:
                self._power_request = None
        self.active = False


# ---------------------------------------------------------------------------
# write_file 대상 열기 (TOCTOU 방지, 키링 #398·#399)
# ---------------------------------------------------------------------------

def _windows_create_file(path: str, *, create_new: bool, directory: bool = False):
    """CreateFileW + FILE_FLAG_OPEN_REPARSE_POINT 로 연다.

    심볼릭 링크·정션을 따라가지 않고 링크 자체 핸들을 받으므로, 호출자가
    FILE_ATTRIBUTE_REPARSE_POINT 를 보고 거부할 수 있다. 반환값은
    (핸들, identity, nlink, attributes). 실패하면 OSError.
    """
    import ctypes
    from ctypes import wintypes

    class _FileTime(ctypes.Structure):
        _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

    class _ByHandleInfo(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("creation", _FileTime),
            ("access", _FileTime),
            ("write", _FileTime),
            ("volume_serial", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("nlink", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_ByHandleInfo)]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    generic_read_write = 0xC0000000
    share_read_write = 0x00000001 | 0x00000002  # FILE_SHARE_DELETE 제외: 이름 교체 차단
    create_new_disp = 1   # CREATE_NEW
    open_existing = 3     # OPEN_EXISTING
    flag_open_reparse = 0x00200000
    flag_backup_semantics = 0x02000000  # 디렉터리 핸들용
    attr_normal = 0x00000080

    handle = kernel32.CreateFileW(
        path,
        0 if directory else generic_read_write,
        share_read_write,
        None,
        create_new_disp if create_new else open_existing,
        flag_open_reparse | (flag_backup_semantics if directory else attr_normal),
        None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    info = _ByHandleInfo()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        err = ctypes.get_last_error()
        kernel32.CloseHandle(handle)
        raise ctypes.WinError(err)
    identity = (int(info.volume_serial),
                (int(info.index_high) << 32) | int(info.index_low))
    return handle, identity, int(info.nlink), int(info.attributes)


def _windows_close_handle(handle) -> None:
    if handle:
        try:
            import ctypes
            ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass


class FileWriter:
    """write_file — 설정 UI "파일 변경 허용" 체크 시에만 동작한다.

    - 허용 폴더(PathGuard) 안에서만, 민감 경로·링크 탈출·하드링크 검사는
      guard.resolve 가 그대로 적용된다.
    - 기존 파일은 쓰기 전에 `<파일>.bak` 로 복사해 둔다(되돌리기).
      백업 경로도 guard.resolve 검사를 받고, 이미 있는 이름(심볼릭 링크·
      하드링크 포함)은 절대 덮지 않고 `.bak.1`, `.bak.2`… 로 비켜 간다.
      새 백업은 O_EXCL 로만 만들어 링크를 따라가지 않는다(키링 #387·#391).
    - 대상 파일은 링크를 따라가지 않는 방식으로 한 번만 열어(리눅스
      O_NOFOLLOW, 윈도우 CreateFileW+FILE_FLAG_OPEN_REPARSE_POINT)
      inode·하드링크를 확인한 뒤, 백업과 쓰기를 같은 핸들로 한다.
      검사 후 대상이 심볼릭 링크·하드링크·다른 파일로 바뀌면 거부한다
      (키링 #398·#399 TOCTOU). 백업 복사는 청크 단위라 큰 파일이어도
      메모리를 통째로 쓰지 않는다.
    - 텍스트만(utf-8), 최대 MAX_WRITE_BYTES. 부모 폴더는 만들지 않는다.
    """

    def __init__(self, guard=None, *, enabled: bool = False,
                 audit: Optional[Callable[[dict], None]] = None):
        self.guard = guard
        self.enabled = bool(enabled)
        self.audit = audit or (lambda _e: None)

    # -- 부모 폴더 고정 (검사~사용 사이 이름 교체 방지) -------------------
    def _open_parent_guard(self, parent: str, expected_identity):
        """부모 폴더 핸들을 잡아 둔다. (종류, 핸들) 반환, 없으면 (None, None).

        POSIX 에서는 dir_fd 로 대상·백업을 열어 부모 이름이 바뀌어도 원래
        폴더 안에서만 동작한다. 윈도우에서는 삭제 공유 없는 디렉터리
        핸들로 부모 이름 교체를 막는다(실패하면 대상 핸들 보호만으로 진행).
        """
        if sys.platform == "win32":
            try:
                handle, identity, _nlink, attrs = _windows_create_file(
                    parent, create_new=False, directory=True)
            except OSError:
                return None, None
            if attrs & 0x400 or identity != expected_identity:  # reparse/교체됨
                _windows_close_handle(handle)
                raise FSError("검사 후 부모 폴더가 바뀌었습니다: %s" % parent,
                              "PATH_SYMLINK_ESCAPE")
            return "windows", handle
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) \
            | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_PATH", 0)
        try:
            fd = os.open(parent, flags)
        except OSError:
            return None, None
        st = os.fstat(fd)
        if not stat_module.S_ISDIR(st.st_mode) \
                or (st.st_dev, st.st_ino) != expected_identity:
            os.close(fd)
            raise FSError("검사 후 부모 폴더가 바뀌었습니다: %s" % parent,
                          "PATH_SYMLINK_ESCAPE")
        return "posix", fd

    @staticmethod
    def _close_parent_guard(kind, handle) -> None:
        if kind == "posix" and handle is not None:
            try:
                os.close(handle)
            except OSError:
                pass
        elif kind == "windows":
            _windows_close_handle(handle)

    # -- 대상 열기 ---------------------------------------------------------
    def _open_target(self, target: str, existed: bool, expected_identity,
                     parent_fd=None) -> int:
        """링크를 따라가지 않고 대상을 열어 fd 반환. 교체됐으면 거부."""
        if sys.platform == "win32":
            try:
                handle, identity, nlink, attrs = _windows_create_file(
                    target, create_new=not existed)
            except FileExistsError:
                raise FSError("검사 후 파일이 생겼습니다. 다시 시도해 주세요: %s"
                              % target, "PATH_SYMLINK_ESCAPE")
            except OSError as exc:
                raise FSError("파일을 열 수 없습니다: %s (%s)" % (target, exc),
                              "RACE_DETECTED")
            if attrs & 0x400 or attrs & 0x10:  # reparse point / 디렉터리
                _windows_close_handle(handle)
                raise FSError("검사 후 대상이 링크로 바뀌었습니다: %s" % target,
                              "PATH_SYMLINK_ESCAPE")
            if nlink > 1:
                _windows_close_handle(handle)
                raise FSError("검사 후 대상이 하드링크가 됐습니다: %s" % target,
                              "HARDLINK_DENIED")
            if expected_identity is not None and identity != expected_identity:
                _windows_close_handle(handle)
                raise FSError("검사 후 대상 파일이 바뀌었습니다: %s" % target,
                              "PATH_SYMLINK_ESCAPE")
            import msvcrt
            try:
                return msvcrt.open_osfhandle(handle, getattr(os, "O_BINARY", 0))
            except OSError as exc:
                _windows_close_handle(handle)
                raise FSError("파일을 열 수 없습니다: %s (%s)" % (target, exc),
                              "RACE_DETECTED")

        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) \
            | getattr(os, "O_BINARY", 0)
        if not existed:
            flags |= os.O_CREAT | os.O_EXCL
        name = os.path.basename(target) if parent_fd is not None else target
        try:
            if parent_fd is not None:
                fd = os.open(name, flags, 0o666, dir_fd=parent_fd)
            else:
                fd = os.open(name, flags, 0o666)
        except FileExistsError:
            raise FSError("검사 후 파일이 생겼습니다. 다시 시도해 주세요: %s"
                          % target, "PATH_SYMLINK_ESCAPE")
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise FSError("검사 후 대상이 링크로 바뀌었습니다: %s" % target,
                              "PATH_SYMLINK_ESCAPE")
            raise FSError("파일을 열 수 없습니다: %s (%s)" % (target, exc),
                              "RACE_DETECTED")
        st = os.fstat(fd)
        if not stat_module.S_ISREG(st.st_mode):
            os.close(fd)
            raise FSError("일반 파일이 아닙니다: %s" % target, "UNKNOWN_COMMAND")
        if int(getattr(st, "st_nlink", 1) or 1) > 1:
            os.close(fd)
            raise FSError("검사 후 대상이 하드링크가 됐습니다: %s" % target,
                          "HARDLINK_DENIED")
        if expected_identity is not None \
                and (st.st_dev, st.st_ino) != expected_identity:
            os.close(fd)
            raise FSError("검사 후 대상 파일이 바뀌었습니다: %s" % target,
                          "PATH_SYMLINK_ESCAPE")
        return fd

    def _make_backup(self, target: str, source_fh, source_stat,
                     parent_fd=None) -> str:
        """열어 둔 원본 핸들에서 새 백업 파일로 청크 복사한다.

        기존 이름은 덮지 않는다. 후보마다 guard.resolve 를 태우고, 생성은
        O_CREAT|O_EXCL 로만 해서 검사~생성 사이 경합에서도 링크를
        따라가지 않는다. 백업을 못 만들면 쓰기 자체를 거부한다.
        """
        source_fh.seek(0)
        for n in range(1000):
            suffix = ".bak" if n == 0 else ".bak.%d" % n
            candidate = target + suffix
            candidate_name = os.path.basename(candidate)
            if parent_fd is not None:
                try:
                    os.stat(candidate_name, dir_fd=parent_fd,
                            follow_symlinks=False)
                    continue  # 기존 파일·링크는 절대 덮지 않음
                except FileNotFoundError:
                    pass
            elif os.path.lexists(candidate):
                continue
            res = self.guard.resolve(candidate)
            if not res.ok:
                raise FSError(res.message, res.code or "PATH_OUTSIDE_ALLOWED")
            try:
                if parent_fd is not None:
                    fd = os.open(candidate_name,
                                 os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                                 0o600, dir_fd=parent_fd)
                else:
                    fd = os.open(candidate,
                                 os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                continue
            try:
                with os.fdopen(fd, "wb") as out:
                    shutil.copyfileobj(source_fh, out, BACKUP_CHUNK_BYTES)
                    try:
                        os.utime(out.fileno(),
                                 ns=(source_stat.st_atime_ns,
                                     source_stat.st_mtime_ns))
                    except (OSError, AttributeError):
                        pass
            except Exception:
                try:
                    if parent_fd is not None:
                        os.unlink(candidate_name, dir_fd=parent_fd)
                    else:
                        os.unlink(candidate)
                except OSError:
                    pass
                raise
            return candidate
        raise FSError("백업 파일 이름을 만들 수 없습니다(.bak 번호 소진).",
                      "WRITE_DISABLED")

    def write_file(self, path: Any, content: Any, *, append: bool = False) -> dict:
        if not self.enabled:
            raise FSError(
                "파일 변경이 꺼져 있습니다. 설정 화면에서 '파일 변경 허용'을 "
                "체크하고 다시 연결해 주세요.", "WRITE_DISABLED")
        if not isinstance(content, str):
            raise FSError("content 는 문자열이어야 합니다.", "UNKNOWN_COMMAND")
        data = content.encode("utf-8")
        if len(data) > MAX_WRITE_BYTES:
            raise FSError("내용이 너무 큽니다(최대 %d바이트)." % MAX_WRITE_BYTES,
                          "UNKNOWN_COMMAND")
        if self.guard is None:
            raise FSError("허용 폴더 검사가 구성되지 않았습니다.", "WRITE_DISABLED")
        res = self.guard.resolve(path)
        if not res.ok:
            raise FSError(res.message, res.code or "PATH_OUTSIDE_ALLOWED")
        target = res.real
        if res.is_dir:
            raise FSError("폴더에는 쓸 수 없습니다: %s" % target, "UNKNOWN_COMMAND")
        parent = os.path.dirname(target)
        try:
            parent_stat = os.lstat(parent)
        except OSError:
            raise FSError("부모 폴더가 없습니다: %s" % parent, "UNKNOWN_COMMAND")
        if not stat_module.S_ISDIR(parent_stat.st_mode):
            raise FSError("부모 폴더가 없습니다: %s" % parent, "UNKNOWN_COMMAND")
        existed = bool(res.exists)
        expected_identity = None
        if existed:
            try:
                target_stat = os.lstat(target)
            except OSError:
                raise FSError("검사 후 대상 파일이 사라졌습니다: %s" % target,
                              "PATH_SYMLINK_ESCAPE")
            if stat_module.S_ISLNK(target_stat.st_mode) \
                    or not stat_module.S_ISREG(target_stat.st_mode):
                raise FSError("검사 후 대상이 링크로 바뀌었습니다: %s" % target,
                              "PATH_SYMLINK_ESCAPE")
            if int(getattr(target_stat, "st_nlink", 1) or 1) > 1:
                raise FSError("하드링크입니다: %s" % target, "HARDLINK_DENIED")
            expected_identity = (target_stat.st_dev, target_stat.st_ino)
        guard_kind, guard_handle = self._open_parent_guard(
            parent, (parent_stat.st_dev, parent_stat.st_ino))
        parent_fd = guard_handle if guard_kind == "posix" else None
        try:
            fd = self._open_target(target, existed, expected_identity,
                                   parent_fd=parent_fd)
            with os.fdopen(fd, "r+b") as fh:
                backup = None
                if existed:
                    backup = self._make_backup(
                        target, fh, os.fstat(fh.fileno()), parent_fd=parent_fd)
                if append:
                    fh.seek(0, os.SEEK_END)
                else:
                    fh.seek(0)
                    fh.truncate(0)
                fh.write(data)
                fh.flush()
                size = os.fstat(fh.fileno()).st_size
        finally:
            self._close_parent_guard(guard_kind, guard_handle)
        self.audit({"event": "write_file", "path": target, "bytes": len(data),
                    "append": bool(append), "backup": backup, "existed": existed})
        return {"path": target, "bytes_written": len(data), "size": size,
                "append": bool(append), "existed": existed, "backup": backup}


class ActionExecutor:
    """v1 동사 디스패치. 승인 등급 검사는 validator/processor 몫."""

    VERBS = {"run_program", "ui_windows", "ui_tree", "ui_read", "ui_click",
             "ui_click_at", "ui_scroll_at", "ui_file_dialog", "ui_type",
             "ui_key", "ui_scroll", "ui_tabs", "screenshot", "write_file"}

    def __init__(self, runner: Optional[ProgramRunner] = None,
                 backend: Any = None, audit: Optional[Callable[[dict], None]] = None,
                 writer: Optional[FileWriter] = None, virtual_mouse: Any = None):
        self.runner = runner or ProgramRunner()
        self.writer = writer or FileWriter()  # 기본 꺼짐(체크 전 거부)
        self._backend = backend  # None 이면 첫 UI 동사에서 lazy 생성
        self.audit = audit or (lambda _e: None)
        from virtual_mouse import VirtualMouse, WindowLocks
        self.virtual_mouse = virtual_mouse or VirtualMouse()
        self._window_locks = WindowLocks()

    @property
    def backend(self):
        if self._backend is None:
            self._backend = PywinautoBackend()
        return self._backend

    def execute(self, command: str, args: dict, sender: Optional[str] = None) -> dict:
        args = args or {}
        if command in ("ui_tree", "ui_read", "ui_click", "ui_click_at", "ui_scroll_at", "ui_file_dialog", "ui_type", "ui_key", "ui_scroll", "ui_tabs", "screenshot"):
            # 같은 창 동시 조작 방지 (AI별 가상 마우스 충돌 방지)
            lock = self._window_locks.lock_for(
                args.get("window_handle") or args.get("window_title"))
            with lock:
                return self._execute(command, args, sender)
        return self._execute(command, args, sender)

    def _run_program(self, args: dict) -> dict:
        """실행 전 열린 창·탭 확인 — 이미 있으면 재사용, 중복 실행 금지.

        Owner 지시(2026-12-13): 항상 창마다 원하는 프로그램이 있는지
        확인하고 실행할 것. reuse_existing=false 또는 force_new=true 면
        확인 없이 새로 연다. 확인 자체가 실패하면(UI 불가 등) 실행은
        막지 않고 reuse_check_failed 를 결과에 남긴다.
        """
        # 검사(허용 목록·셸 차단·경로)는 재사용 여부와 무관하게 먼저.
        resolved, clean_args = self.runner.check(args.get("program"),
                                                 args.get("args"))
        base = _norm_program(resolved)
        reuse = args.get("reuse_existing", True)
        if reuse is False or args.get("force_new"):
            data = self.runner.run_program(args.get("program"),
                                           args.get("args"),
                                           cwd=args.get("cwd"))
            data.update({"already_running": False, "reused": False})
            return data
        titles, urls = _reuse_terms(args)
        is_browser = base in BROWSER_PROGRAMS
        check_error = None
        try:
            # 1) 브라우저 탭 확인 (likesuno 등 이미 열린 탭 재사용)
            if is_browser and (titles or urls):
                listing = self.backend.tabs()
                for tab in listing.get("tabs", []):
                    if _tab_matches(tab, titles[0] if titles else None,
                                    urls[0] if urls else None) or any(
                            _tab_matches(tab, t, None) for t in titles) or any(
                            _tab_matches(tab, None, u) for u in urls):
                        sel = self.backend.tabs(index=tab.get("index"))
                        return {
                            "program": resolved, "args": clean_args,
                            "pid": None, "cwd": args.get("cwd"),
                            "already_running": True, "reused": True,
                            "reused_tab": sel.get("selected") or tab,
                            "message": "이미 열린 탭을 재사용했습니다: %s"
                                       % (tab.get("title") or "?"),
                        }
            # 2) 열린 창 확인 (제목 부분 일치 또는 같은 프로세스)
            for win in self.backend.windows():
                title = str(win.get("title") or "")
                proc = _norm_program(win.get("process_name") or "")
                title_hit = any(t.lower() in title.lower() for t in titles)
                proc_hit = bool(proc) and proc == base and not is_browser
                if title_hit or proc_hit:
                    return {
                        "program": resolved, "args": clean_args,
                        "pid": win.get("process_id"), "cwd": args.get("cwd"),
                        "already_running": True, "reused": True,
                        "reused_window": win,
                        "message": "이미 열린 창을 재사용했습니다: %s" % title,
                    }
        except Exception as exc:  # 확인 실패가 실행을 막지는 않는다
            check_error = str(exc)
        data = self.runner.run_program(args.get("program"), args.get("args"),
                                       cwd=args.get("cwd"))
        data.update({"already_running": False, "reused": False})
        if check_error:
            data["reuse_check_failed"] = check_error
        return data

    def _execute(self, command: str, args: dict,
                 sender: Optional[str] = None) -> dict:
        if command == "write_file":
            data = self.writer.write_file(args.get("path"), args.get("content"),
                                          append=bool(args.get("append")))
        elif command == "run_program":
            data = self._run_program(args)
        elif command == "ui_windows":
            wins = self.backend.windows()
            data = {"windows": wins, "count": len(wins)}
        elif command == "ui_tree":
            data = self.backend.tree_snapshot(
                window_title=args.get("window_title"),
                window_handle=args.get("window_handle"),
                max_nodes=min(int(args.get("max_nodes") or MAX_TREE_NODES), MAX_TREE_NODES))
        elif command == "ui_read":
            data = self.backend.read(**_target(args))
        elif command == "ui_click":
            data = self.backend.click(**_target(args))
        elif command == "ui_click_at":
            click_args = _click_at_args(args)
            if click_args["relative_to"] == "screen":
                # 화면 좌표는 클릭 전에 마커를 먼저 띄워 Owner 이
                # 어디를 누르는지 볼 수 있게 한다.
                self.virtual_mouse.show(
                    sender, click_args["x"], click_args["y"],
                    label="click_at")
            data = self.backend.click_at(**click_args)
        elif command == "ui_scroll_at":
            scroll_args = _scroll_at_args(args)
            if scroll_args["relative_to"] == "screen":
                self.virtual_mouse.show(
                    sender, scroll_args["x"], scroll_args["y"],
                    label="scroll_at")
            data = self.backend.scroll_at(**scroll_args)
        elif command == "ui_file_dialog":
            data = self.backend.file_dialog(**_file_dialog_args(args))
        elif command == "ui_type":
            text = args.get("text")
            if not isinstance(text, str) or len(text) > MAX_TYPE_LEN:
                raise FSError("text 가 없거나 너무 깁니다(최대 %d자)." % MAX_TYPE_LEN,
                              "UNKNOWN_COMMAND")
            data = self.backend.type_text(text, append=bool(args.get("append")),
                                          **_target(args))
        elif command == "ui_key":
            key = str(args.get("key") or "").strip().lower()
            key = KEY_ALIASES.get(key, key)
            if key not in ALLOWED_KEYS:
                raise FSError("허용 키가 아닙니다: %s" % key, "UNKNOWN_COMMAND")
            data = self.backend.key(key, window_title=args.get("window_title"),
                                        window_handle=args.get("window_handle"))
        elif command == "ui_scroll":
            direction = str(args.get("direction") or "down").strip().lower()
            if direction not in SCROLL_DIRECTIONS:
                raise FSError("direction 은 down/up/left/right 중 하나여야 합니다: %s"
                              % direction, "UNKNOWN_COMMAND")
            amount = args.get("amount", DEFAULT_SCROLL_AMOUNT)
            if isinstance(amount, bool) or not isinstance(amount, int) \
                    or not 1 <= amount <= MAX_SCROLL_AMOUNT:
                raise FSError("amount 는 1~%d 정수여야 합니다." % MAX_SCROLL_AMOUNT,
                              "UNKNOWN_COMMAND")
            data = self.backend.scroll(direction=direction, amount=amount,
                                       **_target(args))
        elif command == "screenshot":
            data = self.backend.screenshot(
                window_title=args.get("window_title"),
                window_handle=args.get("window_handle"))
        elif command == "ui_tabs":
            title_contains = _tab_query(args, "title_contains", "title")
            url_contains = _tab_query(args, "url_contains", "url")
            index = args.get("index")
            if index is not None and (isinstance(index, bool)
                                      or not isinstance(index, int)
                                      or index < 0):
                raise FSError("index 는 0 이상 정수여야 합니다.",
                              "UNKNOWN_COMMAND")
            data = self.backend.tabs(
                title_contains=title_contains, url_contains=url_contains,
                index=index, window_title=args.get("window_title"),
                window_handle=args.get("window_handle"))
        else:
            raise FSError("v1 에서 실행할 수 없는 동사입니다: %s" % command,
                          "UNKNOWN_COMMAND")
        if command in ("ui_click", "ui_click_at", "ui_scroll_at", "ui_file_dialog", "ui_type", "ui_scroll") \
                and isinstance(data, dict):
            center = data.get("center") or [None, None]
            data["virtual_mouse"] = self.virtual_mouse.show(
                sender, center[0], center[1],
                label=str(data.get("clicked") or data.get("typed_into")
                          or data.get("scrolled") or command))
        if command == "ui_tabs" and isinstance(data, dict) \
                and data.get("selected"):
            center = data.get("center") or [None, None]
            data["virtual_mouse"] = self.virtual_mouse.show(
                sender, center[0], center[1],
                label=str(data["selected"].get("title") or ""))
        self.audit({"event": "action", "command": command, "sender": sender,
                    "target": args.get("name") or args.get("program") or args.get("key") or args.get("path")
                    or args.get("title_contains") or args.get("url_contains")})
        return data


def _tab_query(args: dict, canonical: str, alias: str) -> Optional[str]:
    """ui_tabs 검색어 정규화. title/url 별칭 허용, 빈 문자열은 없음으로."""
    value = args.get(canonical)
    if value is None:
        value = args.get(alias)
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > MAX_TAB_QUERY_LEN:
        raise FSError("%s 는 최대 %d자 문자열이어야 합니다."
                      % (canonical, MAX_TAB_QUERY_LEN), "UNKNOWN_COMMAND")
    value = value.strip()
    return value or None


def _click_at_args(args: dict) -> dict:
    """ui_click_at 인자 검증·정규화.

    x, y 필수 정수. relative_to 생략 시 창 지정이 있으면 "window"
    (스크린샷 픽셀), 없으면 "screen" (화면 절대 좌표).
    """
    x, y = args.get("x"), args.get("y")
    for name, value in (("x", x), ("y", y)):
        if isinstance(value, bool) or not isinstance(value, int) \
                or not -MAX_CLICK_COORD <= value <= MAX_CLICK_COORD:
            raise FSError("%s 는 -%d~%d 정수 좌표여야 합니다: %r"
                          % (name, MAX_CLICK_COORD, MAX_CLICK_COORD, value),
                          "UNKNOWN_COMMAND")
    relative_to = args.get("relative_to")
    if relative_to is None:
        relative_to = "window" if (args.get("window_title")
                                   or args.get("window_handle")) else "screen"
    relative_to = str(relative_to).strip().lower()
    if relative_to not in CLICK_AT_RELATIVE:
        raise FSError("relative_to 는 window 또는 screen 이어야 합니다: %s"
                      % relative_to, "UNKNOWN_COMMAND")
    if relative_to == "window" and (x < 0 or y < 0):
        raise FSError("window 기준 좌표(스크린샷 픽셀)는 0 이상이어야 "
                      "합니다: (%d, %d)" % (x, y), "UNKNOWN_COMMAND")
    button = str(args.get("button") or "left").strip().lower()
    if button not in CLICK_AT_BUTTONS:
        raise FSError("button 은 left 또는 right 여야 합니다: %s" % button,
                      "UNKNOWN_COMMAND")
    return {"x": x, "y": y, "window_title": args.get("window_title"),
            "window_handle": args.get("window_handle"),
            "relative_to": relative_to, "button": button}


def _scroll_at_args(args: dict) -> dict:
    """ui_scroll_at 인자 검증 — 좌표 규칙은 ui_click_at 과 같다."""
    base = _click_at_args(args)
    base.pop("button", None)
    direction = str(args.get("direction") or "down").strip().lower()
    if direction not in SCROLL_DIRECTIONS:
        raise FSError("direction 은 down/up/left/right 중 하나여야 합니다: %s"
                      % direction, "UNKNOWN_COMMAND")
    amount = args.get("amount", DEFAULT_SCROLL_AMOUNT)
    if isinstance(amount, bool) or not isinstance(amount, int) \
            or not 1 <= amount <= MAX_SCROLL_AMOUNT:
        raise FSError("amount 는 1~%d 정수여야 합니다." % MAX_SCROLL_AMOUNT,
                      "UNKNOWN_COMMAND")
    base.update({"direction": direction, "amount": amount})
    return base


def _target(args: dict) -> dict:
    return {"name": args.get("name"), "automation_id": args.get("automation_id"),
            "control_type": args.get("control_type"),
            "window_title": args.get("window_title"),
            "window_handle": args.get("window_handle"),
            "near_text": args.get("near_text"), "nth": args.get("nth")}


def approval_detail(command: str, args: dict) -> str:
    """승인 팝업에 보여줄 한 줄 상세. 본문 전체는 넣지 않는다."""
    args = args or {}
    if command == "write_file":
        content = str(args.get("content") or "")
        return "파일 %s: %s (%d자, 원본 .bak 백업)" % (
            "추가" if args.get("append") else "쓰기",
            args.get("path") or "?", len(content))
    if command == "run_program":
        argv = args.get("args") or []
        return "실행: %s %s" % (args.get("program") or "?",
                               " ".join(str(a) for a in argv)[:200])
    if command == "ui_click":
        return "클릭: %s (%s 창)" % (args.get("name") or args.get("automation_id") or "?",
                                     args.get("window_title") or "활성")
    if command == "ui_click_at":
        return "좌표 클릭: (%s, %s) %s 기준 (%s 창)" % (
            args.get("x"), args.get("y"),
            args.get("relative_to") or ("window" if args.get("window_title")
                                        or args.get("window_handle")
                                        else "screen"),
            args.get("window_title") or "활성")
    if command == "ui_scroll_at":
        return "좌표 휠 스크롤: (%s, %s) %s %s칸 (%s 창)" % (
            args.get("x"), args.get("y"),
            args.get("direction") or "down",
            args.get("amount") or DEFAULT_SCROLL_AMOUNT,
            args.get("window_title") or "활성")
    if command == "ui_file_dialog":
        action = str(args.get("action") or "open")
        if action == "inspect":
            return "파일 대화상자 상태 확인"
        if action == "cancel":
            return "파일 대화상자 취소"
        return "파일 선택: %s" % (args.get("path") or "?")
    if command == "ui_type":
        text = str(args.get("text") or "")
        return "입력: %s 에 %d자 (%s…)" % (
            args.get("name") or args.get("automation_id") or "?",
            len(text), text[:40].replace("\n", " "))
    if command == "ui_key":
        return "키: %s" % (args.get("key") or "?")
    if command == "ui_scroll":
        return "스크롤: %s %s칸 (%s 창)" % (
            args.get("direction") or "down",
            args.get("amount") or DEFAULT_SCROLL_AMOUNT,
            args.get("window_title") or "활성")
    if command == "screenshot":
        return "화면 캡처: %s 창" % (args.get("window_title") or "활성")
    if command == "ui_tabs":
        query = args.get("title_contains") or args.get("title")
        url = args.get("url_contains") or args.get("url")
        if query or url or args.get("index") is not None:
            return "탭 선택: %s (%s 창)" % (
                query or url or ("index %s" % args.get("index")),
                args.get("window_title") or "모든 창")
        return "브라우저 탭 목록 조회"
    return command
