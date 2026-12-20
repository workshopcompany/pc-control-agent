"""v1.36 동시조작 격리 테스트.

- 창은 한 에이전트만 소유한다.
- 소유 창이 없으면 활성 창으로 보내지 않는다.
- 다른 창은 병렬로 실행된다.
- 가상 마우스/키보드 상태는 에이전트별로 따로다.
"""
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fs_readonly import FSError
from pc_actions import ActionExecutor, FakeUIABackend
from virtual_mouse import AgentInputStates, WindowLocks, canonical_window_key


def backend_two_windows():
    backend = FakeUIABackend()
    backend.windows_data = [
        {"title": "Jarvis Window", "handle": 2001, "active": True,
         "visible": True, "rect": [0, 0, 960, 1040]},
        {"title": "Mochi Window", "handle": 2002, "active": False,
         "visible": True, "rect": [960, 0, 1920, 1040]},
    ]
    return backend


class WindowIsolationTest(unittest.TestCase):
    def test_no_claim_no_active_fallback(self):
        ex = ActionExecutor(backend=backend_two_windows())
        # test_agent_v1 하네스가 소유를 대신 해주므로 원본 경로로 검증한다.
        from test_agent_v1 import _raw_execute
        with self.assertRaises(FSError) as ctx:
            _raw_execute(ex, "ui_click", {"automation_id": "create"},
                         sender="jarvis")
        self.assertEqual(ctx.exception.code, "UI_WINDOW_NOT_CLAIMED")

    def test_window_exclusive_owner(self):
        ex = ActionExecutor(backend=backend_two_windows())
        ex.execute("ui_window_select", {"window_handle": 2001},
                   sender="jarvis")
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_window_select", {"window_handle": 2001},
                       sender="mochi")
        self.assertEqual(ctx.exception.code, "UI_WINDOW_OWNED")
        self.assertEqual(ctx.exception.data["owner"], "jarvis")
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_type",
                       {"automation_id": "lyrics", "text": "x",
                        "window_handle": 2001}, sender="mochi")
        self.assertEqual(ctx.exception.code, "UI_WINDOW_OWNED")
        # 해제 뒤에는 다른 에이전트가 소유할 수 있다.
        ex.execute("ui_window_release", {}, sender="jarvis")
        data = ex.execute("ui_window_select", {"window_handle": 2001},
                          sender="mochi")
        self.assertTrue(data["exclusive"])

    def test_title_and_handle_share_canonical_lock(self):
        locks = WindowLocks()
        self.assertEqual(canonical_window_key(2001), "hwnd:2001")
        self.assertIs(locks.lock_for(2001), locks.lock_for("2001"))
        self.assertIsNot(locks.lock_for(2001), locks.lock_for(2002))

    def test_different_windows_run_in_parallel(self):
        backend = backend_two_windows()
        original_click = backend.click
        started = []
        lock = threading.Lock()
        release = threading.Event()

        def slow_click(**kwargs):
            with lock:
                started.append(kwargs.get("window_handle"))
            if kwargs.get("window_handle") == 2001:
                release.wait(2)
            return original_click(**kwargs)

        backend.click = slow_click
        ex = ActionExecutor(backend=backend)
        ex.execute("ui_window_select", {"window_handle": 2001},
                   sender="jarvis")
        ex.execute("ui_window_select", {"window_handle": 2002},
                   sender="mochi")
        errors = []

        def run(sender):
            try:
                ex.execute("ui_click", {"automation_id": "create"},
                           sender=sender)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        t1 = threading.Thread(target=run, args=("jarvis",))
        t2 = threading.Thread(target=run, args=("mochi",))
        t1.start(); t2.start()
        deadline = time.time() + 2
        while time.time() < deadline:
            with lock:
                seen = list(started)
            if 2002 in seen:
                break
            time.sleep(0.01)
        self.assertIn(2002, seen)  # jarvis 창 작업이 mochi를 막지 않음
        release.set()
        t1.join(2); t2.join(2)
        self.assertEqual(errors, [])

    def test_virtual_input_state_per_agent(self):
        states = AgentInputStates()
        states.mouse("jarvis", 10, 20, "click", 2001)
        states.mouse("mochi", 30, 40, "click", 2002)
        states.key("jarvis", "enter", 2001)
        snap = states.snapshot()
        self.assertEqual((snap["jarvis"]["x"], snap["jarvis"]["y"]), (10, 20))
        self.assertEqual((snap["mochi"]["x"], snap["mochi"]["y"]), (30, 40))
        self.assertEqual(snap["jarvis"]["keys"], [])
        self.assertEqual(snap["jarvis"]["window_handle"], 2001)
        self.assertEqual(snap["mochi"]["window_handle"], 2002)


if __name__ == "__main__":
    unittest.main()
