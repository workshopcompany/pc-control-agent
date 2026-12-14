@echo off
REM PC 제어 에이전트 v0 - PyInstaller 단일 exe 빌드
REM   build_exe.bat
REM 결과: dist\pc-agent-v0.exe  (콘솔 없이 트레이+배지로 실행)
REM 주의: exe 에 토큰을 넣지 않는다. 실행 시 PC_AGENT_TOKEN 환경변수로 준다.

setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [오류] .venv 가 없습니다. 먼저 install.ps1 을 실행하세요.
    exit /b 1
)

set PY=.venv\Scripts\python.exe

echo == PyInstaller 설치 확인 ==
%PY% -m pip install --upgrade "pyinstaller>=6.3.0" || exit /b 1

echo == 아이콘 준비 ==
if exist "assets\pc-agent.ico" (
    set ICON=--icon "assets\pc-agent.ico"
) else (
    set ICON=
    echo [안내] assets\pc-agent.ico 가 없어 기본 아이콘으로 빌드합니다.
)

echo == 빌드 ==
%PY% -m PyInstaller ^
  --noconfirm --clean --onefile --windowed ^
  --name pc-agent-v0 ^
  %ICON% ^
  --hidden-import pystray._win32 ^
  --hidden-import PIL.ImageDraw ^
  --add-data "config.example.json;." ^
  app.py || exit /b 1

echo.
echo == 완료: dist\pc-agent-v0.exe ==
echo 실행 예:  set PC_AGENT_TOKEN=...  ^&^&  dist\pc-agent-v0.exe
echo 설정 파일은 exe 옆의 config.json 을 읽습니다(없으면 config.example.json).
endlocal
