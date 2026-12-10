# PowerShell one-click installer for agy-gemini-bridge on Windows 10/11.
# Supports both local `.\install.ps1` and remote `irm https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.ps1 | iex`.
# Support note:
#   - Native Windows supports CLI, local-llm routing, telemetry, gc, guard hooks, all 7 Google AI Ultra pilot hosts, and stdio MCP (`mcp_server.py`).
#   - Zero-Restart Hot-MCP UDS shim (`mcp_shim.py`) and WarmPoolDaemon (`AF_UNIX`) require POSIX (Linux/macOS or WSL2).
param(
    [string]$PythonExe = "python",
    [string]$InstallDir = "",
    [string]$Hosts = "auto",  # auto | all | ultra | csv of agy,opencode,pi,omp,claude,amp,hermes,openclaw,fx
    [string]$Mode = "hybrid",
    [switch]$CheckOnly,
    [switch]$Offline,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

$ScriptPath = $MyInvocation.MyCommand.Path
if ([string]::IsNullOrWhiteSpace($ScriptPath) -or -not (Test-Path (Join-Path (Split-Path -Parent $ScriptPath) "bridge.py"))) {
    $TargetDir = if (-not [string]::IsNullOrWhiteSpace($InstallDir)) { $InstallDir } else { Join-Path $HOME ".local\share\agy-gemini-bridge" }
    $RepoUrl = if ($env:AGY_BRIDGE_REPO_URL) { $env:AGY_BRIDGE_REPO_URL } else { "https://github.com/tomato991/agy-gemini-bridge.git" }
    $RepoRef = if ($env:AGY_BRIDGE_REF) { $env:AGY_BRIDGE_REF } else { "main" }
    if (Test-Path (Join-Path $TargetDir ".git")) {
        Write-Host "[bootstrap] updating existing checkout at $TargetDir..."
        & git -C $TargetDir pull --ff-only origin $RepoRef
    } else {
        Write-Host "[bootstrap] cloning $RepoUrl ($RepoRef) -> $TargetDir..."
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $TargetDir) | Out-Null
        & git clone --depth 1 --branch $RepoRef $RepoUrl $TargetDir
    }
    $RepoDir = $TargetDir
} else {
    $RepoDir = Split-Path -Parent $ScriptPath
}

$BinDir = Join-Path $HOME ".local\bin"
$BridgeCmd = Join-Path $BinDir "agy-bridge.cmd"
$UsageCmd = Join-Path $BinDir "bridge-usage.cmd"

Write-Host "Checking Python runtime..."
& $PythonExe --version

if ($Uninstall) {
    Write-Host "Uninstalling agy-gemini-bridge CLI shims and host integrations (archives & guard.json preserved)..."
    foreach ($f in @($BridgeCmd, $UsageCmd)) {
        if (Test-Path $f) { Remove-Item -Force $f; Write-Host "[removed] $f" }
    }
    & $PythonExe -B (Join-Path $RepoDir "bridge.py") --no-sync guard uninstall
    & $PythonExe -B -c "import json, sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import dx_ops; print('[hosts]', json.dumps(dx_ops.sync_host_integrations(Path(sys.argv[1]), hosts='all', uninstall=True)['results'], sort_keys=True))" $RepoDir
    Write-Host "Uninstall complete."
    exit 0
}

if (-not $CheckOnly) {
    Write-Host "Installing zero-dependency CLI wrappers into $BinDir..."
    New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
    $BridgePy = Join-Path $RepoDir "bridge.py"
    Set-Content -Path $BridgeCmd -Encoding Ascii -Value "@echo off`r`n`"$PythonExe`" -B `"$BridgePy`" %*`r`n"
    Set-Content -Path $UsageCmd -Encoding Ascii -Value "@echo off`r`n`"$PythonExe`" -B `"$BridgePy`" --no-sync usage %*`r`n"
    Write-Host "[ok] $BridgeCmd"
    Write-Host "[ok] $UsageCmd"

    try {
        & $PythonExe -m pip install --no-deps --no-build-isolation -e $RepoDir 2>$null | Out-Null
    } catch {
        Write-Host "[info] editable pip install skipped (zero-dep .cmd wrappers in $BinDir are ready)."
    }

    Write-Host "Running one-click multi-host setup ($Mode, hosts=$Hosts)..."
    $setupArgs = @("-B", (Join-Path $RepoDir "dx_ops.py"), "setup", "--mode", $Mode, "--hosts", $Hosts, "--wave11-defaults")
    if ($Offline) { $setupArgs += "--offline" }
    & $PythonExe @setupArgs
} else {
    $docArgs = @("-B", (Join-Path $RepoDir "dx_ops.py"), "doctor")
    if ($Offline) { $docArgs += "--offline" }
    & $PythonExe @docArgs
}

if (($env:PATH -split ";") -notcontains $BinDir) {
    Write-Host ""
    Write-Host "PATH notice: add $BinDir to your User PATH (run once in PowerShell):"
    Write-Host "  [Environment]::SetEnvironmentVariable('Path', `$env:Path + ';$BinDir', 'User')"
}

Write-Host ""
Write-Host "Stdio MCP entrypoint (for any additional MCP host):"
Write-Host "  command: $PythonExe"
Write-Host "  args:    [`"-B`", `"$(Join-Path $RepoDir 'plugins\agy-gemini-bridge\scripts\mcp_server.py')`"]"
Write-Host "For Hot-MCP UDS daemon & background sidecar on Windows, run ./install.sh inside WSL2."
