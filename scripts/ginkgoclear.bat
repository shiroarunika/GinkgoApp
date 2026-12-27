@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "ps=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
set "script=%~dp0ginkgoclear.ps1"

if not exist "%script%" (
    echo File tidak ditemukan: "%script%"
    pause
    exit /b 1
)

if /i "%~1"=="--elevated" goto run
set "GINKGO_CLEAR_BATCH=%~f0"
"%ps%" -NoLogo -NoProfile -Command "try { $p = Start-Process -FilePath $env:GINKGO_CLEAR_BATCH -ArgumentList '--elevated' -Verb RunAs -Wait -PassThru -ErrorAction Stop; exit $p.ExitCode } catch { Write-Host $_.Exception.Message; exit 1 }"
if errorlevel 1 (
    echo Permintaan administrator dibatalkan atau skrip gagal dijalankan.
    pause
    exit /b 1
)
exit /b 0

:run
"%ps%" -NoLogo -NoProfile -ExecutionPolicy RemoteSigned -File "%script%"
set "result=%errorlevel%"
pause
exit /b %result%
