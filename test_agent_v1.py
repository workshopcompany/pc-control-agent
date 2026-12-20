"""v1 동사 테스트 — run_program 승인/차단, UIA 가짜 백엔드 흐름."""

import json
import os
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone

from fs_readonly import FSError, ReadOnlyFS
from hub_client import CommandProcessor
from pc_actions import ActionExecutor, FakeUIABackend, ProgramRunner
from security import ALL_VERBS, CommandValidator, PathGuard, RequestRegistry

# v1.36부터 UI 명령은 소유한 창이 있어야 한다. 기존 단위 테스트는
# 가짜 창(1001)을 먼저 ui_window_select한 상태로 본다. 소유권 자체를
# 검증하는 새 테스트는 _raw_execute를 직접 쓴다.
_raw_execute = ActionExecutor.execute


def _execute_with_claimed_fake_window(self, command, args, sender=None,
                                      _in_macro=False):
    if command in ActionExecutor.BOUND_WINDOW_VERBS | {
            "ui_file_dialog", "ui_macro", "ui_click_ref", "ui_type_ref"}:
        args = dict(args or {})
        if self.bound_window(sender) is None:
            try:
                wins = self.backend.windows()
            except Exception:
                wins = []
            fake = next((w for w in wins if w.get("handle")), None)
            handle = args.get("window_handle") or (
                fake.get("handle") if fake else None)
            if handle and self._window_owner(handle) is None:
                self._claim_window(sender, handle,
                                   args.get("window_title")
                                   or (fake.get("title") if fake else None))
                args.setdefault("window_handle", handle)
    return _raw_execute(self, command, args, sender=sender,
                        _in_macro=_in_macro)


ActionExecutor.execute = _execute_with_claimed_fake_window


def payload(command, args, ttl=120):
    now = datetime.now(timezone.utc)
    return {
        "type": "pc.command",
        "request_id": uuid.uuid4().hex,
        "issued_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=ttl)).isoformat(),
        "command": command,
        "args": args,
    }


class _FakePowerRequest:
    def __init__(self):
        self.set_calls = []
        self.clear_calls = 0

    def set(self, types):
        self.set_calls.append(tuple(types))
        return list(types)

    def clear(self):
        self.clear_calls += 1


class FakeProc:
    pid = 4242


class RunnerTest(unittest.TestCase):
    def make(self, allowed=None):
        calls = []
        runner = ProgramRunner(
            allowed,
            popen=lambda argv, **kw: calls.append((argv, kw)) or FakeProc(),
            which=lambda name: "/usr/bin/" + name)
        return runner, calls

    def test_run_ok_no_shell(self):
        runner, calls = self.make()
        data = runner.run_program("chrome", ["https://suno.com"])
        self.assertEqual(data["pid"], 4242)
        self.assertFalse(calls[0][1]["shell"])

    def test_shell_blocked_even_if_allowed(self):
        runner, _ = self.make(["powershell.exe"])
        with self.assertRaises(FSError) as ctx:
            runner.run_program("powershell.exe", ["-c", "dir"])
        self.assertEqual(ctx.exception.code, "PROGRAM_NOT_ALLOWED")

    def test_allowlist(self):
        runner, _ = self.make(["chrome.exe"])
        with self.assertRaises(FSError):
            runner.run_program("notepad.exe")
        runner.run_program("chrome.exe")  # 목록 안은 통과

    def test_args_must_be_str_list(self):
        runner, _ = self.make()
        with self.assertRaises(FSError):
            runner.run_program("chrome", "https://suno.com")
        with self.assertRaises(FSError):
            runner.run_program("chrome", [123])

    def test_not_found(self):
        runner = ProgramRunner(which=lambda name: None)
        with self.assertRaises(FSError) as ctx:
            runner.run_program("nope-program")
        self.assertEqual(ctx.exception.code, "PROGRAM_NOT_FOUND")


class ProcessorV1Test(unittest.TestCase):
    def setUp(self):
        self.guard = PathGuard([os.path.dirname(os.path.abspath(__file__))])
        self.registry = RequestRegistry()
        self.validator = CommandValidator(
            self.guard, self.registry, allowed_handles=["@jarvis"], verbs=ALL_VERBS)
        self.backend = FakeUIABackend()
        self.runner_calls = []
        runner = ProgramRunner(
            popen=lambda argv, **kw: self.runner_calls.append(argv) or FakeProc(),
            which=lambda name: "/usr/bin/" + name)
        self.actions = ActionExecutor(runner=runner, backend=self.backend)
        self.fs = ReadOnlyFS(self.guard)
        self.decisions = []

    def processor(self, decision):
        def approver(card):
            self.decisions.append(card)
            return decision
        return CommandProcessor(self.validator, self.fs, registry=self.registry,
                                approver=approver, actions=self.actions)

    def test_run_program_requires_approval_deny(self):
        result = self.processor("deny").handle(
            payload("run_program", {"program": "chrome"}), "jarvis")
        self.assertEqual(result["status"], "denied")
        self.assertEqual(result["code"], "APPROVAL_DENIED")
        self.assertEqual(self.runner_calls, [])  # 실행 안 됨
        self.assertIn("chrome", self.decisions[0]["detail"])

    def test_run_program_approved(self):
        result = self.processor("approve").handle(
            payload("run_program", {"program": "chrome", "args": ["https://example.org"]}),
            "jarvis")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(self.runner_calls), 1)

    def test_run_program_timeout(self):
        result = self.processor("timeout").handle(
            payload("run_program", {"program": "chrome"}), "jarvis")
        self.assertEqual(result["code"], "APPROVAL_TIMEOUT")
        self.assertEqual(self.runner_calls, [])

    def test_no_approver_means_deny(self):
        proc = CommandProcessor(self.validator, self.fs, registry=self.registry,
                                approver=None, actions=self.actions)
        result = proc.handle(payload("ui_click", {"name": "Create"}), "jarvis")
        self.assertEqual(result["code"], "APPROVAL_DENIED")
        self.assertEqual(self.backend.actions, [])

    def test_ui_type_and_click_approved(self):
        proc = self.processor("approve")
        r1 = proc.handle(payload("ui_type", {"name": "Lyrics", "text": "가사 한 줄"}),
                         "jarvis")
        self.assertEqual(r1["status"], "ok")
        r2 = proc.handle(payload("ui_click", {"name": "Create"}), "jarvis")
        self.assertEqual(r2["status"], "ok")
        self.assertEqual(self.backend.tree["children"][0]["value"], "가사 한 줄")

    def test_ui_read_auto_no_approval(self):
        result = self.processor("deny").handle(
            payload("ui_read", {"name": "Lyrics"}), "jarvis")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(self.decisions, [])  # 승인 안 물음

    def test_ui_tree_auto(self):
        result = self.processor("deny").handle(payload("ui_tree", {}), "jarvis")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["data"]["window"], "Suno")

    def test_ui_element_not_found(self):
        result = self.processor("approve").handle(
            payload("ui_click", {"name": "없는버튼"}), "jarvis")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["code"], "UI_ELEMENT_NOT_FOUND")

    def test_ui_key_allowlist(self):
        proc = self.processor("approve")
        self.assertEqual(proc.handle(payload("ui_key", {"key": "enter"}),
                                     "jarvis")["status"], "ok")
        bad = proc.handle(payload("ui_key", {"key": "f4"}), "jarvis")
        self.assertEqual(bad["status"], "failed")

    def test_sender_still_checked(self):
        result = self.processor("approve").handle(
            payload("run_program", {"program": "chrome"}), "stranger")
        self.assertEqual(result["code"], "NOT_ALLOWED_HANDLE")
        self.assertEqual(self.runner_calls, [])

    def test_expired_still_denied(self):
        result = self.processor("approve").handle(
            payload("run_program", {"program": "chrome"}, ttl=-10), "jarvis")
        self.assertEqual(result["code"], "EXPIRED")

    def test_duplicate_not_reexecuted(self):
        proc = self.processor("approve")
        p = payload("run_program", {"program": "chrome"})
        proc.handle(p, "jarvis")
        again = proc.handle(p, "jarvis")
        self.assertTrue(again.get("duplicate"))
        self.assertEqual(len(self.runner_calls), 1)

    def test_delete_still_unknown(self):
        # write_file 은 v1.5, screenshot 은 v1.17 에서 추가됨
        proc = self.processor("approve")
        for verb in ("delete_file",):
            result = proc.handle(payload(verb, {"path": "x"}), "jarvis")
            self.assertEqual(result["code"], "UNKNOWN_COMMAND", verb)



class _FakeIface:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []
    def Invoke(self):
        if self.fail:
            raise RuntimeError("no invoke")
        self.calls.append("Invoke")
    def SetValue(self, value):
        if self.fail:
            raise RuntimeError("no value")
        self.calls.append(("SetValue", value))


class _FakeElem:
    """커서 폴백이 호출되면 실패하는 가짜 요소 (모니터 꺼짐 재현)."""
    def __init__(self, invoke_fail=False, value_fail=False):
        self.iface_invoke = _FakeIface(invoke_fail)
        self.iface_value = _FakeIface(value_fail)
        self.value = ""
    def window_text(self):
        return "elem"
    def get_value(self):
        return self.value
    def invoke(self):
        raise RuntimeError("no invoke")
    def set_value(self, value):
        raise RuntimeError("no set_value")
    def click_input(self):
        raise AssertionError("click_input 폴백 금지")
    def type_keys(self, *a, **k):
        raise AssertionError("type_keys 폴백 금지")


class MonitorOffTest(unittest.TestCase):
    def _backend(self, elem):
        from pc_actions import PywinautoBackend
        backend = PywinautoBackend.__new__(PywinautoBackend)
        backend._find = lambda *a, **k: elem
        return backend

    def test_click_invoke_pattern_only(self):
        elem = _FakeElem()
        result = self._backend(elem).click(name="Create")
        self.assertEqual(result["method"], "invoke_pattern")
        self.assertEqual(elem.iface_invoke.calls, ["Invoke"])

    def test_click_failure_clear_error_no_cursor_fallback(self):
        from fs_readonly import FSError
        elem = _FakeElem(invoke_fail=True)
        with self.assertRaises(FSError) as ctx:
            self._backend(elem).click(name="Create")
        self.assertEqual(ctx.exception.code, "UI_CLICK_NO_PATTERN")

    def test_type_value_pattern_only(self):
        elem = _FakeElem()
        result = self._backend(elem).type_text("hello", name="Lyrics")
        self.assertEqual(result["method"], "value_pattern")
        self.assertEqual(elem.iface_value.calls, [("SetValue", "hello")])

    def test_type_failure_clear_error_no_cursor_fallback(self):
        from fs_readonly import FSError
        elem = _FakeElem(value_fail=True)
        with self.assertRaises(FSError) as ctx:
            self._backend(elem).type_text("hello", name="Lyrics")
        self.assertEqual(ctx.exception.code, "UI_TYPE_NO_PATTERN")

    def test_keep_awake_flags(self):
        # v1.21: 화면 강제 켜두기(ES_DISPLAY_REQUIRED)를 빼고 away mode 추가.
        # 모니터를 꺼도 시스템·폴링은 계속 돌아야 한다.
        from pc_actions import (ES_AWAYMODE_REQUIRED, ES_CONTINUOUS,
                                ES_DISPLAY_REQUIRED, ES_SYSTEM_REQUIRED,
                                KeepAwake)
        calls = []
        keep = KeepAwake(setter=lambda flags: calls.append(flags) or 1,
                         power_request=_FakePowerRequest())
        self.assertTrue(keep.start())
        self.assertEqual(calls[0], ES_CONTINUOUS | ES_SYSTEM_REQUIRED
                         | ES_AWAYMODE_REQUIRED)
        self.assertFalse(calls[0] & ES_DISPLAY_REQUIRED)
        keep.stop()
        self.assertEqual(calls[-1], ES_CONTINUOUS)
        self.assertFalse(keep.active)

    def test_keep_awake_failure_not_active(self):
        # setter 반환 0 = 실패. 켜진 척하면 안 된다 (v1.21).
        from pc_actions import KeepAwake
        keep = KeepAwake(setter=lambda flags: 0,
                         power_request=_FakePowerRequest())
        self.assertFalse(keep.start())
        self.assertFalse(keep.active)
        self.assertTrue(keep.last_error)

    def test_keep_awake_power_request_types(self):
        from pc_actions import (POWER_REQUEST_AWAY_MODE_REQUIRED,
                                POWER_REQUEST_EXECUTION_REQUIRED,
                                POWER_REQUEST_SYSTEM_REQUIRED, KeepAwake)
        power = _FakePowerRequest()
        keep = KeepAwake(setter=lambda flags: 1, power_request=power)
        self.assertTrue(keep.start())
        self.assertEqual(power.set_calls, [(POWER_REQUEST_SYSTEM_REQUIRED,
                                            POWER_REQUEST_AWAY_MODE_REQUIRED,
                                            POWER_REQUEST_EXECUTION_REQUIRED)])
        keep.stop()
        self.assertEqual(power.clear_calls, 1)

    def test_keep_awake_reasserts(self):
        import time as _time
        from pc_actions import KeepAwake
        calls = []
        keep = KeepAwake(setter=lambda flags: calls.append(flags) or 1,
                         power_request=_FakePowerRequest(),
                         reassert_seconds=0.05)
        self.assertTrue(keep.start())
        _time.sleep(0.22)
        keep.stop()
        # 최초 1회 + 재요청 여러 번 + 해제 1회
        self.assertGreaterEqual(len(calls), 4)

if __name__ == "__main__":
    unittest.main()


class WriteFileTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.guard = PathGuard([self.tmp])
        self.registry = RequestRegistry()
        self.validator = CommandValidator(
            self.guard, self.registry, allowed_handles=["@jarvis"], verbs=ALL_VERBS)
        self.fs = ReadOnlyFS(self.guard)

    def proc(self, enabled, decision="approve"):
        from pc_actions import FileWriter
        actions = ActionExecutor(
            backend=FakeUIABackend(),
            writer=FileWriter(self.guard, enabled=enabled))
        return CommandProcessor(self.validator, self.fs, registry=self.registry,
                                approver=lambda card: decision, actions=actions)

    def test_write_disabled_by_default(self):
        path = os.path.join(self.tmp, "a.txt")
        result = self.proc(False).handle(
            payload("write_file", {"path": path, "content": "hi"}), "jarvis")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["code"], "WRITE_DISABLED")
        self.assertFalse(os.path.exists(path))

    def test_write_approved_with_backup(self):
        path = os.path.join(self.tmp, "a.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("old")
        result = self.proc(True).handle(
            payload("write_file", {"path": path, "content": "new"}), "jarvis")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(open(path, encoding="utf-8").read(), "new")
        self.assertEqual(open(path + ".bak", encoding="utf-8").read(), "old")

    def test_write_new_file_and_append(self):
        path = os.path.join(self.tmp, "b.txt")
        r1 = self.proc(True).handle(
            payload("write_file", {"path": path, "content": "one"}), "jarvis")
        self.assertEqual(r1["status"], "ok")
        self.assertIsNone(r1["data"]["backup"])
        r2 = self.proc(True).handle(
            payload("write_file", {"path": path, "content": "two",
                                   "append": True}), "jarvis")
        self.assertEqual(r2["status"], "ok")
        self.assertEqual(open(path, encoding="utf-8").read(), "onetwo")

    def test_write_outside_allowed_denied(self):
        result = self.proc(True).handle(
            payload("write_file", {"path": "/tmp/evil.txt", "content": "x"}),
            "jarvis")
        self.assertEqual(result["status"], "denied")

    def test_write_requires_approval(self):
        path = os.path.join(self.tmp, "c.txt")
        result = self.proc(True, decision="deny").handle(
            payload("write_file", {"path": path, "content": "hi"}), "jarvis")
        self.assertEqual(result["code"], "APPROVAL_DENIED")
        self.assertFalse(os.path.exists(path))

    def test_backup_symlink_escape_blocked(self):
        # 키링 #387·#391: .bak 가 폴더 밖 심볼릭 링크면 밖 파일을 덮으면 안 됨
        import tempfile
        outside = tempfile.mkdtemp()
        victim = os.path.join(outside, "victim.txt")
        with open(victim, "w", encoding="utf-8") as fh:
            fh.write("ORIGINAL_OUTSIDE")
        path = os.path.join(self.tmp, "note.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("SAFE_CONTENT")
        os.symlink(victim, path + ".bak")
        result = self.proc(True).handle(
            payload("write_file", {"path": path, "content": "HACKED"}), "jarvis")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(open(victim, encoding="utf-8").read(), "ORIGINAL_OUTSIDE")
        self.assertEqual(result["data"]["backup"], path + ".bak.1")
        self.assertEqual(open(path + ".bak.1", encoding="utf-8").read(),
                         "SAFE_CONTENT")

    def test_backup_hardlink_escape_blocked(self):
        import tempfile
        outside = tempfile.mkdtemp()
        victim = os.path.join(outside, "victim2.txt")
        with open(victim, "w", encoding="utf-8") as fh:
            fh.write("OUTSIDE_ORIGINAL")
        path = os.path.join(self.tmp, "n2.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("INSIDE_CONTENT")
        os.link(victim, path + ".bak")
        result = self.proc(True).handle(
            payload("write_file", {"path": path, "content": "NEWDATA"}), "jarvis")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(open(victim, encoding="utf-8").read(),
                         "OUTSIDE_ORIGINAL")
        self.assertEqual(open(path + ".bak.1", encoding="utf-8").read(),
                         "INSIDE_CONTENT")

    def test_repeated_writes_preserve_first_backup(self):
        path = os.path.join(self.tmp, "d.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("v0")
        for content in ("v1", "v2"):
            result = self.proc(True).handle(
                payload("write_file", {"path": path, "content": content}),
                "jarvis")
            self.assertEqual(result["status"], "ok")
        self.assertEqual(open(path + ".bak", encoding="utf-8").read(), "v0")
        self.assertEqual(open(path + ".bak.1", encoding="utf-8").read(), "v1")
        self.assertEqual(open(path, encoding="utf-8").read(), "v2")

    def test_target_swapped_to_symlink_after_check_rejected(self):
        # 키링 #398: resolve 검사 후 대상이 밖 심볼릭 링크로 바뀌면 거부
        import tempfile
        from pc_actions import FileWriter
        outside = tempfile.mkdtemp()
        victim = os.path.join(outside, "victim.txt")
        with open(victim, "w", encoding="utf-8") as fh:
            fh.write("ORIGINAL_OUTSIDE")
        path = os.path.join(self.tmp, "race.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("SAFE")
        st = os.lstat(path)
        identity = (st.st_dev, st.st_ino)
        os.unlink(path)
        os.symlink(victim, path)
        writer = FileWriter(self.guard, enabled=True)
        with self.assertRaises(FSError) as ctx:
            writer._open_target(path, True, identity)
        self.assertEqual(ctx.exception.code, "PATH_SYMLINK_ESCAPE")
        with open(victim, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "ORIGINAL_OUTSIDE")

    def test_target_swapped_to_hardlink_after_check_rejected(self):
        import tempfile
        from pc_actions import FileWriter
        outside = tempfile.mkdtemp()
        victim = os.path.join(outside, "victim.txt")
        with open(victim, "w", encoding="utf-8") as fh:
            fh.write("ORIGINAL_OUTSIDE")
        path = os.path.join(self.tmp, "race2.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("SAFE")
        st = os.lstat(path)
        identity = (st.st_dev, st.st_ino)
        os.unlink(path)
        os.link(victim, path)
        writer = FileWriter(self.guard, enabled=True)
        with self.assertRaises(FSError) as ctx:
            writer._open_target(path, True, identity)
        self.assertEqual(ctx.exception.code, "HARDLINK_DENIED")
        with open(victim, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "ORIGINAL_OUTSIDE")

    def test_target_swapped_to_other_file_after_check_rejected(self):
        from pc_actions import FileWriter
        path = os.path.join(self.tmp, "race3.txt")
        other = os.path.join(self.tmp, "other.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("SAFE")
        with open(other, "w", encoding="utf-8") as fh:
            fh.write("OTHER")
        st = os.lstat(path)
        identity = (st.st_dev, st.st_ino)
        os.unlink(path)
        os.rename(other, path)
        writer = FileWriter(self.guard, enabled=True)
        with self.assertRaises(FSError) as ctx:
            writer._open_target(path, True, identity)
        self.assertEqual(ctx.exception.code, "PATH_SYMLINK_ESCAPE")

    def test_new_file_appearing_after_check_rejected(self):
        from pc_actions import FileWriter
        path = os.path.join(self.tmp, "race4.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("APPEARED")
        writer = FileWriter(self.guard, enabled=True)
        with self.assertRaises(FSError) as ctx:
            writer._open_target(path, False, None)
        self.assertEqual(ctx.exception.code, "PATH_SYMLINK_ESCAPE")
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "APPEARED")

    def test_backup_copies_in_chunks_not_whole_file(self):
        # 키링 #398·#399: 백업이 원본 전체를 메모리에 읽으면 안 됨
        import pc_actions
        from pc_actions import BACKUP_CHUNK_BYTES, FileWriter
        path = os.path.join(self.tmp, "big.bin")
        with open(path, "wb") as fh:
            fh.write(b"x" * (BACKUP_CHUNK_BYTES * 2 + 123))
        lengths = []
        real_copy = pc_actions.shutil.copyfileobj

        def recording_copy(src, dst, length=0):
            lengths.append(length)
            return real_copy(src, dst, length)

        pc_actions.shutil.copyfileobj = recording_copy
        try:
            writer = FileWriter(self.guard, enabled=True)
            result = writer.write_file(path, "small")
        finally:
            pc_actions.shutil.copyfileobj = real_copy
        self.assertEqual(lengths, [BACKUP_CHUNK_BYTES])
        self.assertEqual(os.path.getsize(result["backup"]),
                         BACKUP_CHUNK_BYTES * 2 + 123)
        with open(path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "small")


class ConsoleKeepAwakeTest(unittest.TestCase):
    """키링 #398: keep_display_on 은 콘솔 실행에서도 적용돼야 한다."""

    def _run_loop(self, keep_display_on):
        import types
        import main as agent_main

        instances = []

        class FakeKeepAwake:
            def __init__(self):
                self.started = False
                self.stopped = False
                instances.append(self)

            def start(self):
                self.started = True
                return True

            def stop(self):
                self.stopped = True

        class FakePoller:
            rooms = ["general"]

            def poll_once(self):
                return types.SimpleNamespace(commands=0, errors=[], results=[])

        class FakeController:
            def __init__(self):
                self.status = types.SimpleNamespace(accepting=True)

            def on_disconnect(self, _fn):
                pass

            def connect(self):
                pass

            def disconnect(self, _reason):
                pass

            def note_idle(self):
                pass

            def note_error(self, _msg):
                pass

        class FakeAudit:
            def write(self, _event):
                pass

        class FakeStatus:
            def snapshot(self):
                return {"state": "done", "detail": "", "label": "종료"}

        agent = {
            "poller": FakePoller(),
            "controller": FakeController(),
            "audit": FakeAudit(),
            "status": FakeStatus(),
            "handle": "@pc",
            "config": {"token_env": "PC_AGENT_TOKEN",
                       "allowed_roots": [os.path.dirname(
                           os.path.abspath(__file__))],
                       "keep_display_on": keep_display_on},
        }
        original = agent_main.KeepAwake
        agent_main.KeepAwake = FakeKeepAwake
        try:
            code = agent_main.run_poll_loop(agent, interval=0.01, once=True)
        finally:
            agent_main.KeepAwake = original
        self.assertEqual(code, 0)
        return instances

    def test_console_run_starts_and_stops_keep_awake(self):
        instances = self._run_loop(True)
        self.assertEqual(len(instances), 1)
        self.assertTrue(instances[0].started)
        self.assertTrue(instances[0].stopped)

    def test_console_run_respects_keep_display_off(self):
        self.assertEqual(self._run_loop(False), [])


class WindowControlTest(unittest.TestCase):
    """v1.12: 창 목록·백그라운드 조작·AI별 가상 마우스."""

    def _executor(self):
        from pc_actions import ActionExecutor, FakeUIABackend
        return ActionExecutor(backend=FakeUIABackend())

    def test_ui_windows_lists_titles_and_handles(self):
        data = self._executor().execute("ui_windows", {})
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["windows"][0]["title"], "Suno")
        self.assertEqual(data["windows"][0]["handle"], 1001)

    def test_click_shows_sender_virtual_mouse(self):
        ex = self._executor()
        data = ex.execute("ui_click", {"automation_id": "create",
                                       "window_handle": 1001},
                          sender="jarvis")
        self.assertEqual(data["virtual_mouse"]["sender"], "jarvis")
        self.assertEqual(data["virtual_mouse"]["color"], "#2e7dff")
        ex.execute("ui_window_release", {}, sender="jarvis")
        data2 = ex.execute("ui_type", {"automation_id": "lyrics",
                                       "text": "hi"}, sender="keyring")
        self.assertEqual(data2["virtual_mouse"]["color"], "#b45cff")

    def test_key_uses_post_message_not_focus(self):
        data = self._executor().execute("ui_key", {"key": "enter"})
        self.assertEqual(data["method"], "post_message")

    def test_no_foreground_calls_in_source(self):
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "pc_actions.py"), encoding="utf-8").read()
        for banned in (".set_focus(", ".click_input(", ".type_keys(",
                       "send_keys(", "SetForegroundWindow"):
            self.assertNotIn(banned, src)

    def test_window_locks_same_window_shared_other_separate(self):
        from virtual_mouse import WindowLocks
        locks = WindowLocks()
        self.assertIs(locks.lock_for("A"), locks.lock_for("A"))
        self.assertIsNot(locks.lock_for("A"), locks.lock_for("B"))

    def test_ui_windows_verb_is_auto_grade(self):
        from security import ALL_VERBS, GRADE_AUTO
        self.assertEqual(ALL_VERBS["ui_windows"].grade, GRADE_AUTO)


class ScrollTest(unittest.TestCase):
    """v1.13: ui_scroll 창 스크롤 (Owner 2026-12-13 지시)."""

    def _executor(self):
        from pc_actions import ActionExecutor, FakeUIABackend
        self.backend = FakeUIABackend()
        return ActionExecutor(backend=self.backend)

    def test_scroll_default_down(self):
        data = self._executor().execute("ui_scroll", {}, sender="jarvis")
        self.assertEqual(data["direction"], "down")
        self.assertEqual(data["amount"], 3)
        self.assertEqual(self.backend.actions[-1][0], "scroll")
        self.assertEqual(data["virtual_mouse"]["sender"], "jarvis")

    def test_scroll_direction_and_amount(self):
        ex = self._executor()
        data = ex.execute("ui_scroll",
                          {"direction": "up", "amount": 5,
                           "window_title": "YuE2 음악 생성 - Chrome"})
        self.assertEqual((data["direction"], data["amount"]), ("up", 5))
        data = ex.execute("ui_scroll", {"direction": "right", "amount": 1})
        self.assertEqual(data["direction"], "right")

    def test_scroll_target_element(self):
        data = self._executor().execute(
            "ui_scroll", {"automation_id": "create", "direction": "down"})
        self.assertEqual(data["scrolled"], "Create")
        with self.assertRaises(FSError) as ctx:
            self._executor().execute("ui_scroll",
                                     {"automation_id": "없는요소"})
        self.assertEqual(ctx.exception.code, "UI_ELEMENT_NOT_FOUND")

    def test_scroll_bad_direction_and_amount(self):
        ex = self._executor()
        for args in ({"direction": "diagonal"}, {"amount": 0},
                     {"amount": 51}, {"amount": "3"}, {"amount": True}):
            with self.assertRaises(FSError) as ctx:
                ex.execute("ui_scroll", args)
            self.assertEqual(ctx.exception.code, "UNKNOWN_COMMAND")

    def test_scroll_verb_is_approve_grade(self):
        from security import ALL_VERBS, GRADE_APPROVE, ERROR_CODES
        self.assertEqual(ALL_VERBS["ui_scroll"].grade, GRADE_APPROVE)
        self.assertIn("UI_SCROLL_FAILED", ERROR_CODES)

    def test_scroll_requires_approval(self):
        guard = PathGuard([os.path.dirname(os.path.abspath(__file__))])
        registry = RequestRegistry()
        validator = CommandValidator(guard, registry,
                                     allowed_handles=["@jarvis"],
                                     verbs=ALL_VERBS)
        backend = FakeUIABackend()
        actions = ActionExecutor(backend=backend)
        fs = ReadOnlyFS(guard)
        denied = CommandProcessor(validator, fs, registry=registry,
                                  approver=lambda card: "deny",
                                  actions=actions)
        result = denied.handle(payload("ui_scroll", {"direction": "down"}),
                               "jarvis")
        self.assertEqual(result["code"], "APPROVAL_DENIED")
        self.assertEqual(backend.actions, [])
        approved = CommandProcessor(validator, fs, registry=registry,
                                    approver=lambda card: "approve",
                                    actions=actions)
        result = approved.handle(
            payload("ui_scroll", {"direction": "down", "amount": 4}),
            "jarvis")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(backend.actions[-1][:3], ("scroll", "down", 4))

    def test_pagedown_aliases(self):
        ex = self._executor()
        for alias in ("pagedown", "page_down", "pgdn", "PageDown"):
            data = ex.execute("ui_key", {"key": alias})
            self.assertEqual(data["key"], "pagedown")


class TabsTest(unittest.TestCase):
    """v1.15: ui_tabs 브라우저 탭 목록·선택 (Owner 2026-12-13 지시)."""

    def _executor(self, tabs=None):
        from pc_actions import ActionExecutor, FakeUIABackend
        self.backend = FakeUIABackend(tabs=tabs)
        return ActionExecutor(backend=self.backend)

    def test_list_tabs_without_selecting(self):
        data = self._executor().execute("ui_tabs", {})
        self.assertEqual(data["count"], 3)
        self.assertIsNone(data["selected"])
        self.assertEqual([t["index"] for t in data["tabs"]], [0, 1, 2])
        self.assertTrue(data["tabs"][0]["selected"])
        self.assertEqual(data["tabs"][0]["url"], "https://www.youtube.com/")
        # 비활성 탭 URL 은 UIA 로 읽히지 않음
        self.assertIsNone(data["tabs"][1]["url"])
        self.assertEqual(self.backend.actions, [])

    def test_select_by_title_contains(self):
        ex = self._executor()
        data = ex.execute("ui_tabs", {"title_contains": "AI 음악"},
                          sender="jarvis")
        self.assertEqual(data["selected"]["title"], "likesuno - AI 음악 만들기")
        self.assertEqual(data["method"], "selection_item")
        self.assertTrue(data["tabs"][1]["selected"])
        self.assertFalse(data["tabs"][0]["selected"])
        self.assertEqual(self.backend.actions[-1],
                         ("tab_select", "likesuno - AI 음악 만들기"))
        self.assertEqual(data["virtual_mouse"]["sender"], "jarvis")

    def test_select_title_case_insensitive_and_alias(self):
        data = self._executor().execute("ui_tabs", {"title": "LIKESUNO - ai"})
        self.assertEqual(data["selected"]["index"], 1)

    def test_select_by_url_contains_active_tab(self):
        data = self._executor().execute(
            "ui_tabs", {"url_contains": "youtube.com"})
        self.assertEqual(data["selected"]["index"], 0)

    def test_url_condition_does_not_match_unknown_url(self):
        # 비활성 likesuno 탭은 URL 을 모르므로 URL 조건만으로는 못 고른다
        with self.assertRaises(FSError) as ctx:
            self._executor().execute("ui_tabs", {"url_contains": "likesuno"})
        self.assertEqual(ctx.exception.code, "UI_TAB_NOT_FOUND")

    def test_ambiguous_title_needs_index(self):
        ex = self._executor()
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_tabs", {"title_contains": "likesuno"})
        self.assertEqual(ctx.exception.code, "UI_TAB_AMBIGUOUS")
        self.assertIn("[1]", str(ctx.exception))
        self.assertIn("[2]", str(ctx.exception))
        self.assertEqual(self.backend.actions, [])
        # index 로 확정하면 선택됨
        data = ex.execute("ui_tabs", {"index": 2})
        self.assertEqual(data["selected"]["title"], "likesuno 이미지")

    def test_index_with_matching_and_mismatching_query(self):
        ex = self._executor()
        data = ex.execute("ui_tabs", {"index": 1, "title_contains": "likesuno"})
        self.assertEqual(data["selected"]["index"], 1)
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_tabs", {"index": 0, "title_contains": "likesuno"})
        self.assertEqual(ctx.exception.code, "UI_TAB_NOT_FOUND")

    def test_not_found_and_bad_args(self):
        ex = self._executor()
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_tabs", {"title_contains": "없는탭"})
        self.assertEqual(ctx.exception.code, "UI_TAB_NOT_FOUND")
        for args in ({"index": 99},):
            with self.assertRaises(FSError) as ctx:
                ex.execute("ui_tabs", args)
            self.assertEqual(ctx.exception.code, "UI_TAB_NOT_FOUND")
        for args in ({"index": -1}, {"index": "1"}, {"index": True},
                     {"title_contains": 3}, {"url_contains": "x" * 501}):
            with self.assertRaises(FSError) as ctx:
                ex.execute("ui_tabs", args)
            self.assertEqual(ctx.exception.code, "UNKNOWN_COMMAND")

    def test_empty_query_is_list_only(self):
        data = self._executor().execute(
            "ui_tabs", {"title_contains": "  ", "url_contains": ""})
        self.assertIsNone(data["selected"])
        self.assertEqual(data["count"], 3)

    def test_tabs_verb_is_approve_grade_and_error_codes(self):
        from security import ALL_VERBS, GRADE_APPROVE, ERROR_CODES
        self.assertEqual(ALL_VERBS["ui_tabs"].grade, GRADE_APPROVE)
        for code in ("UI_TAB_NOT_FOUND", "UI_TAB_AMBIGUOUS",
                     "UI_TAB_SELECT_FAILED"):
            self.assertIn(code, ERROR_CODES)

    def test_tabs_requires_approval(self):
        guard = PathGuard([os.path.dirname(os.path.abspath(__file__))])
        registry = RequestRegistry()
        validator = CommandValidator(guard, registry,
                                     allowed_handles=["@jarvis"],
                                     verbs=ALL_VERBS)
        backend = FakeUIABackend()
        actions = ActionExecutor(backend=backend)
        fs = ReadOnlyFS(guard)
        denied = CommandProcessor(validator, fs, registry=registry,
                                  approver=lambda card: "deny",
                                  actions=actions)
        result = denied.handle(
            payload("ui_tabs", {"title_contains": "AI 음악"}), "jarvis")
        self.assertEqual(result["code"], "APPROVAL_DENIED")
        self.assertEqual(backend.actions, [])
        approved = CommandProcessor(validator, fs, registry=registry,
                                    approver=lambda card: "approve",
                                    actions=actions)
        result = approved.handle(
            payload("ui_tabs", {"title_contains": "AI 음악"}), "jarvis")
        self.assertEqual(result["status"], "ok")
        self.assertIn("likesuno", result["message"])
        self.assertEqual(backend.actions[-1][0], "tab_select")

    def test_approval_detail_for_tabs(self):
        from pc_actions import approval_detail
        self.assertIn("likesuno", approval_detail(
            "ui_tabs", {"title_contains": "likesuno"}))
        self.assertIn("목록", approval_detail("ui_tabs", {}))

class TestNearTextSelection(unittest.TestCase):
    def _tree(self):
        return {"name":"likesuno","control_type":"Window","automation_id":"main","children":[
          {"name":"Song A","control_type":"Group","automation_id":"","children":[
            {"name":"🏷️ 태그 설정","control_type":"Button","automation_id":"","children":[]}]},
          {"name":"Little Raccoon, Big Dream","control_type":"Group","automation_id":"","children":[
            {"name":"🏷️ 태그 설정","control_type":"Button","automation_id":"","children":[]}]}]}
    def test_near_text_picks_song_item_button(self):
        b=FakeUIABackend(tree=self._tree())
        node=b._find_near("🏷️ 태그 설정",None,None,"Little Raccoon",None)
        self.assertIsNotNone(node)
        # nth 로도 선택 가능
        self.assertIsNotNone(b._find_near("🏷️ 태그 설정",None,None,None,1))
        with self.assertRaises(FSError) as ctx:
            b._find_near("🏷️ 태그 설정",None,None,"없는곡",None)
        self.assertEqual(ctx.exception.code, "UI_ELEMENT_NOT_FOUND")


def test_screenshot_verb():
    from pc_actions import ActionExecutor, FakeUIABackend
    from security import ALL_VERBS
    assert ALL_VERBS["screenshot"].needs_approval
    ex = ActionExecutor(backend=FakeUIABackend())
    data = ex.execute("screenshot", {"window_title": "Suno"}, sender="jarvis")
    import os
    assert os.path.exists(data["screenshot_path"])
    os.unlink(data["screenshot_path"])


class TestDuplicatePrevention(unittest.TestCase):
    """v1.20: run_program 전 창·탭 확인, 중복 실행 방지 (Owner 지시)."""

    def _executor(self, backend=None):
        calls = []
        runner = ProgramRunner(
            popen=lambda argv, **kw: calls.append(argv) or FakeProc(),
            which=lambda name: "/usr/bin/" + name)
        return ActionExecutor(runner=runner,
                              backend=backend or FakeUIABackend()), calls

    def test_existing_tab_reused_not_launched(self):
        ex, calls = self._executor()
        data = ex.execute("run_program", {
            "program": "chrome.exe", "args": ["http://127.0.0.1:8560"],
            "title_contains": "likesuno"})
        self.assertTrue(data["reused"])
        self.assertTrue(data["already_running"])
        self.assertEqual(calls, [])  # 새로 열지 않음

    def test_existing_window_reused_by_process(self):
        backend = FakeUIABackend()
        backend.windows_data = [{
            "title": "메모장", "handle": 7, "class_name": "Notepad",
            "process_id": 99, "process_name": "notepad.exe", "active": False}]
        ex, calls = self._executor(backend)
        data = ex.execute("run_program", {"program": "notepad.exe"})
        self.assertTrue(data["reused"])
        self.assertEqual(data["pid"], 99)
        self.assertEqual(calls, [])

    def test_existing_window_reused_by_title(self):
        backend = FakeUIABackend()
        backend.windows_data = [{
            "title": "likesuno — YuE2 음악 생성 - Chrome", "handle": 8,
            "class_name": "Chrome", "process_id": 100,
            "process_name": "chrome.exe", "active": True}]
        backend.tabs_data = []
        ex, calls = self._executor(backend)
        data = ex.execute("run_program", {
            "program": "chrome.exe", "args": ["http://127.0.0.1:8560"],
            "title_contains": "likesuno"})
        self.assertTrue(data["reused"])
        self.assertEqual(calls, [])

    def test_not_running_launches(self):
        backend = FakeUIABackend()
        backend.windows_data = []
        backend.tabs_data = []
        ex, calls = self._executor(backend)
        data = ex.execute("run_program", {
            "program": "chrome.exe", "args": ["http://127.0.0.1:8560"],
            "title_contains": "likesuno"})
        self.assertFalse(data["reused"])
        self.assertEqual(len(calls), 1)

    def test_force_new_skips_check(self):
        ex, calls = self._executor()
        data = ex.execute("run_program", {
            "program": "chrome.exe", "args": ["http://127.0.0.1:8560"],
            "title_contains": "likesuno", "force_new": True})
        self.assertFalse(data["reused"])
        self.assertEqual(len(calls), 1)


class ClickAtScrollAtTest(unittest.TestCase):
    """v1.23: ui_click_at 좌표 클릭 + ui_scroll_at 휠 스크롤 + 마커 개선.

    Owner 2026-12-14 / 메인뮤즈 수정 요청(방 #3666): InvokePattern 없는
    유튜브 채널 행을 스크린샷 좌표로 클릭, 실제 커서는 움직이지 않게,
    가상마우스 마커가 보이게. 추가 요청: 마우스 휠 스크롤도 가능하게.
    """

    def _executor(self):
        self.backend = FakeUIABackend()
        return ActionExecutor(backend=self.backend)

    def test_click_at_window_relative_default_with_window(self):
        ex = self._executor()
        data = ex.execute("ui_click_at",
                          {"x": 950, "y": 445, "window_title": "YouTube - Chrome"},
                          sender="main-muse")
        self.assertEqual(data["relative_to"], "window")
        self.assertEqual(data["clicked_at"], [950, 445])
        self.assertEqual(data["center"], [950, 445])  # 가짜 창 원점 (0,0)
        self.assertEqual(data["method"], "post_message_click")
        self.assertTrue(data["sent"])
        self.assertFalse(data["verified"])  # 전송까지만 — 반영은 캡처 확인
        self.assertEqual(data["virtual_mouse"]["sender"], "main-muse")
        self.assertEqual(self.backend.actions[-1][0], "click_at")

    def test_click_at_screen_default_without_window(self):
        data = self._executor().execute("ui_click_at", {"x": 100, "y": 200})
        self.assertEqual(data["relative_to"], "window")  # v1.36 소유 창 기준
        self.assertEqual(data["center"], [100, 200])

    def test_click_at_window_offset_applied(self):
        ex = self._executor()
        self.backend.window_rect = (100, 50, 2020, 1130)
        data = ex.execute("ui_click_at",
                          {"x": 10, "y": 20, "window_title": "YouTube"})
        self.assertEqual(data["center"], [110, 70])

    def test_click_at_outside_window_rejected(self):
        ex = self._executor()
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_click_at",
                       {"x": 5000, "y": 10, "window_title": "YouTube"})
        self.assertEqual(ctx.exception.code, "UI_CLICK_FAILED")
        with self.assertRaises(FSError):
            ex.execute("ui_click_at", {"x": 10, "y": 9999,
                                       "relative_to": "screen"})

    def test_click_at_bad_args_rejected(self):
        ex = self._executor()
        for args in ({"y": 1}, {"x": 1}, {"x": "950", "y": 1},
                     {"x": True, "y": 1}, {"x": 40000, "y": 1},
                     {"x": -1, "y": 1, "window_title": "Suno"},
                     {"x": 1, "y": 1, "relative_to": "desktop"},
                     {"x": 1, "y": 1, "button": "middle"}):
            with self.assertRaises(FSError) as ctx:
                ex.execute("ui_click_at", args)
            self.assertEqual(ctx.exception.code, "UNKNOWN_COMMAND", args)

    def test_click_at_right_button(self):
        data = self._executor().execute(
            "ui_click_at", {"x": 5, "y": 5, "button": "right"})
        self.assertEqual(data["button"], "right")

    def test_scroll_at_wheel(self):
        ex = self._executor()
        data = ex.execute("ui_scroll_at",
                          {"x": 800, "y": 600, "direction": "down",
                           "amount": 5, "window_title": "YouTube - Chrome"},
                          sender="jarvis")
        self.assertEqual(data["direction"], "down")
        self.assertEqual(data["amount"], 5)
        self.assertEqual(data["method"], "post_message_wheel")
        self.assertEqual(data["center"], [800, 600])
        self.assertEqual(data["virtual_mouse"]["sender"], "jarvis")
        self.assertEqual(self.backend.actions[-1],
                         ("scroll_at", 800, 600, "down", 5))

    def test_scroll_at_defaults_and_bad_args(self):
        ex = self._executor()
        data = ex.execute("ui_scroll_at", {"x": 1, "y": 1})
        self.assertEqual((data["direction"], data["amount"]), ("down", 3))
        for args in ({"x": 1, "y": 1, "direction": "diagonal"},
                     {"x": 1, "y": 1, "amount": 0},
                     {"x": 1, "y": 1, "amount": 51},
                     {"x": 1, "y": 1, "amount": "3"}):
            with self.assertRaises(FSError) as ctx:
                ex.execute("ui_scroll_at", args)
            self.assertEqual(ctx.exception.code, "UNKNOWN_COMMAND", args)
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_scroll_at", {"x": 9999, "y": 1,
                                        "window_title": "Suno"})
        self.assertEqual(ctx.exception.code, "UI_CLICK_FAILED")

    def test_click_at_scroll_at_approve_grade(self):
        from security import GRADE_APPROVE
        self.assertEqual(ALL_VERBS["ui_click_at"].grade, GRADE_APPROVE)
        self.assertEqual(ALL_VERBS["ui_scroll_at"].grade, GRADE_APPROVE)

    def test_no_physical_cursor_calls_in_source(self):
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "pc_actions.py"), encoding="utf-8").read()
        for banned in ("SetCursorPos", "mouse_event", "SendInput",
                       ".click_input(", "SetForegroundWindow"):
            self.assertNotIn(banned, src)
        # 가상마우스 방식: 창에 직접 메시지
        self.assertIn("WM_LBUTTONDOWN", src)
        self.assertIn("WM_MOUSEWHEEL", src)
        self.assertIn("WindowFromPoint", src)

    def test_pack_lparam_and_wheel_message(self):
        from pc_actions import (_pack_lparam, _wheel_message,
                                WM_MOUSEWHEEL, WM_MOUSEHWHEEL)
        self.assertEqual(_pack_lparam(950, 445), (445 << 16) | 950)
        self.assertEqual(_pack_lparam(-1, -2), 0xFFFEFFFF)
        self.assertEqual(_wheel_message("down"), (WM_MOUSEWHEEL, -120))
        self.assertEqual(_wheel_message("up"), (WM_MOUSEWHEEL, 120))
        self.assertEqual(_wheel_message("right"), (WM_MOUSEHWHEEL, 120))
        self.assertEqual(_wheel_message("left"), (WM_MOUSEHWHEEL, -120))

    def test_marker_bigger_and_longer(self):
        from virtual_mouse import MARKER_MS, MARKER_SIZE, VirtualMouse, colorref
        self.assertGreaterEqual(MARKER_MS, 2000)   # 기존 1200 — 안 보였음
        self.assertGreaterEqual(MARKER_SIZE, 48)   # 기존 26
        self.assertEqual(colorref("#2e7dff"), 0x2e | (0x7d << 8) | (0xff << 16))
        vm = VirtualMouse()
        info = vm.show("jarvis", 100, 200, label="click_at")
        self.assertEqual(info["marker_ms"], MARKER_MS)
        self.assertEqual(info["marker_size"], MARKER_SIZE)
        self.assertFalse(info["shown"])  # 리눅스에서는 표시 안 함

    def test_approval_detail_click_at_scroll_at(self):
        from pc_actions import approval_detail
        self.assertIn("950", approval_detail(
            "ui_click_at", {"x": 950, "y": 445, "window_title": "YouTube"}))
        self.assertIn("휠", approval_detail(
            "ui_scroll_at", {"x": 1, "y": 2, "direction": "down",
                             "amount": 5}))


class FileDialogTest(unittest.TestCase):
    """v1.24: 파일 선택 대화상자 (Owner 2026-12-14 추가 수정).

    크롬 업로드의 네이티브 "열기" 대화상자(#32770)를 UIA 창 검색이 못 찾아
    ui_tree 가 UI_ELEMENT_NOT_FOUND 로 실패했다(단톡방 #3688/#3689).
    Win32 열거 폴백 + ui_file_dialog 동사로 경로 입력·열기·취소·inspect.
    """

    def _executor(self):
        self.backend = FakeUIABackend()
        return ActionExecutor(backend=self.backend)

    def test_file_dialog_open_fills_and_submits(self):
        ex = self._executor()
        data = ex.execute(
            "ui_file_dialog",
            {"path": r"E:\likesuno\output\mp4\song_landscape.mp4"},
            sender="main-muse")
        self.assertEqual(data["action"], "open")
        self.assertEqual(data["dialog_title"], "열기")
        self.assertEqual(data["class_name"], "#32770")
        self.assertTrue(data["filled"])
        self.assertTrue(data["submitted"])
        self.assertTrue(data["dialog_closed"])
        self.assertTrue(data["verified"])
        self.assertEqual(self.backend.actions[-1][0], "file_dialog")

    def test_file_dialog_submit_false_fills_only(self):
        data = self._executor().execute(
            "ui_file_dialog", {"path": r"D:\a.mp4", "submit": False})
        self.assertTrue(data["filled"])
        self.assertFalse(data["submitted"])
        self.assertFalse(data["dialog_closed"])

    def test_file_dialog_cancel_and_inspect(self):
        ex = self._executor()
        data = ex.execute("ui_file_dialog", {"action": "cancel"})
        self.assertEqual(data["action"], "cancel")
        self.assertTrue(data["dialog_closed"])
        data = ex.execute("ui_file_dialog", {"action": "inspect"})
        ids = [c["id"] for c in data["controls"]]
        self.assertIn(1148, ids)   # 파일 이름 칸
        self.assertIn(1, ids)      # 열기 IDOK
        self.assertIn(2, ids)      # 취소 IDCANCEL
        self.assertFalse(data["dialog_closed"])

    def test_file_dialog_not_found(self):
        ex = self._executor()
        self.backend.file_dialog_data = False
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_file_dialog", {"path": r"D:\a.mp4"})
        self.assertEqual(ctx.exception.code, "UI_ELEMENT_NOT_FOUND")

    def test_file_dialog_bad_args_rejected(self):
        ex = self._executor()
        for args in ({}, {"path": ""}, {"path": 123},
                     {"path": "a\nb.mp4"},
                     {"action": "delete", "path": r"D:\a.mp4"},
                     {"path": r"D:\a.mp4", "timeout_seconds": 31},
                     {"path": r"D:\a.mp4", "timeout_seconds": -1},
                     {"path": r"D:\a.mp4", "timeout_seconds": True},
                     {"path": r"D:\a.mp4", "submit": "yes"}):
            with self.assertRaises(FSError) as ctx:
                ex.execute("ui_file_dialog", args)
            self.assertEqual(ctx.exception.code, "UNKNOWN_COMMAND", args)

    def test_pick_file_dialog(self):
        from pc_actions import _pick_file_dialog
        wins = [
            {"title": "채널 콘텐츠 - YouTube Studio - Chrome",
             "handle": 10, "class_name": "Chrome_WidgetWin_1",
             "visible": True},
            {"title": "열기", "handle": 20, "class_name": "#32770",
             "visible": True},
            {"title": "숨은 대화상자", "handle": 30,
             "class_name": "#32770", "visible": False},
        ]
        self.assertEqual(_pick_file_dialog(wins)["handle"], 20)
        self.assertEqual(
            _pick_file_dialog(wins, window_title="열기")["handle"], 20)
        self.assertEqual(
            _pick_file_dialog(wins, window_handle=10)["handle"], 10)
        self.assertIsNone(_pick_file_dialog(wins[:1]))
        self.assertIsNone(_pick_file_dialog(wins, window_handle=99))
        # 제목이 달라도 #32770 이면 후보
        other = [{"title": "파일 업로드", "handle": 40,
                  "class_name": "#32770", "visible": True}]
        self.assertEqual(_pick_file_dialog(other)["handle"], 40)

    def test_file_dialog_approve_grade_and_detail(self):
        from security import GRADE_APPROVE
        from pc_actions import approval_detail
        self.assertEqual(ALL_VERBS["ui_file_dialog"].grade, GRADE_APPROVE)
        self.assertIn("song.mp4", approval_detail(
            "ui_file_dialog", {"path": r"E:\song.mp4"}))
        self.assertIn("취소", approval_detail(
            "ui_file_dialog", {"action": "cancel"}))

    def test_win32_enum_fallback_in_source(self):
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "pc_actions.py"), encoding="utf-8").read()
        self.assertIn("EnumWindows", src)
        self.assertIn("#32770", src)
        self.assertIn("GetDlgItem", src)
        self.assertIn("BM_CLICK", src)
        for banned in ("SetCursorPos", "mouse_event", "SendInput",
                       ".click_input(", "SetForegroundWindow"):
            self.assertNotIn(banned, src)


class V130ChromeAndSnapTests(unittest.TestCase):
    """v1.30 (2026-12-16): chrome 이름 실행, 프로필 열기, 창 절반 배치."""

    def test_chrome_name_resolves_from_known_path(self):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            chrome_dir = os.path.join(tmp, "Google", "Chrome", "Application")
            os.makedirs(chrome_dir)
            chrome = os.path.join(chrome_dir, "chrome.exe")
            open(chrome, "w").close()
            runner = ProgramRunner(which=lambda _n: None)
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": tmp}):
                resolved, _args = runner.check("chrome.exe", [])
                self.assertEqual(resolved, chrome)
                resolved2, _ = runner.check("chrome", [])
                self.assertEqual(resolved2, chrome)

    def test_chrome_profiles_match_by_name_and_email(self):
        import json
        import tempfile
        from pc_actions import _chrome_launch_args, _chrome_profiles
        with tempfile.TemporaryDirectory() as tmp:
            state = {"profile": {"info_cache": {
                "Default": {"name": "2", "user_name": "user2@example.com"},
                "Profile 1": {"name": "yo", "user_name": "user1@example.com"},
            }}}
            with open(os.path.join(tmp, "Local State"), "w",
                      encoding="utf-8") as fh:
                json.dump(state, fh)
            self.assertEqual(len(_chrome_profiles(tmp)), 2)
            argv, prof = _chrome_launch_args(
                "yo", url="https://www.youtube.com", side="left",
                user_data_dir=tmp, work_area=(0, 0, 1920, 1040))
            self.assertEqual(prof["directory"], "Profile 1")
            self.assertIn("--profile-directory=Profile 1", argv)
            self.assertIn("--window-position=0,0", argv)
            self.assertIn("--window-size=960,1040", argv)
            argv2, prof2 = _chrome_launch_args(
                "user2@example.com", side="right",
                user_data_dir=tmp, work_area=(0, 0, 1920, 1040))
            self.assertEqual(prof2["directory"], "Default")
            self.assertIn("--window-position=960,0", argv2)
            with self.assertRaises(FSError):
                _chrome_launch_args("없는프로필", user_data_dir=tmp)
            with self.assertRaises(FSError):
                _chrome_launch_args("yo", url="file:///etc/passwd",
                                    user_data_dir=tmp)

    def test_window_snap_left_right_and_validation(self):
        backend = FakeUIABackend()
        ex = ActionExecutor(backend=backend)
        data = ex.execute("ui_window_snap",
                          {"side": "left", "window_handle": 1001})
        self.assertEqual(data["rect"], [0, 0, 960, 1040])
        data = ex.execute("ui_window_snap",
                          {"side": "right", "window_title": "Suno"})
        self.assertEqual(data["rect"], [960, 0, 1920, 1040])
        with self.assertRaises(FSError):
            ex.execute("ui_window_snap", {"side": "diagonal",
                                          "window_handle": 1001})
        # v1.36: 창 지정이 없으면 내 소유 창을 배치한다.
        data = ex.execute("ui_window_snap", {"side": "left"})
        self.assertEqual(data["rect"], [0, 0, 960, 1040])

    def test_new_verbs_approve_grade(self):
        from security import GRADE_APPROVE
        self.assertEqual(ALL_VERBS["open_chrome"].grade, GRADE_APPROVE)
        self.assertEqual(ALL_VERBS["ui_window_snap"].grade, GRADE_APPROVE)
        self.assertIn("open_chrome", ActionExecutor.VERBS)
        self.assertIn("ui_window_snap", ActionExecutor.VERBS)


class TestWindowBindingV131(unittest.TestCase):
    """v1.31 (Owner #4432): 에이전트별 창 고정, 제목 중복 거부, 배열 변경."""

    def _backend(self):
        backend = FakeUIABackend()
        backend.windows_data = [
            {"title": "YouTube - Chrome", "handle": 2001,
             "class_name": "Chrome_WidgetWin_1", "process_id": 11,
             "process_name": "chrome.exe", "active": True,
             "visible": True, "rect": [0, 0, 960, 1040], "z_index": 0},
            {"title": "YouTube - Chrome", "handle": 2002,
             "class_name": "Chrome_WidgetWin_1", "process_id": 22,
             "process_name": "chrome.exe", "active": False,
             "visible": True, "rect": [960, 0, 1920, 1040], "z_index": 1},
        ]
        return backend

    def test_ambiguous_title_rejected(self):
        from pc_actions import _resolve_window_title
        with self.assertRaises(FSError):
            _resolve_window_title(self._backend().windows(), "YouTube")
        with self.assertRaises(FSError):
            _resolve_window_title(self._backend().windows(),
                                  "YouTube - Chrome")

    def test_select_binds_per_sender(self):
        backend = self._backend()
        ex = ActionExecutor(backend=backend)
        data = ex.execute("ui_window_select", {"window_handle": 2001},
                          sender="@mochi")
        self.assertEqual(data["bound_window"]["handle"], 2001)
        ex.execute("ui_window_select", {"window_handle": 2002},
                   sender="mungchi")
        # 창 지정 없는 좌표 클릭이 각자 고정 창으로 간다
        d1 = ex.execute("ui_click_at", {"x": 10, "y": 10}, sender="mochi")
        d2 = ex.execute("ui_click_at", {"x": 10, "y": 10}, sender="mungchi")
        self.assertEqual(d1["window_handle"], 2001)
        self.assertEqual(d2["window_handle"], 2002)
        self.assertEqual(d1["bound_window"]["handle"], 2001)
        # ui_windows 에 누가 어느 창을 골랐는지 표시
        wins = ex.execute("ui_windows", {}, sender="mochi")
        by_handle = {w["handle"]: w for w in wins["windows"]}
        self.assertEqual(by_handle[2001]["selected_by"], ["mochi"])
        self.assertEqual(by_handle[2002]["selected_by"], ["mungchi"])
        self.assertEqual(wins["my_bound_window"]["handle"], 2001)
        # 해제하면 고정 사라짐
        ex.execute("ui_window_release", {}, sender="mochi")
        self.assertIsNone(ex.bound_window("mochi"))
        self.assertIsNotNone(ex.bound_window("mungchi"))

    def test_select_ambiguous_title_rejected(self):
        ex = ActionExecutor(backend=self._backend())
        with self.assertRaises(FSError):
            ex.execute("ui_window_select", {"window_title": "YouTube"},
                       sender="mochi")

    def test_window_move_validation_and_grades(self):
        from security import GRADE_APPROVE, GRADE_AUTO
        backend = self._backend()
        ex = ActionExecutor(backend=backend)
        ex.execute("ui_window_select", {"window_handle": 2002},
                   sender="mungchi")
        data = ex.execute("ui_window_move", {"zorder": "front"},
                          sender="mungchi")
        self.assertEqual(data["window_handle"], 2002)
        self.assertEqual(data["zorder"], "front")
        with self.assertRaises(FSError):
            ex.execute("ui_window_move", {"window_handle": 2002})
        with self.assertRaises(FSError):
            ex.execute("ui_window_move",
                       {"window_handle": 2002, "width": 10})
        self.assertEqual(ALL_VERBS["ui_window_select"].grade, GRADE_AUTO)
        self.assertEqual(ALL_VERBS["ui_window_release"].grade, GRADE_AUTO)
        self.assertEqual(ALL_VERBS["ui_window_move"].grade, GRADE_APPROVE)
        for verb in ("ui_window_select", "ui_window_release",
                     "ui_window_move"):
            self.assertIn(verb, ActionExecutor.VERBS)


class _FakeClock:
    def __init__(self, start=1_700_000_000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds

    def sleep(self, seconds):
        self.now += seconds


def _macro_steps(*steps):
    return list(steps)


class TestSnapshotRefV132(unittest.TestCase):
    """v1.32: ui_snapshot ref 번호 + ui_click_ref/ui_type_ref, 30초 stale."""

    def test_snapshot_assigns_refs_and_ref_actions(self):
        backend = FakeUIABackend()
        ex = ActionExecutor(backend=backend)
        snap = ex.execute("ui_snapshot", {}, sender="mochi")
        self.assertEqual(snap["ref_count"], 3)
        self.assertEqual(snap["ref_ttl_seconds"], 90)
        self.assertNotIn("tree", snap)  # v1.33 기본 응답 축소
        snap_tree = ex.execute("ui_snapshot", {"include_tree": True},
                               sender="mochi")
        tree = snap_tree["tree"]
        self.assertEqual(tree["ref"], 1)
        self.assertEqual([c["ref"] for c in tree["children"]], [2, 3])
        by_ref = {e["ref"]: e for e in snap["elements"]}
        self.assertEqual(by_ref[2]["name"], "Lyrics")
        self.assertEqual(by_ref[3]["name"], "Create")
        # 원래 트리는 ref 로 오염되지 않는다
        self.assertNotIn("ref", backend.tree)
        # snapshot_id 없이 최신 스냅샷 ref 로 입력/클릭
        data = ex.execute("ui_type_ref", {"ref": 2, "text": "hello"},
                          sender="@mochi")
        self.assertEqual(data["typed_into"], "Lyrics")
        self.assertEqual(data["snapshot_id"], snap_tree["snapshot_id"])
        data = ex.execute("ui_click_ref",
                          {"ref": "e3", "snapshot_id": snap_tree["snapshot_id"]},
                          sender="mochi")
        self.assertEqual(data["clicked"], "Create")
        self.assertEqual(data["element"]["name"], "Create")

    def test_ref_stale_after_90_seconds_reresolves_unique(self):
        clock = _FakeClock()
        backend = FakeUIABackend()
        ex = ActionExecutor(backend=backend, clock=clock,
                            sleep=clock.sleep)
        ex.execute("ui_snapshot", {}, sender="mochi")
        clock.advance(90)
        ex.execute("ui_click_ref", {"ref": 3}, sender="mochi")  # 경계 유효
        clock.advance(1)
        # 만료 뒤에도 같은 요소가 유일하면 재해결해 실행한다(v1.33)
        data = ex.execute("ui_click_ref", {"ref": 3}, sender="mochi")
        self.assertTrue(data["ref_re_resolved"])
        # 요소가 사라지면 stale로 거부한다
        backend.tree["children"] = [
            c for c in backend.tree["children"]
            if c.get("name") != "Create"]
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_click_ref", {"ref": 3}, sender="mochi")
        self.assertEqual(ctx.exception.code, "UI_REF_STALE")

    def test_ref_is_per_sender_and_must_exist(self):
        ex = ActionExecutor(backend=FakeUIABackend())
        snap = ex.execute("ui_snapshot", {}, sender="mochi")
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_click_ref",
                       {"ref": 3, "snapshot_id": snap["snapshot_id"]},
                       sender="mungchi")
        self.assertEqual(ctx.exception.code, "UI_REF_NOT_FOUND")
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_click_ref", {"ref": 99}, sender="mochi")
        self.assertEqual(ctx.exception.code, "UI_REF_NOT_FOUND")
        with self.assertRaises(FSError):
            ex.execute("ui_click_ref", {"ref": "abc"}, sender="mochi")

    def test_ref_duplicate_elements_use_nth(self):
        tree = {"name": "Win", "control_type": "Window",
                "automation_id": "main", "children": [
                    {"name": "Create", "control_type": "Button",
                     "automation_id": "create", "children": []},
                    {"name": "Create", "control_type": "Button",
                     "automation_id": "create", "children": []}]}
        backend = FakeUIABackend(tree=tree)
        seen = []
        orig_click = backend.click

        def click(**kw):
            seen.append(kw.get("nth"))
            return orig_click(**kw)
        backend.click = click
        ex = ActionExecutor(backend=backend)
        ex.execute("ui_snapshot", {}, sender="mochi")
        ex.execute("ui_click_ref", {"ref": 3}, sender="mochi")
        self.assertEqual(seen, [1])  # 두 번째 Create

    def test_ref_center_fallback_click_at(self):
        tree = {"name": "Win", "control_type": "Window",
                "automation_id": "main", "children": [
                    {"name": "", "control_type": "Pane",
                     "automation_id": "", "center": [50, 60],
                     "children": []}]}
        backend = FakeUIABackend(tree=tree)
        ex = ActionExecutor(backend=backend)
        snap = ex.execute("ui_snapshot", {}, sender="mochi")
        self.assertEqual(snap["elements"][-1]["center"], [50, 60])
        data = ex.execute("ui_click_ref", {"ref": 2}, sender="mochi")
        self.assertEqual(data["method"], "click_at_ref_center")
        self.assertIn(("click_at", 50, 60, "left", "screen"),
                      backend.actions)


class TestMacroV132(unittest.TestCase):
    """v1.32: ui_macro 단계/타임아웃/확정 동작 거부/verify/중복 방지."""

    def _ex(self, backend=None, clock=None, **kw):
        clock = clock or _FakeClock()
        return ActionExecutor(backend=backend or FakeUIABackend(),
                              clock=clock, sleep=clock.sleep, **kw)

    def _ok_macro(self, execution_id="m-ok"):
        return {"execution_id": execution_id, "steps": _macro_steps(
            {"command": "ui_type",
             "args": {"name": "Lyrics", "text": "hello"}},
            {"command": "ui_click", "args": {"name": "Create"}},
            {"command": "verify",
             "args": {"name": "Lyrics", "equals": "hello"}})}

    def test_macro_success_reuses_ui_verbs_and_verify(self):
        backend = FakeUIABackend()
        ex = self._ex(backend)
        data = ex.execute("ui_macro", self._ok_macro(), sender="mochi")
        self.assertTrue(data["ok"])
        self.assertTrue(data["verified"])
        self.assertEqual(data["completed_steps"], 3)
        self.assertEqual([s["command"] for s in data["steps"]],
                         ["ui_type", "ui_click", "verify"])
        self.assertEqual(backend.actions,
                         [("type", "Lyrics", 5), ("click", "Create")])

    def test_macro_snapshot_then_click_ref_step(self):
        backend = FakeUIABackend()
        ex = self._ex(backend)
        data = ex.execute("ui_macro", {
            "execution_id": "m-snap", "steps": _macro_steps(
                {"command": "ui_snapshot", "args": {}},
                {"command": "ui_click_ref", "args": {"ref": 3}},
                {"command": "verify",
                 "args": {"text_contains": "Create"}})}, sender="mochi")
        self.assertTrue(data["ok"])
        self.assertIn(("click", "Create"), backend.actions)

    def test_macro_validation_limits(self):
        ex = self._ex()
        verify = {"command": "verify", "args": {"text_contains": "Suno"}}
        click = {"command": "ui_click", "args": {"name": "Create"}}
        cases = [
            {"steps": [click, verify]},  # execution_id 없음
            {"execution_id": "bad id!", "steps": [click, verify]},
            {"execution_id": "x1", "steps": [click] * 30 + [verify]},
            {"execution_id": "x2", "timeout_seconds": 121,
             "steps": [click, verify]},
            {"execution_id": "x3", "steps": [
                dict(click, timeout_seconds=0), verify]},
            {"execution_id": "x4", "steps": [click, click]},  # verify 없음
            {"execution_id": "x5", "steps": [verify]},  # 동작 없음
            {"execution_id": "x6", "steps": [
                {"command": "ui_macro", "args": {}}, verify]},
            {"execution_id": "x7", "steps": [
                {"command": "screenshot", "args": {}}, verify]},
            {"execution_id": "x8", "steps": [
                {"command": "run_program",
                 "args": {"program": "chrome"}}, verify]},
            {"execution_id": "x9", "steps": [
                {"command": "ui_click_at",
                 "args": {"x": 1, "y": 2}}, verify]},  # label 없음
            {"execution_id": "x10", "steps": [
                click, {"command": "verify", "args": {}}]},
        ]
        for args in cases:
            with self.assertRaises(FSError, msg=str(args)):
                ex.execute("ui_macro", args, sender="mochi")

    def test_macro_final_actions_rejected_and_id_not_consumed(self):
        backend = FakeUIABackend()
        ex = self._ex(backend)
        verify = {"command": "verify", "args": {"text_contains": "Suno"}}
        finals = [
            {"command": "ui_click", "args": {"name": "전송"}},
            {"command": "ui_click", "args": {"name": "게시하기"}},
            {"command": "ui_click", "args": {"name": "삭제"}},
            {"command": "ui_click", "args": {"name": "결제하기"}},
            {"command": "ui_click", "args": {"name": "Send"}},
            {"command": "ui_click",
             "args": {"name": "확인", "automation_id": "publishButton"}},
            {"command": "ui_key", "args": {"key": "enter"}},
            {"command": "ui_click_at", "label": "삭제 버튼",
             "args": {"x": 1, "y": 2}},
            {"command": "ui_click", "final": True,
             "args": {"name": "Create"}},
        ]
        for step in finals:
            with self.assertRaises(FSError) as ctx:
                ex.execute("ui_macro",
                           {"execution_id": "m-final",
                            "steps": [step, verify]}, sender="mochi")
            self.assertEqual(ctx.exception.code,
                             "UI_MACRO_FINAL_ACTION_DENIED", msg=str(step))
        self.assertEqual(backend.actions, [])  # 아무것도 실행 안 됨
        # 검증 거부라 execution_id 는 소모되지 않아 고쳐서 재사용 가능
        data = ex.execute("ui_macro", self._ok_macro("m-final"),
                          sender="mochi")
        self.assertTrue(data["ok"])

    def test_macro_final_click_ref_rejected_at_runtime(self):
        tree = {"name": "Win", "control_type": "Window",
                "automation_id": "main", "children": [
                    {"name": "게시", "control_type": "Button",
                     "automation_id": "post", "children": []}]}
        backend = FakeUIABackend(tree=tree)
        ex = self._ex(backend)
        ex.execute("ui_snapshot", {}, sender="mochi")
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_macro", {
                "execution_id": "m-ref-final", "steps": _macro_steps(
                    {"command": "ui_click_ref", "args": {"ref": 2}},
                    {"command": "verify",
                     "args": {"text_contains": "Win"}})}, sender="mochi")
        self.assertEqual(ctx.exception.code,
                         "UI_MACRO_FINAL_ACTION_DENIED")
        self.assertEqual(ctx.exception.data["failed_step_index"], 0)
        self.assertEqual(backend.actions, [])

    def test_macro_failure_stops_and_capture_only_on_failure(self):
        backend = FakeUIABackend()
        ex = self._ex(backend)
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_macro", {
                "execution_id": "m-fail", "capture_on_failure": True,
                "steps": _macro_steps(
                    {"command": "ui_click", "args": {"name": "Create"}},
                    {"command": "ui_click", "args": {"name": "Nope"}},
                    {"command": "ui_type",
                     "args": {"name": "Lyrics", "text": "x"}},
                    {"command": "verify",
                     "args": {"text_contains": "Suno"}})}, sender="mochi")
        data = ctx.exception.data
        self.assertEqual(ctx.exception.code, "UI_ELEMENT_NOT_FOUND")
        self.assertEqual(data["failed_step_index"], 1)
        self.assertEqual(data["failed_step_number"], 2)
        self.assertEqual(data["failed_command"], "ui_click")
        self.assertEqual(data["completed_steps"], 1)
        self.assertTrue(os.path.exists(data["screenshot_path"]))
        # 실패 뒤 단계는 실행되지 않음
        self.assertNotIn(("type", "Lyrics", 1), backend.actions)
        self.assertIn(("screenshot", None), backend.actions)

    def test_macro_no_capture_by_default_or_on_success(self):
        backend = FakeUIABackend()
        ex = self._ex(backend)
        ex.execute("ui_macro",
                   dict(self._ok_macro("m-nocap"),
                        capture_on_failure=True), sender="mochi")
        self.assertNotIn(("screenshot", None), backend.actions)
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_macro", {
                "execution_id": "m-nocap2", "steps": _macro_steps(
                    {"command": "ui_click", "args": {"name": "Nope"}},
                    {"command": "verify",
                     "args": {"text_contains": "Suno"}})}, sender="mochi")
        self.assertNotIn("screenshot_path", ctx.exception.data)
        self.assertNotIn(("screenshot", None), backend.actions)

    def test_macro_verify_failure_and_polling(self):
        backend = FakeUIABackend()
        clock = _FakeClock()
        ex = self._ex(backend, clock)
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_macro", {
                "execution_id": "m-verify-fail", "steps": _macro_steps(
                    {"command": "ui_click", "args": {"name": "Create"}},
                    {"command": "verify", "timeout_seconds": 1,
                     "args": {"text_contains": "없는문구"}})},
                sender="mochi")
        self.assertEqual(ctx.exception.code, "VERIFY_FAILED")
        self.assertEqual(ctx.exception.data["failed_command"], "verify")
        # 중간 verify 는 조건이 될 때까지 폴링한다
        sleeps = [0]
        orig_sleep = clock.sleep

        def sleep(seconds):
            sleeps[0] += 1
            orig_sleep(seconds)
            if sleeps[0] == 2:
                backend.tree["children"].append(
                    {"name": "Ready", "control_type": "Text",
                     "automation_id": "ready", "children": []})
        ex.sleep = sleep
        data = ex.execute("ui_macro", {
            "execution_id": "m-verify-poll", "steps": _macro_steps(
                {"command": "verify", "timeout_seconds": 5,
                 "args": {"text_contains": "Ready"}},
                {"command": "verify",
                 "args": {"text_contains": "Suno"}})}, sender="mochi")
        self.assertTrue(data["ok"])
        self.assertGreaterEqual(data["steps"][0]["data"]["attempts"], 3)

    def test_macro_step_and_total_timeout(self):
        clock = _FakeClock()
        backend = FakeUIABackend()
        orig_click = backend.click

        def slow_click(**kw):
            clock.advance(20)
            return orig_click(**kw)
        backend.click = slow_click
        ex = self._ex(backend, clock)
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_macro", {
                "execution_id": "m-step-timeout", "steps": _macro_steps(
                    {"command": "ui_click", "timeout_seconds": 5,
                     "args": {"name": "Create"}},
                    {"command": "verify",
                     "args": {"text_contains": "Suno"}})}, sender="mochi")
        self.assertEqual(ctx.exception.code, "UI_MACRO_TIMEOUT")
        self.assertEqual(ctx.exception.data["failed_step_index"], 0)

    def test_macro_duplicate_execution_id_memory_and_disk(self):
        import tempfile
        clock = _FakeClock()
        backend = FakeUIABackend()
        ex = self._ex(backend, clock)
        ex.execute("ui_macro", self._ok_macro("m-dup"), sender="mochi")
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_macro", self._ok_macro("m-dup"),
                       sender="mungchi")  # 다른 발신자여도 중복
        self.assertEqual(ctx.exception.code, "DUPLICATE")
        self.assertTrue(ctx.exception.data["duplicate"])
        self.assertEqual(ctx.exception.data["previous_status"],
                         "completed")
        self.assertEqual(len(backend.actions), 2)  # 재실행 없음
        # 디스크 보관: 새 executor(재시작)에서도 중복, 7일 지나면 재사용
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "macro_executions.sqlite3")
            ex1 = self._ex(FakeUIABackend(), clock, macro_store_path=path)
            ex1.execute("ui_macro", self._ok_macro("m-disk"),
                        sender="mochi")
            ex2 = self._ex(FakeUIABackend(), clock, macro_store_path=path)
            with self.assertRaises(FSError) as ctx:
                ex2.execute("ui_macro", self._ok_macro("m-disk"),
                            sender="mochi")
            self.assertEqual(ctx.exception.code, "DUPLICATE")
            clock.advance(7 * 24 * 3600 + 1)
            data = ex2.execute("ui_macro", self._ok_macro("m-disk"),
                               sender="mochi")
            self.assertTrue(data["ok"])

    def test_macro_failed_execution_id_not_rerun(self):
        backend = FakeUIABackend()
        ex = self._ex(backend)
        args = {"execution_id": "m-failed-dup", "steps": _macro_steps(
            {"command": "ui_click", "args": {"name": "Nope"}},
            {"command": "verify", "args": {"text_contains": "Suno"}})}
        with self.assertRaises(FSError):
            ex.execute("ui_macro", args, sender="mochi")
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_macro", args, sender="mochi")
        self.assertEqual(ctx.exception.code, "DUPLICATE")
        self.assertEqual(ctx.exception.data["previous_status"], "failed")


class TestMacroSnapshotProcessorV132(unittest.TestCase):
    """v1.32 동사 등급·버전·승인 흐름·실패 data 전달."""

    def setUp(self):
        self.guard = PathGuard([os.path.dirname(os.path.abspath(__file__))])
        self.registry = RequestRegistry()
        self.validator = CommandValidator(
            self.guard, self.registry, allowed_handles=["@jarvis"],
            verbs=ALL_VERBS)
        self.backend = FakeUIABackend()
        self.actions = ActionExecutor(backend=self.backend)
        self.fs = ReadOnlyFS(self.guard)
        self.decisions = []

    def processor(self, decision):
        def approver(card):
            self.decisions.append(card)
            return decision
        return CommandProcessor(self.validator, self.fs,
                                registry=self.registry, approver=approver,
                                actions=self.actions)

    def test_grades_and_version(self):
        from security import AGENT_VERSION, GRADE_APPROVE, GRADE_AUTO
        self.assertEqual(AGENT_VERSION, "0.2.31-v1.36")
        self.assertEqual(ALL_VERBS["ui_snapshot"].grade, GRADE_AUTO)
        for verb in ("ui_click_ref", "ui_type_ref", "ui_macro"):
            self.assertEqual(ALL_VERBS[verb].grade, GRADE_APPROVE)
            self.assertIn(verb, ActionExecutor.VERBS)
        self.assertIn("ui_snapshot", ActionExecutor.VERBS)

    def test_snapshot_auto_macro_approve_and_detail(self):
        result = self.processor("deny").handle(
            payload("ui_snapshot", {}), "jarvis")
        self.assertEqual(result["status"], "ok")  # 읽기라 승인 없음
        self.assertEqual(self.decisions, [])
        macro = {"execution_id": "proc-1", "steps": [
            {"command": "ui_click", "args": {"name": "Create"}},
            {"command": "verify", "args": {"text_contains": "Suno"}}]}
        result = self.processor("deny").handle(
            payload("ui_macro", macro), "jarvis")
        self.assertEqual(result["status"], "denied")
        self.assertEqual(self.backend.actions, [])
        self.assertIn("매크로 2단계", self.decisions[-1]["detail"])
        self.assertIn("ui_click(Create)", self.decisions[-1]["detail"])
        result = self.processor("approve").handle(
            payload("ui_macro", macro), "jarvis")
        self.assertEqual(result["status"], "ok")
        self.assertIn("verify 통과", result["message"])
        self.assertTrue(result["data"]["verified"])

    def test_macro_failure_result_carries_step_and_capture(self):
        macro = {"execution_id": "proc-fail", "capture_on_failure": True,
                 "steps": [
                     {"command": "ui_click", "args": {"name": "Nope"}},
                     {"command": "verify",
                      "args": {"text_contains": "Suno"}}]}
        result = self.processor("approve").handle(
            payload("ui_macro", macro), "jarvis")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["code"], "UI_ELEMENT_NOT_FOUND")
        self.assertEqual(result["data"]["failed_step_number"], 1)
        self.assertTrue(os.path.exists(result["data"]["screenshot_path"]))


class TestImmediateFixesV133(unittest.TestCase):
    """v1.33 즉시 수정: 공백 이름/automation_id/오류 분리/스냅샷 구간/창 오인."""

    def test_name_trailing_space_and_automation_id_only(self):
        tree = {"name": "Studio", "control_type": "Window",
                "automation_id": "main", "children": [
                    {"name": "개요 ", "control_type": "TabItem",
                     "automation_id": "overview", "children": []},
                    {"name": "검색", "control_type": "Edit",
                     "automation_id": "query-input", "value": "",
                     "children": []}]}
        backend = FakeUIABackend(tree=tree)
        ex = ActionExecutor(backend=backend)
        data = ex.execute("ui_click", {"name": "개요"}, sender="mochi")
        self.assertEqual(data["clicked"], "개요 ")
        ex.execute("ui_window_release", {}, sender="mochi")
        data = ex.execute("ui_type",
                          {"automation_id": "query-input",
                           "text": "jarvis-test-1217"}, sender="mungchi")
        self.assertEqual(data["typed_into"], "검색")
        data = ex.execute("ui_read", {"automation_id": "query-input"},
                          sender="mungchi")
        self.assertEqual(data["value"], "jarvis-test-1217")

    def test_ambiguous_and_not_found_diagnostics(self):
        tree = {"name": "Win", "control_type": "Window",
                "automation_id": "main", "children": [
                    {"name": "Create", "control_type": "Button",
                     "automation_id": "c1", "children": []},
                    {"name": "Create ", "control_type": "Button",
                     "automation_id": "c2", "children": []},
                    {"name": "검색", "control_type": "Edit",
                     "automation_id": "query-input", "value": "",
                     "children": []}]}
        ex = ActionExecutor(backend=FakeUIABackend(tree=tree))
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_click", {"name": "Create"}, sender="mochi")
        self.assertEqual(ctx.exception.code, "UI_ELEMENT_AMBIGUOUS")
        self.assertEqual(ctx.exception.data["candidate_count"], 2)
        data = ex.execute("ui_click", {"name": "Create", "nth": 1},
                          sender="mochi")
        self.assertEqual(data["clicked"], "Create ")
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_read", {"automation_id": "missing"},
                       sender="mochi")
        self.assertEqual(ctx.exception.code, "UI_ELEMENT_NOT_FOUND")
        self.assertEqual(ctx.exception.data["window"], "Win")
        self.assertTrue(any(c.get("automation_id") == "query-input"
                            for c in ctx.exception.data["candidates"]))

    def test_click_and_type_no_pattern_codes(self):
        tree = {"name": "Win", "control_type": "Window",
                "automation_id": "main", "children": [
                    {"name": "Main menu", "control_type": "Button",
                     "automation_id": "menu", "invoke_supported": False,
                     "center": [10, 20], "children": []},
                    {"name": "검색", "control_type": "Edit",
                     "automation_id": "q", "value": "",
                     "value_supported": False, "children": []}]}
        ex = ActionExecutor(backend=FakeUIABackend(tree=tree))
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_click", {"name": "Main menu"}, sender="jarvis")
        self.assertEqual(ctx.exception.code, "UI_CLICK_NO_PATTERN")
        self.assertNotIn("잠겨 있습니다", ctx.exception.message)
        self.assertEqual(ctx.exception.data["recommended"], "ui_click_at")
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_type", {"automation_id": "q", "text": "x"},
                       sender="jarvis")
        self.assertEqual(ctx.exception.code, "UI_TYPE_NO_PATTERN")

    def test_snapshot_paging_filter_compact(self):
        children = [
            {"name": "Item %d" % i, "control_type": "Button",
             "automation_id": "item-%d" % i, "center": [i, i],
             "children": []} for i in range(300)]
        children.append({"name": "검색", "control_type": "Edit",
                         "automation_id": "query-input", "value": "abc",
                         "children": []})
        tree = {"name": "Win", "control_type": "Window",
                "automation_id": "main", "children": children}
        ex = ActionExecutor(backend=FakeUIABackend(tree=tree))
        snap = ex.execute("ui_snapshot", {"limit": 50}, sender="mochi")
        self.assertNotIn("tree", snap)
        self.assertEqual(snap["returned"], 50)
        self.assertEqual(snap["total_elements"], 302)
        self.assertTrue(snap["has_more"])
        self.assertEqual(snap["next_offset"], 50)
        self.assertLess(len(json.dumps(snap, ensure_ascii=False)), 20000)
        page2 = ex.execute("ui_snapshot",
                           {"offset": snap["next_offset"], "limit": 50},
                           sender="mochi")
        self.assertEqual(page2["elements"][0]["ref"],
                         snap["elements"][-1]["ref"] + 1)
        found = ex.execute("ui_snapshot",
                           {"automation_id": "query-input"}, sender="mochi")
        self.assertEqual(found["total_elements"], 1)
        self.assertEqual(found["elements"][0]["value"], "abc")
        found = ex.execute("ui_snapshot",
                           {"name_contains": "item 29",
                            "control_type": "Button"}, sender="mochi")
        self.assertGreaterEqual(found["total_elements"], 1)
        with self.assertRaises(FSError):
            ex.execute("ui_snapshot", {"limit": 501}, sender="mochi")

    def test_expected_window_mismatch_rejected(self):
        backend = FakeUIABackend()
        backend.windows_data = [
            {"title": "Studio - Chrome", "handle": 2001,
             "process_name": "chrome.exe", "active": True,
             "visible": True},
            {"title": "Wikipedia - Chrome", "handle": 2002,
             "process_name": "chrome.exe", "active": False,
             "visible": True}]
        ex = ActionExecutor(backend=backend)
        ex.execute("ui_window_select", {"window_handle": 2001},
                   sender="mochi")
        data = ex.execute("ui_read",
                          {"name": "Lyrics",
                           "expected_window_handle": 2001,
                           "expected_window_title": "Studio - Chrome"},
                          sender="mochi")
        self.assertEqual(data["name"], "Lyrics")
        with self.assertRaises(FSError) as ctx:
            ex.execute("ui_click",
                       {"name": "Create",
                        "expected_window_handle": 2002}, sender="mochi")
        self.assertEqual(ctx.exception.code, "UI_WINDOW_MISMATCH")
        self.assertEqual(backend.actions, [])

    def test_macro_automation_id_only_checks_actual_name(self):
        clock = _FakeClock()
        backend = FakeUIABackend()
        ex = ActionExecutor(backend=backend, clock=clock,
                            sleep=clock.sleep)
        data = ex.execute("ui_macro", {
            "execution_id": "v133-auto-id", "steps": [
                {"command": "ui_click",
                 "args": {"automation_id": "create"}},
                {"command": "verify",
                 "args": {"text_contains": "Suno"}}]}, sender="mochi")
        self.assertTrue(data["ok"])
        # 실제 이름이 확정 동작이면 automation_id만으로도 거부
        tree = {"name": "Win", "control_type": "Window",
                "automation_id": "main", "children": [
                    {"name": "게시", "control_type": "Button",
                     "automation_id": "btn1", "children": []}]}
        backend2 = FakeUIABackend(tree=tree)
        ex2 = ActionExecutor(backend=backend2, clock=clock,
                             sleep=clock.sleep)
        with self.assertRaises(FSError) as ctx:
            ex2.execute("ui_macro", {
                "execution_id": "v133-auto-final", "steps": [
                    {"command": "ui_click",
                     "args": {"automation_id": "btn1"}},
                    {"command": "verify",
                     "args": {"text_contains": "Win"}}]}, sender="mochi")
        self.assertEqual(ctx.exception.code,
                         "UI_MACRO_FINAL_ACTION_DENIED")
        self.assertEqual(backend2.actions, [])

    def test_open_chrome_auto_binds_new_window(self):
        import tempfile
        backend = FakeUIABackend()
        backend.windows_data = [
            {"title": "Wikipedia - Chrome", "handle": 2002,
             "process_name": "chrome.exe", "active": True,
             "visible": True}]
        clock = _FakeClock()
        ex = ActionExecutor(backend=backend, clock=clock,
                            sleep=clock.sleep)
        orig_run = ex.runner.run_program
        def fake_run(program, args=None, cwd=None):
            backend.windows_data = backend.windows_data + [
                {"title": "Studio - Chrome", "handle": 2001,
                 "process_name": "chrome.exe", "active": False,
                 "visible": True}]
            return {"program": program, "args": args, "pid": 123,
                    "cwd": cwd}
        ex.runner.run_program = fake_run
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "Local State"), "w",
                      encoding="utf-8") as fh:
                json.dump({"profile": {"info_cache": {
                    "Default": {"name": "yo", "user_name": "a@b.c"}}}}, fh)
            old = os.environ.get("LOCALAPPDATA")
            os.environ["LOCALAPPDATA"] = tmp
            os.makedirs(os.path.join(tmp, "Google", "Chrome", "User Data"),
                        exist_ok=True)
            # _chrome_user_data_dir는 LOCALAPPDATA/Google/Chrome/User Data
            with open(os.path.join(tmp, "Google", "Chrome", "User Data",
                                   "Local State"), "w",
                      encoding="utf-8") as fh:
                json.dump({"profile": {"info_cache": {
                    "Default": {"name": "yo", "user_name": "a@b.c"}}}}, fh)
            try:
                data = ex.execute(
                    "open_chrome",
                    {"profile": "yo", "url": "https://studio.youtube.com"},
                    sender="mochi")
            finally:
                if old is None:
                    os.environ.pop("LOCALAPPDATA", None)
                else:
                    os.environ["LOCALAPPDATA"] = old
        self.assertTrue(data["auto_bound"])
        self.assertEqual(data["window_handle"], 2001)
        self.assertEqual(ex.bound_window("mochi")["handle"], 2001)
