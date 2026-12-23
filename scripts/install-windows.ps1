# Windows source install. No account, key, scheduled task or plugin activation.
[CmdletBinding()]
param([string]$Vault)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$lb = if ($env:LINK_BRAIN_HOME) { $env:LINK_BRAIN_HOME } else { Join-Path $HOME '.link-brain' }
$bin = Join-Path $lb 'bin'
if ($Vault) {
    $Vault = (Resolve-Path -LiteralPath $Vault).ProviderPath
    if (!(Test-Path -LiteralPath (Join-Path $Vault '.obsidian') -PathType Container)) { throw 'Open the target vault in Obsidian once first.' }
    if (Test-Path -LiteralPath (Join-Path $lb 'config.json')) { throw 'Existing Link Brain configuration found. This installer is for first installs only.' }
    $venv = Join-Path $lb 'py'
} else {
    $Vault = Join-Path $root 'vault'
    $venv = Join-Path $root '.venv'
}
$plugin = Join-Path $Vault '.obsidian\plugins\link-brain-actions'
$reader = Join-Path $venv 'reader-src'
$python = Join-Path $venv 'Scripts\python.exe'
foreach ($name in 'git','uv','go') { Get-Command $name -CommandType Application -ErrorAction Stop | Out-Null }
foreach ($path in @($plugin, (Join-Path $bin 'link-brain-reader.exe'), (Join-Path $bin 'relatedfile.exe'), (Join-Path $venv 'Scripts\link-brain.exe'))) {
    if (Test-Path -LiteralPath $path) { throw "Existing installation found at $path. Stopped without replacing it." }
}
function Invoke-InstallStep {
    $command = $args[0]
    $arguments = $args[1..($args.Length - 1)]
    & $command @arguments
    if ($LASTEXITCODE -ne 0) { throw "Failed ($LASTEXITCODE): $($args[0]) $($args[1])" }
}
Push-Location -LiteralPath $root
try {
    if (!(Test-Path -LiteralPath $python)) { Invoke-InstallStep uv venv --python 3.12 $venv }
    $url,$revision = ((Get-Content -LiteralPath 'reader\UPSTREAM' -Encoding UTF8 | Where-Object { $_ -match '^https://' } | Select-Object -First 1) -split '\s+')
    if (!(Test-Path -LiteralPath (Join-Path $reader '.git'))) {
        Invoke-InstallStep git init -q $reader
        Invoke-InstallStep git -C $reader config core.autocrlf false
    }
    Invoke-InstallStep git -C $reader fetch --quiet --depth=1 $url $revision
    if (!(Test-Path -LiteralPath (Join-Path $reader 'go.mod'))) {
        Invoke-InstallStep git -C $reader checkout -q --detach FETCH_HEAD
    }
    $patch = Join-Path $root 'reader\link-brain-reader.patch'
    if (!(Test-Path -LiteralPath (Join-Path $reader 'cmd\relatedfile\main.go'))) {
        Invoke-InstallStep git -C $reader apply $patch
    }
    $programs = @{'link-brain-reader.exe'='.'; 'relatedfile.exe'='./cmd/relatedfile'}
    Push-Location -LiteralPath $reader
    try {
        foreach ($name in $programs.Keys) {
            Invoke-InstallStep go build -trimpath -o (Join-Path $venv $name) $programs[$name]
        }
    } finally { Pop-Location }
    Invoke-InstallStep uv pip install --python $python -e '.[full]'
    Invoke-InstallStep $python -m link_brain version
    Invoke-InstallStep $python -m link_brain setup check --components core
    [IO.Directory]::CreateDirectory($bin) | Out-Null
    foreach ($name in $programs.Keys) { [IO.File]::Copy((Join-Path $venv $name), (Join-Path $bin $name)) }
    [IO.Directory]::CreateDirectory($plugin) | Out-Null
    foreach ($name in 'main.js','manifest.json','styles.css') {
        [IO.File]::Copy((Join-Path $root "obsidian-plugins\link-brain-actions\$name"), (Join-Path $plugin $name))
    }
    $readerStatus = & $python -m link_brain reader status | ConvertFrom-Json
    if (!$readerStatus.reader -or !$readerStatus.relatedfile) { throw 'Reader tools were not detected.' }
    Write-Output "Installed. Open this folder as a vault in Obsidian: $Vault"
    Write-Output "Enable Link Brain Actions in Community plugins. Python: $python"
} finally { Pop-Location }

