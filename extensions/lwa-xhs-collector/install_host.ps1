<#
  LWA 小红书收集：注册 Chrome 本机入口（Native Messaging Host，com.lwa.xhs_collector）。只写当前用户（HKCU），不用管理员。

  安装：powershell -ExecutionPolicy Bypass -File install_host.ps1 -ExtensionId <chrome://extensions 里的 ID>
        （不给 -ExtensionId 会问一次；-Python 可指定解释器，默认依次找 程序目录\.venv、~\.link-brain\py、PATH 里的 python）
  卸载：powershell -ExecutionPolicy Bypass -File install_host.ps1 -Uninstall
#>
param(
    [string[]]$ExtensionId = @(),
    [string]$Python = "",
    [switch]$Uninstall
)
$ErrorActionPreference = "Stop"

$HostName = "com.lwa.xhs_collector"
$RegKey = "HKCU:\Software\Google\Chrome\NativeMessagingHosts\$HostName"
$HostDir = Join-Path $env:USERPROFILE ".link-brain\native-host"
$Manifest = Join-Path $HostDir "$HostName.json"
$Launcher = Join-Path $HostDir "lwa_xhs_host.bat"
$RepoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)

if ($Uninstall) {
    if (Test-Path $RegKey) { Remove-Item -Path $RegKey -Recurse -Force -Confirm:$false }
    foreach ($f in @($Manifest, $Launcher)) { if (Test-Path $f) { Remove-Item -Path $f -Force -Confirm:$false } }
    Write-Host "已卸载本机入口 $HostName（队列文件 ~\.link-brain\mac-queue.json 留着没动）"
    exit 0
}

if (-not $ExtensionId -or $ExtensionId.Count -eq 0) {
    $answer = Read-Host "扩展 ID（chrome://extensions 里「LWA 小红书收集」卡片上那串 32 个字母）"
    $ExtensionId = @($answer)
}
$ids = @($ExtensionId | ForEach-Object { $_ -split "[,\s]+" } | Where-Object { $_ } | ForEach-Object { $_.Trim().ToLower() })
foreach ($id in $ids) {
    if ($id -notmatch '^[a-p]{32}$') { Write-Error "扩展 ID 不对：$id（应是 32 个 a-p 的小写字母）" }
}
if ($ids.Count -eq 0) { Write-Error "没给扩展 ID" }

if (-not $Python) {
    $candidates = @(
        (Join-Path $RepoRoot ".venv\Scripts\python.exe"),
        (Join-Path $env:USERPROFILE ".link-brain\py\python.exe")
    )
    $Python = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $Python) {
        $cmd = Get-Command python -ErrorAction SilentlyContinue
        if ($cmd) { $Python = $cmd.Source }
    }
}
if (-not $Python -or -not (Test-Path $Python)) { Write-Error "找不到 Python，用 -Python 指定 python.exe 的位置" }

# 先确认这个解释器能载入本机入口（只 import，不连任何服务）
Push-Location $RepoRoot
try {
    & $Python -c "import link_brain.mac_native_host" 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { Write-Error "这个 Python 载入不了 link_brain：$Python" }
} finally { Pop-Location }

New-Item -ItemType Directory -Force -Path $HostDir | Out-Null

$bat = "@echo off`r`ncd /d `"$RepoRoot`"`r`nset PYTHONIOENCODING=utf-8`r`n`"$Python`" -m link_brain.mac_native_host %*`r`n"
[System.IO.File]::WriteAllText($Launcher, $bat, [System.Text.Encoding]::Default)

$origins = @($ids | ForEach-Object { "chrome-extension://$_/" })
$json = [ordered]@{
    name            = $HostName
    description     = "LWA 小红书收集 本机入口"
    path            = $Launcher
    type            = "stdio"
    allowed_origins = $origins
} | ConvertTo-Json -Depth 3
# Chrome 读不了带 BOM 的清单：UTF-8 不带 BOM 写
[System.IO.File]::WriteAllText($Manifest, $json, (New-Object System.Text.UTF8Encoding $false))

New-Item -Path $RegKey -Force | Out-Null
Set-Item -Path $RegKey -Value $Manifest

Write-Host "已注册本机入口 $HostName"
Write-Host "  扩展：$($ids -join ', ')"
Write-Host "  程序目录：$RepoRoot"
Write-Host "  Python：$Python"
Write-Host "回 chrome://extensions 点一下扩展的刷新即可。"
