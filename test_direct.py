"""v1.25 직접 채널 테스트 (허브 없이 가짜 클라이언트)."""
import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from direct_client import DirectRunner


class FakeClient:
    def __init__(self, command=None):
        self.command = command
        self.posted = []
    def pc_next(self, wait):
        cmd, self.command = self.command, None
        return cmd
    def pc_post_result(self, rid, result, attachments):
        self.posted.append((rid, result, attachments))
        return {"ok": True}
    def upload(self, path):
        return {"file_id": "f" * 32}


class FakeProcessor:
    def handle(self, payload, sender):
        return {"type": "pc.result", "request_id": payload["request_id"],
                "status": "ok", "message": "sender=" + sender}


class TestDirectRunner(unittest.TestCase):
    def test_no_command(self):
        runner = DirectRunner(FakeClient(None), FakeProcessor())
        self.assertEqual(runner.poll_once(), (0, []))

    def test_command_processed_and_result_posted(self):
        client = FakeClient({"request_id": "r1", "sender": "jarvis",
                             "payload": {"type": "pc.command", "request_id": "r1",
                                         "command": "ui_windows", "args": {}}})
        runner = DirectRunner(client, FakeProcessor())
        done, errors = runner.poll_once()
        self.assertEqual((done, errors), (1, []))
        rid, result, attachments = client.posted[0]
        self.assertEqual(rid, "r1")
        self.assertEqual(result["message"], "sender=jarvis")
        self.assertEqual(attachments, [])

    def test_processor_error_still_replies(self):
        class Boom:
            def handle(self, payload, sender):
                raise RuntimeError("boom")
        client = FakeClient({"request_id": "r2", "sender": "keyring",
                             "payload": {"request_id": "r2"}})
        runner = DirectRunner(client, Boom())
        done, _ = runner.poll_once()
        self.assertEqual(done, 1)
        self.assertEqual(client.posted[0][1]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
