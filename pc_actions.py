"""v1 동사 구현 — run_program / ui_tree / ui_read / ui_click / ui_type / ui_key / ui_scroll / ui_tabs / screenshot.

원칙 (Owner 결정 2026-12-13):
- 프로그램 실행은 가능하되 **실행 전 반드시 사용자 승인** (등급 approve).
- 허용 프로그램: 우선 모두 허용, 시작 시 UI에서 선택. `allowed_programs` 가
  비어 있으면 전부 허용(승인은 여전히 필수), 채워져 있으면 목록 안만 허용.
- 화면 조작은 UIA(Windows UI Automation) 기본, 캡처 없음. 커서를 움직이지
  않는 invoke/set_value 우선, 좌표 클릭은 쓰지 않는다.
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

    def _window(self, window_title=None, window_handle=None):
        # 창을 맨 앞으로 가져오지 않는다 — set_focus/포그라운드 호출 없음.
        # UIA 패턴(Invoke/Value)은 백그라운드 창에서도 동작한다.
        if window_handle:
            win = self._desktop.window(handle=int(window_handle))
        elif window_title:
            win = self._desktop.window(title_re=".*%s.*" % _escape_re(window_title))
        else:
            win = self._desktop.window(active_only=True)
        if not win.exists(timeout=5):
            raise FSError("창을 찾을 수 없습니다: %s"
                          % (window_title or window_handle or "(활성 창)"),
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
             "ui_type", "ui_key", "ui_scroll", "ui_tabs", "screenshot", "write_file"}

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
        if command in ("ui_tree", "ui_read", "ui_click", "ui_type", "ui_key", "ui_scroll", "ui_tabs", "screenshot"):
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
        if command in ("ui_click", "ui_type", "ui_scroll") and isinstance(data, dict):
            center = data.get("center") or [None, None]
            data["virtual_mouse"] = self.virtual_mouse.show(
                sender, center[0], center[1],
                label=str(data.get("clicked") or data.get("typed_into")
                          or data.get("scrolled") or ""))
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
