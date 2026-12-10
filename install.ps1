# Installs fbwatcher for the current user on Windows, then opens its settings page.
# Run it again to update.
#
#   From a downloaded copy:  double-click install.cmd
#   Straight from GitHub:    powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/dp195/fbwatcher/main/install.ps1 | iex"
#
# Set FBWATCHER_SOURCE to install from somewhere else (a folder, a .zip URL, git+https://...),
# and FBWATCHER_NO_START=1 to skip opening the settings page at the end.
$ErrorActionPreference = "Stop"

$Repository = "https://github.com/dp195/fbwatcher"

function Say($text) { Write-Host "`n==> $text" -ForegroundColor Cyan }

function Invoke-Checked {
    # Native commands don't stop the script on failure by themselves.
    $command, $rest = $args
    & $command @rest
    if ($LASTEXITCODE -ne 0) { throw "$command failed (exit code $LASTEXITCODE)" }
}

$releaseTag = $null
if ($env:FBWATCHER_SOURCE) {
    $source = $env:FBWATCHER_SOURCE
} else {
    try {
        $release = Invoke-RestMethod -TimeoutSec 15 -Uri "https://api.github.com/repos/dp195/fbwatcher/releases/latest"
        $releaseTag = $release.tag_name
        if ($releaseTag -cnotmatch '^v(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}$') {
            throw "Invalid fbwatcher release tag: $releaseTag"
        }
        $source = "fbwatcher @ $Repository/archive/refs/tags/$releaseTag.zip"
    } catch {
        if ($_.Exception.Response.StatusCode -ne 404) { throw }
        # Allow bootstrapping before the first tagged release is published.
        $source = "fbwatcher @ $Repository/archive/refs/heads/main.zip"
    }
}

# uv installs Python itself, so nothing else is needed.
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    $env:Path = "$(Join-Path $HOME '.local\bin');$env:Path"
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Say "Installing uv (it brings its own Python)"
        # In its own process, so nothing it does can end this script.
        Invoke-Checked powershell -NoProfile -ExecutionPolicy ByPass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    }
}

Say "Installing fbwatcher from $source"
Invoke-Checked uv tool install --reinstall --python ">=3.10" $source
# Puts `fbwatcher` on PATH in new terminals. Not fatal: the shortcuts don't need it. (Windows
# PowerShell turns a redirected native command's stderr into an error, hence the try.)
try { uv tool update-shell *> $null } catch { }
$exe = Join-Path (uv tool dir --bin) "fbwatcher.exe"
$toolPython = Join-Path (uv tool dir) "fbwatcher\Scripts\python.exe"
if ($releaseTag) {
    $uvExe = (Get-Command uv -CommandType Application).Source
    Invoke-Checked $toolPython -I -m fbwatcher.updates $releaseTag $uvExe $exe
}

# fbwatcher drives your installed Google Chrome.
$chrome = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $chrome) {
    Say "Google Chrome isn't installed"
    Write-Host "fbwatcher works best with it: https://www.google.com/chrome/"
    Write-Host "Downloading a stand-in browser (Chromium) so it works in the meantime."
    Invoke-Checked $toolPython -m playwright install chromium
}

# Shortcuts on the desktop and in the Start menu, opening the settings page in a console window.
$shell = New-Object -ComObject WScript.Shell
$shortcuts = @(
    (Join-Path ([Environment]::GetFolderPath("Desktop")) "fbwatcher.lnk"),
    (Join-Path ([Environment]::GetFolderPath("Programs")) "fbwatcher.lnk")
)
foreach ($path in $shortcuts) {
    $link = $shell.CreateShortcut($path)
    $link.TargetPath = $exe
    $link.Arguments = "ui"
    # Home, so a config.yaml in some other folder isn't picked up instead.
    $link.WorkingDirectory = $HOME
    $link.Description = "Watch Facebook groups for keywords"
    $link.Save()
}

Set-Location $HOME
Say "Done"
Write-Host "Open fbwatcher again from the desktop or Start menu shortcut, or run: fbwatcher ui"
Write-Host "Your settings file (your Facebook login is kept next to it): $(& $exe config-path)"
if (-not $env:FBWATCHER_NO_START) {
    Say "Opening the settings page (close this window or press Ctrl+C to quit)"
    & $exe ui
}
