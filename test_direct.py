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
        self.assertTrue(runner.wait_idle(2))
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
        self.assertTrue(runner.wait_idle(2))
        self.assertEqual(client.posted[0][1]["status"], "failed")


    def test_different_senders_run_in_parallel_same_sender_serial(self):
        import threading, time
        started = []
        lock = threading.Lock()
        release = threading.Event()

        class Slow:
            def handle(self, payload, sender):
                with lock:
                    started.append((sender, payload["request_id"]))
                if payload["request_id"] == "a1":
                    release.wait(2)
                return {"type": "pc.result",
                        "request_id": payload["request_id"],
                        "status": "ok", "message": sender}

        class QueueClient(FakeClient):
            def __init__(self, commands):
                self.commands = list(commands)
                self.posted = []
                self._lock = threading.Lock()
            def pc_next(self, wait):
                return self.commands.pop(0) if self.commands else None
            def pc_post_result(self, rid, result, attachments):
                with self._lock:
                    self.posted.append((rid, result, attachments))
                return {"ok": True}

        def cmd(rid, sender):
            return {"request_id": rid, "sender": sender,
                    "payload": {"request_id": rid}}
        client = QueueClient([cmd("a1", "jarvis"), cmd("a2", "jarvis"),
                              cmd("b1", "mochi")])
        runner = DirectRunner(client, Slow())
        for _ in range(3):
            self.assertEqual(runner.poll_once(), (1, []))
        deadline = time.time() + 2
        while time.time() < deadline:
            with lock:
                seen = list(started)
            if ("mochi", "b1") in seen:
                break
            time.sleep(0.01)
        # mochi는 jarvis의 긴 작업과 병렬로 시작하고, jarvis a2는 a1 뒤다.
        self.assertIn(("mochi", "b1"), seen)
        self.assertNotIn(("jarvis", "a2"), seen)
        release.set()
        self.assertTrue(runner.wait_idle(2))
        self.assertEqual({r for r, _x, _y in client.posted},
                         {"a1", "a2", "b1"})


if __name__ == "__main__":
    unittest.main()
