# Auto-sync and Auto-rebuild Daemon for CadForge on Windows
param (
    [int]$PollIntervalSeconds = 10,
    [switch]$WatchGit = $true,
    [switch]$WatchFiles = $true,
    [int]$Port = 8787
)

$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

# Ensure PATH includes cargo
$env:Path = [System.Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path","User")

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "  CadForge Automated Sync & Live Rebuild Daemon" -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "Watching directory : $Root"
Write-Host "Poll Interval      : $PollIntervalSeconds s"
Write-Host "Auto-pull Git      : $WatchGit"
Write-Host "Auto-watch Files   : $WatchFiles"
Write-Host "Server Port        : $Port"
Write-Host "Press Ctrl+C to stop.`n"

$ServerProcess = $null

function Start-CadForgeServer {
    param([int]$p)
    Write-Host "[Daemon] Starting cadforge on port $p..." -ForegroundColor Green
    $env:CADFORGE_NO_OPEN = "1"
    $script:ServerProcess = Start-Process -FilePath "$Root\target\release\cadforge.exe" -ArgumentList "--port", "$p" -PassThru -NoNewWindow
    Start-Sleep -Seconds 1
}

function Stop-CadForgeServer {
    Write-Host "[Daemon] Stopping running cadforge process..." -ForegroundColor Yellow
    Get-Process -Name "cadforge" -ErrorAction SilentlyContinue | ForEach-Object {
        Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 500
}

function Build-CadForge {
    Write-Host "`n[Daemon] Recompiling release binary (cargo build --release)..." -ForegroundColor Yellow
    Stop-CadForgeServer
    $start = Get-Date
    & cargo build --release
    if ($LASTEXITCODE -eq 0) {
        $elapsed = [math]::Round(((Get-Date) - $start).TotalSeconds, 2)
        Write-Host "[Daemon] Recompile successful in ${elapsed}s!`n" -ForegroundColor Green
        Start-CadForgeServer -p $Port
        return $true
    } else {
        Write-Host "[Daemon] Compilation failed! Review error above. Waiting for next change..." -ForegroundColor Red
        return $false
    }
}

# Initial build if executable missing
if (!(Test-Path "$Root\target\release\cadforge.exe")) {
    Build-CadForge
} else {
    # If not running, start it
    $running = Get-Process -Name "cadforge" -ErrorAction SilentlyContinue
    if (!$running) {
        Start-CadForgeServer -p $Port
    } else {
        Write-Host "[Daemon] CadForge is already running (PID: $($running.Id -join ', '))." -ForegroundColor Cyan
    }
}

# Track last modified time of src and Cargo files
$LastFileHash = ""
function Get-SrcState {
    $files = Get-ChildItem -Path "$Root\src", "$Root\Cargo.toml", "$Root\Cargo.lock" -Recurse -File -ErrorAction SilentlyContinue
    $sb = [System.Text.StringBuilder]::new()
    foreach ($f in $files) {
        [void]$sb.Append("$($f.FullName):$($f.LastWriteTimeUtc.Ticks);")
    }
    return $sb.ToString()
}

$LastFileHash = Get-SrcState

while ($true) {
    Start-Sleep -Seconds $PollIntervalSeconds

    $NeedsRebuild = $false

    # 1. Check Git remote changes if WatchGit is enabled
    if ($WatchGit) {
        try {
            # Check if there is an upstream configured
            $upstream = git rev-parse --abbrev-ref --symbolic-full-name "@{u}" 2>$null
            if ($upstream) {
                & git fetch --quiet 2>$null
                $localCommit = & git rev-parse HEAD 2>$null
                $remoteCommit = & git rev-parse "@{u}" 2>$null
                if ($localCommit -and $remoteCommit -and ($localCommit -ne $remoteCommit)) {
                    Write-Host "[Daemon] New git commits detected upstream ($localCommit -> $remoteCommit)! Pulling changes..." -ForegroundColor Magenta
                    $pullOutput = & git pull --rebase 2>&1
                    Write-Host $pullOutput
                    $diff = & git diff-tree -r --name-only --no-commit-id $localCommit HEAD 2>$null
                    if ($diff -match "^(src/|Cargo\.)") {
                        Write-Host "[Daemon] Git update modified Rust sources." -ForegroundColor Magenta
                        $NeedsRebuild = $true
                    } elseif ($diff -match "^static/") {
                        Write-Host "[Daemon] Git update modified static UI files. Refresh browser (F5) to see changes." -ForegroundColor Cyan
                    }
                }
            }
        } catch {
            # Ignore transient git network errors
        }
    }

    # 2. Check local file modifications in src/
    if ($WatchFiles -and !$NeedsRebuild) {
        $currentState = Get-SrcState
        if ($currentState -ne $LastFileHash) {
            Write-Host "[Daemon] Local file change detected in src/ or Cargo.toml!" -ForegroundColor Yellow
            $LastFileHash = $currentState
            $NeedsRebuild = $true
        }
    }

    if ($NeedsRebuild) {
        Build-CadForge
        $LastFileHash = Get-SrcState
    }
}
