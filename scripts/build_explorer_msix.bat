@echo off
setlocal EnableExtensions
cd /d "%~dp0\.."

rem ============================================================
rem  Membangun paket MSIX bertanda tangan untuk menu utama Windows 11 (makeappx + signtool).
rem  Jalankan SETELAH scripts\Nuitka_build.bat. Detail & opsi: scripts\build_explorer_msix.ps1
rem    build_explorer_msix.bat                     -> otomatis mencari Windows SDK
rem    build_explorer_msix.bat -SdkBin "<folder>"  -> tentukan folder makeappx/signtool
rem ============================================================

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0build_explorer_msix.ps1" %*
if errorlevel 1 (
    echo.
    echo [GAGAL] Paket MSIX tidak terbentuk. Baca pesan di atas.
    pause
    exit /b 1
)
echo.
pause
exit /b 0
