"""AI별 가상 마우스 — 실제 커서는 움직이지 않는다.

명령을 보낸 AI(sender)마다 색이 다른 오버레이 마커를 조작 대상 요소
위치에 잠깐 표시한다. 오버레이 창은 클릭 통과(WS_EX_TRANSPARENT)라
사용자 작업을 방해하지 않고, 포그라운드도 가져가지 않는다
(WS_EX_NOACTIVATE). 모니터가 꺼져 있거나 tkinter 가 없으면 조용히
건너뛴다 — 표시 실패가 명령 실패가 되면 안 된다.

동시 명령 충돌 방지: UI 동사는 창(window_title/handle) 단위 락으로
직렬화한다. 같은 창을 두 AI가 동시에 만지지 않고, 다른 창은 병렬 가능.
"""

from __future__ import annotations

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
    "michael": "#ffd02e",
}
DEFAULT_COLOR = "#9aa0a6"
MARKER_MS = 1200  # 마커 표시 시간


def color_for(sender: Optional[str]) -> str:
    return AGENT_COLORS.get(str(sender or "").strip().lstrip("@").lower(),
                            DEFAULT_COLOR)


class WindowLocks:
    """창 단위 락 모음 — 같은 창 동시 조작 방지, 다른 창은 병렬."""

    def __init__(self):
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def lock_for(self, window_key: Optional[str]) -> threading.Lock:
        key = str(window_key or "(active)")
        with self._guard:
            if key not in self._locks:
                self._locks[key] = threading.Lock()
            return self._locks[key]


class VirtualMouse:
    """sender별 오버레이 마커 표시기 (best-effort)."""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.last_shown: Optional[dict] = None  # 테스트/감사 확인용
        self._root = None
        self._thread: Optional[threading.Thread] = None
        self._queue: list[dict] = []
        self._qlock = threading.Lock()

    def show(self, sender: Optional[str], x, y, label: str = "") -> dict:
        """마커를 (x, y)에 표시 예약. 실제 표시 성공 여부와 무관하게 기록 반환."""
        info = {"sender": str(sender or ""), "color": color_for(sender),
                "x": x, "y": y, "label": label}
        self.last_shown = info
        if not self.enabled or sys.platform != "win32" or x is None or y is None:
            info["shown"] = False
            return info
        with self._qlock:
            self._queue.append(info)
        self._ensure_thread()
        info["shown"] = True
        return info

    # ------------------------------------------------------------------
    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="virtual-mouse-overlay")
        self._thread.start()

    def _run(self) -> None:  # pragma: no cover - 윈도우 실기 전용
        try:
            import tkinter as tk
        except Exception:
            return
        root = tk.Tk()
        root.withdraw()
        self._root = root

        def pump():
            with self._qlock:
                items, self._queue = self._queue, []
            for info in items:
                try:
                    self._draw(tk, root, info)
                except Exception:
                    pass
            root.after(80, pump)

        root.after(80, pump)
        try:
            root.mainloop()
        except Exception:
            pass

    def _draw(self, tk, root, info: dict) -> None:  # pragma: no cover
        win = tk.Toplevel(root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        size = 26
        x, y = int(info["x"]), int(info["y"])
        win.geometry("%dx%d+%d+%d" % (size, size, x - size // 2, y - size // 2))
        canvas = tk.Canvas(win, width=size, height=size,
                           highlightthickness=0, bg="white")
        canvas.pack()
        canvas.create_oval(2, 2, size - 2, size - 2,
                           outline=info["color"], width=3)
        canvas.create_oval(size // 2 - 2, size // 2 - 2,
                           size // 2 + 2, size // 2 + 2,
                           fill=info["color"], outline=info["color"])
        if info.get("sender"):
            canvas.create_text(size // 2, size - 4, text=info["sender"][:8],
                               fill=info["color"], font=("Segoe UI", 6))
        # 클릭 통과 + 포커스 안 가져감 (사용자 마우스/창 방해 금지)
        try:
            import ctypes
            hwnd = win.winfo_id()
            GWL_EXSTYLE = -20
            WS_EX_TRANSPARENT = 0x20
            WS_EX_LAYERED = 0x80000
            WS_EX_NOACTIVATE = 0x08000000
            user32 = ctypes.windll.user32
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                                  style | WS_EX_TRANSPARENT | WS_EX_LAYERED
                                  | WS_EX_NOACTIVATE)
            user32.SetLayeredWindowAttributes(hwnd, 0xFFFFFF, 0, 0x1)  # 흰색 투명
        except Exception:
            pass
        win.after(MARKER_MS, win.destroy)
