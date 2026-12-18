"""시작프로그램 등록 (v1.26, Owner 2026-12-14 지시).

PC를 켜면 프로그램이 자동으로 떠서 **잠금 상태로 접속 대기**한다.
Owner가 폰에서 허용하기 전에는 어떤 AI 명령도 실행되지 않으므로,
자동 실행 자체가 권한을 여는 것은 아니다.

등록 위치: HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run
(관리자 권한 불필요, 현재 사용자 로그인 시 실행)
"""

from __future__ import annotations

import os
import sys
from typing import Optional

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "PCControlAgent"


def build_launch_command(base_dir: Optional[str] = None,
                         executable: Optional[str] = None,
                         frozen: Optional[bool] = None) -> str:
    """시작프로그램에 넣을 실행 명령 문자열.

    exe 빌드(PyInstaller frozen)면 exe 자체를, 소스 실행이면 콘솔 창이
    뜨지 않는 pythonw 로 app.py --autostart 를 실행한다.
    """
    base = base_dir or os.path.dirname(os.path.abspath(__file__))
    exe = executable or sys.executable
    is_frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    if is_frozen:
        return '"%s" --autostart' % exe
    pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if not os.path.exists(pythonw):
        pythonw = exe
    return '"%s" "%s" --autostart' % (pythonw, os.path.join(base, "app.py"))


def _winreg():
    import winreg  # 윈도우 전용; 리눅스 테스트에서는 호출되지 않는다
    return winreg


def is_registered() -> bool:
    if os.name != "nt":
        return False
    try:
        winreg = _winreg()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, VALUE_NAME)
            return bool(value)
    except OSError:
        return False


def register(command: Optional[str] = None) -> bool:
    """시작프로그램 등록. 윈도우가 아니면 False."""
    if os.name != "nt":
        return False
    winreg = _winreg()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ,
                          command or build_launch_command())
    return True


def unregister() -> bool:
    if os.name != "nt":
        return False
    try:
        winreg = _winreg()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, VALUE_NAME)
        return True
    except OSError:
        return False


def apply(enabled: bool) -> bool:
    """체크 상태대로 등록/해제하고 실제 등록 여부를 돌려준다."""
    if enabled:
        register()
    else:
        unregister()
    return is_registered()
