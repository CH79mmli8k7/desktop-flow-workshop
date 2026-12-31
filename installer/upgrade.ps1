param(
    [Parameter(Mandatory)][ValidateSet("Main", "Secondary")][string]$Role,
    [switch]$Upgrade,
    [switch]$CheckOnly
)

$ErrorActionPreference = "Stop"
$root = Join-Path $env:ProgramData "DesktopFlowWorkshop"
$legacy = Join-Path $env:LOCALAPPDATA "DesktopFlowWorkshop\coordinator"
$rolePath = Join-Path $root "installation.json"
$configPath = Join-Path $root "coordinator.json"
$userKey = "HKCU:\Software\DesktopFlowWorkshop\桌面流程工坊\collaboration"

if (Test-Path -LiteralPath $rolePath) {
    $installed = (Get-Content -LiteralPath $rolePath -Raw -Encoding UTF8 | ConvertFrom-Json).role
    if ($installed -ne $Role) { throw "覆盖安装不能更改原电脑角色。" }
}
$savedSettings = Get-ItemProperty -LiteralPath $userKey -Name role,fingerprint -ErrorAction SilentlyContinue
if ($savedSettings.role -in "main", "secondary" -and $savedSettings.role -ne $Role) {
    throw "安装角色与当前用户的协同角色不一致。"
}
$hasDatabase = Test-Path -LiteralPath (Join-Path $root "PostgreSQLData\PG_VERSION")
if ($Role -eq "Secondary") {
    if ($hasDatabase -or (Test-Path -LiteralPath $configPath)) {
        throw "检测到主电脑数据库，请核对原安装角色。"
    }
    return
}
if (-not (Test-Path -LiteralPath $configPath)) {
    if ($Upgrade -or $hasDatabase -or (Test-Path -LiteralPath (Join-Path $root "PostgreSQL\bin\psql.exe"))) {
        throw "原数据库配置缺失，请恢复 coordinator.json 后重试。"
    }
    return
}
try {
    $config = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
} catch {
    throw "原数据库配置无法读取，请先恢复 coordinator.json。"
}
if (-not $config.dsn -or -not $config.admin_token -or -not $config.data_dir) {
    throw "原主电脑配置不完整。"
}
if ([IO.Path]::GetFullPath($config.data_dir).TrimEnd('\') -ne $root) {
    throw "检测到自定义协同目录，请核对升级路径。"
}

function Get-WorkshopFingerprint([string]$Path) {
    $cert = [Security.Cryptography.X509Certificates.X509Certificate2]::new($Path)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return [BitConverter]::ToString($sha.ComputeHash($cert.RawData)).Replace("-", "") }
    finally { $cert.Dispose(); $sha.Dispose() }
}

$certPath = Join-Path $root "coordinator.crt"
$keyPath = Join-Path $root "coordinator.key"
$oldCert = Join-Path $legacy "coordinator.crt"
$oldKey = Join-Path $legacy "coordinator.key"
$pin = [string]$savedSettings.fingerprint
$machineCert = Test-Path -LiteralPath $certPath -PathType Leaf
$machineKey = Test-Path -LiteralPath $keyPath -PathType Leaf
if ($machineCert -and $pin -and (Get-WorkshopFingerprint $certPath) -ne $pin) {
    throw "主机证书与原配对指纹不符。"
}
if ($machineCert -and $machineKey) { return }
if (-not $pin -or -not (Test-Path -LiteralPath $oldCert -PathType Leaf) -or
    -not (Test-Path -LiteralPath $oldKey -PathType Leaf) -or (Get-WorkshopFingerprint $oldCert) -ne $pin) {
    throw "没有找到与原配对指纹一致的证书和私钥。请使用原主电脑的 Windows 账户升级。"
}
if ($machineKey -and (Get-FileHash -LiteralPath $keyPath).Hash -ne (Get-FileHash -LiteralPath $oldKey).Hash) {
    throw "已有协同私钥与旧版不一致。"
}
if ($CheckOnly) { return }

# 旧版可能由桌面程序在用户目录启动服务。先复制已发布项目，最后再启用证书。
$projects = Join-Path $root "projects"
[IO.Directory]::CreateDirectory($projects) | Out-Null
if (Test-Path -LiteralPath "$legacy\projects") {
    foreach ($file in Get-ChildItem -LiteralPath "$legacy\projects" -File) {
        if ($file.Name -notmatch '^[a-zA-Z0-9-]+\.(json|zip)$') { continue }
        $target = Join-Path $projects $file.Name
        if (Test-Path -LiteralPath $target) {
            if ((Get-FileHash -LiteralPath $target).Hash -ne (Get-FileHash -LiteralPath $file.FullName).Hash) {
                throw "已发布项目存在同名冲突，已保留两份原文件。"
            }
            continue
        }
        [IO.File]::Copy($file.FullName, $target, $false)
    }
}
if (-not $machineKey) {
    # 先应用主机配置文件的受限访问权限，再写入私钥。原文件留在原处。
    $staged = Join-Path $root ([IO.Path]::GetRandomFileName())
    try {
        $acl = [IO.File]::GetAccessControl($configPath, [Security.AccessControl.AccessControlSections]::Access)
        $stream = [IO.FileStream]::new($staged, [IO.FileMode]::CreateNew,
            [Security.AccessControl.FileSystemRights]::Write, [IO.FileShare]::None,
            4096, [IO.FileOptions]::None, $acl)
        try {
            $keyBytes = [IO.File]::ReadAllBytes($oldKey)
            $stream.Write($keyBytes, 0, $keyBytes.Length)
        } finally { $stream.Dispose() }
        [IO.File]::Move($staged, $keyPath)
    } finally {
        if (Test-Path -LiteralPath $staged) { Remove-Item -LiteralPath $staged }
    }
}
if (-not $machineCert) { [IO.File]::Copy($oldCert, $certPath, $false) }
