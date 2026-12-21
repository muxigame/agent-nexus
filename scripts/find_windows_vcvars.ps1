# Find the installed x64 developer environment without modifying host or runner settings.
function Find-AgentNexusVcvars64 {
    [CmdletBinding()]
    param(
        [string]$VsWhere = (Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'),
        [string[]]$ProgramRoots = @($env:ProgramW6432, $env:ProgramFiles, ${env:ProgramFiles(x86)})
    )

    $Auxiliary = 'VC\Auxiliary\Build\vcvars64.bat'
    if ($VsWhere -and (Test-Path -LiteralPath $VsWhere -PathType Leaf)) {
        $Sets = @(
            @('-latest', '-products', '*', '-requires', 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64'),
            @('-all', '-prerelease', '-products', '*')
        )
        foreach ($Options in $Sets) {
            try {
                # Capture the whole native result before inspecting its exit. Stopping the
                # pipeline at the first line can cancel native output on some PowerShell hosts.
                $Locations = @(& $VsWhere @Options -property installationPath 2>$null)
                if ($LASTEXITCODE -ne 0) { continue }
                foreach ($Location in $Locations) {
                    if (-not $Location -or -not [IO.Path]::IsPathRooted($Location)) { continue }
                    $Candidate = Join-Path $Location.Trim() $Auxiliary
                    if (Test-Path -LiteralPath $Candidate -PathType Leaf) { return $Candidate }
                }
            } catch {
                # The runner may have a usable VS install that setup-component discovery misses.
            }
        }
    }

    foreach ($Root in ($ProgramRoots | Where-Object { $_ } | Select-Object -Unique)) {
        $VS = Join-Path $Root 'Microsoft Visual Studio'
        if (-not (Test-Path -LiteralPath $VS -PathType Container)) { continue }
        foreach ($Generation in (Get-ChildItem -LiteralPath $VS -Directory | Sort-Object LastWriteTime -Descending)) {
            foreach ($Edition in (Get-ChildItem -LiteralPath $Generation.FullName -Directory)) {
                $Candidate = Join-Path $Edition.FullName $Auxiliary
                if (Test-Path -LiteralPath $Candidate -PathType Leaf) { return $Candidate }
            }
        }
    }
    throw 'No installed Visual Studio x64 developer environment (vcvars64.bat) was found'
}
