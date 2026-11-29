<#
.SYNOPSIS
Запускает MCP-мост и монитор Antigravity CLI (Claude Desktop -> agy) из установленного навыка orchestrate.
.EXAMPLE
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.agents\skills\orchestrate\scripts\agy_bridge.ps1"
.EXAMPLE
.\agy_bridge.ps1 -Workspace "C:\Users\artem\SDS Assistant" -Model gemini-4-hydrogen-high
.EXAMPLE
.\agy_bridge.ps1 -Transport streamable-http -Port 8765
#>
[CmdletBinding()]
param(
    [ValidateSet('stdio', 'streamable-http')]
    [string]$Transport = 'stdio',
    [ValidateRange(1, 65535)]
    [int]$Port = 8765,
    [string]$PublicHost = $env:MCP_PUBLIC_HOST,
    [string]$Workspace = $env:ORCHESTRATE_WORKSPACE,
    [string[]]$AllowedWorkspaces = @(),
    [string]$StateDir = $env:ORCHESTRATE_STATE_DIR,
    [string]$AgyBin = (Join-Path $env:USERPROFILE '.gemini\bin\agy.exe'),
    [string]$PythonBin = $env:ORCHESTRATE_PYTHON,
    [string]$Model = $env:AGY_MODEL,
    [ValidateSet('', 'plan', 'accept-edits', 'auto')]
    [string]$Mode = $env:AGY_MODE,
    [ValidateSet('', 'low', 'medium', 'high', 'xhigh', 'max')]
    [string]$Effort = $env:AGY_EFFORT,
    [ValidateRange(1, 7200)]
    [int]$TimeoutSeconds = 1200
)

function Resolve-BridgePython {
    param([string]$Explicit, [string]$DefaultWorkspace)
    if ($Explicit) {
        if (-not (Test-Path $Explicit -PathType Leaf)) {
            throw "Не найден Python: $Explicit"
        }
        return $Explicit
    }
    $candidates = [System.Collections.Generic.List[string]]::new()
    $probePaths = @(
        (Join-Path $env:LOCALAPPDATA 'Python\bin\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'Python\pythoncore-3.14-64\python.exe'),
        (Join-Path $env:USERPROFILE 'AI-Orchestrated-Workflow\.venv\Scripts\python.exe'),
        (Join-Path $env:USERPROFILE 'SDS Assistant\.venv\Scripts\python.exe')
    )
    if ($DefaultWorkspace) {
        $probePaths = @((Join-Path $DefaultWorkspace '.venv\Scripts\python.exe')) + $probePaths
    }
    foreach ($p in $probePaths) {
        if ($p -and -not $candidates.Contains($p)) { $candidates.Add($p) }
    }
    foreach ($cmd in (Get-Command python -CommandType Application -All -ErrorAction SilentlyContinue)) {
        if ($cmd.Source -and -not $candidates.Contains($cmd.Source)) { $candidates.Add($cmd.Source) }
    }
    $checked = @()
    foreach ($py in $candidates) {
        if (-not (Test-Path $py -PathType Leaf)) { continue }
        if ((Get-Item $py).Length -eq 0) { continue }
        $checked += $py
        & $py -c "import mcp.server" *> $null
        if ($LASTEXITCODE -eq 0) { return $py }
    }
    throw "Не найден Python с пакетом mcp>=2,<3 (проверены: $($checked -join ', ')). Установите: python -m pip install `"mcp>=2,<3`""
}

$ErrorActionPreference = 'Stop'
$BridgeScript = Join-Path $PSScriptRoot 'agy_bridge.py'
if (-not (Test-Path $BridgeScript -PathType Leaf)) {
    throw "Не найден скрипт моста: $BridgeScript"
}
if (-not (Test-Path $AgyBin -PathType Leaf)) {
    throw "Не найден исполняемый файл agy: $AgyBin"
}

if (-not $AllowedWorkspaces -or $AllowedWorkspaces.Count -eq 0) {
    if ($env:AGY_ALLOWED_WORKSPACES) {
        $AllowedWorkspaces = $env:AGY_ALLOWED_WORKSPACES -split ';' | Where-Object { $_ }
    } else {
        $AllowedWorkspaces = @($env:USERPROFILE)
    }
}
$env:AGY_ALLOWED_WORKSPACES = ($AllowedWorkspaces | ForEach-Object { (Resolve-Path $_).Path }) -join [IO.Path]::PathSeparator

if ($Workspace) {
    $env:ORCHESTRATE_WORKSPACE = (Resolve-Path $Workspace).Path
} elseif (-not $env:ORCHESTRATE_WORKSPACE) {
    $defaultSds = Join-Path $env:USERPROFILE 'SDS Assistant'
    if (Test-Path $defaultSds -PathType Container) {
        $env:ORCHESTRATE_WORKSPACE = $defaultSds
    } else {
        $env:ORCHESTRATE_WORKSPACE = $env:USERPROFILE
    }
}

if (-not $StateDir) {
    $StateDir = Join-Path $env:USERPROFILE '.local\state\ai-orchestrated-workflow'
}
$env:ORCHESTRATE_STATE_DIR = $StateDir
$env:AGY_BIN = $AgyBin
$env:AGY_TIMEOUT_SECONDS = [string]$TimeoutSeconds

foreach ($pair in @(
    @{ Name = 'AGY_MODEL'; Value = $Model },
    @{ Name = 'AGY_MODE'; Value = $Mode },
    @{ Name = 'AGY_EFFORT'; Value = $Effort },
    @{ Name = 'MCP_PUBLIC_HOST'; Value = $PublicHost }
)) {
    if ($pair.Value) {
        Set-Item -Path "Env:$($pair.Name)" -Value $pair.Value
    } else {
        Remove-Item -Path "Env:$($pair.Name)" -ErrorAction SilentlyContinue
    }
}

$serverArgs = @($BridgeScript, '--transport', $Transport)
if ($Transport -eq 'streamable-http') {
    $serverArgs += @('--port', [string]$Port)
    [Console]::Error.WriteLine("MCP bridge (Antigravity): http://127.0.0.1:$Port/mcp (state: $StateDir)")
}

# В режиме stdio stdout принадлежит JSON-RPC протоколу MCP; лишний вывод запрещён.
$ResolvedPython = Resolve-BridgePython -Explicit $PythonBin -DefaultWorkspace $env:ORCHESTRATE_WORKSPACE
& $ResolvedPython @serverArgs
exit $LASTEXITCODE
