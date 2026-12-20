"""PC 제어 에이전트 v0 — 실행 진입점 (온디맨드).

v1.26 (Owner 2026-12-14): PC를 켜면 시작프로그램으로 자동 실행되어
**잠금 상태로 접속 대기**한다. Owner가 폰 허브 페이지에서 AI별로 체크해
허용한 시간 동안만 그 AI의 명령이 실행된다(기본 잠금, 이중 게이트).
실행하면 트레이 아이콘 + 플로팅 배지가 뜨고, 배지의 `연결 끊기` 한 번으로 즉시 멈춘다.

사용:
    python main.py --config config.json                # 트레이·배지 포함 실행
    python main.py --config config.json --no-ui        # 콘솔만 (원격/디버그)
    python main.py --config config.json --once         # 폴링 1회만 (점검)
    python main.py --config config.json --selftest PATH  # 허브 없이 읽기 동사 확인
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import time
from typing import Any, Optional

from access_gate import AccessGate
from browser_bridge import BrowserBridge, load_or_create_token
from fs_readonly import FSError, ReadOnlyFS, ReadOnlyLimits
from direct_client import DirectRunner
from hub_client import CommandProcessor, HubClient, HubError, Poller
from pc_actions import ActionExecutor, FileWriter, KeepAwake, ProgramRunner
from security import (
    AGENT_VERSION,
    AuditLog,
    CommandValidator,
    PathGuard,
    PolicyError,
    RequestRegistry,
    ALL_VERBS,
    new_request_id,
)
from ui_tray import (
    AgentStatus,
    AgentUI,
    ApprovalBroker,
    IdleMonitor,
    STATE_DISCONNECTED,
    StatusController,
)

DEFAULTS: dict[str, Any] = {
    "handle": "@pc",
    "hub_url": "https://your-hub.example.com/agent-mail",
    "token_env": "PC_AGENT_TOKEN",
    "poll_interval_seconds": 3,
    # 명령 채널: "direct"(허브 직접 채널 롱폴링, 기본) | "room"(단톡방 경유, 구방식)
    "command_channel": "direct",
    "direct_wait_seconds": 15,
    "rooms": ["general"],
    "allow_dm": True,
    "allowed_roots": [],
    "allowed_handles": ["@jarvis", "@main-muse", "@pickle", "@keyring", "@boo", "@mongshil", "@mochi", "@mungchi"],
    "allowed_programs": [],
    "allow_file_write": False,  # 설정 UI "파일 변경 허용" 체크 시에만 True
    "keep_display_on": True,  # 연결 중 절전 방지 (모니터는 꺼도 됨, v1.21)
    "autostart": True,  # PC 켜면 자동 실행 → 잠금 상태로 접속 대기 (v1.26)
    "require_phone_unlock": True,  # 폰에서 허용한 AI만 명령 가능 (v1.26)
    "command_ttl_seconds": 120,
    "approval_timeout_pc_seconds": 180,
    "approval_timeout_phone_seconds": 600,
    "idle_threshold_seconds": 3,
    "max_read_bytes": 262144,
    "max_listing_entries": 500,
    "max_search_files": 2000,
    "max_search_matches": 200,
    "search_timeout_seconds": 10,
    "audit": {"dir": "audit", "enabled": True},
    "state": {"dir": "state", "request_retention_hours": 24},
    "ui": {"tray": True, "floating_badge": True},
    "startup_full_rescan": True,
    # v1.34 브라우저 확장 브리지: 로컬 전용 포트로 확장이 붙는다.
    # 확장을 설치하지 않은 프로필은 연결되지 않으므로 켜 둬도 ui_* 에 영향 없음.
    "browser_bridge": {"enabled": True, "port": 18767},
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def merge_config(user_config: dict) -> dict:
    """DEFAULTS + 사용자 config 병합. 모든 실행 경로가 이 함수를 쓴다.

    allowed_handles 는 합집합: 새 AI 친구가 추가돼도 config.json 에 저장된
    옛 목록이 기본 목록을 덮어쓰지 못한다 (v1.27 모찌, v1.29 설정 UI 경로 포함).
    실제 명령 허용은 폰 허브 게이트가 따로 통제하므로 기본 목록 합집합은 안전하다.
    """
    config = _deep_merge(DEFAULTS, user_config or {})
    handles: list[str] = []
    seen: set[str] = set()
    for handle in list(DEFAULTS["allowed_handles"]) + list(config.get("allowed_handles") or []):
        key = str(handle).strip().lower().lstrip("@")
        if key and key not in seen:
            seen.add(key)
            handles.append("@" + key)
    config["allowed_handles"] = handles
    return config


def load_config(path: str) -> dict:
    """config.json 로드. 토큰은 환경변수 우선, 없으면 config pc_token (Owner 지시로 저장)."""
    with open(path, "r", encoding="utf-8") as fh:
        user_config = json.load(fh)
    config = merge_config(user_config)

    # 예전 키 호환: approval_timeout_seconds 하나만 있으면 PC 승인 타임아웃으로 쓴다.
    if "approval_timeout_seconds" in user_config and "approval_timeout_pc_seconds" not in user_config:
        config["approval_timeout_pc_seconds"] = int(user_config["approval_timeout_seconds"])

    if not config["allowed_roots"]:
        raise SystemExit("설정 오류: allowed_roots 가 비어 있습니다. 허용 폴더 없이 켜지 않습니다.")
    # pc_token 만 예외: Owner 지시로 설정 UI 가 config 에 저장한다.
    # 그 외 토큰 키는 여전히 금지. config.json 자체는 PathGuard 차단 목록에 있다.
    forbidden = {"token", "api_token", "agent_mail_token"}
    leaked = forbidden & {k.lower() for k in user_config}
    if leaked:
        raise SystemExit("설정 오류: 토큰을 config 파일에 두지 마세요(%s). 환경변수를 쓰세요."
                         % ", ".join(sorted(leaked)))
    return config


def build_agent(config: dict, *, ui_enabled: bool = True,
                config_dir: str = ".") -> dict:
    """구성 요소 조립. 테스트에서도 그대로 쓴다(허브 없이)."""
    handle = config["handle"]
    audit_dir = config["audit"]["dir"]
    if not os.path.isabs(audit_dir):
        audit_dir = os.path.join(config_dir, audit_dir)
    audit_path = os.path.join(audit_dir, "pc_agent_audit_%s.jsonl" % time.strftime("%Y%m%d"))
    audit = AuditLog(audit_path, enabled=bool(config["audit"].get("enabled", True)))
    audit.session_id = None

    guard = PathGuard(config["allowed_roots"], audit=audit)
    limits = ReadOnlyLimits(
        max_read_bytes=int(config["max_read_bytes"]),
        max_listing_entries=int(config["max_listing_entries"]),
        max_search_files=int(config["max_search_files"]),
        max_search_matches=int(config["max_search_matches"]),
        search_timeout_seconds=float(config["search_timeout_seconds"]),
    )
    fs = ReadOnlyFS(guard, limits=limits, audit=audit)

    # request_id 처리 기록을 디스크(SQLite)에 남긴다. 재시작 후 전체 재조회해도
    # 처리済み 명령이 다시 실행되지 않는다. 보관 기간은 명령 수명(2분)보다 훨씬 길게.
    state_dir = config.get("state", {}).get("dir") or "state"
    if not os.path.isabs(state_dir):
        state_dir = os.path.join(config_dir, state_dir)
    retention_hours = float(config.get("state", {}).get("request_retention_hours", 24))
    registry_path = os.path.join(state_dir, "processed_requests.sqlite3")
    registry = RequestRegistry(ttl_seconds=int(retention_hours * 3600),
                               storage_path=registry_path)
    registry.prune()
    audit.write({"event": "state_store", "path": registry_path,
                 "retention_hours": retention_hours, "error": registry.storage_error})
    # 어떤 경로로 config 가 와도 기본 허용 목록은 빠지지 않게 마지막으로 합친다 (v1.29).
    config["allowed_handles"] = merge_config(
        {"allowed_handles": config.get("allowed_handles") or []})["allowed_handles"]
    validator = CommandValidator(
        guard, registry,
        allowed_handles=config["allowed_handles"],
        verbs=ALL_VERBS,
        max_ttl_seconds=max(int(config["command_ttl_seconds"]), 5) * 4,
        audit=audit,
    )
    status = AgentStatus(STATE_DISCONNECTED)
    audit.session_id = status.session_id
    controller = StatusController(status)
    pc_timeout = int(config["approval_timeout_pc_seconds"])
    broker = ApprovalBroker(timeout_seconds=pc_timeout)
    idle = IdleMonitor(threshold_seconds=float(config["idle_threshold_seconds"]))
    ui = AgentUI(status=status, controller=controller, broker=broker, idle=idle,
                 root=config["allowed_roots"][0],
                 tray_enabled=bool(config["ui"].get("tray", True)),
                 badge_enabled=bool(config["ui"].get("floating_badge", True)))

    # 폰 허용 게이트: 클라이언트(토큰)가 있어야 상태를 읽을 수 있다.
    # 토큰이 없으면 폴링 자체가 시작되지 않으므로 게이트 없이 둔다.
    token = os.environ.get(config["token_env"], "") or config.get("pc_token", "")
    gate = None
    if token and config.get("require_phone_unlock", True):
        gate = AccessGate(HubClient(config["hub_url"], token, handle),
                          audit=lambda e: audit.write(e))

    # v1.34 브라우저 확장 브리지 기동 (실패해도 ui_* 경로는 계속 동작).
    # 페어링 토큰은 state/browser_bridge_token.txt 에만 저장하고,
    # Owner가 확장 팝업에 한 번 붙여넣는다. 값은 로그에 남기지 않는다.
    browser_bridge = None
    bridge_config = config.get("browser_bridge") or {}
    if bridge_config.get("enabled", True):
        try:
            bridge_token = load_or_create_token(
                os.path.join(state_dir, "browser_bridge_token.txt"))
            browser_bridge = BrowserBridge(
                port=int(bridge_config.get("port") or 18767),
                token=bridge_token,
                audit=lambda e: audit.write(e))
            browser_bridge.start()
        except Exception as exc:  # 브리지 실패가 에이전트 전체를 막지 않게
            audit.write({"event": "browser_bridge_init_failed",
                         "error": str(exc)})
            browser_bridge = None

    actions = ActionExecutor(
        runner=ProgramRunner(config.get("allowed_programs") or []), audit=audit,
        writer=FileWriter(guard, enabled=bool(config.get("allow_file_write")),
                          audit=audit),
        # ui_macro execution_id 중복 방지 기록 (로컬 7일, 재시작 유지)
        macro_store_path=os.path.join(state_dir, "macro_executions.sqlite3"),
        browser_bridge=browser_bridge)
    processor = CommandProcessor(
        validator, fs, registry=registry, audit=audit, actions=actions,
        approver=ui.approver() if ui_enabled else None,
        approval_timeout_seconds=pc_timeout,
        approval_channel="pc",
        access_gate=gate,
    )

    client: Optional[HubClient] = None
    if token:
        client = HubClient(config["hub_url"], token, handle)
    poller = None
    direct = None
    if client is not None:
        direct = DirectRunner(
            client, processor, audit=audit,
            wait_seconds=float(config.get("direct_wait_seconds", 15)))
        poller = Poller(
            client, processor, handle=handle,
            rooms=config["rooms"], allow_dm=bool(config["allow_dm"]),
            audit=audit, startup_full_rescan=bool(config["startup_full_rescan"]),
        )

    return {
        "config": config,
        "audit": audit,
        "guard": guard,
        "fs": fs,
        "registry": registry,
        "validator": validator,
        "processor": processor,
        "client": client,
        "poller": poller,
        "direct": direct,
        "access_gate": gate,
        "status": status,
        "browser_bridge": browser_bridge,
        "controller": controller,
        "ui": ui,
        "handle": handle,
        "state_dir": state_dir,
    }


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------


def _write_heartbeat(agent: dict, hub_failures: int) -> None:
    """state/heartbeat.json 에 마지막 폴링 시각 기록.

    연결이 끊겼을 때 "프로세스가 죽었는지, PC가 잤는지, 허브만 안 닿았는지"를
    나중에 구분하기 위한 기록이다. 실패해도 폴링을 막지 않는다.
    """
    try:
        state_dir = agent.get("state_dir") or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "state")
        os.makedirs(state_dir, exist_ok=True)
        path = os.path.join(state_dir, "heartbeat.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"ts": time.time(), "version": AGENT_VERSION,
                       "hub_failures": hub_failures}, fh)
        os.replace(tmp, path)
    except Exception:
        pass


def run_poll_loop(agent: dict, *, interval: float, once: bool = False,
                  max_iterations: Optional[int] = None) -> int:
    poller: Poller = agent["poller"]
    controller: StatusController = agent["controller"]
    audit: AuditLog = agent["audit"]
    if poller is None:
        print("[pc-agent] 허브 토큰이 없어 폴링을 시작할 수 없습니다. "
              "환경변수 %s 를 확인하세요." % agent["config"]["token_env"])
        return 2

    stop = {"flag": False}

    def request_stop(*_args: Any) -> None:
        stop["flag"] = True
        controller.disconnect("프로그램 종료")

    controller.on_disconnect(lambda reason: stop.update(flag=True))
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, request_stop)
        except (ValueError, OSError):
            pass  # 메인 스레드가 아니면 무시

    channel = str(agent["config"].get("command_channel", "direct")).lower()
    if channel not in ("direct", "room") or agent.get("direct") is None:
        channel = "room"
    controller.connect()
    audit.write({"event": "session_start", "handle": agent["handle"],
                 "rooms": poller.rooms, "version": AGENT_VERSION,
                 "channel": channel,
                 "allowed_roots": agent["config"]["allowed_roots"]})
    print("[pc-agent] v%s 시작 · 핸들 %s · 채널 %s%s"
          % (AGENT_VERSION, agent["handle"], channel,
             " (롱폴링)" if channel == "direct"
             else " · %s초 폴링 · 방 %s" % (interval, ",".join(poller.rooms))))
    print("[pc-agent] 허용 폴더: %s" % ", ".join(agent["config"]["allowed_roots"]))
    if agent.get("access_gate") is not None:
        print("[pc-agent] 기본 잠금 상태입니다. Owner가 폰 허브 페이지에서 "
              "허용한 AI만 명령할 수 있습니다.")
    print("[pc-agent] 끄려면 배지의 '연결 끊기' 또는 Ctrl+C.")

    # keep_display_on 은 설정 UI 경로뿐 아니라 콘솔 실행(main.py --config)
    # 에서도 적용한다 (키링 #398 참고 사항). SetThreadExecutionState 는
    # 호출 스레드 기준이라 폴링 스레드에서 켜고 끈다.
    keep_awake = None
    if agent["config"].get("keep_display_on", True):
        try:
            keep_awake = KeepAwake()
            keep_awake.start()
        except Exception:
            keep_awake = None

    iterations = 0
    exit_code = 0
    hub_failures = 0
    try:
        while not stop["flag"]:
            if not controller.status.accepting:
                break
            try:
                if channel == "direct":
                    try:
                        done, errors = agent["direct"].poll_once()
                    except HubError as exc:
                        if exc.status == 404:
                            # 구버전 허브(직접 채널 없음)면 이번 세션만 방 경유로 폴백
                            channel = "room"
                            print("[pc-agent] 허브에 직접 채널이 없어 단톡방 경유로 폴백합니다.")
                            audit.write({"event": "direct_fallback_room"})
                            continue
                        raise
                    commands, errors_list = done, errors
                else:
                    report = poller.poll_once()
                    commands, errors_list = report.commands, report.errors
                if commands:
                    controller.note_idle()
                    print("[pc-agent] 명령 %d건 처리 (%s)" % (commands, channel))
                if errors_list:
                    hub_failures += 1
                    controller.note_error("; ".join(errors_list[:2]))
                    print("[pc-agent] 허브 오류: %s" % "; ".join(errors_list[:2]))
                else:
                    if hub_failures:
                        print("[pc-agent] 허브 연결 회복 (실패 %d회 뒤)" % hub_failures)
                        audit.write({"event": "hub_recovered",
                                     "failures": hub_failures})
                    hub_failures = 0
                    if commands == 0:
                        controller.note_idle()
            except Exception as exc:  # 폴링 한 번의 실패가 프로세스를 죽이지 않게
                hub_failures += 1
                controller.note_error(str(exc))
                audit.write({"event": "poll_failed", "error": str(exc)})
                print("[pc-agent] 폴링 실패: %s" % exc)
            _write_heartbeat(agent, hub_failures)
            iterations += 1
            if once:
                break
            if max_iterations is not None and iterations >= max_iterations:
                break
            # 허브가 안 닿을 땐 간격을 늘려 재시도하되, 절대 포기하지 않는다.
            # 모니터 off·네트워크 일시 단절 뒤에도 스스로 회복해야 한다.
            if channel == "direct" and not hub_failures:
                wait = 0.1  # 롱폴링 자체가 대기 역할
            else:
                wait = interval * min(2 ** hub_failures, 10) if hub_failures else interval
            for _ in range(int(max(1, wait * 10))):
                if stop["flag"]:
                    break
                time.sleep(0.1)

    finally:
        if keep_awake is not None:
            keep_awake.stop()

    state = agent["status"].snapshot()
    audit.write({"event": "session_end", "state": state["state"], "detail": state["detail"]})
    print("[pc-agent] 종료 (%s)" % state["label"])
    return exit_code


def run_selftest(agent: dict, target: str) -> int:
    """허브 없이 읽기 동사 4개를 로컬에서 확인한다."""
    fs: ReadOnlyFS = agent["fs"]
    print("[selftest] 허용 폴더:", agent["config"]["allowed_roots"])
    try:
        listing = fs.list_dir(target)
        print("[selftest] list_dir OK · 항목 %d개" % listing["count"])
        files = [e for e in listing["entries"] if not e["is_dir"] and not e.get("sensitive")]
        if not files:
            for entry in listing["entries"]:
                if entry["is_dir"] and not entry.get("sensitive"):
                    sub = fs.list_dir(os.path.join(listing["path"], entry["name"]))
                    files = [e for e in sub["entries"] if not e["is_dir"] and not e.get("sensitive")]
                    if files:
                        listing = sub
                        break
        if files:
            first = os.path.join(listing["path"], files[0]["name"])
            info = fs.read_file(first)
            print("[selftest] read_file OK · %s · %d바이트 (%s)"
                  % (files[0]["name"], info["bytes_read"], info.get("encoding")))
            print("[selftest] stat OK ·", fs.stat(first)["size"])
        search = fs.search_text(target, "e", max_matches=5, max_files=50)
        print("[selftest] search_text OK · 결과 %d건" % search["match_count"])
    except (FSError, PolicyError) as exc:
        print("[selftest] 실패: %s" % exc)
        return 1
    print("[selftest] 통과")
    return 0


def run_offline_test(agent: dict) -> int:
    """허브 없이 '가짜 요청'으로 7단계 검사를 확인한다(개발용)."""
    processor: CommandProcessor = agent["processor"]
    root = agent["config"]["allowed_roots"][0]
    payload = {
        "type": "pc.command",
        "request_id": new_request_id(),
        "issued_at": time.time(),
        "expires_at": time.time() + 60,
        "command": "list_dir",
        "args": {"path": root},
    }
    sender = agent["config"]["allowed_handles"][0]
    print(json.dumps(processor.handle(payload, sender), ensure_ascii=False, indent=2))
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="PC 제어 에이전트 v0 (읽기 전용)")
    parser.add_argument("--config", default="config.json", help="설정 파일 경로")
    parser.add_argument("--no-ui", action="store_true", help="트레이·배지 없이 콘솔만")
    parser.add_argument("--once", action="store_true", help="폴링 1회만")
    parser.add_argument("--interval", type=float, default=None, help="폴링 간격(초) 덮어쓰기")
    parser.add_argument("--selftest", metavar="PATH", help="허브 없이 읽기 동사 확인")
    parser.add_argument("--offline-test", action="store_true", help="가짜 요청 1건 처리(개발용)")
    parser.add_argument("--version", action="version", version="pc-agent v" + AGENT_VERSION)
    args = parser.parse_args(argv)

    config_path = args.config
    if not os.path.exists(config_path):
        fallback = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.example.json")
        print("[pc-agent] %s 가 없습니다. %s 로 대신합니다." % (config_path, fallback))
        config_path = fallback

    config = load_config(config_path)
    agent = build_agent(config, ui_enabled=not args.no_ui,
                        config_dir=os.path.dirname(os.path.abspath(config_path)))

    if args.selftest:
        return run_selftest(agent, args.selftest)
    if args.offline_test:
        return run_offline_test(agent)

    if not args.no_ui:
        agent["ui"].start()

    interval = args.interval if args.interval is not None else float(config["poll_interval_seconds"])
    try:
        return run_poll_loop(agent, interval=interval, once=args.once)
    finally:
        # 끊기: 남은 명령은 실행하지 않고 폐기한다.
        if agent["registry"] is not None:
            agent["registry"].prune()


if __name__ == "__main__":
    raise SystemExit(main())
