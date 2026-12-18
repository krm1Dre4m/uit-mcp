# Install or repair uit-mcp on Windows. Usage: .\setup.ps1 [-Yes] [-DryRun] [-SkipLogin] [-NoCodex]
[CmdletBinding()]
param(
    [switch]$Yes,
    [switch]$DryRun,
    [switch]$SkipLogin,
    [switch]$NoCodex
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $root

function Write-SetupInfo([string]$text) { Write-Host $text }
function Find-Uv {
    $command = Get-Command uv -ErrorAction SilentlyContinue
    if ($command) { return (Resolve-Path -LiteralPath $command.Source).Path }
    foreach ($candidate in @(
        (Join-Path $HOME ".local\bin\uv.exe"),
        (Join-Path $HOME ".cargo\bin\uv.exe")
    )) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }
    return $null
}

$uv = Find-Uv
if (-not $uv) {
    Write-SetupInfo "uv is required to provision Python from .python-version and install locked dependencies."
    $install = $Yes
    if (-not $install) {
        if ($Host.Name -eq "ConsoleHost" -and [Environment]::UserInteractive) {
            $answer = Read-Host "Install uv now using the official installer? [y/N]"
            $install = $answer -match "^(?i:y|yes)$"
        }
    }
    if (-not $install) {
        throw "uv is not installed. Install it from https://docs.astral.sh/uv/getting-started/installation/ and rerun .\setup.ps1."
    }
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
    $uv = Find-Uv
    if (-not $uv) {
        throw "uv was installed but is not on PATH. Add $HOME\.local\bin to PATH, open a new terminal, and rerun setup."
    }
}

Write-SetupInfo "Using uv: $uv"
$arguments = @("-m", "uit_mcp.setup")
if ($Yes) { $arguments += "--yes" }
if ($DryRun) { $arguments += "--dry-run" }
if ($SkipLogin) { $arguments += "--skip-login" }
if ($NoCodex) { $arguments += "--no-codex" }

& $uv sync --frozen --directory $root
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& $uv run --directory $root --no-sync python @arguments
exit $LASTEXITCODE
