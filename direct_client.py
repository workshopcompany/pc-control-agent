"""PC 직접 채널 클라이언트 (v1.25, Owner 2026-12-14 지시).

단톡방(general) 경유를 버리고 허브의 직접 채널로 명령을 받는다.

- PC → 허브 방향 롱폴링만 쓴다: `GET /v1/pc/next?wait=N` (인바운드 포트 없음,
  포트포워딩 불필요). 명령이 오면 즉시 반환되고, 없으면 wait 초 뒤 빈 응답.
- 에이전트 → 허브: `POST /v1/pc/command?wait=N` 으로 명령을 넣고 결과를
  같은 HTTP 응답으로 동기 수신한다. 방에는 결과 보고만 남긴다.
- 결과: `POST /v1/pc/result`. 스크린샷은 기존 `/v1/upload` 로 올리고
  file_id 를 attachments 로 붙인다(서버가 명령한 에이전트에게 다운로드 권한 부여).
- 보안은 기존과 동일: 토큰 인증, 서버가 정한 sender 만 신뢰, 허용 핸들/폴더/
  프로그램 검사와 연결 버튼=승인 원칙은 CommandProcessor 가 그대로 수행한다.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Optional

from hub_client import CommandProcessor, HubClient, HubError, build_result


class DirectRunner:
    """롱폴링 1회 = 명령 최대 1건 처리. 루프/재연결은 main 이 맡는다."""

    def __init__(
        self,
        client: HubClient,
        processor: CommandProcessor,
        *,
        audit: Optional[Callable[[dict], None]] = None,
        wait_seconds: float = 15.0,
    ):
        self.client = client
        self.processor = processor
        self.audit = audit or (lambda _e: None)
        self.wait_seconds = wait_seconds

    def poll_once(self) -> tuple[int, list[str]]:
        """(처리한 명령 수, 오류 목록). HubError 는 호출자에게 올린다."""
        command = self.client.pc_next(self.wait_seconds)
        if not command:
            return 0, []
        payload = command.get("payload") or {}
        sender = str(command.get("sender") or "").strip()
        request_id = str(command.get("request_id") or payload.get("request_id") or "")
        try:
            result = self.processor.handle(payload, sender)
        except Exception as exc:  # 처리 중 예상 밖 오류도 회신한다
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
        return 1, []
