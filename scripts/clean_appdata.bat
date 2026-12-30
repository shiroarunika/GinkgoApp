@echo off
setlocal
title Ginkgo App - Cleaner

echo Folder yang akan DIHAPUS PERMANEN:
echo   %APPDATA%\FwPyTools
echo   %APPDATA%\GinkgoApp
echo   %LOCALAPPDATA%\GinkgoApp
echo.
echo Isi GinkgoApp: config, kunci enkripsi (vault), riwayat chat, daftar peer, foto profil.
echo Setelah dihapus, semua itu hilang dan tidak bisa dipulihkan.
echo File yang diterima (Documents\GinkgoApp) TIDAK dihapus.
echo.

rem Tutup aplikasi dulu supaya file tidak terkunci
tasklist /FI "IMAGENAME eq GinkgoApp.exe" 2>nul | find /I "GinkgoApp.exe" >nul
if not errorlevel 1 (
    echo GinkgoApp.exe sedang berjalan. Tutup aplikasinya dulu, lalu jalankan ulang file ini.
    echo.
    pause
    exit /b 1
)

set /p CONFIRM=Ketik YA lalu Enter untuk melanjutkan: 
if /I not "%CONFIRM%"=="YA" (
    echo Dibatalkan.
    pause
    exit /b 0
)
echo.

call :wipe "%APPDATA%\FwPyTools"
call :wipe "%APPDATA%\GinkgoApp"
if defined LOCALAPPDATA call :wipe "%LOCALAPPDATA%\GinkgoApp"

echo.
echo Selesai.
pause
exit /b 0

:wipe
if not exist "%~1\" (
    echo [lewati] %~1 tidak ada
    goto :eof
)
rmdir /S /Q "%~1"
if exist "%~1\" (
    echo [GAGAL ] %~1 masih ada ^(ada file yang sedang dipakai?^)
) else (
    echo [OK    ] %~1 dihapus
)
goto :eof
