# PowerShell one-click installer for agy-gemini-bridge on Windows 10/11.
# Supports both local `.\install.ps1` and remote `irm https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.ps1 | iex`.
# Support note:
#   - Native Windows supports CLI, local-llm routing, telemetry, gc, guard hook, OpenCode/Claude hooks, and stdio MCP (`mcp_server.py`).
#   - Zero-Restart Hot-MCP UDS shim (`mcp_shim.py`) and WarmPoolDaemon (`AF_UNIX`) require POSIX (Linux/macOS or WSL2).
param(
    [string]$PythonExe = "python",
    [string]$InstallDir = "",
    [string]$Hosts = "auto",  # auto | all | ultra | csv of agy,opencode,pi,omp,claude,amp,hermes,openclaw,fx
    [string]$Mode = "hybrid",
    [switch]$CheckOnly,
    [switch]$Offline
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

Write-Host "Checking Python runtime..."
& $PythonExe --version

if (-not $CheckOnly) {
    Write-Host "Installing editable CLI package (pure stdlib, zero external deps)..."
    & $PythonExe -m pip install --no-deps -e $RepoDir

    Write-Host "Running one-click multi-host setup ($Mode, hosts=$Hosts)..."
    $setupArgs = @("-B", (Join-Path $RepoDir "dx_ops.py"), "setup", "--mode", $Mode, "--hosts", $Hosts, "--wave11-defaults")
    if ($Offline) { $setupArgs += "--offline" }
    & $PythonExe @setupArgs
}

Write-Host "Running self-check..."
& $PythonExe (Join-Path $RepoDir "bridge_lint.py") --repo $RepoDir

Write-Host ""
Write-Host "Stdio MCP entrypoint (add to mcp_config.json):"
Write-Host "  command: $PythonExe"
Write-Host "  args:    [`"-B`", `"$(Join-Path $RepoDir 'plugins\agy-gemini-bridge\scripts\mcp_server.py')`"]"
Write-Host "For Hot-MCP UDS daemon / WarmPoolDaemon on Windows, run ./install.sh inside WSL2."
