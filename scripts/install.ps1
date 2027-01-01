# Vestigia - Windows Global Installer
# Run: iex (irm https://raw.githubusercontent.com/leonardo-saran/vestigia/main/scripts/install.ps1)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$RepoUrl = "https://github.com/leonardo-saran/vestigia.git"
$MemoryDir = Join-Path $env:USERPROFILE ".memory"
$AttachmentsDir = Join-Path $env:USERPROFILE ".attachments"
$BinDir = Join-Path $env:USERPROFILE ".local\bin"
$Esc = [char]27

# -- Output ------------------------------------------------------------------
function Write-Rule { Write-Host "  ---------------------------------------------" -ForegroundColor DarkGray }
function Write-Phase($num, $msg) {
    Write-Host ""
    Write-Host "  [$num] " -NoNewline -ForegroundColor DarkGray
    Write-Host $msg -ForegroundColor White
}
function Write-Step($msg) { Write-Host "  >  $msg" -ForegroundColor DarkGray }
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

$TmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("memory-fw-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null

try {
    # -- Header --------------------------------------------------------------
    Write-Host ""
    Write-Host "  Vestigia" -ForegroundColor White
    Write-Host "  Git-native, agent-agnostic memory framework with local FTS5 RAG" -ForegroundColor DarkGray
    Write-Rule
    Write-Host ""
    Write-Host "  This installer will" -ForegroundColor White
    Write-Host "  >  Verify git, gh, Python 3.9+, and SQLite FTS5" -ForegroundColor DarkGray
    Write-Host "  >  Authenticate gh CLI if not already signed in" -ForegroundColor DarkGray
    Write-Host "  >  Create, clone, or safely upgrade private <username>/memory at ~/.memory (preserving Custom rules and INDEX)" -ForegroundColor DarkGray
    Write-Host "  >  Create, clone, or safely upgrade private <username>/attachments at ~/.attachments (preserving manifest.json)" -ForegroundColor DarkGray
    Write-Host "  >  Install ~/.local/bin/memory.cmd and update your User PATH" -ForegroundColor DarkGray
    Write-Host "  >  Configure native lifecycle hooks, global instruction blocks, and surgical memory CLI allowlists for detected harnesses" -ForegroundColor DarkGray
    $CodexDir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE ".codex" }
    if (Test-Path $CodexDir) {
        Write-Host "  >  Install trusted Codex system hooks at %ProgramData%\OpenAI\Codex\hooks.json (if elevated)" -ForegroundColor DarkGray
    }
    Write-Host ""
    Write-Host "  Existing rules in your harness configs and repos will not be overwritten."
    Write-Host ""
    $confirm = Read-Host -Prompt "  Proceed with install? (y/N)"
    Write-Host ""
    if ($confirm -notmatch '^[Yy]$') {
        Write-Warn "Aborted. Nothing was changed."
        Write-Host ""
        exit 0
    }
    Write-Rule

    # -- [1/5] Prerequisites -------------------------------------------------
    Write-Phase "1/5" "Checking prerequisites"

    foreach ($cmd in @("git", "gh")) {
        if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
            Write-Fail "$cmd not found. Install it and re-run this installer."
            exit 1
        }
    }

    $PyCmd = Invoke-SpinCommand "Verifying git, gh, Python 3.9+, and SQLite FTS5" {
        $found = $null
        foreach ($candidate in @("python", "python3")) {
            if (Get-Command $candidate -ErrorAction SilentlyContinue) {
                $out = & $candidate -c "import sys, sqlite3; assert sys.version_info >= (3, 9); c = sqlite3.connect(':memory:'); c.execute('CREATE VIRTUAL TABLE t USING fts5(x)'); print('OK')" 2>&1
                if ($LASTEXITCODE -eq 0 -and ("$out").Trim() -eq "OK") {
                    $found = $candidate
                    break
                }
            }
        }
        if (-not $found) { throw "Python 3.9+ with SQLite FTS5 support not found." }
        return $found
    }
    $PyCmd = ("$PyCmd").Trim()

    $GitName = (& git config --get user.name 2>$null)
    $GitEmail = (& git config --get user.email 2>$null)
    if ([string]::IsNullOrWhiteSpace($GitName) -or [string]::IsNullOrWhiteSpace($GitEmail)) {
        Write-Fail "Git identity is not configured."
        Write-Step 'Run: git config --global user.name "Your Name"'
        Write-Step 'Run: git config --global user.email "you@example.com"'
        exit 1
    }
    Write-OK "Git identity configured ($($GitName.Trim()) <$($GitEmail.Trim())>)"

    # -- [2/5] GitHub Authentication -----------------------------------------
    Write-Phase "2/5" "Checking GitHub authentication"

    $null = & gh auth status 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Warn "GitHub CLI is not authenticated."
        Write-Step "Starting interactive login with gh auth login..."
        Write-Host ""
        & gh auth login
        Write-Host ""
        $null = & gh auth status 2>&1
        if ($LASTEXITCODE -ne 0) {
            Write-Fail "GitHub authentication cancelled or failed."
            exit 1
        }
    }

    $GhUser = (& gh api user --jq .login 2>$null)
    if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($GhUser)) {
        Write-Fail "Could not resolve authenticated GitHub username."
        exit 1
    }
    $GhUser = $GhUser.Trim()
    Write-OK "Authenticated as $GhUser"

    $null = Invoke-SpinCommand "Configuring Git credentials via gh CLI" {
        $null = & gh auth setup-git 2>&1
    }

    # -- [3/5] Fetch Framework -----------------------------------------------
    Write-Phase "3/5" "Fetching Vestigia"

    $FwDir = Join-Path $TmpDir "vestigia"
    $null = Invoke-SpinCommand "Cloning vestigia (shallow)" {
        param($url, $dest)
        $out = & git clone --quiet --depth=1 $url $dest 2>&1
        if ($LASTEXITCODE -ne 0) { throw "git clone failed: $out" }
    } -ArgumentList $RepoUrl, $FwDir

    # -- [4/5] Provision ~/.memory and ~/.attachments ------------------------
    Write-Phase "4/5" "Provisioning ~/.memory and ~/.attachments"

    $setupRepoBlock = {
        param($RepoName, $LocalDir, $Role, $GhUser, $FwDir, $PyCmd)

        function Set-OriginUrl([string]$Dir, [string]$Url) {
            $null = & git -C $Dir remote get-url origin 2>&1
            if ($LASTEXITCODE -eq 0) {
                $out = & git -C $Dir remote set-url origin $Url 2>&1
            } else {
                $out = & git -C $Dir remote add origin $Url 2>&1
            }
            if ($LASTEXITCODE -ne 0) { throw "git remote origin failed: $out" }
        }

        function Sync-FrameworkFiles([string]$Dir, [string]$Fw, [string]$Py, [string]$R) {
            if ($R -eq "memory") {
                $out = & $Py (Join-Path $Fw "src\memory.py") scaffold $Dir --upgrade 2>&1
                if ($LASTEXITCODE -ne 0) { throw "scaffold upgrade failed: $out" }
                foreach ($f in @("src", "README.md", "AGENTS.md", ".gitignore")) {
                    if (Test-Path (Join-Path $Dir $f)) {
                        $null = & git -C $Dir add -A -- $f 2>&1
                    }
                }
                $legacyTracked = (& git -C $Dir ls-files -- scripts/memory.py 2>$null)
                if ($legacyTracked) {
                    $null = & git -C $Dir add -A -- scripts 2>&1
                }
                $null = & git -C $Dir diff --cached --quiet 2>&1
                if ($LASTEXITCODE -ne 0) {
                    $out = & git -C $Dir commit --quiet -m "chore(memory): update memory CLI and templates" 2>&1
                    if ($LASTEXITCODE -ne 0) { throw "git commit memory upgrade failed: $out" }
                }
            } else {
                $srcReadme = Join-Path $Fw "templates\attachments\README.md"
                $dstReadme = Join-Path $Dir "README.md"
                if (-not (Test-Path $dstReadme) -or ((Get-FileHash $srcReadme -Algorithm SHA256).Hash -ne (Get-FileHash $dstReadme -Algorithm SHA256).Hash)) {
                    Copy-Item $srcReadme $dstReadme -Force
                }
                $srcManifest = Join-Path $Fw "templates\attachments\manifest.json"
                $dstManifest = Join-Path $Dir "manifest.json"
                if (-not (Test-Path $dstManifest)) {
                    Copy-Item $srcManifest $dstManifest -Force
                }
                foreach ($f in @("README.md", "manifest.json")) {
                    if (Test-Path (Join-Path $Dir $f)) {
                        $null = & git -C $Dir add -- $f 2>&1
                    }
                }
                $null = & git -C $Dir diff --cached --quiet 2>&1
                if ($LASTEXITCODE -ne 0) {
                    $out = & git -C $Dir commit --quiet -m "chore(attachments): update attachments template" 2>&1
                    if ($LASTEXITCODE -ne 0) { throw "git commit attachments upgrade failed: $out" }
                }
            }
        }

        function Invoke-ScaffoldInto([string]$Dir, [string]$Fw, [string]$Py, [string]$R) {
            if ($R -eq "memory") {
                $out = & $Py (Join-Path $Fw "src\memory.py") scaffold $Dir 2>&1
                if ($LASTEXITCODE -ne 0) { throw "scaffold failed: $out" }
            } else {
                New-Item -ItemType Directory -Force -Path $Dir | Out-Null
                Copy-Item (Join-Path $Fw "templates\attachments\README.md") (Join-Path $Dir "README.md") -Force
                Copy-Item (Join-Path $Fw "templates\attachments\manifest.json") (Join-Path $Dir "manifest.json") -Force
            }
        }

        $remoteUrl = "https://github.com/$GhUser/$RepoName.git"
        $hasLocalGit = Test-Path (Join-Path $LocalDir ".git")
        if ((Test-Path $LocalDir) -and -not $hasLocalGit) {
            throw "Directory $LocalDir exists and is not a git repository."
        }

        $null = & gh repo view "$GhUser/$RepoName" 2>&1
        $remoteExists = ($LASTEXITCODE -eq 0)

        # Branch A: local git repo exists
        if ($hasLocalGit) {
            if (-not $remoteExists) {
                $out = & gh repo create "$GhUser/$RepoName" --private 2>&1
                if ($LASTEXITCODE -ne 0) { throw "gh repo create failed: $out" }
                Set-OriginUrl $LocalDir $remoteUrl
                $null = & git -C $LocalDir rev-parse --verify --quiet HEAD 2>&1
                if ($LASTEXITCODE -ne 0) {
                    Invoke-ScaffoldInto $LocalDir $FwDir $PyCmd $Role
                    $null = & git -C $LocalDir checkout --quiet -B main 2>&1
                    $null = & git -C $LocalDir add -A 2>&1
                    $out = & git -C $LocalDir commit --quiet -m "chore: scaffold $RepoName" 2>&1
                    if ($LASTEXITCODE -ne 0) { throw "git commit failed: $out" }
                }
                $null = & git -C $LocalDir show-ref --verify --quiet refs/heads/main 2>&1
                if ($LASTEXITCODE -ne 0) {
                    $null = & git -C $LocalDir branch main HEAD 2>&1
                    if ($LASTEXITCODE -ne 0) { throw "git branch main failed" }
                }
                $out = & git -C $LocalDir push --quiet -u origin main 2>&1
                if ($LASTEXITCODE -ne 0) { throw "git push main failed: $out" }
                $null = & git -C $LocalDir show-ref --verify --quiet refs/heads/edge 2>&1
                if ($LASTEXITCODE -eq 0) {
                    $null = & git -C $LocalDir checkout --quiet edge 2>&1
                } else {
                    $null = & git -C $LocalDir checkout --quiet -b edge 2>&1
                }
                if ($LASTEXITCODE -ne 0) { throw "git checkout edge failed" }
                Sync-FrameworkFiles $LocalDir $FwDir $PyCmd $Role
                $out = & git -C $LocalDir push --quiet -u origin edge 2>&1
                if ($LASTEXITCODE -ne 0) { throw "git push edge failed: $out" }
                return
            }

            Set-OriginUrl $LocalDir $remoteUrl
            $out = & git -C $LocalDir fetch origin --quiet --prune 2>&1
            if ($LASTEXITCODE -ne 0) { throw "git fetch failed: $out" }

            $null = & git -C $LocalDir rev-parse --verify --quiet HEAD 2>&1
            if ($LASTEXITCODE -ne 0) {
                $null = & git -C $LocalDir show-ref --verify --quiet refs/remotes/origin/edge 2>&1
                if ($LASTEXITCODE -eq 0) {
                    $null = & git -C $LocalDir checkout --quiet -B edge origin/edge 2>&1
                    if ($LASTEXITCODE -ne 0) { throw "git checkout edge failed" }
                } else {
                    $null = & git -C $LocalDir show-ref --verify --quiet refs/remotes/origin/main 2>&1
                    if ($LASTEXITCODE -eq 0) {
                        $null = & git -C $LocalDir checkout --quiet -B main origin/main 2>&1
                        $null = & git -C $LocalDir checkout --quiet -b edge 2>&1
                        $out = & git -C $LocalDir push --quiet -u origin edge 2>&1
                        if ($LASTEXITCODE -ne 0) { throw "git push edge failed: $out" }
                    } else {
                        Invoke-ScaffoldInto $LocalDir $FwDir $PyCmd $Role
                        $null = & git -C $LocalDir checkout --quiet -B main 2>&1
                        $null = & git -C $LocalDir add -A 2>&1
                        $out = & git -C $LocalDir commit --quiet -m "chore: scaffold $RepoName" 2>&1
                        if ($LASTEXITCODE -ne 0) { throw "git commit failed: $out" }
                        $out = & git -C $LocalDir push --quiet -u origin main 2>&1
                        if ($LASTEXITCODE -ne 0) { throw "git push main failed: $out" }
                        $null = & git -C $LocalDir checkout --quiet -b edge 2>&1
                        $out = & git -C $LocalDir push --quiet -u origin edge 2>&1
                        if ($LASTEXITCODE -ne 0) { throw "git push edge failed: $out" }
                        return
                    }
                }
            }

            $null = & git -C $LocalDir show-ref --verify --quiet refs/remotes/origin/edge 2>&1
            if ($LASTEXITCODE -eq 0) {
                $null = & git -C $LocalDir show-ref --verify --quiet refs/heads/edge 2>&1
                if ($LASTEXITCODE -eq 0) {
                    $null = & git -C $LocalDir checkout --quiet edge 2>&1
                } else {
                    $null = & git -C $LocalDir checkout --quiet -b edge origin/edge 2>&1
                }
                if ($LASTEXITCODE -ne 0) { throw "git checkout edge failed" }
                $out = & git -C $LocalDir pull --rebase --quiet origin edge 2>&1
                if ($LASTEXITCODE -ne 0) { throw "git pull --rebase failed: $out" }
            } else {
                $null = & git -C $LocalDir show-ref --verify --quiet refs/remotes/origin/main 2>&1
                if ($LASTEXITCODE -ne 0) {
                    $null = & git -C $LocalDir show-ref --verify --quiet refs/heads/main 2>&1
                    if ($LASTEXITCODE -ne 0) {
                        $null = & git -C $LocalDir branch main HEAD 2>&1
                    }
                    $out = & git -C $LocalDir push --quiet -u origin main 2>&1
                    if ($LASTEXITCODE -ne 0) { throw "git push main failed: $out" }
                }
                $null = & git -C $LocalDir show-ref --verify --quiet refs/heads/edge 2>&1
                if ($LASTEXITCODE -eq 0) {
                    $null = & git -C $LocalDir checkout --quiet edge 2>&1
                } else {
                    $null = & git -C $LocalDir checkout --quiet -b edge 2>&1
                }
                $out = & git -C $LocalDir push --quiet -u origin edge 2>&1
                if ($LASTEXITCODE -ne 0) { throw "git push edge failed: $out" }
            }

            Sync-FrameworkFiles $LocalDir $FwDir $PyCmd $Role
            $null = & git -C $LocalDir show-ref --verify --quiet refs/remotes/origin/main 2>&1
            if ($LASTEXITCODE -ne 0) {
                $null = & git -C $LocalDir show-ref --verify --quiet refs/heads/main 2>&1
                if ($LASTEXITCODE -eq 0) {
                    $out = & git -C $LocalDir push --quiet -u origin main 2>&1
                } else {
                    $out = & git -C $LocalDir push --quiet origin HEAD:refs/heads/main 2>&1
                }
                if ($LASTEXITCODE -ne 0) { throw "git push main failed: $out" }
            }
            $out = & git -C $LocalDir push --quiet -u origin edge 2>&1
            if ($LASTEXITCODE -ne 0) { throw "git push edge failed: $out" }
            return
        }

        # Branch B: no local dir, remote exists
        if ($remoteExists) {
            $out = & gh repo clone "$GhUser/$RepoName" $LocalDir -- --quiet 2>&1
            if ($LASTEXITCODE -ne 0) { throw "gh repo clone failed: $out" }
            Set-OriginUrl $LocalDir $remoteUrl
            $null = & git -C $LocalDir rev-parse --verify --quiet HEAD 2>&1
            if ($LASTEXITCODE -ne 0) {
                Invoke-ScaffoldInto $LocalDir $FwDir $PyCmd $Role
                $null = & git -C $LocalDir checkout --quiet -B main 2>&1
                $null = & git -C $LocalDir add -A 2>&1
                $out = & git -C $LocalDir commit --quiet -m "chore: scaffold $RepoName" 2>&1
                if ($LASTEXITCODE -ne 0) { throw "git commit failed: $out" }
                $out = & git -C $LocalDir push --quiet -u origin main 2>&1
                if ($LASTEXITCODE -ne 0) { throw "git push main failed: $out" }
                $null = & git -C $LocalDir checkout --quiet -b edge 2>&1
                $out = & git -C $LocalDir push --quiet -u origin edge 2>&1
                if ($LASTEXITCODE -ne 0) { throw "git push edge failed: $out" }
                return
            }
            $null = & git -C $LocalDir show-ref --verify --quiet refs/remotes/origin/edge 2>&1
            if ($LASTEXITCODE -eq 0) {
                $null = & git -C $LocalDir checkout --quiet -B edge origin/edge 2>&1
                if ($LASTEXITCODE -ne 0) { throw "git checkout edge failed" }
            } else {
                $null = & git -C $LocalDir checkout --quiet -b edge 2>&1
                $out = & git -C $LocalDir push --quiet -u origin edge 2>&1
                if ($LASTEXITCODE -ne 0) { throw "git push edge failed: $out" }
            }
            Sync-FrameworkFiles $LocalDir $FwDir $PyCmd $Role
            $out = & git -C $LocalDir push --quiet origin edge 2>&1
            if ($LASTEXITCODE -ne 0) { throw "git push edge failed: $out" }
            return
        }

        # Branch C: neither local dir nor remote exists
        Invoke-ScaffoldInto $LocalDir $FwDir $PyCmd $Role
        $null = & git -C $LocalDir init --quiet -b main 2>&1
        if ($LASTEXITCODE -ne 0) { throw "git init failed" }
        $null = & git -C $LocalDir add -A 2>&1
        $out = & git -C $LocalDir commit --quiet -m "chore: scaffold $RepoName" 2>&1
        if ($LASTEXITCODE -ne 0) { throw "git commit failed: $out" }
        $out = & gh repo create "$GhUser/$RepoName" --private 2>&1
        if ($LASTEXITCODE -ne 0) { throw "gh repo create failed: $out" }
        Set-OriginUrl $LocalDir $remoteUrl
        $out = & git -C $LocalDir push --quiet -u origin main 2>&1
        if ($LASTEXITCODE -ne 0) { throw "git push main failed: $out" }
        $null = & git -C $LocalDir checkout --quiet -b edge 2>&1
        $out = & git -C $LocalDir push --quiet -u origin edge 2>&1
        if ($LASTEXITCODE -ne 0) { throw "git push edge failed: $out" }
    }

    $null = Invoke-SpinCommand "Syncing $GhUser/memory -> ~/.memory (edge)" $setupRepoBlock -ArgumentList "memory", $MemoryDir, "memory", $GhUser, $FwDir, $PyCmd
    $null = Invoke-SpinCommand "Syncing $GhUser/attachments -> ~/.attachments (edge)" $setupRepoBlock -ArgumentList "attachments", $AttachmentsDir, "attachments", $GhUser, $FwDir, $PyCmd

    # -- [5/5] Global CLI & Harness Hooks ------------------------------------
    Write-Phase "5/5" "Installing CLI and global harness hooks"

    $installOut = Invoke-SpinCommand "Installing ~/.local/bin/memory.cmd and detecting harnesses" {
        param($py, $memDir)
        $out = & $py (Join-Path $memDir "src\memory.py") install --python $py 2>&1
        if ($LASTEXITCODE -ne 0) { throw "memory install failed: $out" }
        return ($out -join "`n")
    } -ArgumentList $PyCmd, $MemoryDir

    $null = Invoke-SpinCommand "Ensuring ~/.local/bin is in User PATH" {
        param($dir)
        $userPath = [Environment]::GetEnvironmentVariable("Path", "User")
        if ([string]::IsNullOrEmpty($userPath)) {
            [Environment]::SetEnvironmentVariable("Path", $dir, "User")
        } elseif (($userPath -split ';') -notcontains $dir) {
            [Environment]::SetEnvironmentVariable("Path", "$dir;$userPath", "User")
        }
    } -ArgumentList $BinDir

    # -- Summary -------------------------------------------------------------
    Write-Host ""
    Write-Rule
    Write-Host ""
    Write-Host "  Vestigia is ready." -ForegroundColor White
    Write-Host ""
    Write-Host "  GitHub user   $GhUser"
    Write-Host "  Memory repo   $MemoryDir  (branch: edge)"
    Write-Host "  Attachments   $AttachmentsDir  (branch: edge)"
    Write-Host "  CLI command   $BinDir\memory.cmd"

    $hookedLines = ("$installOut" -split "`r?`n") | Where-Object { $_ -match '^(created|appended|updated|unchanged) \(' }
    if ($hookedLines) {
        Write-Host ""
        Write-Host "  Detected harnesses" -ForegroundColor White
        foreach ($line in $hookedLines) {
            Write-Host "  " -NoNewline
            Write-Host "◉  " -NoNewline -ForegroundColor White
            Write-Host $line
        }
    }

    $actionLines = ("$installOut" -split "`r?`n") | Where-Object { $_ -match '^(action|note) \(' }
    if ($actionLines) {
        Write-Host ""
        Write-Host "  Action required" -ForegroundColor White
        foreach ($line in $actionLines) {
            Write-Host "  " -NoNewline
            Write-Host "!  " -NoNewline -ForegroundColor White
            Write-Host $line
        }
    }

    Write-Host ""
    Write-Host "  Next steps" -ForegroundColor White
    Write-Host "  1. Open a new terminal so memory is on your PATH."
    Write-Host "  2. Add your preferences in ~/.memory/AGENTS.md (under Custom rules)."
    Write-Host '  3. Test retrieval anytime with memory query "<keywords>".'
    Write-Host ""
    Write-Rule
    Write-Host ""
} finally {
    if (Test-Path $TmpDir) {
        Remove-Item -Path $TmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
