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

import copy
import errno
import json
import os
import re
import shutil
import stat as stat_module
import subprocess
import sys
import threading
import time
import uuid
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
SNAPSHOT_DEFAULT_LIMIT = 150
SNAPSHOT_MAX_LIMIT = 500
SNAPSHOT_NAME_MAX = 300
SNAPSHOT_VALUE_MAX = 500


def _norm_ui_name(value: Any) -> str:
    """UI 요소 이름 비교용 정규화: 앞뒤 공백만 무시한다(v1.33)."""
    return str(value or "").strip()


def _ui_element_matches(name: Any, automation_id: Any, control_type: Any,
                        *, want_name=None, want_automation_id=None,
                        want_control_type=None) -> bool:
    if want_name is not None and _norm_ui_name(name) != _norm_ui_name(want_name):
        return False
    if want_automation_id is not None and str(automation_id or "") != str(want_automation_id):
        return False
    if want_control_type is not None and str(control_type or "") != str(want_control_type):
        return False
    return want_name is not None or want_automation_id is not None


def _candidate_summary(name: Any, automation_id: Any, control_type: Any,
                       center: Any = None) -> dict:
    out = {"name": _norm_ui_name(name)[:SNAPSHOT_NAME_MAX],
           "control_type": str(control_type or "")}
    if automation_id:
        out["automation_id"] = str(automation_id)
    if center:
        out["center"] = center
    return {k: v for k, v in out.items() if v not in ("", None)}


def _not_found_error(query: dict, window: Any = None,
                     window_handle: Any = None,
                     candidates: Optional[list] = None,
                     same_name_count: int = 0) -> FSError:
    cand = list(candidates or [])[:20]
    data = {"query": {k: v for k, v in query.items() if v not in (None, "")},
            "window": window, "window_handle": window_handle,
            "candidates": cand, "same_name_count": same_name_count,
            "hint": "검색칸처럼 레이어 안에 있는 요소는 먼저 여는 버튼을 "
                    "누른 뒤 ui_snapshot(offset/limit 또는 name_contains/"
                    "automation_id/control_type 필터)으로 다시 확인하세요."}
    return FSError(
        "UI 요소를 찾을 수 없습니다: %s (창=%s handle=%s, 보이는 후보 %d개). "
        "레이어를 먼저 열어야 하는 요소인지, 이름/automation_id가 맞는지 "
        "ui_snapshot으로 확인하세요."
        % (data["query"], window or "?", window_handle or "?", len(cand)),
        "UI_ELEMENT_NOT_FOUND", data)


def _ambiguous_error(query: dict, candidates: list,
                     window: Any = None, window_handle: Any = None) -> FSError:
    cand = list(candidates or [])[:20]
    data = {"query": {k: v for k, v in query.items() if v not in (None, "")},
            "window": window, "window_handle": window_handle,
            "candidate_count": len(candidates or []), "candidates": cand,
            "hint": "nth, near_text, automation_id, control_type 중 하나로 "
                    "대상을 좁히세요. 임의로 첫 번째를 고르지 않았습니다."}
    return FSError(
        "조건에 맞는 UI 요소가 %d개입니다. nth/near_text/automation_id/"
        "control_type으로 좁혀 주세요: %s"
        % (len(candidates or []), data["query"]),
        "UI_ELEMENT_AMBIGUOUS", data)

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
                      window_handle=None,
                      owner_window_handle=None) -> Optional[dict]:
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
    if owner_window_handle:
        owned = [w for w in cands
                 if int(w.get("owner_handle") or 0)
                 == int(owner_window_handle)]
        if owned:
            cands = owned
        elif any(w.get("owner_handle") for w in cands):
            # 소유자가 확인되는데 내 창이 아니면 남의 대화상자다.
            return None
        elif len(cands) > 1:
            return None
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
            "owner_window_handle": args.get("owner_window_handle"),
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


#: 이름만으로 실행할 때 찾을 알려진 설치 위치 (v1.30, 2026-12-16).
#: chrome.exe 는 PATH 에 없어서 이름만 주면 PROGRAM_NOT_FOUND 였다
#: (단톡방 #4221). 환경변수 기준 상대 경로라 테스트에서도 검증된다.
_KNOWN_PROGRAM_PATHS = {
    "chrome.exe": [
        ("ProgramFiles", "Google/Chrome/Application/chrome.exe"),
        ("ProgramFiles(x86)", "Google/Chrome/Application/chrome.exe"),
        ("LOCALAPPDATA", "Google/Chrome/Application/chrome.exe"),
    ],
    "msedge.exe": [
        ("ProgramFiles(x86)", "Microsoft/Edge/Application/msedge.exe"),
        ("ProgramFiles", "Microsoft/Edge/Application/msedge.exe"),
    ],
    "firefox.exe": [
        ("ProgramFiles", "Mozilla Firefox/firefox.exe"),
        ("ProgramFiles(x86)", "Mozilla Firefox/firefox.exe"),
        ("LOCALAPPDATA", "Mozilla Firefox/firefox.exe"),
    ],
    "brave.exe": [
        ("ProgramFiles", "BraveSoftware/Brave-Browser/Application/brave.exe"),
        ("LOCALAPPDATA", "BraveSoftware/Brave-Browser/Application/brave.exe"),
    ],
    "notepad.exe": [("SystemRoot", "System32/notepad.exe")],
    "explorer.exe": [("SystemRoot", "explorer.exe")],
}


def _exe_name(name: str) -> str:
    base = _norm_program(name)
    return base if base.endswith(".exe") else base + ".exe"


def _app_paths_lookup(name: str) -> Optional[str]:
    """윈도우 App Paths 레지스트리에서 설치 경로를 찾는다 (윈도우 전용)."""
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:
        return None
    exe = _exe_name(name)
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for prefix in ("SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\",
                       "SOFTWARE\\WOW6432Node\\Microsoft\\Windows\\"
                       "CurrentVersion\\App Paths\\"):
            try:
                with winreg.OpenKey(hive, prefix + exe) as key:
                    value, _kind = winreg.QueryValueEx(key, None)
            except OSError:
                continue
            path = str(value or "").strip().strip('"')
            if path and os.path.isfile(path):
                return path
    return None


def _known_program_path(name: str) -> Optional[str]:
    for env_name, rel in _KNOWN_PROGRAM_PATHS.get(_exe_name(name), []):
        base = os.environ.get(env_name)
        if not base:
            continue
        path = os.path.join(base, *rel.split("/"))
        if os.path.isfile(path):
            return path
    return None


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


#: 창 절반 배치 (v1.30, 2026-12-16 Owner 지시 — 모찌 왼쪽 yo /
#: 뭉치 오른쪽 2 프로필 유튜브 분석). Win+방향키를 못 보내서 전용 동사.
WINDOW_SNAP_SIDES = {"left", "right", "maximize"}


def _snap_rect(side: str, work_area) -> tuple:
    """작업 영역 (left, top, right, bottom) → 배치 사각형 (x, y, w, h)."""
    left, top, right, bottom = (int(v) for v in work_area)
    width, height = right - left, bottom - top
    if side == "left":
        return (left, top, width // 2, height)
    if side == "right":
        return (left + width // 2, top, width - width // 2, height)
    return (left, top, width, height)  # maximize = 작업 영역 전체


#: 창 이동/앞뒤 배열 (v1.31, 2026-12-16 Owner 단톡방 #4432:
#: 각자 창을 선택해 구분하고, 뒤에 있어도 컨트롤하고, 배열도 바꿀 수 있게)
WINDOW_ZORDERS = {"front", "back", "unchanged"}


def _resolve_window_title(windows: list, window_title) -> Optional[dict]:
    """제목으로 창 하나를 확정한다. 여럿이면 임의로 고르지 않고 거부.

    v1.31 핵심 수정: 두 크롬 창 제목이 둘 다 "YouTube..." 일 때 부분
    일치가 맨 앞 창을 잡아 다른 에이전트 창에서 명령이 실행되던 문제
    (Owner #4432 관찰). 정확 일치가 여럿이거나 부분 일치가 여럿이면
    후보 handle 목록과 함께 거부한다. 파일 대화상자 제목("열기" 등)은
    대화상자 클래스가 하나면 그걸 고른다 (기존 동작 유지).
    없으면 None.
    """
    needle = str(window_title or "").strip().lower()
    if not needle:
        return None
    visible = [w for w in windows if w.get("visible") is not False
               and w.get("handle")]
    exact = [w for w in visible
             if str(w.get("title") or "").strip().lower() == needle]
    hits = exact or [w for w in visible
                     if needle in str(w.get("title") or "").lower()]
    if not hits:
        return None
    if len(hits) == 1:
        return hits[0]
    if needle in FILE_DIALOG_TITLES:
        dialogs = [w for w in hits
                   if w.get("class_name") == FILE_DIALOG_CLASS]
        if len(dialogs) == 1:
            return dialogs[0]
    cand = ", ".join("%s(handle %s)" % (w.get("title"), w.get("handle"))
                     for w in hits[:10])
    raise FSError(
        "제목이 맞는 창이 %d개입니다. ui_windows 로 handle 을 확인해 "
        "window_handle 로 지정하거나 ui_window_select 로 내 창을 "
        "고정하세요: %s" % (len(hits), cand), "UI_ELEMENT_NOT_FOUND")


def _window_move_args(args: dict) -> dict:
    """ui_window_move 인자 검증·정규화."""
    out = {"window_title": args.get("window_title"),
           "window_handle": args.get("window_handle")}
    if not out["window_title"] and not out["window_handle"]:
        raise FSError("window_title 또는 window_handle 이 필요합니다 "
                      "(ui_windows 로 확인).", "UNKNOWN_COMMAND")
    for key, lo, hi in (("x", -32768, 32767), ("y", -32768, 32767),
                        ("width", 100, 16384), ("height", 100, 16384)):
        value = args.get(key)
        if value is None:
            out[key] = None
            continue
        if isinstance(value, bool) or not isinstance(value, int) \
                or not lo <= value <= hi:
            raise FSError("%s 는 %d~%d 정수여야 합니다: %r"
                          % (key, lo, hi, value), "UNKNOWN_COMMAND")
        out[key] = value
    zorder = str(args.get("zorder") or "unchanged").strip().lower()
    if zorder not in WINDOW_ZORDERS:
        raise FSError("zorder 는 front/back/unchanged 중 하나여야 "
                      "합니다: %s" % zorder, "UNKNOWN_COMMAND")
    out["zorder"] = zorder
    if all(out[k] is None for k in ("x", "y", "width", "height")) \
            and zorder == "unchanged":
        raise FSError("x/y/width/height/zorder 중 하나는 필요합니다.",
                      "UNKNOWN_COMMAND")
    return out


def _work_area() -> Optional[tuple]:
    """주 모니터 작업 영역 (윈도우 전용, 실패하면 None)."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        rect = wintypes.RECT()
        SPI_GETWORKAREA = 0x0030
        if ctypes.windll.user32.SystemParametersInfoW(
                SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
            return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        pass
    return None


def _chrome_user_data_dir() -> Optional[str]:
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        return None
    return os.path.join(base, "Google", "Chrome", "User Data")


def _chrome_profiles(user_data_dir: Optional[str] = None) -> list:
    """크롬 프로필 목록 [{directory, name, email}] — Local State 에서 읽는다.

    프로필 선택 화면을 클릭으로 헤매지 않고 이름(yo/2)·이메일로 바로
    열기 위한 것 (v1.30). 읽기 실패면 빈 목록.
    """
    user_data_dir = user_data_dir or _chrome_user_data_dir()
    if not user_data_dir:
        return []
    try:
        with open(os.path.join(user_data_dir, "Local State"),
                  encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return []
    cache = ((state.get("profile") or {}).get("info_cache") or {})
    profiles = []
    for directory, info in cache.items():
        if not isinstance(info, dict):
            continue
        profiles.append({
            "directory": directory,
            "name": str(info.get("name") or ""),
            "email": str(info.get("user_name") or ""),
        })
    return profiles


def _match_chrome_profile(profiles: list, query: str) -> dict:
    """프로필 이름/이메일/폴더명으로 하나를 확정한다. 애매하면 거부."""
    q = str(query or "").strip().lower()
    if not q:
        raise FSError("profile 이 필요합니다 (예: yo, 2, 이메일).",
                      "UNKNOWN_COMMAND")
    for key in ("directory", "name", "email"):
        exact = [p for p in profiles if p[key].strip().lower() == q]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            break
    partial = [p for p in profiles
               if q in p["name"].lower() or q in p["email"].lower()]
    if len(partial) == 1:
        return partial[0]
    names = ", ".join(p["name"] or p["directory"] for p in profiles) or "없음"
    raise FSError("크롬 프로필을 확정할 수 없습니다: %s (있는 프로필: %s)"
                  % (query, names), "UNKNOWN_COMMAND")


def _chrome_launch_args(profile: str, url: Optional[str] = None,
                        side: Optional[str] = None,
                        user_data_dir: Optional[str] = None,
                        work_area=None) -> tuple:
    """open_chrome 실행 인자 (argv, 프로필 정보) 를 만든다."""
    profiles = _chrome_profiles(user_data_dir)
    if not profiles:
        raise FSError("크롬 프로필 목록을 읽을 수 없습니다 "
                      "(Local State 없음). 크롬이 설치돼 있는지 확인하세요.",
                      "PROGRAM_NOT_FOUND")
    matched = _match_chrome_profile(profiles, profile)
    if url is not None:
        if not isinstance(url, str) or len(url) > MAX_ARG_LEN \
                or not url.lower().startswith(("http://", "https://")):
            raise FSError("url 은 http/https 주소여야 합니다: %r" % (url,),
                          "UNKNOWN_COMMAND")
    argv = ["--profile-directory=%s" % matched["directory"], "--new-window"]
    if side is not None:
        side = str(side).strip().lower()
        if side not in WINDOW_SNAP_SIDES:
            raise FSError("side 는 left/right/maximize 중 하나여야 합니다: %s"
                          % side, "UNKNOWN_COMMAND")
        area = work_area if work_area is not None else _work_area()
        if area:
            x, y, w, h = _snap_rect(side, area)
            argv += ["--window-position=%d,%d" % (x, y),
                     "--window-size=%d,%d" % (w, h)]
    if url:
        argv.append(url)
    return argv, matched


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
            # PATH → App Paths 레지스트리 → 알려진 설치 위치 순으로 찾는다.
            # chrome.exe 처럼 PATH 에 없는 프로그램도 이름만으로 실행되게
            # (v1.30, 단톡방 #4221 실패 원인).
            found = (self._which(program) or self._which(_exe_name(program))
                     or _app_paths_lookup(program)
                     or _known_program_path(program))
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

    def _matches(self, node, name=None, automation_id=None,
                 control_type=None) -> bool:
        return _ui_element_matches(
            node.get("name"), node.get("automation_id"),
            node.get("control_type"), want_name=name,
            want_automation_id=automation_id,
            want_control_type=control_type)

    def _find(self, node: dict, name=None, automation_id=None,
              control_type=None) -> Optional[dict]:
        if self._matches(node, name, automation_id, control_type):
            return node
        for child in node.get("children", []):
            hit = self._find(child, name, automation_id, control_type)
            if hit is not None:
                return hit
        return None

    def _all_nodes(self):
        out = []
        def walk(node):
            out.append(node)
            for c in node.get("children", []):
                walk(c)
        walk(self.tree)
        return out

    def _diagnostic_candidates(self):
        out, seen = [], set()
        for node in self._all_nodes():
            if node.get("control_type") not in ("Edit", "Button", "ComboBox"):
                continue
            cand = _candidate_summary(node.get("name"),
                                      node.get("automation_id"),
                                      node.get("control_type"),
                                      node.get("center"))
            key = json.dumps(cand, ensure_ascii=False, sort_keys=True)
            if key not in seen:
                seen.add(key); out.append(cand)
            if len(out) >= 20:
                break
        return out

    def _find_near(self, name, automation_id, control_type, near_text, nth,
                   window_title=None, window_handle=None):
        hits=[]
        def walk(node, ancestors):
            if self._matches(node, name, automation_id, control_type):
                hits.append((node, ancestors))
            for c in node.get("children",[]):
                walk(c, ancestors+[node])
        walk(self.tree, [])
        query = {"name": name, "automation_id": automation_id,
                 "control_type": control_type, "near_text": near_text,
                 "nth": nth}
        win_name = window_title or self.tree.get("name")
        win_handle = window_handle or 1001
        if near_text:
            def score(hit):
                _node, ancestors = hit
                # 가까운 조상(부모 그룹) 이름이 near_text를 포함하면 최우선.
                for depth, anc in enumerate(reversed(ancestors)):
                    if near_text in str(anc.get("name") or ""):
                        return depth
                    sib = [str(c.get("name") or "")
                           for c in anc.get("children", [])]
                    if any(near_text in t for t in sib):
                        return 10 + depth
                return 10**9
            scored = sorted(((score(h), h) for h in hits),
                            key=lambda item: item[0])
            if scored and scored[0][0] < 10**9:
                if nth is None:
                    best = scored[0][0]
                    tied = [h for sc, h in scored if sc == best]
                    if len(tied) > 1:
                        raise _ambiguous_error(
                            query,
                            [_candidate_summary(
                                n.get("name"), n.get("automation_id"),
                                n.get("control_type"), n.get("center"))
                             for n, _a in tied], win_name, win_handle)
                    return tied[0][0]
                hits = [h for _sc, h in scored]
            else:
                hits = []
        if not hits:
            same = sum(1 for n in self._all_nodes()
                       if name is not None
                       and _norm_ui_name(n.get("name")) == _norm_ui_name(name))
            raise _not_found_error(query, win_name, win_handle,
                                   self._diagnostic_candidates(), same)
        if nth is None and len(hits) > 1:
            raise _ambiguous_error(
                query,
                [_candidate_summary(n.get("name"), n.get("automation_id"),
                                    n.get("control_type"), n.get("center"))
                 for n, _a in hits], win_name, win_handle)
        idx=nth or 0
        if idx >= len(hits):
            raise _not_found_error(query, win_name, win_handle,
                                   self._diagnostic_candidates(), len(hits))
        return hits[idx][0]

    windows_data = None  # 테스트에서 열린 창 목록 주입용

    def windows(self) -> list:
        if self.windows_data is not None:
            return list(self.windows_data)
        return [{"title": self.tree.get("name"), "handle": 1001,
                 "class_name": "FakeWindow", "process_id": 4242,
                 "process_name": "fake.exe", "active": True}]

    def tree_snapshot(self, window_title=None, window_handle=None,
                      max_nodes=MAX_TREE_NODES, include_rect=False) -> dict:
        # include_rect 는 실제 백엔드와 인터페이스를 맞추기 위한 인자.
        # 가짜 트리 노드에 rect/center 가 있으면 그대로 실려 나간다.
        return {"window": self.tree.get("name"), "tree": self.tree,
                "window_handle": window_handle or 1001}

    def read(self, name=None, automation_id=None, control_type=None,
             window_title=None, window_handle=None, near_text=None, nth=None) -> dict:
        node = self._find_near(name, automation_id, control_type, near_text, nth,
                               window_title, window_handle)
        return {"name": node.get("name"), "control_type": node.get("control_type"),
                "automation_id": node.get("automation_id"),
                "value": node.get("value", "")}

    def click(self, name=None, automation_id=None, control_type=None,
              window_title=None, window_handle=None, near_text=None, nth=None) -> dict:
        node = self._find_near(name, automation_id, control_type, near_text, nth,
                               window_title, window_handle)
        if node.get("invoke_supported") is False:
            raise FSError(
                "클릭 실패 — 요소(%s)는 찾았지만 Invoke/Expand/Selection "
                "패턴을 지원하지 않습니다. 화면 잠금으로 단정하지 않습니다. "
                "ui_snapshot 좌표로 ui_click_at을 쓰거나 다른 요소를 고르세요."
                % _norm_ui_name(node.get("name")),
                "UI_CLICK_NO_PATTERN",
                {"element": _candidate_summary(
                    node.get("name"), node.get("automation_id"),
                    node.get("control_type"), node.get("center") or [120, 80]),
                 "window": window_title or self.tree.get("name"),
                 "window_handle": window_handle or 1001,
                 "recommended": "ui_click_at"})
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
                "window_handle": window_handle or 1001,
                "occluded_by_other_window": False,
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
                "window_handle": window_handle or 1001,
                "occluded_by_other_window": False,
                "sent": True, "verified": False}

    # 가짜 작업 영역 (ui_window_snap 테스트용)
    work_area = (0, 0, 1920, 1040)

    def snap_window(self, side, window_title=None, window_handle=None) -> dict:
        x, y, w, h = _snap_rect(side, self.work_area)
        self.actions.append(("snap_window", side, window_title, window_handle))
        return {"side": side, "window": window_title or self.tree.get("name"),
                "window_handle": window_handle or 1001,
                "rect": [x, y, x + w, y + h], "verified": True}

    def move_window(self, window_title=None, window_handle=None, x=None,
                    y=None, width=None, height=None,
                    zorder="unchanged") -> dict:
        self.actions.append(("move_window", window_title, window_handle,
                             x, y, width, height, zorder))
        rect = [x or 0, y or 0, (x or 0) + (width or 960),
                (y or 0) + (height or 1040)]
        return {"window": window_title or self.tree.get("name"),
                "window_handle": window_handle or 1001, "rect": rect,
                "zorder": zorder, "verified": True}

    def type_text(self, text, name=None, automation_id=None, control_type=None,
                  window_title=None, window_handle=None, append=False, near_text=None, nth=None) -> dict:
        node = self._find_near(name, automation_id, control_type, near_text, nth,
                               window_title, window_handle)
        if node.get("value_supported") is False:
            raise FSError(
                "입력 실패 — 요소(%s)는 찾았지만 ValuePattern 값 설정을 "
                "지원하지 않습니다. 화면 잠금으로 단정하지 않습니다."
                % _norm_ui_name(node.get("name")), "UI_TYPE_NO_PATTERN",
                {"element": _candidate_summary(
                    node.get("name"), node.get("automation_id"),
                    node.get("control_type"), node.get("center") or [120, 80]),
                 "window": window_title or self.tree.get("name"),
                 "window_handle": window_handle or 1001})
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
            node = self._find_near(name, automation_id, control_type,
                                   near_text, nth, window_title, window_handle)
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
                    submit=True, owner_window_handle=None) -> dict:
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
                rect = wintypes.RECT()
                has_rect = bool(user32.GetWindowRect(
                    hwnd, ctypes.byref(rect)))
                out.append({
                    "title": buf.value,
                    "handle": int(hwnd),
                    "class_name": cls.value,
                    "process_id": int(pid.value) or None,
                    "visible": bool(user32.IsWindowVisible(hwnd)),
                    "owner_handle": int(owner) if owner else None,
                    "is_dialog": cls.value == FILE_DIALOG_CLASS,
                    # EnumWindows 순서 = z-order (0 이 맨 앞). 각자 자기
                    # 창이 앞인지 뒤인지 구분할 수 있게 (v1.31).
                    "z_index": len(out),
                    "rect": [rect.left, rect.top, rect.right, rect.bottom]
                            if has_rect else None,
                    "foreground": int(hwnd) == int(
                        user32.GetForegroundWindow() or 0),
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
            # Win32 열거로 먼저 확정한다 (v1.31): 제목이 맞는 창이
            # 여럿이면 맨 앞 창을 임의로 잡지 않고 거부한다 — 두 크롬
            # 창 제목이 둘 다 YouTube 일 때 다른 에이전트 창에서
            # 명령이 실행되던 원인 (Owner #4432).
            hit = _resolve_window_title(self._win32_windows(),
                                        window_title)
            if hit is not None:
                return self._desktop.window(handle=int(hit["handle"]))
            win = self._desktop.window(
                title_re=".*%s.*" % _escape_re(window_title))
            if win.exists(timeout=5):
                return win
            raise FSError("창을 찾을 수 없습니다: %s" % window_title,
                          "UI_ELEMENT_NOT_FOUND")
        raise FSError(
            "대상 창이 지정되지 않았습니다. 활성 창으로는 보내지 않습니다. "
            "ui_windows 후 ui_window_select로 내 창을 소유하세요.",
            "UI_WINDOW_NOT_CLAIMED")

    def snap_window(self, side, window_title=None, window_handle=None) -> dict:
        """창을 모니터 작업 영역 왼쪽/오른쪽 절반(또는 전체)으로 맞춘다.

        Win+방향키를 보낼 수 없어서 만든 전용 동사 (v1.30). 창을 맨
        앞으로 가져오지 않고(SWP_NOACTIVATE) 실제 커서도 안 움직인다.
        제목 부분 일치가 여럿이면 임의로 고르지 않고 거부한다 — 왼쪽/오른쪽
        두 크롬 창 제목이 둘 다 YouTube 일 수 있어서 handle 지정을 권장.
        """
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        hwnd = None
        title = window_title
        if window_handle:
            hwnd = int(window_handle)
            if not user32.IsWindow(hwnd):
                raise FSError("창을 찾을 수 없습니다: %s" % window_handle,
                              "UI_ELEMENT_NOT_FOUND")
        elif window_title:
            hit = _resolve_window_title(self._win32_windows(),
                                        window_title)
            if hit is None:
                raise FSError("창을 찾을 수 없습니다: %s" % window_title,
                              "UI_ELEMENT_NOT_FOUND")
            hwnd = int(hit["handle"])
            title = hit.get("title")
        else:
            raise FSError("window_title 또는 window_handle 이 필요합니다.",
                          "UNKNOWN_COMMAND")

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD),
                        ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT),
                        ("dwFlags", wintypes.DWORD)]

        MONITOR_DEFAULTTONEAREST = 2
        monitor = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if monitor and user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            work = (info.rcWork.left, info.rcWork.top,
                    info.rcWork.right, info.rcWork.bottom)
        else:
            work = _work_area()
            if not work:
                raise FSError("모니터 작업 영역을 읽을 수 없습니다.",
                              "UI_UNAVAILABLE")
        x, y, w, h = _snap_rect(side, work)
        SW_RESTORE = 9
        if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        SWP_NOZORDER, SWP_NOACTIVATE = 0x0004, 0x0010
        if not user32.SetWindowPos(hwnd, None, x, y, w, h,
                                   SWP_NOZORDER | SWP_NOACTIVATE):
            raise FSError("창 배치를 바꿀 수 없습니다 (handle %s)." % hwnd,
                          "UI_CLICK_FAILED")
        rect = wintypes.RECT()
        verified = False
        actual = None
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            actual = [rect.left, rect.top, rect.right, rect.bottom]
            verified = all(abs(a - b) <= 2 for a, b in
                           zip(actual, [x, y, x + w, y + h]))
        return {"side": side, "window": title, "window_handle": hwnd,
                "rect": actual or [x, y, x + w, y + h],
                "verified": verified}

    def move_window(self, window_title=None, window_handle=None, x=None,
                    y=None, width=None, height=None,
                    zorder="unchanged") -> dict:
        """창 위치·크기·앞뒤 순서 변경 (v1.31, Owner #4432).

        포커스를 가져오지 않는다(SWP_NOACTIVATE). zorder=front 는
        활성화 없이 맨 앞으로, back 은 맨 뒤로 보낸다 — 뒤 창을
        컨트롤하다가 필요할 때만 배열을 바꾸는 용도.
        """
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        title = window_title
        if window_handle:
            hwnd = int(window_handle)
            if not user32.IsWindow(hwnd):
                raise FSError("창을 찾을 수 없습니다: %s" % window_handle,
                              "UI_ELEMENT_NOT_FOUND")
        elif window_title:
            hit = _resolve_window_title(self._win32_windows(),
                                        window_title)
            if hit is None:
                raise FSError("창을 찾을 수 없습니다: %s" % window_title,
                              "UI_ELEMENT_NOT_FOUND")
            hwnd = int(hit["handle"])
            title = hit.get("title")
        else:
            raise FSError("window_title 또는 window_handle 이 필요합니다.",
                          "UNKNOWN_COMMAND")
        SWP_NOSIZE, SWP_NOMOVE = 0x0001, 0x0002
        SWP_NOZORDER, SWP_NOACTIVATE = 0x0004, 0x0010
        flags = SWP_NOACTIVATE
        if x is None or y is None:
            flags |= SWP_NOMOVE
        if width is None or height is None:
            flags |= SWP_NOSIZE
        insert_after = None
        if zorder == "front":
            insert_after = 0   # HWND_TOP
        elif zorder == "back":
            insert_after = 1   # HWND_BOTTOM
        else:
            flags |= SWP_NOZORDER
        if (flags & (SWP_NOMOVE | SWP_NOSIZE)) != (SWP_NOMOVE | SWP_NOSIZE):
            SW_RESTORE = 9
            if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND,
                                        ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int,
                                        wintypes.UINT]
        if not user32.SetWindowPos(hwnd, insert_after, x or 0, y or 0,
                                   width or 0, height or 0, flags):
            raise FSError("창 배열을 바꿀 수 없습니다 (handle %s)." % hwnd,
                          "UI_CLICK_FAILED")
        rect = wintypes.RECT()
        actual = None
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            actual = [rect.left, rect.top, rect.right, rect.bottom]
        return {"window": title, "window_handle": hwnd, "rect": actual,
                "zorder": zorder, "verified": actual is not None}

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
            win32 = {w.get("handle"): w for w in self._win32_windows()}
            for w in out:
                extra = win32.get(w.get("handle")) or {}
                w["rect"] = extra.get("rect")
                w["z_index"] = extra.get("z_index")
                w["foreground"] = bool(extra.get("foreground"))
                w["owner_handle"] = extra.get("owner_handle")
            seen = {w.get("handle") for w in out}
            for w in win32.values():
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
                    "active": bool(w.get("foreground")),
                    "is_dialog": bool(w.get("is_dialog")),
                    "rect": w.get("rect"),
                    "z_index": w.get("z_index"),
                    "foreground": bool(w.get("foreground")),
                    "owner_handle": w.get("owner_handle"),
                })
        except Exception:
            pass
        out.sort(key=lambda w: (w.get("z_index") is None,
                                w.get("z_index") or 0))
        for w in out:
            w.setdefault("is_dialog",
                         w.get("class_name") == FILE_DIALOG_CLASS)
        return out

    def _element_summary(self, elem) -> dict:
        return _candidate_summary(
            _safe(elem.window_text),
            _safe(lambda: elem.element_info.automation_id),
            _safe(lambda: elem.element_info.control_type),
            _center(elem))

    def _diagnostic_candidates(self, win) -> list:
        out, seen = [], set()
        try:
            elems = []
            for ctype in ("Edit", "Button", "ComboBox"):
                try:
                    elems.extend(win.descendants(control_type=ctype))
                except Exception:
                    pass
        except Exception:
            elems = []
        for elem in elems:
            cand = self._element_summary(elem)
            if not cand.get("name") and not cand.get("automation_id"):
                continue
            key = json.dumps(cand, ensure_ascii=False, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            out.append(cand)
            if len(out) >= 20:
                break
        return out

    def _find(self, window_title, name, automation_id, control_type,
              window_handle=None, near_text=None, nth=None):
        win = self._window(window_title, window_handle)
        if name is None and automation_id is None:
            raise FSError("name 또는 automation_id 가 필요합니다.",
                          "UNKNOWN_COMMAND")
        query = {"name": name, "automation_id": automation_id,
                 "control_type": control_type, "near_text": near_text,
                 "nth": nth}
        win_name = _safe(win.window_text)
        win_handle = getattr(win.element_info, "handle", None) or window_handle

        def collect():
            # automation_id/control_type으로 먼저 좁히고, 이름은 앞뒤
            # 공백을 무시해 수동 비교한다(v1.33: `개요 ` 탭).
            try:
                if automation_id:
                    pool = win.descendants(auto_id=automation_id)
                elif control_type:
                    pool = win.descendants(control_type=control_type)
                else:
                    pool = win.descendants()
            except Exception:
                try:
                    pool = win.descendants()
                except Exception:
                    pool = []
            return [e for e in pool if _ui_element_matches(
                _safe(e.window_text),
                _safe(lambda e=e: e.element_info.automation_id),
                _safe(lambda e=e: e.element_info.control_type),
                want_name=name, want_automation_id=automation_id,
                want_control_type=control_type)]

        # 화면 로딩을 잠깐 기다린다. 기존 child_window.exists(5초)와 같은
        # 상한이되, 찾으면 즉시 반환한다.
        import time as _t
        deadline = _t.time() + 5
        hits = collect()
        while not hits and _t.time() < deadline:
            _t.sleep(0.25)
            hits = collect()
        if not hits:
            same = 0
            if name is not None:
                try:
                    same = sum(
                        1 for e in win.descendants()
                        if _norm_ui_name(_safe(e.window_text))
                        == _norm_ui_name(name))
                except Exception:
                    same = 0
            raise _not_found_error(query, win_name, win_handle,
                                   self._diagnostic_candidates(win), same)
        if near_text:
            anchors = []
            try:
                anchors = [e for e in win.descendants()
                           if near_text in _safe(e.window_text)]
            except Exception:
                anchors = []
            def score(elem):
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
            scored = sorted(((score(e), e) for e in hits),
                            key=lambda item: item[0])
            if scored[0][0] >= 2 + 10**9:
                raise _not_found_error(
                    query, win_name, win_handle,
                    self._diagnostic_candidates(win), len(hits))
            if nth is None:
                best = scored[0][0]
                tied = [e for sc, e in scored if sc == best]
                if len(tied) > 1:
                    raise _ambiguous_error(
                        query, [self._element_summary(e) for e in tied],
                        win_name, win_handle)
                return tied[0]
            hits = [e for _sc, e in scored]
        if nth is None and len(hits) > 1:
            raise _ambiguous_error(
                query, [self._element_summary(e) for e in hits],
                win_name, win_handle)
        idx = nth or 0
        if idx >= len(hits):
            raise _not_found_error(query, win_name, win_handle,
                                   self._diagnostic_candidates(win),
                                   len(hits))
        return hits[idx]

    def tree_snapshot(self, window_title=None, window_handle=None,
                      max_nodes=MAX_TREE_NODES, include_rect=False) -> dict:
        win = self._window(window_title, window_handle)
        count = [0]

        def walk(elem, depth=0):
            count[0] += 1
            node = {"name": _safe(elem.window_text),
                    "control_type": _safe(lambda: elem.element_info.control_type),
                    "automation_id": _safe(lambda: elem.element_info.automation_id),
                    "children": []}
            if node["control_type"] in ("Edit", "ComboBox"):
                try:
                    value = elem.get_value()
                except Exception:
                    value = None
                if value:
                    node["value"] = str(value)[:SNAPSHOT_VALUE_MAX]
            if include_rect:
                # ui_snapshot ref 의 좌표 폴백용. rect 를 못 읽는 요소는
                # rect 없이 나가고, 클릭은 이름/automation_id 로만 된다.
                try:
                    rect = elem.rectangle()
                    node["rect"] = [int(rect.left), int(rect.top),
                                    int(rect.right), int(rect.bottom)]
                    node["center"] = [(node["rect"][0] + node["rect"][2]) // 2,
                                      (node["rect"][1] + node["rect"][3]) // 2]
                except Exception:
                    pass
            if depth < 25 and count[0] < max_nodes:
                for child in elem.children():
                    if count[0] >= max_nodes:
                        break
                    node["children"].append(walk(child, depth + 1))
            return node

        return {"window": _safe(win.window_text), "tree": walk(win),
                "window_handle": getattr(win.element_info, "handle", None),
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
                    "클릭 실패 — 요소(%s)는 찾았지만 Invoke/Expand/"
                    "Selection 패턴을 지원하지 않습니다. 화면 잠금으로 "
                    "단정하지 않습니다. ui_snapshot 좌표로 ui_click_at을 "
                    "쓰거나 다른 요소를 고르세요. (%s)"
                    % (_norm_ui_name(_safe(elem.window_text)),
                       "; ".join(errors)),
                    "UI_CLICK_NO_PATTERN",
                    {"element": self._element_summary(elem),
                     "window": window_title,
                     "window_handle": window_handle,
                     "pattern_errors": errors,
                     "recommended": "ui_click_at"})
        return {"clicked": _safe(elem.window_text), "method": method,
                "center": _center(elem)}

    def _point_target(self, x, y, window_title, window_handle, relative_to):
        """좌표가 가리키는 대상 창의 자식 HWND 를 찾는다 (클릭/휠 공용).

        창 범위 밖 좌표는 거부한다. 다른 창에 가려진 지점도 대상 창
        자식 HWND 에 직접 보내며 occluded 로 표시한다 (v1.31).
        반환: (win, target_hwnd, screen_point, client_point, user32, occluded)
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

        # v1.31: 다른 창에 가려져 있어도 대상 창 자식 HWND 에 직접
        # 메시지를 보낸다 (Owner #4432: 뒤에 있어도 컨트롤).
        # WindowFromPoint 는 가린 창을 주므로, 대상 루트 안에서
        # ChildWindowFromPointEx 로 재귀 탐색한다.
        user32.WindowFromPoint.restype = wintypes.HWND
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        user32.GetAncestor.restype = wintypes.HWND
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.ChildWindowFromPointEx.restype = wintypes.HWND
        user32.ChildWindowFromPointEx.argtypes = [
            wintypes.HWND, wintypes.POINT, wintypes.UINT]
        GA_ROOT = 2
        visible = user32.WindowFromPoint(
            wintypes.POINT(screen[0], screen[1]))
        occluded = bool(visible) and user32.GetAncestor(
            visible, GA_ROOT) != user32.GetAncestor(hwnd, GA_ROOT)
        CWP_SKIPINVISIBLE, CWP_SKIPTRANSPARENT = 0x0001, 0x0004
        target = hwnd
        for _ in range(32):
            pt = wintypes.POINT(screen[0], screen[1])
            if not user32.ScreenToClient(target, ctypes.byref(pt)):
                break
            child = user32.ChildWindowFromPointEx(
                target, pt, CWP_SKIPINVISIBLE | CWP_SKIPTRANSPARENT)
            if not child or int(child) == int(target):
                break
            target = child

        # 화면 좌표 → 대상 자식 창의 클라이언트 좌표
        pt = wintypes.POINT(screen[0], screen[1])
        if not user32.ScreenToClient(target, ctypes.byref(pt)):
            raise FSError("클라이언트 좌표 변환에 실패했습니다.",
                          "UI_CLICK_FAILED")
        return win, target, screen, pt, user32, occluded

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
        win, target, screen, pt, user32, occluded = self._point_target(
            x, y, window_title, window_handle, relative_to)
        lparam = _pack_lparam(pt.x, pt.y)
        import time as _t
        for msg, wparam in _click_messages(button):
            if not user32.PostMessageW(target, msg, wparam, lparam):
                raise FSError(
                    "클릭 메시지 전송 실패(0x%04X)." % msg, "UI_CLICK_FAILED")
            if msg in (WM_LBUTTONDOWN, WM_RBUTTONDOWN):
                _t.sleep(0.05)  # down/up 사이 간격 (앱이 클릭으로 인식하게)
        return {"clicked_at": [x, y], "center": screen, "button": button,
                "relative_to": relative_to, "method": "post_message_click",
                "window": _safe(win.window_text),
                "window_handle": window_handle,
                "occluded_by_other_window": occluded,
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
        win, target, screen, pt, user32, occluded = self._point_target(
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
                    "휠 메시지 전송 실패(0x%04X)." % msg, "UI_SCROLL_FAILED")
            _t.sleep(0.03)
        return {"scrolled_at": [x, y], "center": screen,
                "direction": direction, "amount": amount,
                "relative_to": relative_to, "method": "post_message_wheel",
                "window": _safe(win.window_text),
                "window_handle": window_handle,
                "occluded_by_other_window": occluded,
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
        raise FSError("대화상자 버튼 클릭 메시지를 보내지 못했습니다.", "UI_CLICK_FAILED")

    def file_dialog(self, path=None, action="open", window_title=None,
                    window_handle=None, timeout_seconds=5,
                    submit=True, owner_window_handle=None) -> dict:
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
            dlg = _pick_file_dialog(
                self._win32_windows(), window_title=window_title,
                window_handle=window_handle,
                owner_window_handle=owner_window_handle)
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
                    "입력 실패 — 요소(%s)는 찾았지만 ValuePattern 값 "
                    "설정을 지원하지 않습니다. 화면 잠금으로 단정하지 "
                    "않습니다. (%s)"
                    % (_norm_ui_name(_safe(elem.window_text)),
                       "; ".join(errors)),
                    "UI_TYPE_NO_PATTERN",
                    {"element": self._element_summary(elem),
                     "window": window_title,
                     "window_handle": window_handle,
                     "pattern_errors": errors})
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
            raise FSError("키 전송 실패(PostMessage).",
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
            "스크롤 실패 — 이 창/요소가 ScrollPattern/휠 메시지를 "
            "지원하지 않습니다. 화면 잠금으로 단정하지 않습니다. (%s)"
            % "; ".join(errors),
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
                    "탭 선택 실패 — 이 탭이 SelectionItem/Invoke 패턴을 "
                    "지원하지 않습니다. 화면 잠금으로 단정하지 않습니다. (%s)"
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


# ---------------------------------------------------------------------------
# v1.32 — ui_snapshot ref + ui_macro
# ---------------------------------------------------------------------------
#
# 결정(2026-12-17): 매크로는 단계 최대 30개, 전체 120초, 단계별
# 타임아웃, 실패 시 즉시 중단하고 단계/원인 반환, 전송·게시·삭제·결제
# 확정 동작은 매크로 안에서 거부(단일 동사로 따로 승인), 마지막 단계는
# verify 필수, execution_id 중복 방지(로컬 7일), 캡처는 실패 시에만
# 옵션. 스냅샷 ref 는 90초 지나면 stale 로 거부하되, 같은 요소를 유일하게
# 재해결할 수 있으면 그 요소로 이어서 실행한다(v1.33).
#
# 브라우저 확장 브리지는 이번 버전에 넣지 않는다. 다음 단계로, 읽기
# 전용(DOM 스냅샷/읽기)부터 여는 것으로 README/API_SPEC 에 명시했다.

MACRO_MAX_STEPS = 30
MACRO_MAX_TOTAL_SECONDS = 120
MACRO_DEFAULT_STEP_TIMEOUT = 15
MACRO_EXECUTION_TTL_SECONDS = 7 * 24 * 3600  # execution_id 로컬 보관 7일
SNAPSHOT_REF_TTL_SECONDS = 90

#: 매크로 단계로 재사용할 수 있는 기존 ui_* 동사 (+ verify).
#: screenshot 은 capture_on_failure 옵션으로만, run_program/open_chrome/
#: write_file 은 매크로 밖 단일 동사로만, ui_macro 중첩은 금지.
MACRO_STEP_VERBS = {
    "ui_windows", "ui_tree", "ui_snapshot", "ui_read", "ui_click",
    "ui_click_ref", "ui_click_at", "ui_scroll_at", "ui_file_dialog",
    "ui_type", "ui_type_ref", "ui_key", "ui_scroll", "ui_tabs",
    "ui_window_snap", "ui_window_select", "ui_window_release",
    "ui_window_move",
}

_EXECUTION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

# 확정 동작 가드레일: 이름에 이 말이 들어가면 매크로 클릭을 거부한다.
# 보수적이다("삭제된 항목" 폴더 클릭도 막힌다) — 그런 클릭은 매크로
# 밖 단일 ui_click 으로 하면 된다. 이름만으로 확정 동작인지 알 수
# 없는 경우(좌표 클릭, automation_id 만 있는 클릭)는 label 선언을
# 요구해 같은 검사를 태운다. 그래도 이름이 거짓이면 못 잡는
# 가드레일이지 증명은 아니다.
_FINAL_KOREAN = ("전송", "보내기", "게시", "발행", "삭제", "지우기",
                 "결제", "송금", "이체", "구매확정", "주문확정", "업로드")
_FINAL_ENGLISH_RE = re.compile(
    r"\b(send|publish|delete|remove|submit|checkout|pay\s+now|"
    r"place\s+order|confirm\s+(payment|order|purchase)|post)\b",
    re.IGNORECASE)
_FINAL_ID_TOKENS = {"send", "publish", "delete", "remove", "submit",
                    "checkout", "pay", "payment", "post"}
_FINAL_INTENTS = {"send", "publish", "post", "delete", "remove", "pay",
                  "payment", "checkout", "submit", "전송", "게시",
                  "삭제", "결제"}


class MacroFailure(FSError):
    """매크로 실패. data 에 단계별 결과·실패 단계·원인·캡처 경로를 담아
    hub_client 가 failed 결과의 data 로 그대로 실어 보낸다."""

    def __init__(self, message: str, code: Optional[str] = None,
                 data: Optional[dict] = None):
        super().__init__(message, code)
        self.data = data or {}


def _final_text_reason(text: Any, *, automation_id: bool = False) -> Optional[str]:
    raw = str(text or "").strip()
    if not raw:
        return None
    compact = re.sub(r"\s+", "", raw)
    for word in _FINAL_KOREAN:
        if word in compact:
            return "'%s' 확정 동작으로 보이는 대상(%s)" % (word, raw[:60])
    if _FINAL_ENGLISH_RE.search(raw):
        return "전송·게시·삭제·결제 확정 동작으로 보이는 대상(%s)" % raw[:60]
    if automation_id:
        tokens = {t.lower() for t in re.findall(
            r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+", raw)}
        hit = tokens & _FINAL_ID_TOKENS
        if hit:
            return "automation_id(%s)가 확정 동작으로 보입니다" % raw[:60]
    return None


def _step_final_reason(command: str, args: dict, step: dict) -> Optional[str]:
    """단계가 확정 동작이면 거부 사유, 아니면 None."""
    for src in (step, args):
        if src.get("final") is True or src.get("final_action") is True \
                or src.get("is_final") is True:
            return "final 로 표시된 확정 동작"
        intent = str(src.get("intent") or src.get("action_kind")
                     or "").strip().lower()
        if intent in _FINAL_INTENTS:
            return "intent=%s 확정 동작" % intent
    if command == "ui_key":
        key = str(args.get("key") or "").strip().lower()
        key = KEY_ALIASES.get(key, key)
        if key == "enter":
            # 채팅 전송·폼 제출이 될 수 있어 매크로 안에서는 막는다.
            # Enter 가 필요하면 매크로 뒤 단일 ui_key 로 따로 보낸다.
            return "ui_key enter 는 전송·제출이 될 수 있는 확정 동작"
        return None
    if command == "ui_click":
        reason = _final_text_reason(args.get("name"))
        if reason:
            return reason
        reason = _final_text_reason(args.get("automation_id"),
                                    automation_id=True)
        if reason:
            return reason
        label = step.get("label") or args.get("label") \
            or args.get("target_label")
        return _final_text_reason(label)
    if command == "ui_click_at":
        label = step.get("label") or args.get("label") \
            or args.get("target_label") or args.get("target")
        return _final_text_reason(label)
    if command == "ui_click_ref":
        # 실제 요소 이름은 실행 시점에 스냅샷에서 확인한다.
        label = step.get("label") or args.get("label") \
            or args.get("target_label")
        return _final_text_reason(label)
    return None


_VERIFY_CONDITIONS = ("text_contains", "contains", "not_contains",
                      "absent_text", "equals", "text_equals", "ref",
                      "name", "automation_id")


def _normalize_macro_args(args: dict) -> dict:
    """ui_macro 인자 검증·정규화. 여기서 거부되면 execution_id 는
    소모되지 않는다(아직 아무 동작도 안 했으므로 고쳐서 재사용 가능)."""
    if not isinstance(args, dict):
        raise FSError("ui_macro args 가 필요합니다.", "UNKNOWN_COMMAND")
    execution_id = args.get("execution_id")
    if not isinstance(execution_id, str) \
            or not _EXECUTION_ID_RE.match(execution_id.strip()):
        raise FSError(
            "execution_id 가 필요합니다(영문/숫자/._:-, 최대 128자). "
            "매크로마다 새 값을 주고, 같은 값 재전송은 중복으로 "
            "거부됩니다(로컬 7일 보관).", "UNKNOWN_COMMAND")
    execution_id = execution_id.strip()
    total = args.get("timeout_seconds", MACRO_MAX_TOTAL_SECONDS)
    if isinstance(total, bool) or not isinstance(total, (int, float)) \
            or not 0 < total <= MACRO_MAX_TOTAL_SECONDS:
        raise FSError("timeout_seconds(전체)는 0 초과 %d 이하 숫자여야 "
                      "합니다." % MACRO_MAX_TOTAL_SECONDS, "UNKNOWN_COMMAND")
    capture = args.get("capture_on_failure", False)
    if not isinstance(capture, bool):
        raise FSError("capture_on_failure 는 true/false 여야 합니다.",
                      "UNKNOWN_COMMAND")
    raw_steps = args.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise FSError("steps 배열이 필요합니다(최대 %d단계, 마지막은 "
                      "verify)." % MACRO_MAX_STEPS, "UNKNOWN_COMMAND")
    if len(raw_steps) > MACRO_MAX_STEPS:
        raise FSError("steps 는 최대 %d단계입니다(받은 단계 %d개). "
                      "나눠서 보내세요."
                      % (MACRO_MAX_STEPS, len(raw_steps)), "UNKNOWN_COMMAND")
    if len(raw_steps) < 2:
        raise FSError("steps 는 동작 단계 + 마지막 verify 로 최소 "
                      "2단계여야 합니다.", "UNKNOWN_COMMAND")
    steps = []
    for i, raw in enumerate(raw_steps):
        where = "%d번째 단계" % (i + 1)
        if not isinstance(raw, dict):
            raise FSError("%s가 객체가 아닙니다." % where, "UNKNOWN_COMMAND")
        command = raw.get("command") or raw.get("verb")
        if command is None and isinstance(raw.get("verify"), dict):
            command = "verify"
            step_args = dict(raw["verify"])
        elif isinstance(raw.get("args"), dict):
            step_args = copy.deepcopy(raw["args"])
        elif raw.get("args") is not None:
            raise FSError("%s args 는 객체여야 합니다." % where,
                          "UNKNOWN_COMMAND")
        else:
            # {"command":"ui_click","name":"..."} 평면 형태도 받는다.
            step_args = {k: copy.deepcopy(v) for k, v in raw.items()
                         if k not in ("command", "verb", "timeout_seconds",
                                      "label", "final", "final_action",
                                      "is_final", "intent", "action_kind")}
        command = str(command or "").strip()
        if command == "ui_macro":
            raise FSError("%s: ui_macro 중첩은 안 됩니다." % where,
                          "UNKNOWN_COMMAND")
        if command != "verify" and command not in MACRO_STEP_VERBS:
            raise FSError(
                "%s: 매크로 단계로 쓸 수 없는 동사입니다: %s. 단계는 "
                "기존 ui_* 동사와 verify 만 됩니다(screenshot 은 "
                "capture_on_failure 로, run_program/write_file 은 "
                "단일 동사로)." % (where, command or "(없음)"),
                "UNKNOWN_COMMAND")
        timeout = raw.get("timeout_seconds")
        if timeout is None and command == "verify":
            timeout = step_args.pop("timeout_seconds", None)
        if timeout is None:
            timeout = MACRO_DEFAULT_STEP_TIMEOUT
        if isinstance(timeout, bool) \
                or not isinstance(timeout, (int, float)) \
                or not 0 < timeout <= MACRO_MAX_TOTAL_SECONDS:
            raise FSError("%s timeout_seconds 는 0 초과 %d 이하 숫자여야 "
                          "합니다." % (where, MACRO_MAX_TOTAL_SECONDS),
                          "UNKNOWN_COMMAND")
        if command == "verify" and not any(
                step_args.get(k) not in (None, "")
                for k in _VERIFY_CONDITIONS):
            raise FSError(
                "%s verify 조건이 없습니다. text_contains / "
                "not_contains / equals / name·automation_id / ref 중 "
                "하나 이상 주세요." % where, "UNKNOWN_COMMAND")
        if command == "ui_click_at" and not (
                raw.get("label") or step_args.get("label")
                or step_args.get("target_label")
                or step_args.get("target")):
            raise FSError(
                "%s ui_click_at 은 label(무엇을 누르는지)이 필요합니다. "
                "좌표만으로는 전송·게시·삭제·결제 확정 동작인지 "
                "검사할 수 없습니다." % where, "UNKNOWN_COMMAND")
        if command == "ui_click" and not step_args.get("name") \
                and not step_args.get("automation_id") and not (
                raw.get("label") or step_args.get("label")
                or step_args.get("target_label")):
            raise FSError(
                "%s ui_click 은 name, automation_id 또는 label 이 "
                "필요합니다." % where, "UNKNOWN_COMMAND")
        reason = _step_final_reason(command, step_args, raw)
        if reason:
            raise FSError(
                "%s 거부: %s. 전송·게시·삭제·결제 확정 동작은 매크로 "
                "안에 넣지 말고, 매크로가 끝난 뒤 단일 동사로 따로 "
                "승인받아 실행하세요." % (where, reason),
                "UI_MACRO_FINAL_ACTION_DENIED")
        steps.append({"command": command, "args": step_args,
                      "timeout_seconds": float(timeout),
                      "label": raw.get("label") or step_args.get("label")
                      or step_args.get("target_label")})
    if steps[-1]["command"] != "verify":
        raise FSError(
            "마지막 단계는 verify 여야 합니다(지금 마지막: %s). "
            "동작이 실제로 반영됐는지 확인하는 verify 를 끝에 "
            "붙이세요." % steps[-1]["command"], "UNKNOWN_COMMAND")
    window_handle = args.get("window_handle")
    if window_handle is not None and (isinstance(window_handle, bool)
                                      or not isinstance(window_handle, int)):
        raise FSError("window_handle 은 정수여야 합니다.", "UNKNOWN_COMMAND")
    expected_handle = args.get("expected_window_handle")
    if expected_handle is not None and (
            isinstance(expected_handle, bool)
            or not isinstance(expected_handle, int)):
        raise FSError("expected_window_handle 은 정수여야 합니다.",
                      "UNKNOWN_COMMAND")
    return {"execution_id": execution_id, "steps": steps,
            "timeout_seconds": float(total),
            "capture_on_failure": capture,
            "window_title": args.get("window_title"),
            "window_handle": window_handle,
            "expected_window_title": args.get("expected_window_title"),
            "expected_window_handle": expected_handle}


def _parse_ref(value: Any) -> int:
    """ref 번호 정규화: 12 / "12" / "e12" / "ref-12" 모두 받는다."""
    if isinstance(value, bool):
        raise FSError("ref 는 번호여야 합니다: %r" % (value,),
                      "UNKNOWN_COMMAND")
    if isinstance(value, int):
        ref = value
    elif isinstance(value, str):
        match = re.fullmatch(r"(?:e|ref-?)?(\d+)", value.strip().lower())
        if not match:
            raise FSError("ref 는 번호여야 합니다: %r" % (value,),
                          "UNKNOWN_COMMAND")
        ref = int(match.group(1))
    else:
        raise FSError("ref 는 번호여야 합니다: %r" % (value,),
                      "UNKNOWN_COMMAND")
    if ref < 1:
        raise FSError("ref 는 1 이상이어야 합니다: %r" % (value,),
                      "UNKNOWN_COMMAND")
    return ref


def _summarize_step_data(data: Any) -> Any:
    """단계 결과를 매크로 결과에 실을 크기로 줄인다(트리 전체 방지)."""
    if not isinstance(data, dict):
        return data
    try:
        size = len(json.dumps(data, ensure_ascii=False, default=str))
    except Exception:
        size = 0
    if size <= 8000:
        return data
    keep = {}
    for key in ("window", "window_handle", "snapshot_id", "ref_count",
                "nodes", "truncated", "count", "clicked", "typed_into",
                "selected", "bound_window", "verified", "checks"):
        if key in data:
            keep[key] = data[key]
    keep["truncated_data"] = True
    keep["note"] = "단계 결과가 커서 요약만 실었습니다(%d자)." % size
    return keep


def _strip_screenshot_path(data: Any) -> Any:
    """중복 응답/보관본에서 옛 캡처 경로를 뺀다(다시 업로드 방지)."""
    if isinstance(data, dict):
        return {k: _strip_screenshot_path(v) for k, v in data.items()
                if k != "screenshot_path"}
    if isinstance(data, list):
        return [_strip_screenshot_path(v) for v in data]
    return data


class MacroExecutionStore:
    """execution_id 중복 방지 저장소 (로컬 7일).

    path 를 주면 SQLite 에 남겨 프로그램 재시작 뒤에도 같은
    execution_id 가 다시 실행되지 않는다. 실행 전에 claim 으로
    자리를 잡으므로 실행 도중 죽어도 재실행되지 않는다.
    """

    def __init__(self, path: Optional[str] = None,
                 ttl_seconds: int = MACRO_EXECUTION_TTL_SECONDS):
        self.path = path
        self.ttl_seconds = ttl_seconds
        self.storage_error: Optional[str] = None
        self._lock = threading.Lock()
        self._memory: dict = {}
        self._db = None
        if path:
            self._connect()

    def _connect(self) -> None:
        import sqlite3
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)) or ".",
                        exist_ok=True)
            self._db = sqlite3.connect(self.path, check_same_thread=False,
                                       timeout=10)
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute(
                """CREATE TABLE IF NOT EXISTS macro_executions (
                       execution_id TEXT PRIMARY KEY,
                       sender TEXT,
                       created_at REAL NOT NULL,
                       status TEXT,
                       result TEXT
                   )""")
            self._db.commit()
        except Exception as exc:  # 디스크가 막혀도 메모리로 계속 동작
            self._db = None
            self.storage_error = str(exc)

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self.ttl_seconds
        for key in [k for k, v in self._memory.items()
                    if v["created_at"] < cutoff]:
            del self._memory[key]
        if self._db is not None:
            try:
                self._db.execute(
                    "DELETE FROM macro_executions WHERE created_at < ?",
                    (cutoff,))
                self._db.commit()
            except Exception as exc:
                self.storage_error = str(exc)

    def claim(self, execution_id: str, sender: Optional[str],
              now: float) -> Optional[dict]:
        """자리 잡기. 이미 있으면 기존 기록을, 새로 잡으면 None."""
        with self._lock:
            self._prune_locked(now)
            existing = self._memory.get(execution_id)
            if existing is None and self._db is not None:
                try:
                    row = self._db.execute(
                        "SELECT sender, created_at, status, result FROM "
                        "macro_executions WHERE execution_id=?",
                        (execution_id,)).fetchone()
                except Exception as exc:
                    self.storage_error = str(exc)
                    row = None
                if row:
                    existing = {
                        "execution_id": execution_id, "sender": row[0],
                        "created_at": float(row[1]), "status": row[2],
                        "result": json.loads(row[3]) if row[3] else None}
                    self._memory[execution_id] = existing
            if existing is not None:
                return copy.deepcopy(existing)
            record = {"execution_id": execution_id, "sender": sender,
                      "created_at": now, "status": "running",
                      "result": None}
            self._memory[execution_id] = record
            if self._db is not None:
                try:
                    self._db.execute(
                        "INSERT INTO macro_executions "
                        "(execution_id, sender, created_at, status, result) "
                        "VALUES (?,?,?,?,?)",
                        (execution_id, sender, now, "running", None))
                    self._db.commit()
                except Exception as exc:
                    self.storage_error = str(exc)
            return None

    def finish(self, execution_id: str, status: str, result: dict) -> None:
        stored = _strip_screenshot_path(copy.deepcopy(result))
        with self._lock:
            record = self._memory.get(execution_id)
            if record is not None:
                record["status"] = status
                record["result"] = stored
            if self._db is not None:
                try:
                    self._db.execute(
                        "UPDATE macro_executions SET status=?, result=? "
                        "WHERE execution_id=?",
                        (status, json.dumps(stored, ensure_ascii=False,
                                            default=str), execution_id))
                    self._db.commit()
                except Exception as exc:
                    self.storage_error = str(exc)


class ActionExecutor:
    """v1 동사 디스패치. 승인 등급 검사는 validator/processor 몫."""

    VERBS = {"run_program", "open_chrome", "ui_windows", "ui_tree",
             "ui_read", "ui_click", "ui_click_at", "ui_scroll_at",
             "ui_file_dialog", "ui_type", "ui_key", "ui_scroll", "ui_tabs",
             "ui_window_snap", "ui_window_select", "ui_window_release",
             "ui_window_move", "screenshot", "write_file",
             # v1.32
             "ui_snapshot", "ui_click_ref", "ui_type_ref", "ui_macro",
             # v1.34 브라우저 확장 브리지
             "browser_status", "browser_tabs", "browser_snapshot",
             "browser_read", "browser_wait_for", "browser_release_tab",
             "browser_navigate", "browser_new_tab", "browser_select_tab",
             "browser_close_tab", "browser_click", "browser_type",
             "browser_scroll"}

    #: 창 지정을 생략하면 보낸 사람의 고정 창(ui_window_select)을 쓰는 동사.
    #: ui_file_dialog 는 대화상자가 별도 창이라 제외한다.
    #: ui_click_ref/ui_type_ref 는 스냅샷이 찍힌 창을 쓰고, ui_macro 는
    #: 단계마다 이 규칙을 다시 적용한다.
    BOUND_WINDOW_VERBS = {"ui_tree", "ui_snapshot", "ui_read", "ui_click",
                          "ui_click_at", "ui_scroll_at", "ui_type",
                          "ui_key", "ui_scroll", "ui_tabs",
                          "ui_window_snap", "ui_window_move", "screenshot"}

    def __init__(self, runner: Optional[ProgramRunner] = None,
                 backend: Any = None, audit: Optional[Callable[[dict], None]] = None,
                 writer: Optional[FileWriter] = None, virtual_mouse: Any = None,
                 *, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 macro_store: Optional[MacroExecutionStore] = None,
                 macro_store_path: Optional[str] = None,
                 browser_bridge: Any = None):
        self.runner = runner or ProgramRunner()
        self.writer = writer or FileWriter()  # 기본 꺼짐(체크 전 거부)
        self._backend = backend  # None 이면 첫 UI 동사에서 lazy 생성
        self.audit = audit or (lambda _e: None)
        self.clock = clock
        self.sleep = sleep
        self.macro_store = macro_store or MacroExecutionStore(
            macro_store_path)
        from virtual_mouse import VirtualMouse, WindowLocks
        self.virtual_mouse = virtual_mouse or VirtualMouse()
        self._window_locks = WindowLocks()
        # 에이전트별 배타 소유 창 (v1.36): sender -> {handle,title,...}
        # 창 지정을 생략한 명령이 활성 창(다른 에이전트 창)으로 가는
        # 일을 막는다. 프로그램 재시작하면 초기화된다.
        self._bound_windows: dict = {}
        self._bound_lock = threading.Lock()
        # ui_snapshot ref (v1.32): snapshot_id -> {sender, created_at,
        # expires_at, window, window_handle, refs{번호: locator}}.
        # 메모리에만 있고 90초 지나면 stale(유일 재해결 시 예외). 발신자별로 최신 스냅샷을
        # 기억해 snapshot_id 없이 ref 번호만으로 쓸 수 있게 한다.
        self._snapshots: dict = {}
        self._latest_snapshot: dict = {}
        self._snapshot_lock = threading.Lock()
        # v1.34 브라우저 확장 브리지. None 이면 browser_* 는
        # BROWSER_NOT_CONNECTED 로 거부하고 ui_* 경로는 그대로 동작한다.
        self.browser_bridge = browser_bridge

    @staticmethod
    def _sender_key(sender) -> str:
        return str(sender or "").strip().lstrip("@").lower() or "unknown"

    def bound_window(self, sender) -> Optional[dict]:
        with self._bound_lock:
            hit = self._bound_windows.get(self._sender_key(sender))
            return dict(hit) if hit else None

    def _claim_window(self, sender, handle, title=None) -> dict:
        """창을 한 에이전트만 소유하게 한다(v1.36).

        같은 창을 다른 에이전트가 이미 소유했으면 실행 전에 거부한다.
        에이전트가 새 창을 소유하면 이전 창 소유는 자동으로 풀린다.
        """
        key = self._sender_key(sender) or "unknown"
        handle = int(handle)
        with self._bound_lock:
            for owner, bound in self._bound_windows.items():
                if owner != key and int(bound.get("handle") or 0) == handle:
                    raise FSError(
                        "창(handle %s, %s)은 %s가 소유해 사용 중입니다. "
                        "같은 창을 동시에 조작하지 않습니다. ui_windows로 "
                        "다른 창을 고르거나 소유자가 ui_window_release한 뒤 "
                        "ui_window_select하세요."
                        % (handle, title or bound.get("title") or "?", owner),
                        "UI_WINDOW_OWNED",
                        {"window_handle": handle, "window_title": title,
                         "owner": owner, "sender": key})
            bound = {"handle": handle, "title": title, "owner": key,
                     "claimed_at": self.clock(),
                     "last_used_at": self.clock()}
            self._bound_windows[key] = bound
            return dict(bound)

    def _window_owner(self, handle):
        with self._bound_lock:
            for owner, bound in self._bound_windows.items():
                if int(bound.get("handle") or 0) == int(handle):
                    return owner
        return None

    @property
    def backend(self):
        if self._backend is None:
            self._backend = PywinautoBackend()
        return self._backend

    def _check_expected_window(self, args: dict, actual_handle=None,
                               actual_title=None) -> None:
        """expected_window_*와 실제 대상 창이 다르면 실행 전 거부(v1.33)."""
        expected_handle = args.get("expected_window_handle")
        expected_title = args.get("expected_window_title")
        if expected_handle is not None:
            if isinstance(expected_handle, bool) \
                    or not isinstance(expected_handle, int):
                raise FSError("expected_window_handle 은 정수여야 합니다.",
                              "UNKNOWN_COMMAND")
            if actual_handle is None or int(actual_handle) != expected_handle:
                raise FSError(
                    "기대한 창(handle %s)과 실제 대상 창(handle %s, %s)이 "
                    "달라 실행하지 않았습니다. ui_windows로 확인하고 "
                    "ui_window_select로 내 창을 고정하세요."
                    % (expected_handle, actual_handle, actual_title or "?"),
                    "UI_WINDOW_MISMATCH",
                    {"expected_window_handle": expected_handle,
                     "actual_window_handle": actual_handle,
                     "actual_window_title": actual_title})
        if expected_title is not None:
            if not isinstance(expected_title, str) \
                    or not expected_title.strip():
                raise FSError("expected_window_title 은 비어 있지 않은 "
                              "문자열이어야 합니다.", "UNKNOWN_COMMAND")
            if _norm_ui_name(actual_title).casefold() \
                    != _norm_ui_name(expected_title).casefold():
                raise FSError(
                    "기대한 창 제목(%s)과 실제 대상 창 제목(%s, handle %s)이 "
                    "달라 실행하지 않았습니다. ui_windows로 확인하세요."
                    % (expected_title, actual_title or "?", actual_handle),
                    "UI_WINDOW_MISMATCH",
                    {"expected_window_title": expected_title,
                     "actual_window_handle": actual_handle,
                     "actual_window_title": actual_title})

    def _actual_window_for_args(self, args: dict, sender, bound):
        """expected 검사에 쓸 실제 창(handle,title)을 정한다."""
        if args.get("window_handle"):
            handle = int(args["window_handle"])
            title = args.get("window_title")
            if not title:
                try:
                    hit = next((w for w in self.backend.windows()
                                if int(w.get("handle") or 0) == handle), None)
                    title = hit.get("title") if hit else None
                except Exception:
                    title = None
            return handle, title
        if args.get("window_title"):
            try:
                hit = _resolve_window_title(self.backend.windows(),
                                            args["window_title"])
            except FSError:
                raise
            except Exception:
                hit = None
            if hit:
                return int(hit["handle"]), hit.get("title")
            return None, args.get("window_title")
        if bound:
            return bound.get("handle"), bound.get("title")
        # v1.36: 활성/포그라운드 창 폴백 금지. 그 창은 Owner가 쓰는
        # 창일 수 있고, 에이전트 가상 입력이 실제 작업과 섞인다.
        return None, None

    def execute(self, command: str, args: dict,
                sender: Optional[str] = None,
                _in_macro: bool = False) -> dict:
        args = dict(args or {})
        # 매크로/ref 는 단계·대상 동사를 execute 로 다시 부르므로
        # 창 락을 잡은 채 들어가지 않는다(락이 재진입 불가).
        if command == "ui_macro":
            if _in_macro:
                raise FSError("ui_macro 중첩은 안 됩니다.",
                              "UNKNOWN_COMMAND")
            return self._execute_macro(args, sender)
        if command in ("ui_click_ref", "ui_type_ref"):
            return self._execute_ref(command, args, sender,
                                     in_macro=_in_macro)
        if command.startswith("browser_"):
            # 웹페이지 내부 작업은 확장 브리지로 (v1.34). 연결이 없으면
            # 추정 클릭 없이 오류로 중단한다 — 폴백 판단은 에이전트 몫.
            if self.browser_bridge is None:
                raise FSError(
                    "브라우저 브리지가 꺼져 있습니다. ui_* 로 폴백하거나 "
                    "중단·보고하세요.", "BROWSER_NOT_CONNECTED")
            return self.browser_bridge.execute(command, args, sender)
        bound = None
        if command in self.BOUND_WINDOW_VERBS:
            if not args.get("window_handle") and not args.get("window_title"):
                bound = self.bound_window(sender)
                if bound:
                    args["window_handle"] = bound["handle"]
            actual_handle, actual_title = self._actual_window_for_args(
                args, sender, bound)
            if args.get("expected_window_handle") is not None \
                    or args.get("expected_window_title") is not None:
                self._check_expected_window(
                    args, actual_handle=actual_handle,
                    actual_title=actual_title)
            if actual_handle is None:
                raise FSError(
                    "대상 창이 고정되지 않았습니다. 활성 창으로는 보내지 "
                    "않습니다. ui_windows로 내 창 handle을 확인해 "
                    "ui_window_select로 먼저 소유하세요.",
                    "UI_WINDOW_NOT_CLAIMED", {"sender": self._sender_key(sender)})
            # 명시 handle/제목으로 온 명령도 소유를 확정한다. 다른
            # 에이전트 소유 창이면 여기서 거부돼 단계가 섞이지 않는다.
            bound = self._claim_window(sender, actual_handle, actual_title)
            args["window_handle"] = int(actual_handle)
            if actual_title:
                args.setdefault("window_title", actual_title)
        if command == "ui_file_dialog":
            # 파일 대화상자는 소유 창의 자식이어야 한다. 소유 창이 없으면
            # Owner/다른 에이전트 대화상자를 건드릴 수 있어 거부한다.
            bound = self.bound_window(sender)
            if not bound:
                raise FSError(
                    "파일 대화상자는 먼저 내 창을 ui_window_select로 "
                    "소유한 뒤 사용하세요.", "UI_WINDOW_NOT_CLAIMED",
                    {"sender": self._sender_key(sender)})
            args.setdefault("owner_window_handle", bound["handle"])
        if command in ("ui_tree", "ui_snapshot", "ui_read", "ui_click", "ui_click_at", "ui_scroll_at", "ui_file_dialog", "ui_type", "ui_key", "ui_scroll", "ui_tabs", "ui_window_snap", "ui_window_select", "ui_window_move", "screenshot"):
            lock_key = (args.get("window_handle")
                        if command != "ui_file_dialog"
                        else "file-dialog:%s" % bound["handle"])
            lock = self._window_locks.lock_for(lock_key)
            with lock:
                data = self._execute(command, args, sender)
        else:
            data = self._execute(command, args, sender)
        if bound and isinstance(data, dict):
            data["bound_window"] = bound
        return data

    # -- v1.32 ui_snapshot / ref --------------------------------------
    def _execute_snapshot(self, args: dict,
                          sender: Optional[str] = None) -> dict:
        """요소마다 ref 번호를 붙이되 응답은 축소·구간 조회한다(v1.33).

        기본 응답에는 전체 tree를 넣지 않는다(허브 20,000자 잘림 방지).
        elements는 offset/limit 구간만 반환하고, name_contains/
        automation_id/control_type 필터로 깊은 요소에 바로 닿을 수 있다.
        ref 번호 자체는 전체 트리 기준이라 구간을 바꿔도 같은 요소를
        가리킨다. include_tree=true면 빈 필드를 뺀 축소 tree를 함께 준다.
        """
        max_nodes = args.get("max_nodes") or MAX_TREE_NODES
        if isinstance(max_nodes, bool) or not isinstance(max_nodes, int) \
                or max_nodes < 1:
            raise FSError("max_nodes 는 1 이상 정수여야 합니다.",
                          "UNKNOWN_COMMAND")
        offset = args.get("offset", 0)
        limit = args.get("limit", SNAPSHOT_DEFAULT_LIMIT)
        if isinstance(offset, bool) or not isinstance(offset, int) \
                or offset < 0:
            raise FSError("offset 은 0 이상 정수여야 합니다.",
                          "UNKNOWN_COMMAND")
        if isinstance(limit, bool) or not isinstance(limit, int) \
                or not 1 <= limit <= SNAPSHOT_MAX_LIMIT:
            raise FSError("limit 은 1~%d 정수여야 합니다."
                          % SNAPSHOT_MAX_LIMIT, "UNKNOWN_COMMAND")
        include_tree = args.get("include_tree", False)
        if not isinstance(include_tree, bool):
            raise FSError("include_tree 는 true/false 여야 합니다.",
                          "UNKNOWN_COMMAND")
        name_contains = args.get("name_contains")
        filter_id = args.get("automation_id")
        filter_type = args.get("control_type")
        for key, value in (("name_contains", name_contains),
                           ("automation_id", filter_id),
                           ("control_type", filter_type)):
            if value is not None and not isinstance(value, str):
                raise FSError("%s 는 문자열이어야 합니다." % key,
                              "UNKNOWN_COMMAND")
        raw = self.backend.tree_snapshot(
            window_title=args.get("window_title"),
            window_handle=args.get("window_handle"),
            max_nodes=min(max_nodes, MAX_TREE_NODES), include_rect=True)
        tree = copy.deepcopy(raw.get("tree") or {})
        refs: dict = {}
        all_elements = []
        occurrence: dict = {}
        counter = [0]

        def compact_node(node, ref):
            out = {"ref": ref}
            name = _norm_ui_name(node.get("name"))
            if name:
                out["name"] = name[:SNAPSHOT_NAME_MAX]
            if node.get("control_type"):
                out["control_type"] = node.get("control_type")
            if node.get("automation_id"):
                out["automation_id"] = node.get("automation_id")
            if node.get("center"):
                out["center"] = node.get("center")
            if node.get("value"):
                out["value"] = str(node.get("value"))[:SNAPSHOT_VALUE_MAX]
            return out

        def walk(node):
            if not isinstance(node, dict):
                return None
            counter[0] += 1
            ref = counter[0]
            name = node.get("name") or ""
            automation_id = node.get("automation_id") or ""
            control_type = node.get("control_type") or ""
            key = (_norm_ui_name(name), automation_id, control_type)
            nth = occurrence.get(key, 0)
            occurrence[key] = nth + 1
            center = node.get("center")
            if not center and isinstance(node.get("rect"), (list, tuple)) \
                    and len(node["rect"]) == 4:
                rect = node["rect"]
                center = [(int(rect[0]) + int(rect[2])) // 2,
                          (int(rect[1]) + int(rect[3])) // 2]
            locator = {"name": name, "automation_id": automation_id,
                       "control_type": control_type, "nth": nth,
                       "center": center, "rect": node.get("rect")}
            refs[ref] = locator
            compact = compact_node(dict(node, center=center), ref)
            if name or automation_id or center:
                # elements에는 children을 넣지 않는다(응답 폭증 방지).
                all_elements.append(dict(compact))
            children = []
            for child in node.get("children") or []:
                child_compact = walk(child)
                if child_compact is not None:
                    children.append(child_compact)
            if children:
                compact["children"] = children
            return compact

        compact_tree = walk(tree) if tree else None
        filtered = all_elements
        if name_contains:
            needle = _norm_ui_name(name_contains).casefold()
            filtered = [e for e in filtered
                        if needle in str(e.get("name") or "").casefold()]
        if filter_id:
            filtered = [e for e in filtered
                        if e.get("automation_id") == filter_id]
        if filter_type:
            filtered = [e for e in filtered
                        if e.get("control_type") == filter_type]
        page = filtered[offset:offset + limit]
        has_more = offset + len(page) < len(filtered)
        now = self.clock()
        snapshot_id = uuid.uuid4().hex[:16]
        window_handle = raw.get("window_handle") or args.get("window_handle")
        record = {"snapshot_id": snapshot_id,
                  "sender": self._sender_key(sender),
                  "created_at": now,
                  "expires_at": now + SNAPSHOT_REF_TTL_SECONDS,
                  "window": raw.get("window"),
                  "window_title": args.get("window_title"),
                  "window_handle": window_handle,
                  "refs": refs}
        with self._snapshot_lock:
            for key in [k for k, v in self._snapshots.items()
                        if now - v["created_at"] > 600]:
                del self._snapshots[key]
            self._snapshots[snapshot_id] = record
            self._latest_snapshot[record["sender"]] = snapshot_id
        data = {"snapshot_id": snapshot_id,
                "window": raw.get("window"),
                "window_handle": window_handle,
                "elements": page,
                "ref_count": counter[0],
                "nodes": raw.get("nodes", counter[0]),
                "total_elements": len(filtered),
                "all_elements": len(all_elements),
                "returned": len(page),
                "offset": offset, "limit": limit,
                "next_offset": offset + len(page) if has_more else None,
                "has_more": has_more,
                "tree_truncated": bool(raw.get("truncated")),
                "elements_truncated": has_more,
                "truncated": bool(raw.get("truncated")) or has_more,
                "created_at": now,
                "expires_at": record["expires_at"],
                "ref_ttl_seconds": SNAPSHOT_REF_TTL_SECONDS,
                "note": "ref 번호는 %d초 유효합니다. elements는 %d~%d/"
                        "%d개 구간입니다%s. 더 보려면 offset=%s 또는 "
                        "name_contains/automation_id/control_type 필터를 "
                        "쓰세요. 클릭은 ui_click_ref {ref}, 입력은 "
                        "ui_type_ref {ref, text}."
                        % (SNAPSHOT_REF_TTL_SECONDS,
                           offset + 1 if page else 0,
                           offset + len(page), len(filtered),
                           " (필터 적용)" if (name_contains or filter_id
                                               or filter_type) else "",
                           offset + len(page) if has_more else "-")}
        if include_tree:
            data["tree"] = compact_tree
        return data

    def _reresolve_locator(self, record: dict, locator: dict):
        """만료된 ref를 같은 창에서 유일하게 다시 찾으면 새 locator 반환."""
        name = locator.get("name") or None
        automation_id = locator.get("automation_id") or None
        control_type = locator.get("control_type") or None
        if not name and not automation_id:
            return None
        try:
            raw = self.backend.tree_snapshot(
                window_title=record.get("window_title"),
                window_handle=record.get("window_handle"),
                max_nodes=MAX_TREE_NODES, include_rect=True)
        except Exception:
            return None
        matches = []
        occurrence = {}
        def walk(node):
            if not isinstance(node, dict):
                return
            key = (_norm_ui_name(node.get("name")),
                   node.get("automation_id") or "",
                   node.get("control_type") or "")
            nth = occurrence.get(key, 0)
            occurrence[key] = nth + 1
            if _ui_element_matches(
                    node.get("name"), node.get("automation_id"),
                    node.get("control_type"), want_name=name,
                    want_automation_id=automation_id,
                    want_control_type=control_type):
                center = node.get("center")
                if not center and isinstance(node.get("rect"),
                                              (list, tuple)) \
                        and len(node["rect"]) == 4:
                    rect = node["rect"]
                    center = [(int(rect[0]) + int(rect[2])) // 2,
                              (int(rect[1]) + int(rect[3])) // 2]
                matches.append({"name": node.get("name") or "",
                                "automation_id":
                                    node.get("automation_id") or "",
                                "control_type":
                                    node.get("control_type") or "",
                                "nth": nth, "center": center,
                                "rect": node.get("rect")})
            for child in node.get("children") or []:
                walk(child)
        walk(raw.get("tree") or {})
        wanted_nth = locator.get("nth", 0)
        exact = [m for m in matches if m["nth"] == wanted_nth]
        if len(matches) == 1:
            return matches[0]
        if len(exact) == 1 and len(matches) > 1:
            # 같은 이름/ID/종류가 여럿이면 nth 위치가 같아도 화면이
            # 바뀐 뒤 다른 요소일 수 있어 재해결하지 않는다.
            return None
        return None

    def _resolve_ref(self, args: dict, sender: Optional[str]):
        """(record, ref, locator, age) 또는 stale/not-found 예외."""
        ref = _parse_ref(args.get("ref"))
        sender_key = self._sender_key(sender)
        snapshot_id = args.get("snapshot_id")
        with self._snapshot_lock:
            if snapshot_id:
                record = self._snapshots.get(str(snapshot_id))
            else:
                latest = self._latest_snapshot.get(sender_key)
                record = self._snapshots.get(latest) if latest else None
            record = copy.deepcopy(record) if record else None
        if record is None or record["sender"] != sender_key:
            raise FSError(
                "스냅샷을 찾을 수 없습니다. ui_snapshot 을 먼저 찍고 "
                "그 ref 를 %d초 안에 쓰세요." % SNAPSHOT_REF_TTL_SECONDS,
                "UI_REF_NOT_FOUND")
        now = self.clock()
        locator = record["refs"].get(ref)
        if now > record["expires_at"]:
            fresh = self._reresolve_locator(record, locator) \
                if locator else None
            if fresh is not None:
                fresh = dict(fresh, re_resolved=True)
                return record, ref, fresh, now - record["created_at"]
            raise FSError(
                "ref %d 가 만료됐고(스냅샷 %s, %d초 지남) 같은 요소를 "
                "유일하게 다시 찾지 못했습니다. 옛 번호로 누르지 "
                "않습니다. ui_snapshot 을 다시 찍으세요."
                % (ref, record["snapshot_id"],
                   int(now - record["created_at"])),
                "UI_REF_STALE",
                {"ref": ref, "snapshot_id": record["snapshot_id"],
                 "window": record.get("window"),
                 "window_handle": record.get("window_handle"),
                 "element": {k: locator.get(k) for k in
                             ("name", "automation_id", "control_type")}
                 if locator else None,
                 "hint": "ui_snapshot을 다시 찍어 새 ref를 쓰세요."})
        if locator is None:
            raise FSError(
                "ref %d 가 이 스냅샷에 없습니다(ref 1~%d). "
                "ui_snapshot 결과의 번호를 확인하세요."
                % (ref, len(record["refs"])), "UI_REF_NOT_FOUND")
        return record, ref, locator, now - record["created_at"]

    def _execute_ref(self, command: str, args: dict,
                     sender: Optional[str] = None,
                     in_macro: bool = False) -> dict:
        record, ref, locator, age = self._resolve_ref(args, sender)
        self._check_expected_window(
            args, actual_handle=record.get("window_handle"),
            actual_title=record.get("window"))
        element = {"name": locator.get("name"),
                   "control_type": locator.get("control_type"),
                   "automation_id": locator.get("automation_id")}
        if in_macro and command == "ui_click_ref":
            reason = _final_text_reason(locator.get("name")) \
                or _final_text_reason(locator.get("automation_id"),
                                      automation_id=True)
            if reason:
                raise FSError(
                    "매크로 안 ref %d 클릭 거부: %s. 확정 동작은 매크로 "
                    "뒤 단일 동사로 따로 실행하세요." % (ref, reason),
                    "UI_MACRO_FINAL_ACTION_DENIED")
        target = {"name": locator.get("name") or None,
                  "automation_id": locator.get("automation_id") or None,
                  "control_type": locator.get("control_type") or None,
                  "window_title": record.get("window_title"),
                  "window_handle": record.get("window_handle"),
                  "nth": locator.get("nth", 0)}
        try:
            if command == "ui_type_ref":
                text = args.get("text")
                if not isinstance(text, str) or len(text) > MAX_TYPE_LEN:
                    raise FSError("text 가 없거나 너무 깁니다(최대 %d자)."
                                  % MAX_TYPE_LEN, "UNKNOWN_COMMAND")
                if not target["name"] and not target["automation_id"]:
                    raise FSError(
                        "ref %d 요소는 이름/automation_id 가 없어 입력 "
                        "대상으로 지정할 수 없습니다. ui_snapshot 으로 "
                        "입력칸 ref 를 다시 확인하세요." % ref,
                        "UI_TYPE_FAILED")
                data = self.execute(
                    "ui_type",
                    dict(target, text=text,
                         append=bool(args.get("append"))),
                    sender=sender, _in_macro=in_macro)
            elif target["name"] or target["automation_id"]:
                data = self.execute("ui_click", target, sender=sender,
                                    _in_macro=in_macro)
            elif locator.get("center"):
                center = locator["center"]
                data = self.execute(
                    "ui_click_at",
                    {"x": int(center[0]), "y": int(center[1]),
                     "relative_to": "screen",
                     "window_handle": record.get("window_handle"),
                     "window_title": record.get("window_title"),
                     "label": "ref %d" % ref},
                    sender=sender, _in_macro=in_macro)
                data["method"] = "click_at_ref_center"
            else:
                raise FSError(
                    "ref %d 요소는 이름/automation_id/좌표가 없어 클릭할 "
                    "수 없습니다. screenshot + ui_click_at 을 쓰세요."
                    % ref, "UI_CLICK_FAILED")
        except FSError as exc:
            if exc.code == "UI_ELEMENT_NOT_FOUND":
                raise FSError(
                    "%s (ref %d, 스냅샷 %s — 화면이 바뀌었으면 "
                    "ui_snapshot 을 다시 찍으세요)"
                    % (exc.message, ref, record["snapshot_id"]),
                    exc.code)
            raise
        data = dict(data)
        data.update({"ref": ref, "snapshot_id": record["snapshot_id"],
                     "element": element,
                     "ref_age_seconds": round(age, 3),
                     "ref_re_resolved": bool(locator.get("re_resolved"))})
        return data

    # -- v1.32 verify / ui_macro ---------------------------------------
    def _verify_once(self, args: dict, sender: Optional[str],
                     macro_window: dict) -> tuple:
        """(통과 여부, checks, observed). 요소 없음은 통과 아님으로."""
        window = {}
        for key in ("window_title", "window_handle"):
            window[key] = args.get(key) or macro_window.get(key)
        contains = args.get("text_contains") or args.get("contains")
        not_contains = args.get("not_contains") or args.get("absent_text")
        equals = args.get("equals")
        if equals is None:
            equals = args.get("text_equals")
        checks = []
        observed = ""
        if args.get("ref") is not None or args.get("name") \
                or args.get("automation_id"):
            if args.get("ref") is not None:
                record, ref, locator, _age = self._resolve_ref(args, sender)
                read_args = {
                    "name": locator.get("name") or None,
                    "automation_id": locator.get("automation_id") or None,
                    "control_type": locator.get("control_type") or None,
                    "window_title": record.get("window_title"),
                    "window_handle": record.get("window_handle"),
                    "nth": locator.get("nth", 0)}
                checks.append("ref %d 요소 존재" % ref)
            else:
                read_args = dict(
                    window, name=args.get("name"),
                    automation_id=args.get("automation_id"),
                    control_type=args.get("control_type"),
                    near_text=args.get("near_text"), nth=args.get("nth"))
                checks.append("요소 존재: %s"
                              % (args.get("name")
                                 or args.get("automation_id")))
            try:
                data = self.execute("ui_read", read_args, sender=sender,
                                    _in_macro=True)
            except FSError as exc:
                if exc.code == "UI_ELEMENT_NOT_FOUND":
                    return False, checks, "(요소 없음)"
                raise
            observed = str(data.get("value") or "")
            haystack = "%s\n%s" % (data.get("name") or "", observed)
        else:
            data = self.execute("ui_tree", dict(window), sender=sender,
                                _in_macro=True)
            texts = []

            def collect(node):
                if isinstance(node, dict):
                    for key in ("name", "value"):
                        if node.get(key):
                            texts.append(str(node[key]))
                    for child in node.get("children") or []:
                        collect(child)

            collect(data.get("tree") or {})
            haystack = "\n".join(texts)
            observed = haystack
        ok = True
        if contains:
            checks.append("text_contains: %s" % contains)
            ok = ok and str(contains).casefold() in haystack.casefold()
        if not_contains:
            checks.append("not_contains: %s" % not_contains)
            ok = ok and str(not_contains).casefold() \
                not in haystack.casefold()
        if equals is not None:
            checks.append("equals: %s" % equals)
            # equals 는 입력값 대조라 대소문자까지 정확히 본다.
            # 요소 지정 시에는 값만, 트리 모드에서는 노드 텍스트 정확 일치.
            if args.get("ref") is not None or args.get("name") \
                    or args.get("automation_id"):
                ok = ok and observed == str(equals)
            else:
                ok = ok and str(equals) in haystack.split("\n")
        return ok, checks, observed[:500]

    def _execute_verify(self, args: dict, sender: Optional[str],
                        timeout: float, macro_window: dict) -> dict:
        """verify 조건이 맞을 때까지 timeout 안에서 다시 확인한다."""
        deadline = self.clock() + timeout
        attempts = 0
        while True:
            attempts += 1
            ok, checks, observed = self._verify_once(
                args, sender, macro_window)
            if ok:
                return {"verified": True, "checks": checks,
                        "observed": observed, "attempts": attempts}
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise FSError(
                    "verify 실패: %s. 관찰값: %s"
                    % ("; ".join(checks), observed[:200] or "(없음)"),
                    "VERIFY_FAILED")
            self.sleep(min(0.5, remaining))

    def _execute_macro(self, args: dict,
                       sender: Optional[str] = None) -> dict:
        spec = _normalize_macro_args(args)
        execution_id = spec["execution_id"]
        existing = self.macro_store.claim(
            execution_id, self._sender_key(sender) or None, self.clock())
        if existing is not None:
            data = {"execution_id": execution_id, "ok": False,
                    "duplicate": True,
                    "previous_status": existing.get("status"),
                    "previous_sender": existing.get("sender"),
                    "previous_created_at": existing.get("created_at"),
                    "previous_result": _strip_screenshot_path(
                        existing.get("result"))}
            raise MacroFailure(
                "execution_id %s 는 이미 처리됐습니다(상태 %s). "
                "다시 실행하지 않았습니다. 새 매크로는 새 "
                "execution_id 를 주세요."
                % (execution_id, existing.get("status")),
                "DUPLICATE", data)
        macro_window = {"window_title": spec["window_title"],
                        "window_handle": spec["window_handle"],
                        "expected_window_title":
                            spec.get("expected_window_title"),
                        "expected_window_handle":
                            spec.get("expected_window_handle")}
        started = self.clock()
        deadline = started + spec["timeout_seconds"]
        step_results = []
        self.audit({"event": "macro_start", "execution_id": execution_id,
                    "sender": sender, "steps": len(spec["steps"])})

        def fail(index: int, command: str, code: Optional[str],
                 message: str, duration_ms: int) -> MacroFailure:
            step_results.append({
                "index": index, "step_number": index + 1,
                "command": command, "ok": False, "code": code,
                "message": message, "duration_ms": duration_ms})
            data = {"execution_id": execution_id, "ok": False,
                    "duplicate": False, "status": "failed",
                    "failed_step_index": index,
                    "failed_step_number": index + 1,
                    "failed_command": command,
                    "code": code, "message": message,
                    "completed_steps": index,
                    "step_count": len(spec["steps"]),
                    "steps": step_results,
                    "duration_ms": int((self.clock() - started) * 1000)}
            if spec["capture_on_failure"]:
                # 캡처는 실패 시에만. 캡처 실패가 원래 원인을 가리지 않게.
                shot_args = dict(macro_window)
                if not shot_args["window_handle"] \
                        and not shot_args["window_title"]:
                    bound = self.bound_window(sender)
                    if bound:
                        shot_args["window_handle"] = bound["handle"]
                try:
                    shot = self.execute("screenshot", shot_args,
                                        sender=sender, _in_macro=True)
                    data["screenshot_path"] = shot.get("screenshot_path")
                    data["capture"] = {
                        "window": shot.get("window"),
                        "width": shot.get("width"),
                        "height": shot.get("height")}
                except Exception as exc:
                    data["capture_error"] = str(
                        getattr(exc, "message", exc))
            self.macro_store.finish(execution_id, "failed", data)
            self.audit({"event": "macro_failed",
                        "execution_id": execution_id, "sender": sender,
                        "failed_step_index": index, "code": code})
            return MacroFailure(
                "매크로 %d/%d단계(%s) 실패: %s"
                % (index + 1, len(spec["steps"]), command, message),
                code, data)

        for index, step in enumerate(spec["steps"]):
            command = step["command"]
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise fail(index, command, "UI_MACRO_TIMEOUT",
                           "전체 제한 시간 %g초를 넘겨 이 단계를 "
                           "시작하지 않았습니다."
                           % spec["timeout_seconds"], 0)
            step_timeout = min(step["timeout_seconds"], remaining)
            step_started = self.clock()
            try:
                if command == "verify":
                    data = self._execute_verify(
                        step["args"], sender, step_timeout, macro_window)
                else:
                    step_args = dict(step["args"])
                    if command in self.BOUND_WINDOW_VERBS \
                            or command == "ui_window_select":
                        for key in ("window_title", "window_handle",
                                    "expected_window_title",
                                    "expected_window_handle"):
                            if not step_args.get(key) \
                                    and macro_window.get(key):
                                step_args[key] = macro_window[key]
                    if command == "ui_click" \
                            and not step_args.get("name") \
                            and step_args.get("automation_id"):
                        # automation_id만으로 찾은 실제 이름으로 확정
                        # 동작 검사를 실행 직전에 수행한다(v1.33).
                        found = self.execute(
                            "ui_read",
                            {k: step_args.get(k) for k in (
                                "automation_id", "control_type",
                                "window_title", "window_handle",
                                "expected_window_title",
                                "expected_window_handle",
                                "near_text", "nth")},
                            sender=sender, _in_macro=True)
                        reason = _final_text_reason(found.get("name"))
                        if reason:
                            raise FSError(
                                "매크로 안 automation_id 클릭 거부: %s. "
                                "확정 동작은 매크로 뒤 단일 동사로 따로 "
                                "실행하세요." % reason,
                                "UI_MACRO_FINAL_ACTION_DENIED")
                    data = self.execute(command, step_args, sender=sender,
                                        _in_macro=True)
            except FSError as exc:
                raise fail(index, command, exc.code, exc.message,
                           int((self.clock() - step_started) * 1000))
            except Exception as exc:  # 단계 오류도 단계/원인으로 반환
                raise fail(index, command, None, "실행 중 오류: %s" % exc,
                           int((self.clock() - step_started) * 1000))
            duration = self.clock() - step_started
            if duration > step["timeout_seconds"] \
                    or self.clock() > deadline:
                # 동기 UIA 호출은 중간에 끊을 수 없어, 제한을 넘겨
                # 끝난 단계는 반영됐을 수 있음을 그대로 알린다.
                raise fail(
                    index, command, "UI_MACRO_TIMEOUT",
                    "단계가 제한 시간(단계 %g초/전체 %g초)을 넘겨 "
                    "끝났습니다(%.1f초). 동작은 이미 반영됐을 수 "
                    "있으니 화면을 확인하세요."
                    % (step["timeout_seconds"], spec["timeout_seconds"],
                       duration), int(duration * 1000))
            step_results.append({
                "index": index, "step_number": index + 1,
                "command": command, "ok": True,
                "label": step.get("label"),
                "duration_ms": int(duration * 1000),
                "data": _summarize_step_data(data)})
        result = {"execution_id": execution_id, "ok": True,
                  "duplicate": False, "status": "completed",
                  "verified": True,
                  "verify": step_results[-1]["data"],
                  "completed_steps": len(spec["steps"]),
                  "step_count": len(spec["steps"]),
                  "steps": step_results,
                  "duration_ms": int((self.clock() - started) * 1000)}
        if self.macro_store.storage_error:
            result["macro_store_error"] = self.macro_store.storage_error
        self.macro_store.finish(execution_id, "completed", result)
        self.audit({"event": "macro_completed",
                    "execution_id": execution_id, "sender": sender,
                    "steps": len(spec["steps"])})
        return result

    def _run_program(self, args: dict, sender=None) -> dict:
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
                        tab_handle = tab.get("window_handle")
                        owner = (self._window_owner(tab_handle)
                                 if tab_handle else None)
                        if owner and owner != self._sender_key(sender):
                            continue
                        if tab_handle:
                            self._claim_window(sender, tab_handle,
                                               tab.get("title"))
                            sel = self.backend.tabs(
                                index=tab.get("index"),
                                window_handle=tab_handle)
                            reused_tab = sel.get("selected") or tab
                        else:
                            # 소유 창을 확정 못 하면 탭을 선택하지 않는다.
                            reused_tab = tab
                        return {
                            "program": resolved, "args": clean_args,
                            "pid": None, "cwd": args.get("cwd"),
                            "already_running": True, "reused": True,
                            "reused_tab": reused_tab,
                            "bound_window": self.bound_window(sender),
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
                    owner = (self._window_owner(win.get("handle"))
                             if win.get("handle") else None)
                    if owner and owner != self._sender_key(sender):
                        continue
                    if win.get("handle"):
                        self._claim_window(sender, win["handle"], title)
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
            data = self._run_program(args, sender)
        elif command == "open_chrome":
            # 프로필 이름(yo/2)·이메일로 크롬 새 창을 바로 연다 (v1.30).
            # run_program 재사용 로직을 타면 다른 프로필 탭을 재사용할 수
            # 있어 runner 를 직접 부른다. side 를 주면 창 위치·크기도
            # 인자로 주고, 실제 배치는 ui_window_snap 으로 확정한다.
            argv, profile = _chrome_launch_args(
                args.get("profile"), url=args.get("url"),
                side=args.get("side") or args.get("window"))
            try:
                before_handles = {int(w.get("handle") or 0)
                                  for w in self.backend.windows()}
            except Exception:
                before_handles = set()
            data = self.runner.run_program("chrome.exe", argv)
            # 새로 열린 창이 하나면 보낸 사람 창으로 자동 고정한다(v1.33).
            # 여럿이거나 못 찾으면 임의로 고르지 않고 후보를 돌려준다.
            auto_bound = None
            candidates = []
            deadline = self.clock() + 5
            while True:
                try:
                    wins = self.backend.windows()
                except Exception:
                    wins = []
                candidates = [
                    w for w in wins
                    if int(w.get("handle") or 0) not in before_handles
                    and _norm_program(w.get("process_name") or "")
                    in ("chrome.exe", "chrome", "")]
                # process_name을 모르는 백엔드에서는 새 창 자체를 후보로
                if not candidates:
                    candidates = [
                        w for w in wins
                        if int(w.get("handle") or 0) not in before_handles]
                if candidates or self.clock() >= deadline:
                    break
                self.sleep(0.25)
            if len(candidates) == 1:
                hit = candidates[0]
                try:
                    auto_bound = self._claim_window(
                        sender, hit["handle"], hit.get("title"))
                except FSError:
                    auto_bound = None
            data.update({
                "window_handle": auto_bound["handle"] if auto_bound else None,
                "window_title": auto_bound["title"] if auto_bound else None,
                "bound_window": auto_bound,
                "auto_bound": bool(auto_bound),
                "window_candidates": [
                    {"handle": w.get("handle"), "title": w.get("title")}
                    for w in candidates[:10]],
                "profile": profile["name"] or profile["directory"],
                "profile_directory": profile["directory"],
                "url": args.get("url"),
                "side": (str(args.get("side") or args.get("window"))
                         .strip().lower()
                         if (args.get("side") or args.get("window"))
                         else None),
                "message": ("크롬 %s 프로필 새 창을 열고 내 창으로 "
                            "고정했습니다(handle %s)."
                            % (profile["name"] or profile["directory"],
                               auto_bound["handle"]))
                           if auto_bound else
                           ("크롬 %s 프로필 새 창을 열었습니다. 새 창을 "
                            "하나로 확정하지 못해 자동 고정하지 않았습니다. "
                            "ui_windows 로 handle 을 확인해 "
                            "ui_window_select 로 고정하세요."
                            % (profile["name"] or profile["directory"])),
            })
        elif command == "ui_window_snap":
            side = str(args.get("side") or "").strip().lower()
            if side not in WINDOW_SNAP_SIDES:
                raise FSError("side 는 left/right/maximize 중 하나여야 "
                              "합니다: %s" % side, "UNKNOWN_COMMAND")
            if not args.get("window_title") and not args.get("window_handle"):
                raise FSError("window_title 또는 window_handle 이 "
                              "필요합니다 (ui_windows 로 확인).",
                              "UNKNOWN_COMMAND")
            data = self.backend.snap_window(
                side, window_title=args.get("window_title"),
                window_handle=args.get("window_handle"))
        elif command == "ui_window_select":
            # 내 창 고정 (v1.31): 이후 창 지정 없는 UI 명령은 이 창으로.
            if not args.get("window_title") and not args.get("window_handle"):
                raise FSError("window_title 또는 window_handle 이 "
                              "필요합니다 (ui_windows 로 확인).",
                              "UNKNOWN_COMMAND")
            wins = self.backend.windows()
            if args.get("window_handle"):
                hit = next((w for w in wins if int(w.get("handle") or 0)
                            == int(args["window_handle"])), None)
                if hit is None:
                    raise FSError("창을 찾을 수 없습니다: %s"
                                  % args["window_handle"],
                                  "UI_ELEMENT_NOT_FOUND")
            else:
                hit = _resolve_window_title(wins, args["window_title"])
                if hit is None:
                    raise FSError("창을 찾을 수 없습니다: %s"
                                  % args["window_title"],
                                  "UI_ELEMENT_NOT_FOUND")
            key = self._sender_key(sender) or "unknown"
            bound = self._claim_window(sender, hit["handle"],
                                       hit.get("title"))
            data = {"selected_by": key, "bound_window": bound,
                    "also_selected_by": [], "exclusive": True,
                    "note": "이 창은 이제 나만 소유합니다. 이후 창 지정 "
                            "없는 UI 명령은 이 창으로 갑니다. 바꾸려면 "
                            "ui_window_select 를 다시, 풀려면 "
                            "ui_window_release 를 보내세요."}
        elif command == "ui_window_release":
            key = self._sender_key(sender) or "unknown"
            with self._bound_lock:
                released = self._bound_windows.pop(key, None)
            data = {"released_by": key, "released_window": released}
        elif command == "ui_window_move":
            data = self.backend.move_window(**_window_move_args(args))
        elif command == "ui_windows":
            wins = self.backend.windows()
            with self._bound_lock:
                bindings = {k: dict(v)
                            for k, v in self._bound_windows.items()}
            for w in wins:
                w["selected_by"] = sorted(
                    k for k, v in bindings.items()
                    if v.get("handle") == w.get("handle"))
            data = {"windows": wins, "count": len(wins),
                    "bound_windows": bindings,
                    "my_bound_window": bindings.get(
                        self._sender_key(sender))}
        elif command == "ui_tree":
            data = self.backend.tree_snapshot(
                window_title=args.get("window_title"),
                window_handle=args.get("window_handle"),
                max_nodes=min(int(args.get("max_nodes") or MAX_TREE_NODES), MAX_TREE_NODES))
        elif command == "ui_snapshot":
            data = self._execute_snapshot(args, sender)
        elif command == "ui_read":
            data = self.backend.read(**_target(args))
        elif command == "ui_click":
            data = self.backend.click(**_target(args))
        elif command == "ui_click_at":
            click_args = _click_at_args(args)
            if click_args["relative_to"] == "screen":
                # 화면 좌표는 클릭 전에 마커를 먼저 띄워 Owner 가
                # 어디를 누르는지 볼 수 있게 한다.
                self.virtual_mouse.show(
                    sender, click_args["x"], click_args["y"],
                    label="click_at",
                    window_handle=args.get("window_handle"))
            data = self.backend.click_at(**click_args)
        elif command == "ui_scroll_at":
            scroll_args = _scroll_at_args(args)
            if scroll_args["relative_to"] == "screen":
                self.virtual_mouse.show(
                    sender, scroll_args["x"], scroll_args["y"],
                    label="scroll_at",
                    window_handle=args.get("window_handle"))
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
            if isinstance(data, dict):
                states = getattr(self.virtual_mouse, "input_states", None)
                if states is not None:
                    data["virtual_keyboard"] = states.key(
                        sender, key, args.get("window_handle"))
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
                          or data.get("scrolled") or command),
                window_handle=args.get("window_handle"))
        if command == "ui_tabs" and isinstance(data, dict) \
                and data.get("selected"):
            center = data.get("center") or [None, None]
            data["virtual_mouse"] = self.virtual_mouse.show(
                sender, center[0], center[1],
                label=str(data["selected"].get("title") or ""),
                window_handle=args.get("window_handle"))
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
    if command == "open_chrome":
        return "크롬 열기: %s 프로필 %s %s" % (
            args.get("profile") or "?", args.get("url") or "",
            args.get("side") or args.get("window") or "")
    if command == "ui_window_snap":
        return "창 배치: %s (%s 창)" % (
            args.get("side") or "?",
            args.get("window_title") or args.get("window_handle") or "?")
    if command == "ui_window_select":
        return "내 창 고정: %s" % (
            args.get("window_title") or args.get("window_handle") or "?")
    if command == "ui_window_release":
        return "내 창 고정 해제"
    if command == "ui_window_move":
        return "창 배열 변경: %s 창 (x=%s y=%s %sx%s %s)" % (
            args.get("window_title") or args.get("window_handle") or "?",
            args.get("x"), args.get("y"), args.get("width"),
            args.get("height"), args.get("zorder") or "unchanged")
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
    if command == "ui_snapshot":
        return "화면 구조+ref 번호 읽기: %s 창" % (
            args.get("window_title") or args.get("window_handle") or "활성")
    if command == "ui_click_ref":
        return "ref %s 클릭 (스냅샷 %s)" % (
            args.get("ref"), args.get("snapshot_id") or "최신")
    if command == "ui_type_ref":
        text = str(args.get("text") or "")
        return "ref %s 에 %d자 입력 (%s…)" % (
            args.get("ref"), len(text), text[:40].replace("\n", " "))
    if command == "ui_macro":
        steps = args.get("steps") if isinstance(args.get("steps"), list) \
            else []
        parts = []
        for i, step in enumerate(steps[:MACRO_MAX_STEPS]):
            if not isinstance(step, dict):
                parts.append("%d.?" % (i + 1))
                continue
            cmd = step.get("command") or step.get("verb") or (
                "verify" if isinstance(step.get("verify"), dict) else "?")
            sargs = step.get("args") if isinstance(step.get("args"), dict) \
                else step
            target = (sargs.get("name") or step.get("label")
                      or sargs.get("label") or sargs.get("target_label")
                      or (("ref %s" % sargs.get("ref"))
                          if sargs.get("ref") is not None else None)
                      or sargs.get("key") or sargs.get("title_contains")
                      or sargs.get("text_contains") or "")
            parts.append("%d.%s%s" % (i + 1, cmd,
                                      ("(%s)" % str(target)[:40])
                                      if target else ""))
        return "매크로 %d단계 (execution_id %s%s): %s" % (
            len(steps), args.get("execution_id") or "?",
            ", 실패 시 캡처" if args.get("capture_on_failure") else "",
            " → ".join(parts)[:600])
    if command.startswith("browser_"):
        profile = args.get("profile") or "연결된 프로필"
        if command in ("browser_navigate", "browser_new_tab"):
            return "브라우저 이동 (%s): %s" % (profile, args.get("url") or "새 탭")
        if command == "browser_click":
            target = args.get("text") or args.get("selector") \
                or ("ref %s" % args.get("ref"))
            return "브라우저 클릭 (%s): %s" % (profile, str(target)[:80])
        if command == "browser_type":
            text = str(args.get("input_text") or args.get("text") or "")
            target = (args.get("target_text") or args.get("selector")
                      or ("ref %s" % args.get("ref")) or "입력칸")
            return "브라우저 입력 (%s): %s 에 %d자" % (
                profile, str(target)[:60], len(text))
        if command == "browser_close_tab":
            return "브라우저 탭 닫기 (%s): tab %s" % (
                profile, args.get("tab_id"))
        if command == "browser_select_tab":
            return "브라우저 탭 고정 (%s): %s" % (
                profile, args.get("tab_id") or args.get("title_contains")
                or args.get("url_contains") or "?")
        if command == "browser_scroll":
            return "브라우저 스크롤 (%s): %s %s" % (
                profile, args.get("direction") or "down",
                args.get("amount") or 600)
        return "브라우저 %s (%s)" % (command, profile)
    if command == "ui_tabs":
        query = args.get("title_contains") or args.get("title")
        url = args.get("url_contains") or args.get("url")
        if query or url or args.get("index") is not None:
            return "탭 선택: %s (%s 창)" % (
                query or url or ("index %s" % args.get("index")),
                args.get("window_title") or "모든 창")
        return "브라우저 탭 목록 조회"
    return command
