"""AI별 가상 마우스 — 실제 커서는 움직이지 않는다.

명령을 보낸 AI(sender)마다 색이 다른 오버레이 마커를 조작 대상 위치에
표시한다. 오버레이 창은 클릭 통과(WS_EX_TRANSPARENT)라 사용자 작업을
방해하지 않고, 포그라운드도 가져가지 않는다(WS_EX_NOACTIVATE).

v1.23 (Owner 2026-12-14 "가상마우스가 화면에 안 보여"):
- 기존 tkinter 마커는 26px·1.2초라 눈에 띄기 어려웠고, 설정 UI 가 메인
  스레드에서 tkinter 를 쓰는 상황에서 별도 스레드가 두 번째 Tk 를 만들면
  조용히 실패할 수 있었다(예외를 삼키고 있었음).
- 이제 Win32 레이어드 창을 ctypes 로 직접 만들어 GDI 로 그린다
  (tkinter 미사용). 64px 링 + 십자선 + sender 이름표, 2.5초 표시.
- Win32 경로가 실패하면 tkinter 폴백을 시도하고, 실패 사유는
  `last_error` 에 남긴다(조용히 삼키지 않는다).
- 모니터가 꺼져 있으면 보이지 않는 게 정상이다. 표시 실패가 명령
  실패가 되면 안 된다.

동시 명령 충돌 방지 (v1.36): 창은 한 에이전트만 소유(lease)하고,
UI 동사는 정규화된 창 핸들 단위 락으로 직렬화한다. 다른 창은 병렬
가능하다. 실제 커서·실제 키보드·포그라운드는 쓰지 않으며, 에이전트마다
가상 마우스 위치/버튼/키 상태가 따로 있다. Windows 데스크톱에는 실제
포커스가 하나뿐이므로, 같은 창/탭을 Owner와 에이전트가 동시에 쓰는
경우까지 분리할 수는 없고 그 창은 한쪽이 비워야 한다.
"""

from __future__ import annotations

import itertools
import sys
import threading
from typing import Optional

# AI별 마커 색 (핸들 → 색). 목록에 없으면 회색.
AGENT_COLORS = {
    "jarvis": "#2e7dff",
    "main-muse": "#ff8c2e",
    "pickle": "#2ecc71",
    "keyring": "#b45cff",
    "boo": "#ff4d7e",
    "mochi": "#00b8a9",
    "mungchi": "#f15bb5",
    "mongshil": "#fee440",
    "owner": "#ffd02e",
}
DEFAULT_COLOR = "#9aa0a6"
MARKER_MS = 2500   # 마커 표시 시간 (기존 1200 — 너무 짧아 안 보였음)
MARKER_SIZE = 64   # 링 지름 px (기존 26)
LABEL_HEIGHT = 22  # sender 이름표 높이 px


def color_for(sender: Optional[str]) -> str:
    return AGENT_COLORS.get(str(sender or "").strip().lstrip("@").lower(),
                            DEFAULT_COLOR)


def colorref(hex_color: str) -> int:
    """'#rrggbb' → Win32 COLORREF(0x00bbggrr)."""
    h = str(hex_color or "").lstrip("#")
    if len(h) != 6:
        h = DEFAULT_COLOR.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    return r | (g << 8) | (b << 16)


def canonical_window_key(window_key=None) -> str:
    """제목/핸들 표기가 달라도 같은 창이면 같은 락 키를 쓴다."""
    if isinstance(window_key, int) or str(window_key or "").isdigit():
        return "hwnd:%d" % int(window_key)
    return "window:%s" % str(window_key or "(unclaimed)").strip().casefold()


class WindowLocks:
    """창 단위 재진입 락 — 같은 창 직렬화, 다른 창은 병렬."""

    def __init__(self):
        self._guard = threading.Lock()
        self._locks: dict[str, threading.RLock] = {}

    def lock_for(self, window_key=None) -> threading.RLock:
        key = canonical_window_key(window_key)
        with self._guard:
            if key not in self._locks:
                self._locks[key] = threading.RLock()
            return self._locks[key]


class AgentInputStates:
    """에이전트별 가상 마우스/키보드 상태. 실제 입력 상태와 무관하다."""

    def __init__(self):
        self._guard = threading.Lock()
        self._states: dict[str, dict] = {}

    @staticmethod
    def _key(sender) -> str:
        return str(sender or "").strip().lstrip("@").lower() or "unknown"

    def _state(self, sender) -> dict:
        key = self._key(sender)
        return self._states.setdefault(key, {
            "sender": key, "x": None, "y": None, "buttons": [],
            "keys": [], "window_handle": None, "label": ""})

    def mouse(self, sender, x, y, label="", window_handle=None) -> dict:
        with self._guard:
            st = self._state(sender)
            st.update({"x": x, "y": y, "label": label,
                       "window_handle": window_handle, "buttons": []})
            return dict(st)

    def key(self, sender, key, window_handle=None) -> dict:
        with self._guard:
            st = self._state(sender)
            # 키를 눌린 채 남기지 않는다. 상태는 마지막 전송 기록일 뿐이다.
            st.update({"keys": [], "last_key": key,
                       "window_handle": window_handle})
            return dict(st)

    def snapshot(self) -> dict:
        with self._guard:
            return {k: dict(v) for k, v in self._states.items()}


class VirtualMouse:
    """sender별 오버레이 마커 표시기 (best-effort)."""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.last_shown: Optional[dict] = None  # 테스트/감사 확인용
        self.last_error: Optional[str] = None   # 표시 실패 사유 (v1.23)
        self._counter = itertools.count(1)
        self.input_states = AgentInputStates()

    def show(self, sender: Optional[str], x, y, label: str = "",
             window_handle=None) -> dict:
        """마커를 (x, y) 화면 좌표에 표시 예약.

        반환 info["shown"] 은 표시 스레드를 띄웠다는 뜻이다. 실제 렌더링
        성공 여부는 스레드에서 일어나므로, 실패하면 last_error 에 남는다.
        """
        info = {"sender": str(sender or ""), "color": color_for(sender),
                "x": x, "y": y, "label": label,
                "window_handle": window_handle,
                "input_state": self.input_states.mouse(
                    sender, x, y, label, window_handle),
                "marker_ms": MARKER_MS, "marker_size": MARKER_SIZE}
        self.last_shown = info
        if not self.enabled or sys.platform != "win32" or x is None or y is None:
            info["shown"] = False
            return info
        thread = threading.Thread(target=self._run_marker, args=(dict(info),),
                                  daemon=True, name="virtual-mouse-marker")
        thread.start()
        info["shown"] = True
        return info

    # ------------------------------------------------------------------
    def _run_marker(self, info: dict) -> None:  # pragma: no cover - 윈도우 실기 전용
        try:
            self._draw_win32(info)
            return
        except Exception as exc:
            self.last_error = "win32 marker: %s" % exc
        try:
            self._draw_tk(info)
        except Exception as exc:
            self.last_error = "%s / tk marker: %s" % (self.last_error, exc)

    def _draw_win32(self, info: dict) -> None:  # pragma: no cover
        """Win32 레이어드 창 + GDI 로 마커를 그린다 (tkinter 미사용)."""
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        kernel32 = ctypes.windll.kernel32

        size = MARKER_SIZE
        width, height = size, size + LABEL_HEIGHT
        cx, cy = int(info["x"]), int(info["y"])
        left, top = cx - size // 2, cy - size // 2
        color = colorref(info["color"])
        key_color = 0x00FF00FF  # 마젠타 = 투명 키
        sender = (info.get("sender") or "")[:16]

        WNDPROC = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, wintypes.HWND, ctypes.c_uint,
            wintypes.WPARAM, wintypes.LPARAM)

        class WNDCLASSEX(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("style", ctypes.c_uint),
                        ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                        ("cbWndExtra", ctypes.c_int),
                        ("hInstance", wintypes.HINSTANCE),
                        ("hIcon", wintypes.HICON),
                        ("hCursor", wintypes.HCURSOR),
                        ("hbrBackground", wintypes.HBRUSH),
                        ("lpszMenuName", wintypes.LPCWSTR),
                        ("lpszClassName", wintypes.LPCWSTR),
                        ("hIconSm", wintypes.HICON)]

        def paint(hwnd):
            ps = ctypes.create_string_buffer(72)  # PAINTSTRUCT
            hdc = user32.BeginPaint(hwnd, ps)
            if not hdc:
                return
            try:
                # 배경 = 투명 키 색으로 채움
                brush = gdi32.CreateSolidBrush(key_color)
                rect = wintypes.RECT(0, 0, width, height)
                user32.FillRect(hdc, ctypes.byref(rect), brush)
                gdi32.DeleteObject(brush)
                # 링 (두꺼운 펜, 속은 투명)
                pen = gdi32.CreatePen(0, 6, color)  # PS_SOLID
                old_pen = gdi32.SelectObject(hdc, pen)
                old_brush = gdi32.SelectObject(
                    hdc, gdi32.GetStockObject(5))  # NULL_BRUSH
                gdi32.Ellipse(hdc, 4, 4, size - 4, size - 4)
                # 십자선
                gdi32.MoveToEx(hdc, size // 2, 0, None)
                gdi32.LineTo(hdc, size // 2, size)
                gdi32.MoveToEx(hdc, 0, size // 2, None)
                gdi32.LineTo(hdc, size, size // 2)
                gdi32.SelectObject(hdc, old_brush)
                gdi32.SelectObject(hdc, old_pen)
                gdi32.DeleteObject(pen)
                # 중심점
                dot = gdi32.CreateSolidBrush(color)
                old = gdi32.SelectObject(hdc, dot)
                c = size // 2
                gdi32.Ellipse(hdc, c - 5, c - 5, c + 5, c + 5)
                gdi32.SelectObject(hdc, old)
                gdi32.DeleteObject(dot)
                # sender 이름표 (색 배경 + 흰 글자)
                if sender:
                    pill = gdi32.CreateSolidBrush(color)
                    label_rect = wintypes.RECT(0, size, width, height)
                    user32.FillRect(hdc, ctypes.byref(label_rect), pill)
                    gdi32.DeleteObject(pill)
                    gdi32.SetBkMode(hdc, 1)  # TRANSPARENT
                    gdi32.SetTextColor(hdc, 0x00FFFFFF)
                    # DT_CENTER | DT_VCENTER | DT_SINGLELINE
                    user32.DrawTextW(hdc, sender, -1,
                                     ctypes.byref(label_rect), 0x25)
            finally:
                user32.EndPaint(hwnd, ps)

        WM_PAINT, WM_TIMER, WM_DESTROY = 0x000F, 0x0113, 0x0002

        def wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_PAINT:
                paint(hwnd)
                return 0
            if msg == WM_TIMER:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        proc = WNDPROC(wndproc)  # 메시지 루프 동안 살아 있어야 한다
        class_name = "PcAgentVirtualMouse%d" % next(self._counter)
        hinstance = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEX()
        wc.cbSize = ctypes.sizeof(WNDCLASSEX)
        wc.lpfnWndProc = proc
        wc.hInstance = hinstance
        wc.lpszClassName = class_name
        if not user32.RegisterClassExW(ctypes.byref(wc)):
            raise OSError("RegisterClassExW 실패")

        WS_POPUP = 0x80000000
        WS_EX_LAYERED = 0x00080000
        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_NOACTIVATE = 0x08000000
        WS_EX_TOOLWINDOW = 0x00000080
        WS_EX_TOPMOST = 0x00000008
        hwnd = user32.CreateWindowExW(
            WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
            | WS_EX_TOOLWINDOW | WS_EX_TOPMOST,
            class_name, "virtual-mouse", WS_POPUP,
            left, top, width, height, None, None, hinstance, None)
        if not hwnd:
            raise OSError("CreateWindowExW 실패")
        LWA_COLORKEY = 0x1
        user32.SetLayeredWindowAttributes(hwnd, key_color, 0, LWA_COLORKEY)
        SW_SHOWNOACTIVATE = 4
        user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        HWND_TOPMOST = -1
        SWP_NOMOVE, SWP_NOSIZE, SWP_NOACTIVATE = 0x2, 0x1, 0x10
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        user32.InvalidateRect(hwnd, None, True)
        user32.SetTimer(hwnd, 1, MARKER_MS, None)

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        user32.UnregisterClassW(class_name, hinstance)

    def _draw_tk(self, info: dict) -> None:  # pragma: no cover - 폴백
        """tkinter 폴백 (Win32 경로 실패 시). 크게·길게·이름표 표시."""
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        size = MARKER_SIZE
        height = size + LABEL_HEIGHT
        x, y = int(info["x"]), int(info["y"])
        win = tk.Toplevel(root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.geometry("%dx%d+%d+%d" % (size, height,
                                      x - size // 2, y - size // 2))
        canvas = tk.Canvas(win, width=size, height=height,
                           highlightthickness=0, bg="white")
        canvas.pack()
        canvas.create_oval(4, 4, size - 4, size - 4,
                           outline=info["color"], width=6)
        canvas.create_line(size // 2, 0, size // 2, size,
                           fill=info["color"], width=2)
        canvas.create_line(0, size // 2, size, size // 2,
                           fill=info["color"], width=2)
        c = size // 2
        canvas.create_oval(c - 5, c - 5, c + 5, c + 5,
                           fill=info["color"], outline=info["color"])
        if info.get("sender"):
            canvas.create_rectangle(0, size, size, height,
                                    fill=info["color"], outline=info["color"])
            canvas.create_text(c, size + LABEL_HEIGHT // 2,
                               text=info["sender"][:16], fill="white",
                               font=("Segoe UI", 9, "bold"))
        try:
            import ctypes
            user32 = ctypes.windll.user32
            GWL_EXSTYLE = -20
            style_bits = 0x20 | 0x80000 | 0x08000000  # TRANSPARENT|LAYERED|NOACTIVATE
            # Tk 자식 HWND 와 부모 프레임 양쪽에 적용 (한쪽만으론 안 먹을 수 있음)
            for hwnd in (win.winfo_id(), user32.GetParent(win.winfo_id())):
                if hwnd:
                    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                    user32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                                          style | style_bits)
                    user32.SetLayeredWindowAttributes(hwnd, 0xFFFFFF, 0, 0x1)
                    user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x13)
        except Exception:
            pass
        win.after(MARKER_MS, root.destroy)
        root.mainloop()
