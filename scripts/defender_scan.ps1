# Scan release payloads with Microsoft Defender and fail on any detection (docs/design.md §9.5.1).
#
# There is no code-signing certificate, so the Windows build keeps antivirus false positives down instead:
# PyInstaller's bootloader compiled from source (scripts/freeze.py --bootloader-from-source), no UPX, onedir only,
# a version resource on every exe. This scan is the check that it worked: a custom scan of each path with
# remediation disabled (nothing is quarantined, the files stay for the log), failing the job on anything but a clean result.
#
#   pwsh scripts/defender_scan.ps1 build/frozen artifacts/agent-nexus.exe
param([Parameter(Mandatory = $true, ValueFromRemainingArguments = $true)][string[]]$Paths)
$ErrorActionPreference = "Stop"

$candidates = @(
    (Join-Path $env:ProgramFiles "Windows Defender\MpCmdRun.exe")
) + @(Get-ChildItem -ErrorAction SilentlyContinue "$env:ProgramData\Microsoft\Windows Defender\Platform\*\MpCmdRun.exe" |
      Sort-Object FullName -Descending | ForEach-Object { $_.FullName })
$mpcmdrun = $candidates | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
if (-not $mpcmdrun) { throw "MpCmdRun.exe not found: Microsoft Defender is not available on this machine" }
$ci = $env:GITHUB_ACTIONS -eq "true" -or $env:ANX_DEFENDER_CI -eq "1"

# An update can leave the Defender service stopped or restarting; a scan in that moment checks nothing.
function Wait-Defender {
    $end = (Get-Date).AddMinutes(3)
    while ($true) {
        try {
            if ((Get-Service WinDefend).Status -eq "Running" -and (Get-MpComputerStatus)) { return }
        } catch { }
        if ((Get-Date) -ge $end) { throw "the Defender service (WinDefend) is not running: nothing can be scanned" }
        if ($ci) { Start-Service WinDefend -ErrorAction SilentlyContinue }
        Start-Sleep -Seconds 5
    }
}

# "clean", "threat" or "failed (...)". MpCmdRun exits with 2 both for a threat and for a scan it could not do
# ("CmdTool: Failed with hr = ..."), so its output tells them apart. A scan that could not be done is tried again.
function Invoke-Scan([string]$File) {
    foreach ($attempt in 1..3) {
        Wait-Defender
        $output = & $mpcmdrun -Scan -ScanType 3 -File $File -DisableRemediation 2>&1 | Out-String
        $code = $LASTEXITCODE
        Write-Host $output
        $failure = [regex]::Match($output, "Failed with hr = \w+").Value
        if (-not $failure -and $code -eq 0) { return "clean" }
        if (-not $failure -and $code -eq 2) { return "threat" }
        Start-Sleep -Seconds 10
    }
    return "failed (exit $code $failure)"
}

# A GitHub-hosted Windows runner excludes its drives from Defender (ExclusionPath C:\, D:\), turns cloud protection
# (MAPS) off and skips archives: a scan there would check nothing and always pass. In CI (or with ANX_DEFENDER_CI=1)
# those settings are put back for this ephemeral machine first; on a developer's own machine nothing is changed.
if ($ci) {
    Wait-Defender
    $preference = Get-MpPreference
    foreach ($exclusion in @($preference.ExclusionPath)) {
        if ($exclusion) { Write-Host "Defender: removing the runner's path exclusion $exclusion"; Remove-MpPreference -ExclusionPath $exclusion }
    }
    foreach ($exclusion in @($preference.ExclusionExtension)) {
        if ($exclusion) { Write-Host "Defender: removing the runner's extension exclusion $exclusion"; Remove-MpPreference -ExclusionExtension $exclusion }
    }
    # cloud and machine-learning verdicts (where most PyInstaller false positives come from), archives unpacked;
    # samples are never uploaded
    Set-MpPreference -DisableArchiveScanning $false -MAPSReporting Advanced -SubmitSamplesConsent NeverSend
    $left = @((Get-MpPreference).ExclusionPath | Where-Object { $_ })
    if ($left.Count -gt 0) { throw "Defender still excludes: $($left -join ', ')" }
}

# Best effort: today's signatures catch what a user's Defender would. A runner without network to the update
# service still scans with the signatures it has.
& $mpcmdrun -SignatureUpdate | Out-Host
if ($LASTEXITCODE -ne 0) { Write-Host "::warning::Defender signature update failed ($LASTEXITCODE); scanning with the installed signatures" }

# The canary: the EICAR test file, beside what is scanned, must be detected, else the scan proves nothing
# (an exclusion, a disabled engine). Built from two halves so this script itself is not the test file. Real-time
# protection removing it as it is written counts as detected too.
$canaryDir = Join-Path (Split-Path -Parent (Resolve-Path -LiteralPath $Paths[0]).Path) "defender-canary-$PID"
New-Item -ItemType Directory -Force -Path $canaryDir | Out-Null
$canary = Join-Path $canaryDir "eicar.com"
$eicar = 'X5O!P%@AP[4\PZX54(P^)7CC)7}$EICAR' + '-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*'
try { [System.IO.File]::WriteAllText($canary, $eicar) } catch { Write-Host "Defender: the canary was blocked as it was written" }
Start-Sleep -Seconds 2
if (Test-Path -LiteralPath $canary) {
    $verdict = Invoke-Scan $canary
    Remove-Item -Recurse -Force -LiteralPath $canaryDir -ErrorAction SilentlyContinue
    if ($verdict -ne "threat") { throw "Defender did not detect the EICAR canary ($verdict): the scan would check nothing" }
} else {
    Remove-Item -Recurse -Force -LiteralPath $canaryDir -ErrorAction SilentlyContinue
}
Write-Host "Defender: the EICAR canary was detected; scanning"

$failed = @()
foreach ($path in $Paths) {
    $full = (Resolve-Path -LiteralPath $path).Path
    Write-Host "Defender scan: $full"
    # a scan that did not complete is a failure too
    $verdict = Invoke-Scan $full
    if ($verdict -ne "clean") { $failed += "${full}: $verdict" }
}
if ($failed.Count -gt 0) {
    foreach ($item in $failed) { Write-Host "::error::Defender scan, $item" }
    exit 1
}
Write-Host "Defender: no detections in $($Paths.Count) path(s)"
