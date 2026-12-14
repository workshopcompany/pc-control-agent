# PC 제어 에이전트 v0 — 설치·실행 (Windows PowerShell)
#
#   powershell -ExecutionPolicy Bypass -File install.ps1
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Build     # exe 까지
#
# 자동 시작(레지스트리 Run, 작업 스케줄러)은 등록하지 않는다. Owner 결정 #212:
# "쓰 때만 켜는" 온디맨드. the owner이 실행할 때만 에이전트가 산다.

param(
    [switch]$Build,
    [string]$Python = "py",
    [string]$Config = "config.json"
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here

Write-Host "== PC 제어 에이전트 v0 설치 ==" -ForegroundColor Cyan
Write-Host "폴더: $here"

# 1) Python 3.11+ 확인
$pyVersion = & $Python -c "import sys; print('.'.join(map(str, sys.version_info[:2])))"
if ($LASTEXITCODE -ne 0) {
    throw "Python 을 찾지 못했습니다. https://www.python.org/downloads/ 에서 3.11 이상을 설치하세요."
}
$major, $minor = $pyVersion.Split(".")
if ([int]$major -lt 3 -or ([int]$major -eq 3 -and [int]$minor -lt 11)) {
    throw "Python 3.11 이상이 필요합니다. 현재: $pyVersion"
}
Write-Host "Python $pyVersion 확인" -ForegroundColor Green

# 2) 가상환경
if (-not (Test-Path ".venv")) {
    Write-Host "가상환경 생성..."
    & $Python -m venv .venv
}
$venvPython = Join-Path $here ".venv\Scripts\python.exe"

# 3) 의존성
Write-Host "의존성 설치..."
& $venvPython -m pip install --upgrade pip | Out-Null
& $venvPython -m pip install -r requirements.txt
if ($Build) {
    & $venvPython -m pip install "pyinstaller>=6.3.0"
}

# 4) 설정 파일 — 토큰은 파일에 넣지 않는다. 환경변수(PC_AGENT_TOKEN)로만.
if (-not (Test-Path $Config)) {
    Copy-Item "config.example.json" $Config
    Write-Host "설정 파일 생성: $Config" -ForegroundColor Yellow
    Write-Host "  → allowed_roots 를 the owner PC 의 허용 폴더로 바꾸세요." -ForegroundColor Yellow
    Write-Host "  → 예: C:\Users\<you>\Documents\AI_Workspace" -ForegroundColor Yellow
}

# 5) 허브 토큰 (이 창 세션 환경변수. 설정 UI 실행 시 config.json pc_token 에 저장됨)
if (-not $env:PC_AGENT_TOKEN) {
    Write-Host ""
    Write-Host "허브 토큰이 없습니다. 이 창에서 설정하세요(설정 UI에서 입력하면 config.json 에 저장됩니다):" -ForegroundColor Yellow
    $secure = Read-Host "PC_AGENT_TOKEN" -AsSecureString
    $env:PC_AGENT_TOKEN = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
        [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
}

# 6) 자체 점검 (허브 연결 없이 읽기 동사만)
Write-Host "`n== 자체 점검 ==" -ForegroundColor Cyan
& $venvPython main.py --config $Config --selftest (Get-Content $Config -Raw | ConvertFrom-Json).allowed_roots[0]

# 7) 실행 안내
Write-Host ""
Write-Host "== 실행 방법 ==" -ForegroundColor Cyan
Write-Host "  .\.venv\Scripts\python.exe main.py --config $Config        # 트레이+배지"
Write-Host "  .\.venv\Scripts\python.exe main.py --config $Config --no-ui  # 콘솔만"
Write-Host ""
Write-Host "끄기: 플로팅 배지의 '연결 끊기' 1클릭 또는 Ctrl+C" -ForegroundColor Yellow
Write-Host "자동 시작은 등록하지 않았습니다(온디맨드)." -ForegroundColor DarkGray

if ($Build) {
    Write-Host "`nPyInstaller 빌드는 build_exe.bat 을 실행하세요." -ForegroundColor Cyan
}
