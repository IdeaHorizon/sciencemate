# ScienceMate installer for Windows x64
#
# Keep this file ASCII-only, without a BOM. Windows PowerShell 5.1 can
# decode "irm .../install.ps1 | iex" as Latin-1 before parsing the script.
# A BOM then becomes part of the first command.
#
# AFS_RELEASE_URL   Override the release directory.
# AFS_AUTH          Optional read-only Forgejo credentials (user:token).
# AFS_EDITION       personal (default) or pro, if both installers are listed.
# AFS_INSTALL_DIR   Override the destination selected in the wizard.
# AFS_SILENT        Set to 1 for shortcuts and uninstall entry, without launch.
# AFS_DRY_RUN       Set to 1 to preview without downloading or running Setup.

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0
$ProgressPreference = 'SilentlyContinue'

# The packager replaces this assignment. Keep the placeholder unique.
$DefaultUrl = '__RELEASE_URL__'

$Base    = if ($env:AFS_RELEASE_URL) { $env:AFS_RELEASE_URL } else { $DefaultUrl }
$Auth    = $env:AFS_AUTH
$Edition = if ($env:AFS_EDITION) { $env:AFS_EDITION } else { 'personal' }
$Dry     = [bool]$env:AFS_DRY_RUN

function Die($message) { Write-Host "Error: $message" -ForegroundColor Red; exit 1 }
function Say($message) { Write-Host $message }

if (-not $Base -or $Base -eq ('__RELEASE' + '_URL__')) {
    Die "No release URL. Set AFS_RELEASE_URL or build with --release-url."
}
if ([Environment]::OSVersion.Platform -ne 'Win32NT') { Die "Use install.sh on macOS. This script requires Windows." }
if (-not [Environment]::Is64BitOperatingSystem) { Die "ScienceMate requires 64-bit Windows." }

$Base = $Base.TrimEnd('/')
$Headers = @{}
if ($Auth) {
    $Headers['Authorization'] = 'Basic ' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($Auth))
}

# WebClient streams large installers faster than Invoke-WebRequest on PowerShell 5.1.
function Fetch($relative, $destination) {
    $url = "$Base/$relative"
    if ($Dry) { Say "  Download $url -> $destination"; return }
    $client = New-Object System.Net.WebClient
    try {
        foreach ($key in $Headers.Keys) { $client.Headers.Add($key, $Headers[$key]) }
        $client.DownloadFile($url, $destination)
    } finally { $client.Dispose() }
}

$work = Join-Path $env:TEMP ("afs-install-" + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $work -Force | Out-Null
try {
    Say "[1/4] Downloading SHA256SUMS"
    $sumsPath = Join-Path $work 'SHA256SUMS'
    Fetch 'SHA256SUMS' $sumsPath
    if ($Dry) { $lines = @() } else { $lines = Get-Content -LiteralPath $sumsPath -Encoding UTF8 }

    # A release normally has just one installer. Use AFS_EDITION only to
    # disambiguate multiple entries, so a Pro-only release works by default.
    $entries = @()
    foreach ($line in $lines) {
        $parts = $line -split '\s+', 2
        if ($parts.Count -lt 2) { continue }
        $name = $parts[1].Trim()
        if ($name -notlike '*Setup.exe') { continue }
        $entries += [pscustomobject]@{ Sha = $parts[0].Trim().ToLower(); Name = $name }
    }
    if ($entries.Count -gt 1) {
        $wantPro = ($Edition -eq 'pro')
        $entries = @($entries | Where-Object { ($_.Name -like '*-Pro-Setup.exe') -eq $wantPro })
    }
    if (-not $Dry -and $entries.Count -ne 1) {
        Die ("Expected one $Edition installer in SHA256SUMS, found " + $entries.Count + ". " +
             "Entries: " + (($lines | Where-Object { $_ -like '*Setup.exe' }) -join '; '))
    }
    $setupName = if ($Dry) { 'ScienceMate-Setup.exe' } else { $entries[0].Name }
    $setupPath = Join-Path $work $setupName

    Say "[2/4] Downloading ${setupName}"
    Fetch $setupName $setupPath

    Say "[3/4] Verifying SHA-256"
    if (-not $Dry) {
        $actual = (Get-FileHash -LiteralPath $setupPath -Algorithm SHA256).Hash.ToLower()
        if ($actual -ne $entries[0].Sha) {
            Die "SHA-256 mismatch. Expected $($entries[0].Sha), got ${actual}. Installation stopped."
        }
        Say "   $actual OK"
        Unblock-File -Path $setupPath
    }

    Say "[4/4] Running Setup"
    $arguments = @()
    # Silent installs create shortcuts but must not start a long-lived app.
    if ($env:AFS_SILENT) {
        $arguments += '--no-launch'
        $arguments += '--desktop-shortcut'; $arguments += '--start-menu'; $arguments += '--register-uninstall'
    }
    if ($env:AFS_INSTALL_DIR) { $arguments += '--install-dir'; $arguments += $env:AFS_INSTALL_DIR }
    if ($Dry) { Say ("  $setupPath " + ($arguments -join ' ')); exit 0 }
    $proc = if ($arguments.Count -gt 0) {
        Start-Process -FilePath $setupPath -ArgumentList $arguments -Wait -PassThru
    } else {
        Start-Process -FilePath $setupPath -Wait -PassThru
    }
    if ($proc.ExitCode -ne 0) { Die "Setup failed with exit code $($proc.ExitCode)." }
    if ($env:AFS_SILENT) { Say "Installed. Open ScienceMate from the desktop or Start menu." }
    else { Say "ScienceMate installed." }
}
finally {
    Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue
}
