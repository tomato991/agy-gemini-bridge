# PowerShell setup helper for agy-gemini-bridge on Windows 10/11.
# Support note:
#   - Native Windows supports CLI, local-llm routing, telemetry, gc, guard hook, and direct stdio MCP (`mcp_server.py`).
#   - Zero-Restart Hot-MCP UDS shim (`mcp_shim.py`) and WarmPoolDaemon (`AF_UNIX`) require POSIX (Linux/macOS or WSL2).
param(
    [string]$PythonExe = "python",
    [switch]$CheckOnly
)

$ErrorActionPreference = "Stop"
$RepoDir = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "Checking Python runtime..."
& $PythonExe --version

if (-not $CheckOnly) {
    Write-Host "Installing editable CLI package (pure stdlib, zero external deps)..."
    & $PythonExe -m pip install --no-deps -e $RepoDir
}

Write-Host "Running self-check..."
& $PythonExe (Join-Path $RepoDir "bridge_lint.py") --repo $RepoDir

Write-Host ""
Write-Host "Stdio MCP entrypoint (add to mcp_config.json):"
Write-Host "  command: $PythonExe"
Write-Host "  args:    [`"-B`", `"$(Join-Path $RepoDir 'plugins\agy-gemini-bridge\scripts\mcp_server.py')`"]"
Write-Host "For Hot-MCP UDS daemon / WarmPoolDaemon on Windows, run ./install.sh inside WSL2."
