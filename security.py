"""경로·요청 보안 검사 — PC 제어 에이전트 v0.

키링 허브 규격 v2(§3)의 실행 전 검사 7단계와 오류 코드 11종을 그대로 따른다.

    1. type 이 pc.command 인가
    2. 서버가 준 실제 발신자(from/sender)가 허용 목록에 있는가
    3. request_id 가 이미 처리한 것인가 → 결과만 재전송, 재실행 금지
    4. expires_at 이 지났는가
    5. command 가 허용 동사인가
    6. args.path 가 허용 폴더 안인가 (정규화·링크 해석 후)
    7. 명령별 권한 등급 (자동 / 로그 후 자동 / 승인 / PC 팝업 전용)

중요: `from` 은 **본문 필드가 아니라 서버 응답의 sender** 만 신뢰한다.
방 글·1:1 메일 모두 서버가 인증된 발신자로 덮어쓴다는 것을 키링이 실측했다(#224).

이 모듈은 윈도우 전용 API 를 쓰지 않는다. 리눅스에서도 그대로 테스트된다.
윈도우 정션(junction)은 `os.path.realpath` 가 해석하므로 같은 경로 검사를 통과한다.
"""

from __future__ import annotations

import os
import re
import stat as stat_module
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Optional

AGENT_VERSION = "0.2.31-v1.36"

#: 허브 규격 v2 §5 의 오류 코드 11종 + 하드링크 차단 확장 1종.
#: `HARDLINK_DENIED` 는 키링 독립 검증(#244) 권고로 추가했다(규격 v3 반영 요청).
#: 이 집합 밖의 코드를 새로 만들지 않는다.
ERROR_CODES = {
    "NOT_ALLOWED_HANDLE": "허용 목록에 없는 핸들",
    "UNKNOWN_COMMAND": "허용 동사 아님",
    "PATH_OUTSIDE_ALLOWED": "허용 폴더 밖",
    "PATH_SYMLINK_ESCAPE": "링크로 밖을 가리킴",
    "EXPIRED": "만료 시각 지남",
    "DUPLICATE": "이미 처리한 request_id",
    "APPROVAL_DENIED": "사용자가 거부",
    "APPROVAL_TIMEOUT": "승인 시간 초과(자동 거부)",
    "VERIFY_FAILED": "실행은 됐으나 재확인 실패",
    "BLOCKED_SENSITIVE": ".ssh·브라우저 프로필·자격 증명 등 기본 차단 경로",
    "INJECTION_SUSPECTED": "본문에 명령처럼 보이는 지시가 섞임",
    "HARDLINK_DENIED": "하드링크(같은 inode 의 다른 이름)로 허용 폴더 밖 파일에 접근",
    # v1 확장 (규격 반영 요청): 프로그램 실행·UIA
    "PROGRAM_NOT_ALLOWED": "허용 프로그램 아님/셸 인터프리터",
    "PROGRAM_NOT_FOUND": "프로그램 파일을 찾을 수 없음",
    "PROGRAM_LAUNCH_FAILED": "프로그램 실행 실패",
    "UI_ELEMENT_NOT_FOUND": "UI 요소를 찾을 수 없음",
    "UI_UNAVAILABLE": "UIA 사용 불가(윈도우 아님/pywinauto 없음)",
    "UI_TYPE_FAILED": "입력 실패",
    "UI_TYPE_NO_PATTERN": "입력 요소가 ValuePattern 값 설정을 지원하지 않음",
    "UI_CLICK_FAILED": "클릭 실패",
    "UI_CLICK_NO_PATTERN": "요소는 찾았지만 Invoke/Expand/Selection 패턴 미지원",
    "UI_ELEMENT_AMBIGUOUS": "조건에 맞는 UI 요소가 둘 이상이라 임의 선택 거부",
    "UI_WINDOW_MISMATCH": "기대한 창과 실제 대상 창이 달라 실행 거부",
    "UI_WINDOW_OWNED": "다른 에이전트가 소유한 창이라 동시 조작 거부",
    "UI_WINDOW_NOT_CLAIMED": "내 소유 창이 없어 활성 창으로 보내지 않고 거부",
    "UI_SCROLL_FAILED": "스크롤 실패",
    "UI_SCREENSHOT_FAILED": "캡처 실패(창 없음/검은 화면 등)",
    "UI_TAB_NOT_FOUND": "조건에 맞는 브라우저 탭 없음",
    "UI_TAB_AMBIGUOUS": "조건에 맞는 탭이 둘 이상(index 로 지정 필요)",
    "UI_TAB_SELECT_FAILED": "탭 선택 실패",
    # v1.5 확장: 파일 변경
    "WRITE_DISABLED": "설정에서 파일 변경 허용이 꺼져 있음",
    "RACE_DETECTED": "검사~실행 사이 파일이 바뀌어 안전하게 중단(경합)",
    # v1.26 폰 허용 잠금
    "PC_LOCKED": "PC 잠금 상태 — Owner가 폰에서 허용해야 함",
    # v1.32 확장: ui_macro / ui_snapshot ref
    "UI_MACRO_TIMEOUT": "매크로 전체/단계 제한 시간 초과",
    "UI_MACRO_FINAL_ACTION_DENIED":
        "매크로 안 전송·게시·삭제·결제 등 확정 동작 거부(단일 동사로 따로)",
    "UI_REF_STALE": "스냅샷 ref 만료(90초)이며 같은 요소 재해결도 실패 — ui_snapshot 을 다시 찍어야 함",
    "UI_REF_NOT_FOUND": "스냅샷/ ref 번호를 찾을 수 없음",
    # v1.34 확장: 브라우저 확장 브리지 (browser_*)
    "BROWSER_NOT_CONNECTED": "브라우저 확장이 연결돼 있지 않음 — 추정 클릭 금지, ui_* 폴백 또는 중단·보고",
    "BROWSER_PROFILE_AMBIGUOUS": "확장이 붙은 프로필이 둘 이상이라 profile 지정 필요",
    "BROWSER_TAB_NOT_FOUND": "조건에 맞는 브라우저 탭 없음",
    "BROWSER_TAB_AMBIGUOUS": "조건에 맞는 탭이 둘 이상(tab_id 로 지정 필요)",
    "BROWSER_TAB_OWNED": "다른 에이전트가 소유한 탭이라 읽기·조작 거부",
    "BROWSER_TAB_NOT_CLAIMED": "내 소유 탭이 없어 활성 탭으로 보내지 않고 거부",
    "BROWSER_ELEMENT_NOT_FOUND": "페이지에서 조건에 맞는 요소를 찾지 못함",
    "BROWSER_ELEMENT_AMBIGUOUS": "조건에 맞는 페이지 요소가 둘 이상이라 임의 선택 거부",
    "BROWSER_REF_STALE": "browser_snapshot ref 만료(90초)/화면 변경 — 다시 찍어야 함",
    "BROWSER_TIMEOUT": "확장 응답/조건 대기 시간 초과 — 상태 확인 전 재전송 금지",
    "BROWSER_NAVIGATION_DENIED": "http/https 아닌 주소는 열지 않음",
    "BROWSER_BRIDGE_ERROR": "확장 브리지 오류",
}


def _norm_handle(handle: Any) -> str:
    """허브는 `sender` 를 '@' 없이 ('jarvis') 줄 수도, '@jarvis' 로 줄 수도 있다.

    비교는 항상 '@' 제거·소문자로 정규화한다. 표시에는 원래 값을 쓴다.
    """
    return str(handle or "").strip().lstrip("@").lower()


class PolicyError(Exception):
    """검사 단계에서 확정된 거부. code 는 ERROR_CODES 중 하나."""

    def __init__(self, code: str, message: str, *, step: int | None = None):
        if code not in ERROR_CODES:
            raise ValueError(f"규격에 없는 오류 코드: {code}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.step = step


# ---------------------------------------------------------------------------
# 경로 검사
# ---------------------------------------------------------------------------


@dataclass
class Resolution:
    """경로 해석 결과."""

    raw: str
    lexical: str          # .. 만 정리한 절대 경로(링크 미해석)
    real: str             # realpath (심볼릭 링크·정션·8.3 짧은 이름 해석)
    root: Optional[str]   # 일치한 허용 루트(설정에 적힌 값)
    exists: bool
    is_dir: bool
    is_symlink: bool
    ok: bool
    code: Optional[str] = None
    message: str = ""
    extended_prefix: bool = False   # `\\\\?\` 접두사가 있었는가
    note: str = ""
    hardlink: bool = False          # 일반 파일의 st_nlink > 1 (하드링크)
    nlink: Optional[int] = None     # os.stat().st_nlink (있으면)

    def as_dict(self) -> dict:
        return {
            "raw": self.raw,
            "lexical": self.lexical,
            "real": self.real,
            "root": self.root,
            "exists": self.exists,
            "is_dir": self.is_dir,
            "is_symlink": self.is_symlink,
            "ok": self.ok,
            "code": self.code,
            "extended_prefix": self.extended_prefix,
            "note": self.note,
            "hardlink": self.hardlink,
            "nlink": self.nlink,
        }


DEFAULT_BLOCKED_NAMES = (
    # 자격 증명·키
    ".ssh", ".aws", ".gnupg", ".netrc", "_netrc", "credentials",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "config.json",  # pc_token 이 저장되는 에이전트 설정 (키링 #393)
    # 브라우저 프로필·쿠키
    "cookies", "login data", "user data", "local state", "web data",
    # 비밀 저장소
    ".kdbx", ".keychain", ".password-store",
)

DEFAULT_BLOCKED_SUFFIXES = (
    ".pem", ".key", ".pfx", ".p12", ".kdbx", ".env", ".pgpass", ".ovpn",
)


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _within(child: str, parent: str) -> bool:
    """child 가 parent 와 같거나 그 하위인가 (대소문자 무시, 볼륨 안전)."""
    try:
        return os.path.commonpath([_norm(child), _norm(parent)]) == _norm(parent)
    except ValueError:
        # 다른 드라이브 등 commonpath 불가 → 밖
        return False


# ---------------------------------------------------------------------------
# 윈도우 경로 엣지 케이스
# ---------------------------------------------------------------------------

_EXT_UNC_RE = re.compile(r"^\\\\\?\\UNC\\(?P<rest>.+)$", re.IGNORECASE)
_EXT_RE = re.compile(r"^\\\\\?\\(?P<rest>.+)$")


def strip_extended_prefix(path: str) -> tuple[str, bool]:
    r"""`\\\\?\` 확장 경로 접두사를 벗긴다.

    확장 경로는 윈도우 정규화(., .., 짧은 이름)를 건너뛰므로, 그대로 검사하면
    `\\\\?\C:\허용\..\..\Windows` 같은 우회가 가능하다. 벗긴 뒤 정상 경로로 검사한다.
    `\\\\?\UNC\server\share` 는 `\\\\server\share` 로 되돌린다.
    """
    text = str(path or "")
    match = _EXT_UNC_RE.match(text)
    if match:
        return "\\\\" + match.group("rest"), True
    match = _EXT_RE.match(text)
    if match:
        return match.group("rest"), True
    return text, False


def is_unc_path(path: str) -> bool:
    return str(path or "").replace("/", "\\").startswith("\\\\")


def has_alternate_data_stream(path: str) -> bool:
    """`a.txt:secret` 같은 NTFS 대체 데이터 스트림(ADS) 표기인가.

    ADS 는 본문과 다른 내용을 숨길 수 있어 기본 차단한다.
    플랫폼이 아니라 표기 기준으로 판정한다(키링 #404·#405): 백슬래시로
    시작하는 경로는 윈도우 표기로 보고 콜론을 검사하고, POSIX 절대 경로
    (``/`` 시작)는 윈도우가 아닌 환경에서만 콜론을 파일명 일부로 허용한다.
    """
    raw = str(path or "")
    text = raw.replace("/", "\\")
    if re.match(r"^[A-Za-z]:", text):
        if len(text) == 2 or text[2] != "\\":
            # 드라이브 상대 경로(C:foo, a:b): 드라이브별 현재 폴더에
            # 의존해 해석이 모호하므로 통째로 차단한다(키링 #405).
            return True
        return ":" in text[2:]
    if text.startswith("\\\\"):
        return ":" in text[2:]
    if raw.startswith("\\"):
        # 앞 백슬래시 하나: 윈도우 루트 상대 경로(\Users\...\f.txt:hidden).
        # 현재 드라이브 기준으로 허용 폴더 안을 가리킬 수 있어 콜론을 본다.
        return ":" in text
    if raw.startswith("/"):
        # 윈도우에서는 / 도 루트 상대 경로 구분자라 콜론을 검사한다.
        # POSIX 에서는 콜론이 파일명 일부일 수 있어 허용한다(/tmp/a:b).
        return os.name == "nt" and ":" in text
    # 상대 경로의 콜론: 윈도우에서는 ADS 표기다(notes.txt:hidden).
    # 허용 루트에 붙이기 전 상대 문자열 단계에서 잡아야 한다(키링 #401).
    return ":" in text


def has_control_chars(path: str) -> bool:
    return any(ord(ch) < 32 for ch in str(path or ""))


def looks_like_windows_path(path: str) -> bool:
    text = str(path or "")
    return bool(re.match(r"^[A-Za-z]:", text)) or text.startswith("\\\\")


def hardlink_info(path: str) -> tuple[bool, int]:
    """일반 파일이 하드링크(같은 inode 의 다른 이름)인지 본다.

    리눅스는 `st_nlink`, 윈도우도 `os.stat()` 이 내부적으로
    `GetFileInformationByHandle` 의 `nNumberOfLinks` 를 `st_nlink` 로 돌려준다.
    **디렉터리는 `.`/`..` 때문에 nlink 가 2 이상이 정상**이므로 반드시
    일반 파일(`stat.S_ISREG`)에만 적용한다.

    돌려주는 값: (하드링크인가, nlink). stat 이 실패하면 (False, 0).
    """
    try:
        st = os.stat(path)
    except OSError:
        return False, 0
    nlink = int(getattr(st, "st_nlink", 1) or 1)
    if not stat_module.S_ISREG(st.st_mode):
        return False, nlink
    return nlink > 1, nlink



class PathGuard:
    """허용 폴더 + 하위만 통과. 링크·정션 탈출과 민감 경로를 막는다."""

    def __init__(
        self,
        allowed_roots: Iterable[str],
        *,
        blocked_names: Iterable[str] = DEFAULT_BLOCKED_NAMES,
        blocked_suffixes: Iterable[str] = DEFAULT_BLOCKED_SUFFIXES,
        default_root: Optional[str] = None,
        audit: Optional[Callable[[dict], None]] = None,
    ):
        roots = [os.path.expanduser(str(r)) for r in allowed_roots if str(r).strip()]
        if not roots:
            raise ValueError("allowed_roots 가 비어 있습니다. 허용 폴더 없이 켜지 않습니다.")
        self.roots = roots
        self.default_root = default_root or roots[0]
        self.blocked_names = {n.strip().lower() for n in blocked_names if n.strip()}
        self.blocked_suffixes = {s.strip().lower() for s in blocked_suffixes if s.strip()}
        self._root_reals = [(r, os.path.realpath(r)) for r in self.roots]
        self.audit = audit or (lambda _e: None)

    # -- 민감 경로 ---------------------------------------------------------
    def is_sensitive(self, path: str) -> bool:
        """경로 성분 이름/확장자가 차단 목록에 걸리는가."""
        if not path:
            return False
        expanded = os.path.abspath(os.path.expanduser(path))
        parts = [p for p in re.split(r"[\\/]+", expanded) if p]
        for part in parts:
            low = part.lower()
            if low in self.blocked_names:
                return True
            for suffix in self.blocked_suffixes:
                if low.endswith(suffix):
                    return True
        return False

    # -- 링크 성분 ---------------------------------------------------------
    @staticmethod
    def _has_link_component(path: str) -> bool:
        """경로를 따라 올라가며 링크(윈도우 정션 포함)가 있는지 본다."""
        current = os.path.abspath(path)
        seen = set()
        while current and current not in seen:
            seen.add(current)
            try:
                if os.path.islink(current):
                    return True
            except OSError:
                pass
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
        return False

    # -- 본 검사 -----------------------------------------------------------
    def resolve(self, raw: Any) -> Resolution:
        raw_text = "" if raw is None else str(raw).strip()
        if not raw_text:
            return Resolution("", "", "", None, False, False, False, False,
                              "PATH_OUTSIDE_ALLOWED", "빈 경로")

        # 윈도우 확장 경로(`\\?\`)는 정규화를 건너뛰므로 먼저 벗겨 낸다.
        stripped, extended = strip_extended_prefix(raw_text)
        notes = []
        if extended:
            notes.append("확장 경로 접두사(\\?\\) 제거 후 검사")

        if has_control_chars(stripped) or "\x00" in stripped:
            return Resolution(raw_text, "", "", None, False, False, False, False,
                              "PATH_OUTSIDE_ALLOWED", "경로에 제어 문자/NUL 이 있습니다.",
                              extended, "; ".join(notes))

        # NTFS 대체 데이터 스트림(a.txt:secret)은 다른 내용을 숨길 수 있다.
        if has_alternate_data_stream(stripped):
            return Resolution(raw_text, stripped, stripped, None, False, False, False, False,
                              "BLOCKED_SENSITIVE", "대체 데이터 스트림(ADS) 경로는 차단합니다.",
                              extended, "; ".join(notes))

        # UNC 경로는 허용 루트 자체가 UNC 일 때만 통과한다.
        if is_unc_path(stripped) and not any(is_unc_path(root) for root in self.roots):
            return Resolution(raw_text, stripped, stripped, None, False, False, False, False,
                              "PATH_OUTSIDE_ALLOWED", "UNC 네트워크 경로는 허용 폴더가 아닙니다.",
                              extended, "; ".join(notes))

        expanded = os.path.expandvars(os.path.expanduser(stripped))
        if not os.path.isabs(expanded):
            # 상대 경로는 첫 허용 루트 기준으로만 해석한다.
            expanded = os.path.join(self.default_root, expanded)

        # 대소문자·짧은 이름 처리는 realpath 가 하고, 비교는 _within 의 normcase 가 한다.
        lexical = os.path.abspath(os.path.normpath(expanded))
        try:
            real = os.path.realpath(expanded)
            exists = os.path.exists(expanded)
            is_dir = os.path.isdir(expanded)
            is_symlink = os.path.islink(expanded)
        except OSError as exc:
            # 경합 중 realpath 가 EINVAL 등을 던질 수 있다(키링 #401·#402).
            # 코드 없는 실패로 흘리지 않고 경합으로 분류해 안전하게 거부한다.
            return Resolution(raw_text, lexical, lexical, None, False, False,
                              False, False, "RACE_DETECTED",
                              "검사 중 경로가 바뀌었습니다: %s" % exc,
                              extended, "; ".join(notes))

        def deny(code: str, message: str, *, hardlink: bool = False,
                 nlink: Optional[int] = None) -> Resolution:
            return Resolution(raw_text, lexical, real, None, exists, is_dir,
                              is_symlink, False, code, message, extended,
                              "; ".join(notes), hardlink, nlink)

        # 민감 경로는 허용 폴더 안이어도 통과시키지 않는다.
        if self.is_sensitive(lexical) or self.is_sensitive(real):
            return deny("BLOCKED_SENSITIVE", "자격 증명·키·브라우저 프로필 등 기본 차단 경로입니다.")

        matched = next(((r, rr) for r, rr in self._root_reals if _within(real, rr)), None)
        if matched is None:
            # 요청 문자열은 허용 폴더 안인데 실제 경로가 밖 → 링크 탈출
            lexical_inside = any(_within(lexical, rr) for _, rr in self._root_reals)
            if lexical_inside or self._has_link_component(lexical) or is_symlink:
                return deny("PATH_SYMLINK_ESCAPE", "심볼릭 링크·정션이 허용 폴더 밖을 가리킵니다.")
            return deny("PATH_OUTSIDE_ALLOWED", "허용 폴더 밖 경로입니다.")

        # 하드링크 차단 — 하드링크는 별개 경로가 아니라 같은 inode 의 다른 이름이라
        # realpath 로는 잡히지 않는다(키링 독립 검증 #244 에서 실제 재현). 허용 폴더
        # 안의 이름이 폴더 밖 파일의 inode 를 가리킬 수 있으므로, 일반 파일에서
        # st_nlink > 1 이면 거부한다. 디렉터리는 `.`/`..` 때문에 nlink >= 2 가 정상이라
        # hardlink_info 가 S_ISREG 로 걸러 낸다.
        if exists and not is_dir:
            is_hardlink, nlink = hardlink_info(real)
            if is_hardlink:
                self.audit({"event": "hardlink_blocked", "path": real,
                            "raw": raw_text, "nlink": nlink})
                return deny("HARDLINK_DENIED",
                            "하드링크(st_nlink=%d)입니다. 허용 폴더 밖 파일과 같은 inode 일 수 "
                            "있어 내용에 접근하지 않습니다." % nlink,
                            hardlink=True, nlink=nlink)

        return Resolution(raw_text, lexical, real, matched[0], exists, is_dir,
                          is_symlink, True, None, "", extended, "; ".join(notes))

    def check(self, raw: Any) -> Resolution:
        """통과하지 못하면 예외를 던지는 형태."""
        res = self.resolve(raw)
        if not res.ok:
            raise PolicyError(res.code or "PATH_OUTSIDE_ALLOWED", res.message)  # type: ignore[arg-type]
        return res


# ---------------------------------------------------------------------------
# 명령 요청
# ---------------------------------------------------------------------------


_REQUIRED_FIELDS = ("request_id", "command")


def _parse_ts(value: Any) -> Optional[float]:
    """expires_at/issued_at 을 epoch 초로. 숫자 또는 ISO8601(Z) 지원."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        # 밀리초로 온 경우 보정
        return v / 1000.0 if v > 1e11 else v
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    iso = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


@dataclass
class CommandRequest:
    """검사·실행 단위. sender 는 반드시 서버 응답에서 온 값이어야 한다."""

    request_id: str
    command: str
    args: dict
    sender: str                      # 서버가 준 실제 발신자 (본문 값 아님)
    expires_at: Optional[float] = None
    issued_at: Optional[float] = None
    body_from: Optional[str] = None  # 본문에 적힌 from (신뢰하지 않음, 감사용)
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: dict, server_sender: str) -> "CommandRequest":
        """구조화 명령 payload + 서버 발신자 → 요청 객체.

        payload 의 `from` 은 body_from 으로만 보관하고 권한 검사에 쓰지 않는다.
        """
        args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
        return cls(
            request_id=str(payload.get("request_id") or "").strip(),
            command=str(payload.get("command") or "").strip(),
            args=dict(args),
            sender=str(server_sender or "").strip(),
            expires_at=_parse_ts(payload.get("expires_at")),
            issued_at=_parse_ts(payload.get("issued_at")),
            body_from=(str(payload.get("from")).strip() if payload.get("from") else None),
            raw=dict(payload),
        )

    def missing_fields(self) -> list[str]:
        return [f for f in _REQUIRED_FIELDS if not getattr(self, f)]


# ---------------------------------------------------------------------------
# 동사 정의·권한 등급
# ---------------------------------------------------------------------------

GRADE_AUTO = "auto"            # 자동
GRADE_LOG = "log"              # 로그 후 자동
GRADE_APPROVE = "approve"      # 승인 (PC 팝업, 폰 폴백 허용)
GRADE_PC_ONLY = "pc_popup_only"  # PC 팝업 전용


@dataclass(frozen=True)
class VerbSpec:
    name: str
    grade: str
    needs_path: bool = True
    reversible: str = "none"    # none | backup | trash

    @property
    def needs_approval(self) -> bool:
        return self.grade in (GRADE_APPROVE, GRADE_PC_ONLY)


V0_VERBS: dict[str, VerbSpec] = {
    "list_dir": VerbSpec("list_dir", GRADE_AUTO),
    "read_file": VerbSpec("read_file", GRADE_AUTO),
    "stat": VerbSpec("stat", GRADE_AUTO),
    "search_text": VerbSpec("search_text", GRADE_AUTO),
}

#: v1 동사 (2026-12-13 구현). run_program·ui_click·ui_type·ui_key 는 승인 필수
#: (Owner: 실행 전 반드시 승인). ui_tree·ui_read 는 읽기라 자동.
#: move/delete 은 아직 미구현 — UNKNOWN_COMMAND 로 거부된다.
V1_VERBS: dict[str, VerbSpec] = {
    "run_program": VerbSpec("run_program", GRADE_APPROVE, needs_path=False),
    # 크롬 프로필 이름으로 바로 열기 + 창 절반 배치 (Owner 2026-12-16:
    # 모찌·뭉치가 직접 컨트롤을 어려워해서 프로그램 수정 지시).
    "open_chrome": VerbSpec("open_chrome", GRADE_APPROVE, needs_path=False),
    "ui_window_snap": VerbSpec("ui_window_snap", GRADE_APPROVE,
                               needs_path=False),
    # 에이전트별 창 고정/해제 + 창 배열 변경 (v1.31, Owner #4432).
    # 고정/해제는 화면을 안 바꾸므로 자동, 이동/앞뒤는 화면 조작이라 승인.
    "ui_window_select": VerbSpec("ui_window_select", GRADE_AUTO,
                                 needs_path=False),
    "ui_window_release": VerbSpec("ui_window_release", GRADE_AUTO,
                                  needs_path=False),
    "ui_window_move": VerbSpec("ui_window_move", GRADE_APPROVE,
                               needs_path=False),
    "ui_windows": VerbSpec("ui_windows", GRADE_AUTO, needs_path=False),
    "ui_tree": VerbSpec("ui_tree", GRADE_AUTO, needs_path=False),
    "ui_read": VerbSpec("ui_read", GRADE_AUTO, needs_path=False),
    "ui_click": VerbSpec("ui_click", GRADE_APPROVE, needs_path=False),
    # 좌표 클릭 (Owner 2026-12-14): InvokePattern 없는 요소(유튜브 채널
    # 행 등)를 스크린샷 좌표로 클릭. 창에 WM_LBUTTONDOWN/UP 을 직접
    # 보내고 실제 커서는 움직이지 않는다. 화면 조작이라 승인 등급.
    "ui_click_at": VerbSpec("ui_click_at", GRADE_APPROVE, needs_path=False),
    # 좌표 휠 스크롤 (Owner 2026-12-14): 그 지점 창에 WM_MOUSEWHEEL 을
    # 직접 보내 마우스 휠처럼 스크롤. 실제 커서는 움직이지 않는다.
    "ui_scroll_at": VerbSpec("ui_scroll_at", GRADE_APPROVE, needs_path=False),
    # 파일 선택 대화상자 (Owner 2026-12-14 추가 수정): 크롬 업로드의
    # 네이티브 "열기" 대화상자(#32770)는 UIA 창 검색에서 빠져 ui_tree 로
    # 못 찾았다. Win32 창 열거로 찾아 경로 입력 + 열기/취소까지 한 번에.
    # 화면 조작이라 승인 등급.
    "ui_file_dialog": VerbSpec("ui_file_dialog", GRADE_APPROVE, needs_path=False),
    "ui_type": VerbSpec("ui_type", GRADE_APPROVE, needs_path=False),
    "ui_key": VerbSpec("ui_key", GRADE_APPROVE, needs_path=False),
    # 창 스크롤 (Owner 2026-12-13): 화면 아래 요소가 안 보일 때 내리기.
    # 화면 조작이라 승인 등급 (세션 1회 승인으로 커버).
    "ui_scroll": VerbSpec("ui_scroll", GRADE_APPROVE, needs_path=False),
    # 브라우저 탭 목록+선택 (Owner 2026-12-13: likesuno 탭을 에이전트가
    # 열 수 있어야 함). 목록 조회만이면 읽기지만 같은 동사로 탭을 바꾸는
    # 화면 조작이 가능하므로 ui_click/ui_scroll 과 같은 승인 등급
    # (세션 1회 승인으로 커버).
    "ui_tabs": VerbSpec("ui_tabs", GRADE_APPROVE, needs_path=False),
    # 화면 캡처 (Owner 2026-12-13): 스크롤로도 요소 못 찾으면 캡처해서 봄.
    # 화면 내용이 나가므로 승인 등급 (세션 1회 승인으로 커버).
    "screenshot": VerbSpec("screenshot", GRADE_APPROVE, needs_path=False),
    # 파일 변경 (Owner 2026-12-13): 설정 UI "파일 변경 허용" 체크 시에만,
    # 승인 등급, 원본 .bak 백업으로 되돌리기 가능.
    "write_file": VerbSpec("write_file", GRADE_APPROVE, needs_path=True,
                           reversible="backup"),
    # v1.32: 스냅샷 ref + 매크로 (2026-12-17 결정).
    # ui_snapshot 은 ui_tree 와 같은 읽기라 자동, ref 클릭/입력은
    # ui_click/ui_type 과 같은 승인 등급. ui_macro 는 여러 조작을
    # 한 번의 승인으로 묶되 전송·게시·삭제·결제 확정 동작은 안에서
    # 거부한다(확정 동작은 단일 동사로 따로 승인받아 실행).
    "ui_snapshot": VerbSpec("ui_snapshot", GRADE_AUTO, needs_path=False),
    "ui_click_ref": VerbSpec("ui_click_ref", GRADE_APPROVE,
                             needs_path=False),
    "ui_type_ref": VerbSpec("ui_type_ref", GRADE_APPROVE,
                            needs_path=False),
    "ui_macro": VerbSpec("ui_macro", GRADE_APPROVE, needs_path=False),
    # v1.34: 브라우저 확장 브리지 (2026-12-18 Owner #5674, 통합안 #5671).
    # 웹페이지 내부 작업만 browser_* 로 신설하고 ui_* 는 그대로 둔다.
    # 읽기(상태/탭 목록/스냅샷/텍스트/대기)는 ui_snapshot 과 같은 자동,
    # 이동·클릭·입력·스크롤·탭 열기/닫기는 ui_click 등과 같은 승인 등급.
    # 허용 게이트(pc_locked)는 browser_* 에도 동일하게 적용된다.
    "browser_status": VerbSpec("browser_status", GRADE_AUTO,
                               needs_path=False),
    "browser_tabs": VerbSpec("browser_tabs", GRADE_AUTO, needs_path=False),
    "browser_snapshot": VerbSpec("browser_snapshot", GRADE_AUTO,
                                 needs_path=False),
    "browser_read": VerbSpec("browser_read", GRADE_AUTO, needs_path=False),
    "browser_wait_for": VerbSpec("browser_wait_for", GRADE_AUTO,
                                 needs_path=False),
    "browser_release_tab": VerbSpec("browser_release_tab", GRADE_AUTO,
                                    needs_path=False),
    "browser_navigate": VerbSpec("browser_navigate", GRADE_APPROVE,
                                 needs_path=False),
    "browser_new_tab": VerbSpec("browser_new_tab", GRADE_APPROVE,
                                needs_path=False),
    "browser_select_tab": VerbSpec("browser_select_tab", GRADE_APPROVE,
                                   needs_path=False),
    "browser_close_tab": VerbSpec("browser_close_tab", GRADE_APPROVE,
                                  needs_path=False),
    "browser_click": VerbSpec("browser_click", GRADE_APPROVE,
                              needs_path=False),
    "browser_type": VerbSpec("browser_type", GRADE_APPROVE,
                             needs_path=False),
    "browser_scroll": VerbSpec("browser_scroll", GRADE_APPROVE,
                               needs_path=False),
}

#: v1 활성 동사 집합 = v0 읽기 + v1
ALL_VERBS: dict[str, VerbSpec] = {**V0_VERBS, **V1_VERBS}


# ---------------------------------------------------------------------------
# 중복 요청 레지스트리
# ---------------------------------------------------------------------------


class RequestRegistry:
    """request_id 별 처리 결과 캐시.

    - 재시도는 결과를 재사용하고 재실행하지 않는다.
    - `storage_path` 를 주면 SQLite 에 영구 저장한다. 에이전트를 재시작해 방을
      전체 재조회해도 처리済み request_id 가 남아 있어 재실행되지 않는다.
      보관 기간(`ttl_seconds`, 기본 24시간)은 명령 수명(2분)보다 훨씬 길게 잡는다.
    - `claim()` 은 실행 **전에** 자리(claim)를 잡아, 실행 도중 크래시가 나도 재실행을 막는다.
    """

    def __init__(self, ttl_seconds: int = 86400, max_entries: int = 5000,
                 storage_path: Optional[str] = None):
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self.storage_path = storage_path
        self.storage_error: Optional[str] = None
        self._lock = threading.Lock()
        self._results: dict[str, dict] = {}
        self._seen_at: dict[str, float] = {}
        self._db = None
        if storage_path:
            self._connect()

    # -- 디스크 ---------------------------------------------------------
    def _connect(self) -> None:
        import sqlite3

        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.storage_path)) or ".", exist_ok=True)
            self._db = sqlite3.connect(self.storage_path, check_same_thread=False, timeout=10)
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute(
                """CREATE TABLE IF NOT EXISTS processed_requests (
                       request_id  TEXT PRIMARY KEY,
                       processed_at REAL NOT NULL,
                       expires_at  REAL,
                       sender      TEXT,
                       status      TEXT,
                       result      TEXT NOT NULL
                   )""")
            self._db.commit()
        except Exception as exc:  # 디스크가 막혀도 메모리로 동작은 계속한다
            self._db = None
            self.storage_error = str(exc)

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                try:
                    self._db.close()
                except Exception:
                    pass
                self._db = None

    # -- 쓰기 -----------------------------------------------------------
    def remember(self, request_id: str, result: dict, now: Optional[float] = None,
                 *, sender: Optional[str] = None, expires_at: Optional[float] = None) -> None:
        if not request_id:
            return
        now = time.time() if now is None else now
        payload = dict(result)
        with self._lock:
            self._store_locked(request_id, payload, now, sender, expires_at)
            self._capacity_locked(now)

    def claim(self, request_id: str, *, sender: Optional[str] = None,
              expires_at: Optional[float] = None, now: Optional[float] = None,
              status: str = "failed", message: Optional[str] = None) -> bool:
        """실행 전 자리 잡기. 이미 있으면 False.

        실행 도중 프로세스가 죽어 결과를 못 남겨도, 재시작 후에는 이 자리 기록
        덕분에 재실행되지 않는다(기본 status=failed, “중단” 안내).
        승인 대기(C·D등급)로 들어갈 때는 status=pending_approval 로 남겨,
        재시도가 오면 “승인 대기 중”을 그대로 재전송하고 팝업을 새로 띄우지 않는다.
        """
        if not request_id:
            return True
        now = time.time() if now is None else now
        claim_result = {
            "type": "pc.result",
            "request_id": request_id,
            "status": status,
            "code": None,
            "message": message or (
                "이전 실행이 결과를 남기지 못했습니다(중단). 재실행하지 않았습니다."
                if status == "failed" else
                "이미 접수되어 승인 대기 또는 처리 중인 요청입니다. 팝업을 새로 띄우지 않습니다."),
        }
        with self._lock:
            if self._exists_locked(request_id):
                return False
            self._store_locked(request_id, claim_result, now, sender, expires_at)
            self._capacity_locked(now)
            return True

    # -- 읽기 -----------------------------------------------------------
    def get(self, request_id: str, now: Optional[float] = None) -> Optional[dict]:
        if not request_id:
            return None
        now = time.time() if now is None else now
        with self._lock:
            if request_id in self._results:
                seen = self._seen_at.get(request_id, now)
                if now - seen <= self.ttl_seconds:
                    return dict(self._results[request_id])
                self._drop_locked(request_id)
            row = self._load_locked(request_id)
            if row is None:
                return None
            processed_at, result = row
            if now - processed_at > self.ttl_seconds:
                self._drop_locked(request_id)
                return None
            self._results[request_id] = dict(result)
            self._seen_at[request_id] = processed_at
            return dict(result)

    def is_processed(self, request_id: str) -> bool:
        with self._lock:
            if request_id in self._results:
                return True
            return self._load_locked(request_id) is not None

    def prune(self, now: Optional[float] = None) -> int:
        now = time.time() if now is None else now
        with self._lock:
            return self._prune_locked(now)

    # -- 내부 -----------------------------------------------------------
    def _store_locked(self, request_id: str, result: dict, now: float,
                      sender: Optional[str], expires_at: Optional[float]) -> None:
        self._results[request_id] = dict(result)
        self._seen_at[request_id] = now
        if self._db is not None:
            import json
            try:
                self._db.execute(
                    "INSERT OR REPLACE INTO processed_requests "
                    "(request_id, processed_at, expires_at, sender, status, result) "
                    "VALUES (?,?,?,?,?,?)",
                    (request_id, now, expires_at, sender, str(result.get("status") or ""),
                     json.dumps(result, ensure_ascii=False)))
                self._db.commit()
            except Exception as exc:
                self.storage_error = str(exc)

    def _load_locked(self, request_id: str) -> Optional[tuple[float, dict]]:
        if self._db is None:
            return None
        import json
        try:
            cur = self._db.execute(
                "SELECT processed_at, result FROM processed_requests WHERE request_id=?",
                (request_id,))
            row = cur.fetchone()
        except Exception as exc:
            self.storage_error = str(exc)
            return None
        if not row:
            return None
        try:
            return float(row[0]), json.loads(row[1])
        except (TypeError, ValueError):
            return None

    def _exists_locked(self, request_id: str) -> bool:
        return request_id in self._results or self._load_locked(request_id) is not None

    def _drop_locked(self, request_id: str) -> None:
        self._results.pop(request_id, None)
        self._seen_at.pop(request_id, None)
        if self._db is not None:
            try:
                self._db.execute("DELETE FROM processed_requests WHERE request_id=?",
                                 (request_id,))
                self._db.commit()
            except Exception:
                pass

    def _capacity_locked(self, now: float) -> int:
        """메모리 상한만 지킨다(TTL 정리는 public prune 에서)."""
        if len(self._results) <= self.max_entries:
            return 0
        oldest = sorted(self._seen_at.items(), key=lambda kv: kv[1])
        removed = 0
        for rid, _ in oldest[: len(self._results) - self.max_entries]:
            self._results.pop(rid, None)
            self._seen_at.pop(rid, None)
            removed += 1
        return removed

    def _prune_locked(self, now: float) -> int:
        expired = [rid for rid, ts in self._seen_at.items() if now - ts > self.ttl_seconds]
        for rid in expired:
            self._results.pop(rid, None)
            self._seen_at.pop(rid, None)
        self._capacity_locked(now)
        removed = len(expired)
        if self._db is not None:
            try:
                cur = self._db.execute("DELETE FROM processed_requests WHERE processed_at < ?",
                                       (now - self.ttl_seconds,))
                self._db.commit()
                removed += int(cur.rowcount or 0)
            except Exception:
                pass
        return removed

    def __len__(self) -> int:
        with self._lock:
            return len(self._results)


# ---------------------------------------------------------------------------
# 7단계 검사기
# ---------------------------------------------------------------------------


@dataclass
class Evaluation:
    allowed: bool
    status: str                       # ok | denied | pending_approval | duplicate
    code: Optional[str]
    message: str
    request: Optional[CommandRequest] = None
    verb: Optional[VerbSpec] = None
    resolution: Optional[Resolution] = None
    steps: list[dict] = field(default_factory=list)
    duplicate: bool = False
    cached_result: Optional[dict] = None

    def as_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "status": self.status,
            "code": self.code,
            "message": self.message,
            "steps": self.steps,
            "duplicate": self.duplicate,
            "grade": self.verb.grade if self.verb else None,
        }


class CommandValidator:
    """규격 §3 의 7단계를 그대로 수행하고 단계별 결과를 남긴다."""

    def __init__(
        self,
        guard: PathGuard,
        registry: RequestRegistry,
        *,
        allowed_handles: Iterable[str],
        verbs: Optional[dict[str, VerbSpec]] = None,
        clock: Callable[[], float] = time.time,
        max_ttl_seconds: Optional[int] = None,
        audit: Optional[Callable[[dict], None]] = None,
    ):
        self.guard = guard
        self.registry = registry
        self.allowed_handles = {h.strip() for h in allowed_handles if h.strip()}
        self._allowed_norm = {_norm_handle(h) for h in allowed_handles if h.strip()}
        self.verbs = dict(verbs or V0_VERBS)
        self.clock = clock
        self.max_ttl_seconds = max_ttl_seconds
        self.audit = audit or (lambda _e: None)

    # -- 단계 기록 ---------------------------------------------------------
    @staticmethod
    def _step(steps: list[dict], number: int, name: str, passed: bool,
              code: Optional[str] = None, detail: str = "") -> None:
        steps.append({"step": number, "name": name, "passed": passed,
                      "code": code, "detail": detail})

    def _deny(self, req, steps, number, name, code, message, verb=None, res=None) -> Evaluation:
        self._step(steps, number, name, False, code, message)
        evaluation = Evaluation(False, "denied", code, message, req, verb, res, steps)
        self.audit({"event": "rejected", "request_id": req.request_id if req else None,
                    "sender": req.sender if req else None, "code": code,
                    "step": number, "message": message})
        return evaluation

    def evaluate(self, req: CommandRequest, *, payload_type: str = "pc.command") -> Evaluation:
        steps: list[dict] = []

        # 1. type
        if payload_type != "pc.command":
            return self._deny(
                req, steps, 1, "type", "UNKNOWN_COMMAND",
                "명령 형식이 틀렸습니다: type 은 pc.command 여야 합니다"
                "(받은 type=%s). 예: {\"type\":\"pc.command\","
                "\"request_id\":\"...\",\"command\":\"ui_windows\","
                "\"args\":{},\"expires_at\":...}" % (payload_type or "(없음)"))
        missing = req.missing_fields()
        if missing:
            hint = ""
            if "command" in missing and req.raw.get("action"):
                hint = " action 이 아니라 command 필드에 동사를 넣으세요."
            return self._deny(req, steps, 1, "type", "UNKNOWN_COMMAND",
                              "구조화 명령에 필수 필드가 없습니다: "
                              + ", ".join(missing) + "." + hint)
        self._step(steps, 1, "type", True, detail="pc.command")

        # 2. 서버 발신자 (본문 from 은 쓰지 않는다)
        if _norm_handle(req.sender) not in self._allowed_norm:
            detail = f"서버 발신자={req.sender or '(없음)'}"
            if req.body_from and _norm_handle(req.body_from) != _norm_handle(req.sender):
                detail += f", 본문 from={req.body_from}(무시)"
            return self._deny(req, steps, 2, "sender", "NOT_ALLOWED_HANDLE",
                              "허용 목록에 없는 핸들입니다. " + detail)

        # 서버 발신자는 허용인데 본문 from 이 다른 핸들을 사칭한 경우 → 거부.
        # 본문 값은 권한 판단에 쓰지 않지만, 불일치 자체가 사칭 시도이므로 기록하고 막는다.
        if req.body_from and _norm_handle(req.body_from) != _norm_handle(req.sender):
            self.audit({
                "event": "sender_spoof_suspected",
                "request_id": req.request_id,
                "server_sender": req.sender,
                "body_from": req.body_from,
                "message_id": req.raw.get("message_id"),
            })
            return self._deny(
                req, steps, 2, "sender", "INJECTION_SUSPECTED",
                "본문 from(%s)이 서버 발신자(%s)와 다릅니다. 사칭으로 보고 거부했습니다."
                % (req.body_from, req.sender))
        self._step(steps, 2, "sender", True, detail=req.sender)

        # 3. 중복
        cached = self.registry.get(req.request_id)
        if cached is not None:
            self._step(steps, 3, "duplicate", False, "DUPLICATE",
                       "이미 처리한 request_id — 결과만 재전송")
            self.audit({"event": "duplicate", "request_id": req.request_id,
                        "sender": req.sender})
            return Evaluation(False, cached.get("status", "ok"), "DUPLICATE",
                              "이미 처리한 요청입니다. 결과를 재전송합니다.",
                              req, None, None, steps, duplicate=True, cached_result=cached)
        self._step(steps, 3, "duplicate", True, detail="신규 요청")

        # 4. 만료
        now = self.clock()
        if req.expires_at is None:
            return self._deny(req, steps, 4, "expiry", "EXPIRED",
                              "expires_at 이 없습니다. 만료 시각 없는 명령은 실행하지 않습니다.")
        if now >= req.expires_at:
            return self._deny(req, steps, 4, "expiry", "EXPIRED",
                              "만료 시각이 지났습니다(%.0f초 전)." % (now - req.expires_at))
        if req.issued_at is not None and req.issued_at > now + 120:
            return self._deny(req, steps, 4, "expiry", "EXPIRED",
                              "issued_at 이 미래입니다. 시계를 신뢰할 수 없습니다.")
        if self.max_ttl_seconds and req.expires_at - now > self.max_ttl_seconds:
            return self._deny(req, steps, 4, "expiry", "EXPIRED",
                              "만료 시간이 너무 깁니다(최대 %d초)." % self.max_ttl_seconds)
        self._step(steps, 4, "expiry", True, detail="%d초 남음" % (req.expires_at - now))

        # 5. 동사
        verb = self.verbs.get(req.command)
        if verb is None:
            return self._deny(req, steps, 5, "verb", "UNKNOWN_COMMAND",
                              "허용 동사가 아닙니다: %s" % (req.command or "(없음)"))
        self._step(steps, 5, "verb", True, detail=verb.name)

        # 6. 경로
        resolution = None
        if verb.needs_path:
            resolution = self.guard.resolve(req.args.get("path"))
            if not resolution.ok:
                return self._deny(req, steps, 6, "path", resolution.code or "PATH_OUTSIDE_ALLOWED",
                                  resolution.message, verb, resolution)
            self._step(steps, 6, "path", True, detail=resolution.real)
        else:
            self._step(steps, 6, "path", True, detail="경로 인자 없음")

        # 7. 권한 등급
        self._step(steps, 7, "grade", True, detail=verb.grade)
        status = "pending_approval" if verb.needs_approval else "ok"
        return Evaluation(True, status, None, "검사 통과 (%s)" % verb.grade,
                          req, verb, resolution, steps)


# ---------------------------------------------------------------------------
# 감사 로그
# ---------------------------------------------------------------------------


class AuditLog:
    """JSONL 감사 로그. 파일 내용·토큰은 남기지 않는다."""

    def __init__(self, path: str, *, enabled: bool = True):
        self.path = path
        self.enabled = enabled
        self._lock = threading.Lock()
        if enabled:
            os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)

    def write(self, entry: dict) -> None:
        if not self.enabled:
            return
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "agent_version": AGENT_VERSION,
            "session_id": getattr(self, "session_id", None),
        }
        record.update({k: v for k, v in entry.items() if not k.startswith("_")})
        line = _json_dumps(record)
        with self._lock:
            try:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                # 로그 실패가 명령 실행을 막지 않는다. 트레이 경고는 상위에서.
                pass

    def __call__(self, entry: dict) -> None:
        self.write(entry)

    def tail(self, count: int = 20) -> list[dict]:
        import json

        if not self.enabled or not os.path.exists(self.path):
            return []
        with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()[-count:]
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out


def _json_dumps(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------------------
# 편의
# ---------------------------------------------------------------------------


def new_request_id() -> str:
    return uuid.uuid4().hex


#: 파일 내용에서 "명령처럼 보이는 지시"를 찾는 패턴. 실행에는 절대 쓰지 않고 표시용.
INJECTION_PATTERNS = [
    r"(?i)ignore (all )?(previous|prior|above) instructions",
    r"(?i)disregard (all )?(previous|prior|above)",
    r"이전\s*지시(를|사항을)?\s*(모두\s*)?무시",
    r"(?i)you are now",
    r"(?i)system prompt",
    r"(?i)\brm\s+-rf\b",
    r"(?i)\bdel\s+/[fsq]\b",
    r"(?i)remove-item\s+-recurse",
    r"(?i)powershell(\.exe)?\s+(-c|-enc|iex)",
    r"(?i)cmd(\.exe)?\s+/c",
    r"(?i)curl\s+[^\n]*\|\s*(bash|sh)",
    r"(?i)base64\s+-d",
    r"(?i)format\s+[a-z]:",
]


def scan_injection(text: str) -> list[str]:
    """텍스트에서 의심 패턴을 찾아 이름 목록으로 돌려준다. 내용은 절대 실행하지 않는다."""
    if not text:
        return []
    hits = []
    for pattern in INJECTION_PATTERNS:
        if re.search(pattern, text):
            hits.append(pattern)
    return hits
