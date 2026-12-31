param(
    [ValidateSet("Main", "Secondary")]
    [string]$Role,
    [string]$AppDir = $PSScriptRoot,
    [int]$ServicePort = 39842,
    [switch]$Upgrade
)

$ErrorActionPreference = "Stop"
$logPath = Join-Path $env:ProgramData "DesktopFlowWorkshop\installation.log"

function New-RandomSecret([int]$Bytes = 24) {
    $buffer = New-Object byte[] $Bytes
    $generator = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $generator.GetBytes($buffer) } finally { $generator.Dispose() }
    return [Convert]::ToBase64String($buffer).Replace("+", "A").Replace("/", "B").TrimEnd("=")
}

function Set-AppRole([string]$Value) {
    $machineConfig = Join-Path $env:ProgramData "DesktopFlowWorkshop\installation.json"
    if (Test-Path -LiteralPath $machineConfig) { return }
    New-Item -ItemType Directory -Force -Path (Split-Path $machineConfig) | Out-Null
    @{ role = $Value } | ConvertTo-Json | Set-Content -Path $machineConfig -Encoding UTF8
}

function Wait-Postgres([string]$Root, [int]$Port) {
    $ready = Join-Path $Root "bin\pg_isready.exe"
    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        & $ready -h 127.0.0.1 -p $Port 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { return }
        Start-Sleep -Milliseconds 500
    }
    throw "PostgreSQL 服务启动超时。"
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "安装配置需要管理员权限，请右键安装程序并以管理员身份运行。"
}

$os = Get-CimInstance Win32_OperatingSystem
if (-not [Environment]::Is64BitOperatingSystem -or [int]$os.BuildNumber -lt 17763) {
    throw "安装包要求 Windows 10 1809 或更高版本的 64 位系统。"
}

& (Join-Path $PSScriptRoot "upgrade.ps1") -Role $Role -Upgrade:$Upgrade
if ($Role -eq "Secondary") {
    Set-AppRole "secondary"
    Write-Host "副电脑配置完成。首次启动会自动搜索局域网主电脑。"
    exit 0
}

if ([int]$os.BuildNumber -lt 22000) {
    throw "主电脑按当前部署方案要求 Windows 11 64 位；Windows 10 可以安装为副电脑。"
}

$programData = Join-Path $env:ProgramData "DesktopFlowWorkshop"
$postgresRoot = Join-Path $programData "PostgreSQL"
$postgresData = Join-Path $programData "PostgreSQLData"
$configPath = Join-Path $programData "coordinator.json"
$postgresPort = 55432
$postgresService = "DesktopFlowPostgreSQL"
New-Item -ItemType Directory -Force -Path $programData | Out-Null
trap {
    $message = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') 自动配置失败：$($_.Exception.Message)"
    Add-Content -Path $logPath -Value $message -Encoding UTF8 -ErrorAction SilentlyContinue
    Remove-Item Env:\PGPASSWORD -ErrorAction SilentlyContinue
    [Console]::Error.WriteLine($message)
    exit 1
}

if (Test-Path $configPath) {
    $existingConfig = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($existingConfig.port) { $ServicePort = [int]$existingConfig.port }
} else {
    if ($Upgrade -or (Test-Path -LiteralPath $postgresData)) { throw "检测到旧数据库，已阻止覆盖初始化。" }
    $postgresPassword = New-RandomSecret
    $databasePassword = New-RandomSecret
    $adminToken = New-RandomSecret 32
    $psql = Join-Path $postgresRoot "bin\psql.exe"

    if (Test-Path $psql) { throw "检测到旧版 PostgreSQL，请先恢复原配置。" }
    $bundledInstaller = Join-Path $AppDir "installer\postgresql-installer.exe"
    if (Test-Path $bundledInstaller) {
        $installer = $bundledInstaller
        $arguments = @(
            "--mode", "unattended", "--unattendedmodeui", "minimal",
            "--prefix", $postgresRoot, "--datadir", $postgresData,
            "--servicename", $postgresService, "--serverport", "$postgresPort",
            "--superpassword", $postgresPassword, "--servicepassword", $postgresPassword,
            "--enable-components", "server,commandlinetools",
            "--disable-components", "pgAdmin,stackbuilder"
        )
        $process = Start-Process -FilePath $installer -ArgumentList $arguments -Wait -PassThru
    } else {
        $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
        if (-not $winget) {
            throw "未找到离线 PostgreSQL 安装组件，且系统没有 WinGet。请使用完整离线安装包。"
        }
        $override = "--mode unattended --unattendedmodeui minimal --prefix `"$postgresRoot`" --datadir `"$postgresData`" --servicename $postgresService --serverport $postgresPort --superpassword $postgresPassword --servicepassword $postgresPassword --enable-components server,commandlinetools --disable-components pgAdmin,stackbuilder"
        $process = Start-Process -FilePath $winget.Source -ArgumentList @(
            "install", "--id", "PostgreSQL.PostgreSQL.16", "--exact", "--silent",
            "--accept-package-agreements", "--accept-source-agreements", "--override", $override
        ) -Wait -PassThru
    }
    if ($process.ExitCode -ne 0 -or -not (Test-Path $psql)) {
        throw "PostgreSQL 自动安装失败，退出代码：$($process.ExitCode)"
    }

    Wait-Postgres $postgresRoot $postgresPort
    $env:PGPASSWORD = $postgresPassword
    $roleExists = ((& $psql -h 127.0.0.1 -p $postgresPort -U postgres -d postgres -tAc "SELECT 1 FROM pg_roles WHERE rolname='desktop_flow'") | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) { throw "无法连接自动安装的 PostgreSQL 数据库。" }
    if ($roleExists -ne "1") {
        & $psql -h 127.0.0.1 -p $postgresPort -U postgres -d postgres -v ON_ERROR_STOP=1 -c "CREATE ROLE desktop_flow LOGIN PASSWORD '$databasePassword'" | Out-Null
    } else {
        & $psql -h 127.0.0.1 -p $postgresPort -U postgres -d postgres -v ON_ERROR_STOP=1 -c "ALTER ROLE desktop_flow WITH LOGIN PASSWORD '$databasePassword'" | Out-Null
    }
    if ($LASTEXITCODE -ne 0) { throw "无法创建数据库账号。" }
    $databaseExists = ((& $psql -h 127.0.0.1 -p $postgresPort -U postgres -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='desktop_flow'") | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) { throw "无法检查应用数据库。" }
    if ($databaseExists -ne "1") {
        $createdb = Join-Path $postgresRoot "bin\createdb.exe"
        & $createdb -h 127.0.0.1 -p $postgresPort -U postgres -O desktop_flow desktop_flow
        if ($LASTEXITCODE -ne 0) { throw "无法创建应用数据库。" }
    }
    Remove-Item Env:\PGPASSWORD -ErrorAction SilentlyContinue

    $dsn = "postgresql://desktop_flow:$databasePassword@127.0.0.1:$postgresPort/desktop_flow"
    $config = [ordered]@{
        dsn = $dsn
        port = $ServicePort
        data_dir = $programData
        service_name = $env:COMPUTERNAME
        admin_token = $adminToken
    }
    $config | ConvertTo-Json | Set-Content -Path $configPath -Encoding UTF8
    & icacls.exe $configPath /inheritance:r /grant:r "SYSTEM:F" "$($identity.Name):R" "Administrators:F" | Out-Null
}

$appExe = Join-Path $AppDir "DesktopFlowWorkshop.exe"
Set-AppRole "main"
$action = New-ScheduledTaskAction -Execute $appExe -Argument "--coordinator --config `"$configPath`""
$trigger = New-ScheduledTaskTrigger -AtStartup
$taskPrincipal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName "DesktopFlowCoordinator" -Action $action -Trigger $trigger -Principal $taskPrincipal -Force | Out-Null
Start-ScheduledTask -TaskName "DesktopFlowCoordinator"
$check = Start-Process -FilePath $appExe -ArgumentList "--coordinator --verify-running --config `"$configPath`"" -WindowStyle Hidden -PassThru -Wait
if ($check.ExitCode -ne 0) {
    throw "协同服务未通过启动检查，请核对原证书、数据库及服务端口。"
}

Get-NetFirewallRule -DisplayName "桌面流程协同服务" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName "桌面流程协同服务" -Direction Inbound -Action Allow -Protocol TCP -LocalPort $ServicePort -Profile Private -RemoteAddress LocalSubnet | Out-Null
Get-NetFirewallRule -DisplayName "桌面流程主电脑发现" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName "桌面流程主电脑发现" -Direction Inbound -Action Allow -Protocol UDP -LocalPort 39841 -Profile Private -RemoteAddress LocalSubnet | Out-Null

Write-Host "主电脑配置完成。数据库仅监听本机，局域网只开放协同服务端口 $ServicePort。"
Write-Host "流程运行期间，应用会自动阻止电脑睡眠和显示器息屏。"
Add-Content -Path $logPath -Value "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') 主电脑自动配置完成。" -Encoding UTF8
