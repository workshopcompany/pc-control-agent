"""PC 직접 채널 클라이언트 (v1.36 동시조작 격리).

- PC → 허브 롱폴링으로 명령을 받는다(인바운드 포트 없음).
- 에이전트마다 전용 작업 큐/스레드를 둔다. 같은 에이전트 명령은 순서대로,
  다른 에이전트 명령은 병렬로 처리한다. 한 에이전트의 긴 대기가 다른
  에이전트를 막지 않는다.
- 창/탭 소유권과 실제 입력 분리는 ActionExecutor/BrowserBridge가 맡는다.
- 결과는 POST /v1/pc/result. 스크린샷은 /v1/upload 후 attachments로 붙인다.
"""

from __future__ import annotations

import os
import queue
import threading
from typing import Any, Callable, Optional

from hub_client import CommandProcessor, HubClient, HubError, build_result


class DirectRunner:
    """롱폴링 1회 = 명령 최대 1건 접수. 실행은 에이전트별 스레드."""

    MAX_WORKERS = 8

    def __init__(
        self,
        client: HubClient,
        processor: CommandProcessor,
        *,
        audit: Optional[Callable[[dict], None]] = None,
        wait_seconds: float = 15.0,
        max_workers: int = MAX_WORKERS,
    ):
        self.client = client
        self.processor = processor
        self.audit = audit or (lambda _e: None)
        self.wait_seconds = wait_seconds
        self.max_workers = max(1, int(max_workers))
        self._guard = threading.Lock()
        self._queues: dict[str, queue.Queue] = {}
        self._workers: dict[str, threading.Thread] = {}
        self._pending = 0
        self._idle = threading.Condition()

    @staticmethod
    def _sender_key(sender: str) -> str:
        return str(sender or "").strip().lstrip("@").lower() or "unknown"

    def poll_once(self) -> tuple[int, list[str]]:
        """명령 1건을 접수해 해당 에이전트 큐에 넣는다.

        반환값은 기존과 같은 (접수 수, 오류 목록)이다. 실행 완료를
        기다리지 않으므로 다른 에이전트 명령을 계속 받을 수 있다.
        """
        command = self.client.pc_next(self.wait_seconds)
        if not command:
            return 0, []
        sender = str(command.get("sender") or "").strip()
        key = self._sender_key(sender)
        with self._guard:
            q = self._queues.get(key)
            if q is None:
                q = queue.Queue()
                self._queues[key] = q
            q.put(command)
            with self._idle:
                self._pending += 1
            worker = self._workers.get(key)
            if worker is None or not worker.is_alive():
                if len([w for w in self._workers.values()
                        if w.is_alive()]) < self.max_workers:
                    worker = threading.Thread(
                        target=self._worker_loop, args=(key, q),
                        daemon=True, name="pc-agent-%s" % key)
                    self._workers[key] = worker
                    worker.start()
        return 1, []

    def _worker_loop(self, key: str, q: queue.Queue) -> None:
        while True:
            try:
                command = q.get(timeout=30.0)
            except queue.Empty:
                with self._guard:
                    if q.empty() and self._workers.get(key) is threading.current_thread():
                        self._workers.pop(key, None)
                        self._queues.pop(key, None)
                        # 종료 직전 다른 에이전트 큐가 밀려 있으면 깨운다.
                        self._start_queued_workers_locked()
                        return
                continue
            try:
                self._process(command)
            finally:
                q.task_done()
                with self._idle:
                    self._pending -= 1
                    if self._pending <= 0:
                        self._idle.notify_all()

    def _start_queued_workers_locked(self) -> None:
        alive = len([w for w in self._workers.values() if w.is_alive()])
        for key, q in list(self._queues.items()):
            if alive >= self.max_workers:
                break
            worker = self._workers.get(key)
            if not q.empty() and (worker is None or not worker.is_alive()):
                worker = threading.Thread(
                    target=self._worker_loop, args=(key, q), daemon=True,
                    name="pc-agent-%s" % key)
                self._workers[key] = worker
                worker.start()
                alive += 1

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        """접수된 명령이 모두 끝날 때까지 기다린다(테스트/종료용)."""
        with self._idle:
            return self._idle.wait_for(lambda: self._pending <= 0,
                                       timeout=timeout)

    def _process(self, command: dict) -> None:
        payload = command.get("payload") or {}
        sender = str(command.get("sender") or "").strip()
        request_id = str(command.get("request_id")
                         or payload.get("request_id") or "")
        try:
            result = self.processor.handle(payload, sender)
        except Exception as exc:
            result = build_result(request_id, "failed", None,
                                  "처리 중 오류: %s" % exc)
            self.audit({"event": "processor_error", "sender": sender,
                        "request_id": request_id, "error": str(exc),
                        "channel": "direct"})
        attachments: list[str] = []
        shot = (result.get("data") or {}).get("screenshot_path")
        if shot and os.path.exists(shot):
            try:
                up = self.client.upload(shot)
                fid = up.get("file_id") or up.get("id")
                if fid:
                    attachments = [str(fid)]
            except Exception as exc:
                self.audit({"event": "screenshot_upload_failed",
                            "request_id": request_id, "error": str(exc),
                            "channel": "direct"})
        self.client.pc_post_result(request_id, result, attachments)
        self.audit({"event": "replied", "request_id": request_id,
                    "channel": "direct", "sender": sender})
