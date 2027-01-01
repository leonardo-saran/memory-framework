# Vestigia - Windows Global Uninstaller
# Run: iex (irm https://raw.githubusercontent.com/leonardo-saran/vestigia/main/scripts/uninstall.ps1)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$MemoryDir = Join-Path $env:USERPROFILE ".memory"
$BinDir = Join-Path $env:USERPROFILE ".local\bin"
$Esc = [char]27

# -- Output ------------------------------------------------------------------
function Write-Rule { Write-Host "  ---------------------------------------------" -ForegroundColor DarkGray }
function Write-OK($msg)   { Write-Host "  " -NoNewline; Write-Host "◉  " -NoNewline -ForegroundColor White;    Write-Host $msg }
function Write-Warn($msg) { Write-Host "  " -NoNewline; Write-Host "○  " -NoNewline -ForegroundColor DarkGray; Write-Host $msg }
function Write-Fail($msg) { Write-Host "  " -NoNewline; Write-Host "✕  " -NoNewline -ForegroundColor White;    Write-Host $msg }

function Invoke-SpinCommand {
    param (
        [string]$Message,
        [scriptblock]$ScriptBlock,
        [object[]]$ArgumentList = @()
    )

    $frames = @("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
    $job = Start-Job -ScriptBlock $ScriptBlock -ArgumentList $ArgumentList
    $i = 0

    try {
        Write-Host "$Esc[?25l" -NoNewline
        while ($job.State -eq "Running") {
            $frame = $frames[$i]
            Write-Host "`r  " -NoNewline
            Write-Host "$frame  " -NoNewline -ForegroundColor White
            Write-Host "$Message..." -NoNewline
            $i = ($i + 1) % $frames.Length
            Start-Sleep -Milliseconds 80
        }
    } finally {
        Write-Host "$Esc[?25h" -NoNewline
        Write-Host "`r$Esc[K" -NoNewline
    }

    $output = $null
    $failed = $false
    $errText = ""
    try {
        $output = Receive-Job -Job $job -ErrorAction Stop
    } catch {
        $failed = $true
        $errText = $_.Exception.Message
    }
    $state = $job.State
    Remove-Job -Job $job -Force

    if (-not $failed -and $state -eq "Completed") {
        Write-OK $Message
        return $output
    }

    Write-Fail "$Message failed"
    if ($errText) {
        $lines = ($errText -split "`r?`n") | Select-Object -Last 10
        Write-Host ""
        foreach ($line in $lines) {
            if ($line.Trim()) { Write-Host "     $line" -ForegroundColor DarkGray }
        }
        Write-Host ""
    }
    exit 1
}

# -- Header ------------------------------------------------------------------
Write-Host ""
Write-Host "  Vestigia Uninstaller" -ForegroundColor White
Write-Host "  Removes global memory framework hooks and CLI while keeping your memory safe" -ForegroundColor DarkGray
Write-Rule
Write-Host ""

Write-Host "  Will be removed" -ForegroundColor White
Write-Host "  >  $BinDir\memory.cmd (CLI shim)" -ForegroundColor DarkGray
Write-Host "  >  Native lifecycle hooks, surgical memory CLI allowlist rules (Codex rules / Claude permissions.allow), and marked instruction blocks from detected harnesses" -ForegroundColor DarkGray
Write-Host "  >  ~/.local/bin from User PATH (only if directory is empty afterward)" -ForegroundColor DarkGray
Write-Host ""
Write-Host "  Will be preserved" -ForegroundColor White
Write-Host "  >  ~/.memory (local repository and history)" -ForegroundColor DarkGray
Write-Host "  >  ~/.attachments (local binary store)" -ForegroundColor DarkGray
Write-Host "  >  Private GitHub repositories (<username>/memory and /attachments)" -ForegroundColor DarkGray
Write-Host ""

$confirm = Read-Host -Prompt "  Proceed with uninstall? (y/N)"
Write-Host ""

if ($confirm -notmatch '^[Yy]$') {
    Write-Warn "Aborted. Nothing was changed."
    Write-Host ""
    exit 0
}

Write-Rule
Write-Host ""

$uninstallOut = Invoke-SpinCommand "Removing CLI shim and global harness hooks" {
    param($memDir, $binDir)
    $script = Join-Path $memDir "src\memory.py"
    if (-not (Test-Path $script)) {
        $legacy = Join-Path $memDir "scripts\memory.py"
        if (Test-Path $legacy) { $script = $legacy }
    }
    $pyCmd = $null
    foreach ($candidate in @("python", "python3")) {
        if (Get-Command $candidate -ErrorAction SilentlyContinue) {
            $pyCmd = $candidate
            break
        }
    }
    if ((Test-Path $script) -and $pyCmd) {
        $out = & $pyCmd $script install --uninstall 2>&1
        if ($LASTEXITCODE -ne 0) { throw "uninstall failed: $out" }
        return ($out -join "`n")
    } else {
        $shim = Join-Path $binDir "memory.cmd"
        if (Test-Path $shim) { Remove-Item -Path $shim -Force }
        return ""
    }
} -ArgumentList $MemoryDir, $BinDir

$noteLines = ("$uninstallOut" -split "`r?`n") | Where-Object { $_ -match '^note \(' }
if ($noteLines) {
    foreach ($line in $noteLines) {
        Write-Warn $line
    }
}

$null = Invoke-SpinCommand "Cleaning User PATH if ~/.local/bin is empty" {
    param($binDir)
    if (Test-Path $binDir) {
        $remaining = Get-ChildItem -Path $binDir -ErrorAction SilentlyContinue
        if (-not $remaining) {
            $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
            if (-not [string]::IsNullOrEmpty($userPath)) {
                $newPath = (($userPath -split ';') | Where-Object { $_ -and $_ -ne $binDir }) -join ';'
                [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
            }
        }
    }
} -ArgumentList $BinDir

Write-Host ""
Write-Rule
Write-Host ""
Write-Host "  Vestigia has been uninstalled." -ForegroundColor White
Write-Host "  Your data in ~/.memory, ~/.attachments, and GitHub was preserved." -ForegroundColor DarkGray
Write-Host ""
