"""폰 허용 게이트 (v1.26, Owner 2026-12-14 지시).

PC는 켜지면 자동으로 접속 대기하되 **기본은 잠금**이다. Owner가 폰 허브
페이지(https://your-hub.example.com/agent-mail/pc)에서 AI별로 체크해
허용한 시간 동안만 그 AI의 명령을 실행한다.

- 허용 상태는 허브가 들고 있다(POST /v1/pc/access, Owner 토큰 전용).
  PC는 GET /v1/pc/access/state 로 읽어 5초 캐시한다.
- 허브가 잠긴 AI의 직접 채널 명령을 먼저 거부하지만, 단톡방 경유 같은
  우회 경로가 있어도 PC가 여기서 한 번 더 막는다 (이중 잠금).
- 상태를 못 읽으면(허브 오류·구버전 허브) 잠긴 것으로 본다 (fail-closed).
"""

from __future__ import annotations

import time
from typing import Callable, Optional


def _norm(handle: str) -> str:
    return str(handle or "").strip().lstrip("@").lower()


class AccessGate:
    def __init__(self, client, *, cache_seconds: float = 5.0,
                 clock: Callable[[], float] = time.time,
                 audit: Optional[Callable[[dict], None]] = None):
        self.client = client
        self.cache_seconds = cache_seconds
        self.clock = clock
        self.audit = audit or (lambda _e: None)
        self._allowed: set[str] = set()
        self._fetched_at = 0.0
        self._last_error: Optional[str] = None

    def _refresh(self, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self._fetched_at < self.cache_seconds:
            return
        self._fetched_at = now
        try:
            state = self.client.pc_access_state()
            self._allowed = {_norm(h) for h in state.get("allowed", [])}
            if self._last_error is not None:
                self.audit({"event": "access_state_recovered",
                            "allowed": sorted(self._allowed)})
            self._last_error = None
        except Exception as exc:  # 못 읽으면 잠금 (fail-closed)
            if self._last_error != str(exc):
                self.audit({"event": "access_state_failed",
                            "error": str(exc)})
            self._last_error = str(exc)
            self._allowed = set()

    def is_allowed(self, sender: str) -> bool:
        if _norm(sender) == "owner":
            return True  # 최종 판단은 validator 의 허용 핸들 검사가 한다
        self._refresh()
        return _norm(sender) in self._allowed

    def allowed_handles(self) -> list[str]:
        self._refresh()
        return sorted(self._allowed)

    def locked(self) -> bool:
        return not self.allowed_handles()
