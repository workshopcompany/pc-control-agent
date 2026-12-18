"""v1.26 폰 허용 잠금 + 시작프로그램 테스트 (허브 없이 가짜 클라이언트)."""
import os, sys, tempfile, time, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from access_gate import AccessGate
import autostart
from fs_readonly import ReadOnlyFS, ReadOnlyLimits
from hub_client import CommandProcessor
from security import (ALL_VERBS, CommandValidator, PathGuard, RequestRegistry,
                      new_request_id)


class FakeClient:
    def __init__(self, allowed=None, fail=False):
        self.allowed = allowed or []
        self.fail = fail
        self.calls = 0
    def pc_access_state(self):
        self.calls += 1
        if self.fail:
            raise RuntimeError("hub down")
        return {"locked": not self.allowed, "allowed": list(self.allowed)}


class TestAccessGate(unittest.TestCase):
    def test_locked_by_default(self):
        gate = AccessGate(FakeClient([]))
        self.assertFalse(gate.is_allowed("jarvis"))
        self.assertTrue(gate.locked())

    def test_allowed_handle_only(self):
        gate = AccessGate(FakeClient(["jarvis"]))
        self.assertTrue(gate.is_allowed("jarvis"))
        self.assertTrue(gate.is_allowed("@jarvis"))
        self.assertFalse(gate.is_allowed("keyring"))

    def test_fail_closed_on_hub_error(self):
        gate = AccessGate(FakeClient(["jarvis"], fail=True))
        self.assertFalse(gate.is_allowed("jarvis"))

    def test_cache_and_expiry_refresh(self):
        now = [1000.0]
        client = FakeClient(["jarvis"])
        gate = AccessGate(client, cache_seconds=5, clock=lambda: now[0])
        self.assertTrue(gate.is_allowed("jarvis"))
        client.allowed = []          # 폰에서 잠금
        self.assertTrue(gate.is_allowed("jarvis"))   # 캐시 안
        now[0] += 6
        self.assertFalse(gate.is_allowed("jarvis"))  # 새로 읽음
        self.assertEqual(client.calls, 2)


class TestProcessorLock(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        guard = PathGuard([self.tmp])
        self.registry = RequestRegistry(ttl_seconds=3600)
        validator = CommandValidator(guard, self.registry,
                                     allowed_handles=["@jarvis"], verbs=ALL_VERBS)
        fs = ReadOnlyFS(guard, limits=ReadOnlyLimits())
        self.client = FakeClient([])
        self.processor = CommandProcessor(
            validator, fs, registry=self.registry,
            access_gate=AccessGate(self.client, cache_seconds=0))

    def payload(self, rid):
        return {"type": "pc.command", "request_id": rid,
                "issued_at": time.time(), "expires_at": time.time() + 60,
                "command": "list_dir", "args": {"path": self.tmp}}

    def test_locked_denied_then_allowed_retry_same_id(self):
        rid = new_request_id()
        denied = self.processor.handle(self.payload(rid), "jarvis")
        self.assertEqual(denied["status"], "denied")
        self.assertEqual(denied["code"], "PC_LOCKED")
        # 허용 후 같은 request_id 재시도가 중복으로 막히지 않는다
        self.client.allowed = ["jarvis"]
        ok = self.processor.handle(self.payload(rid), "jarvis")
        self.assertEqual(ok["status"], "ok")


class TestAutostart(unittest.TestCase):
    def test_launch_command_source(self):
        cmd = autostart.build_launch_command(
            base_dir=r"E:\windows_agent_v0",
            executable=r"C:\Python312\python.exe", frozen=False)
        self.assertIn("--autostart", cmd)
        self.assertIn("app.py", cmd)

    def test_launch_command_frozen(self):
        cmd = autostart.build_launch_command(
            executable=r"E:\pc-agent.exe", frozen=True)
        self.assertEqual(cmd, r'"E:\pc-agent.exe" --autostart')

    def test_non_windows_no_register(self):
        if os.name != "nt":
            self.assertFalse(autostart.is_registered())
            self.assertFalse(autostart.register())
            self.assertFalse(autostart.unregister())


class TestAllowedHandlesUnion(unittest.TestCase):
    def test_old_config_handles_union_with_defaults(self):
        # v1.28 버그 재현: 설정 UI 경로는 _deep_merge 만 써서 옛 config 목록이
        # 기본 목록을 덮었고 @mochi 가 빠져 NOT_ALLOWED_HANDLE 이 났다.
        import main as agent_main
        old_config = {"allowed_handles": ["@jarvis", "@main-muse", "@pickle",
                                          "@keyring", "@boo"],
                      "allowed_roots": ["/tmp"]}
        merged = agent_main.merge_config(old_config)
        for handle in ("@mongshil", "@mochi", "@mungchi"):
            self.assertIn(handle, merged["allowed_handles"])

    def test_settings_ui_uses_merge_config(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "settings_ui.py")
        with open(path, encoding="utf-8") as fh:
            source = fh.read()
        self.assertIn("agent_main.merge_config(config)", source)
        self.assertNotIn("_deep_merge(agent_main.DEFAULTS, config)", source)


if __name__ == "__main__":
    unittest.main()
