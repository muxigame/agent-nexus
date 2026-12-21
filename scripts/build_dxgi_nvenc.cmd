@echo off
setlocal
if "%~2"=="" (
    echo In an x64 VS Developer Command Prompt:
    echo build_dxgi_nvenc.cmd ^<external_nvEncodeAPI.h_directory^> ^<existing_output_directory^>
    exit /b 2
)
if not exist "%~1\nvEncodeAPI.h" exit /b 3
if not exist "%~2\" exit /b 4
if /I not "%VSCMD_ARG_TGT_ARCH%"=="x64" exit /b 5
set "ANX_NATIVE_SOURCE=%~dp0..\agent_nexus\native"
set "ANX_NVENC_INCLUDE=%~f1"
pushd "%~2" || exit /b 6
cl /nologo /O2 /W4 /WX /std:c++17 /EHsc /LD /DANX_MEDIA_DLL_EXPORT /I "%ANX_NVENC_INCLUDE%" "%ANX_NATIVE_SOURCE%\d3d11_nvenc_backend.cpp" /link /out:anx_dxgi_nvenc.dll /implib:anx_dxgi_nvenc.lib
set "ANX_NATIVE_RESULT=%errorlevel%"
popd
exit /b %ANX_NATIVE_RESULT%
