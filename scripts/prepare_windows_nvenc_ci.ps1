[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Out,
    # An offline build may supply the same header bytes; the SHA-256 check is identical.
    [string]$HeaderPath
)

$ErrorActionPreference = 'Stop'
$Version = 'n12.2.72.0'
$HeaderSha256 = '4677a397e3ec5300a6b38bf49cba42bb63a922ab26f24bc63a05ed08857cba16'
$HeaderUri = "https://raw.githubusercontent.com/FFmpeg/nv-codec-headers/$Version/include/ffnvcodec/nvEncodeAPI.h"
$Output = [IO.Path]::GetFullPath($Out)
if (Test-Path -LiteralPath $Output) {
    throw "Use a fresh output directory for the native media build: $Output"
}
$VsWhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
if (-not (Test-Path -LiteralPath $VsWhere -PathType Leaf)) {
    throw 'Visual Studio installer discovery tool not present on this Windows builder'
}
$VS = & $VsWhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath |
    Select-Object -First 1
if ($LASTEXITCODE -ne 0 -or -not $VS) { throw 'No Visual Studio x64 C++ build tools were found' }
$Vcvars = Join-Path $VS 'VC\Auxiliary\Build\vcvars64.bat'
if (-not (Test-Path -LiteralPath $Vcvars -PathType Leaf)) { throw 'vcvars64.bat is missing' }

$Include = Join-Path $Output 'include'
$Bin = Join-Path $Output 'out'
[IO.Directory]::CreateDirectory($Include) | Out-Null
[IO.Directory]::CreateDirectory($Bin) | Out-Null
$Pending = Join-Path $Include 'nvEncodeAPI.h.partial'
$Header = Join-Path $Include 'nvEncodeAPI.h'
$Wrapper = Join-Path $Output 'compile-x64.cmd'
try {
    if ($HeaderPath) {
        Copy-Item -LiteralPath $HeaderPath -Destination $Pending
    } else {
        Invoke-WebRequest -UseBasicParsing -Uri $HeaderUri -MaximumRedirection 0 -TimeoutSec 45 -OutFile $Pending
    }
    if ((Get-FileHash -LiteralPath $Pending -Algorithm SHA256).Hash -ne $HeaderSha256) {
        throw "Public SDK header failed pinned SHA-256 validation ($Version)"
    }
    $Text = [IO.File]::ReadAllText($Pending)
    $CommentEnd = $Text.IndexOf('*/', [StringComparison]::Ordinal)
    if (-not $Text.StartsWith('/*') -or $CommentEnd -lt 0) { throw 'Pinned header notice missing' }
    $NoticePath = Join-Path $PSScriptRoot '..\agent_nexus\native\LICENSE-nvEncodeAPI.txt'
    $LF = [string][char]10
    $CRLF = [string][char]13 + [char]10
    $ExpectedNotice = ($Text.Substring(0, $CommentEnd + 2) + $LF).Replace($CRLF, $LF)
    $Notice = [IO.File]::ReadAllText($NoticePath).Replace($CRLF, $LF)
    if ($Notice -cne $ExpectedNotice) { throw 'Packaged NVIDIA notice does not match the pinned header' }
    Move-Item -LiteralPath $Pending -Destination $Header

    # Let the stock x64 developer script initialise cl/SDK in this build child only.
    # Paths live in the child environment; no machine settings are edited.
    $WrapperText = @'
@echo off
call "%ANX_CI_VCVARS%"
if errorlevel 1 exit /b 20
call "%ANX_CI_GPU_BUILD%" "%ANX_CI_GPU_INCLUDE%" "%ANX_CI_GPU_OUT%"
exit /b %errorlevel%
'@
    [IO.File]::WriteAllText($Wrapper, $WrapperText.Replace("`n", "`r`n").Replace("`r`r`n", "`r`n"), [Text.Encoding]::ASCII)
    $Info = [Diagnostics.ProcessStartInfo]::new()
    $Info.FileName = $env:ComSpec
    $Info.Arguments = '/d /s /c ""' + $Wrapper + '""'
    $Info.UseShellExecute = $false
    $Info.EnvironmentVariables['ANX_CI_VCVARS'] = $Vcvars
    $Info.EnvironmentVariables['ANX_CI_GPU_BUILD'] = Join-Path $PSScriptRoot 'build_dxgi_nvenc.cmd'
    $Info.EnvironmentVariables['ANX_CI_GPU_INCLUDE'] = $Include
    $Info.EnvironmentVariables['ANX_CI_GPU_OUT'] = $Bin
    $Compiler = [Diagnostics.Process]::Start($Info)
    try {
        $Compiler.WaitForExit()
        if ($Compiler.ExitCode -ne 0) { throw "Native media compiler exited $($Compiler.ExitCode)" }
    } finally { $Compiler.Dispose() }

    $Dll = Join-Path $Bin 'anx_dxgi_nvenc.dll'
    if (-not (Test-Path -LiteralPath $Dll -PathType Leaf)) { throw 'The compiler did not produce anx_dxgi_nvenc.dll' }
    $DllSha256 = (Get-FileHash -LiteralPath $Dll -Algorithm SHA256).Hash.ToLowerInvariant()
    Write-Output "Native media SDK $Version SHA256=$HeaderSha256"
    Write-Output "Verified compiler output: $Dll SHA256=$DllSha256"
} finally {
    if (Test-Path -LiteralPath $Pending -PathType Leaf) { Remove-Item -LiteralPath $Pending }
    if (Test-Path -LiteralPath $Wrapper -PathType Leaf) { Remove-Item -LiteralPath $Wrapper }
}
