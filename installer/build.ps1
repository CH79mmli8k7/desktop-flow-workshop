param(
    [string]$Python = ".\.venv\Scripts\python.exe",
    [string]$PostgreSQLInstaller = "",
    [string]$InnoCompiler = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
if (-not (Test-Path $Python)) { throw "未找到构建用 Python：$Python" }
$env:Path = (($env:Path -split ";") | Where-Object {
    $_ -and $_ -notmatch "OpenAI\.CodexPrimaryRuntime|\\\.cache\\codex-runtimes"
}) -join ";"

& $Python -m pip install -r requirements.txt -r build-requirements.txt
if ($LASTEXITCODE -ne 0) { throw "构建依赖安装失败" }

$packageRoot = Join-Path $root "dist\package"
& $Python -m PyInstaller --noconfirm --clean --onedir --windowed --distpath $packageRoot `
    --name DesktopFlowWorkshop --icon assets\app_icon.ico `
    --add-data "assets\app_icon.ico:assets" --add-data "assets\spin_up.svg:assets" --add-data "assets\spin_down.svg:assets" `
    --collect-all rapidocr_onnxruntime --collect-all psycopg --collect-all cryptography `
    --hidden-import coordinator_service --hidden-import pyautogui --hidden-import pyperclip app.py
if ($LASTEXITCODE -ne 0) { throw "应用打包失败" }

$payload = Join-Path $packageRoot "DesktopFlowWorkshop\installer"
New-Item -ItemType Directory -Force -Path $payload | Out-Null
Copy-Item "$PSScriptRoot\*.ps1" $payload -Force
if (-not $PostgreSQLInstaller) {
    $PostgreSQLInstaller = Get-ChildItem (Join-Path $root "build-tools\postgresql-*-windows-x64.exe") -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1 -ExpandProperty FullName
}
if ($PostgreSQLInstaller) {
    if (-not (Test-Path $PostgreSQLInstaller)) { throw "PostgreSQL 安装程序不存在：$PostgreSQLInstaller" }
    Copy-Item $PostgreSQLInstaller (Join-Path $payload "postgresql-installer.exe") -Force
}

$iscc = @(
    $InnoCompiler,
    (Join-Path $root "build-tools\InnoSetup6\ISCC.exe"),
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $iscc) {
    Write-Host "应用已打包到 dist\DesktopFlowWorkshop。安装 Inno Setup 6 后可生成统一安装程序。"
    exit 0
}
& $iscc "$PSScriptRoot\desktop_flow.iss"
if ($LASTEXITCODE -ne 0) { throw "安装程序生成失败" }
Write-Host "安装程序已生成到 dist\installer。"
