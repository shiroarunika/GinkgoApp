@echo off
setlocal EnableExtensions
cd /d "%~dp0\.."

rem ============================================================
rem  Build Ginkgo App (Nuitka, mode standalone / folder)
rem    Nuitka_build.bat            -> build biasa (tanpa jendela konsol)
rem    Nuitka_build.bat console    -> build dengan konsol (untuk melihat error saat uji)
rem    Nuitka_build.bat clean      -> hapus .venv, build_nuitka, dist_nuitka lalu build ulang
rem ============================================================

set APP_NAME=GinkgoApp
set CONSOLE_MODE=--windows-console-mode=disable
set FRESH=0
if /i "%~1"=="console" set CONSOLE_MODE=--windows-console-mode=force
if /i "%~1"=="clean"   set FRESH=1

echo.
echo [1/5] Memeriksa file yang dibutuhkan...
if not exist src\main.py          ( echo [ERROR] src\main.py tidak ada.          & goto :fail )
if not exist requirements.txt     ( echo [ERROR] requirements.txt tidak ada.     & goto :fail )
if not exist config\config.conf   ( echo [ERROR] config\config.conf tidak ada.   & goto :fail )
if not exist assets\icons\icon.ico ( echo [ERROR] assets\icons\icon.ico tidak ada. & goto :fail )
if not exist native\explorer_cmd\GinkgoExplorerCmd.dll echo [INFO] native\explorer_cmd\GinkgoExplorerCmd.dll tidak ada ^(jalankan native\explorer_cmd\build.bat; tanpa itu hanya menu klasik^).

rem Ikon opsional: kalau tidak ada, aplikasi memakai cadangan (emoji / teks) -> hanya peringatan.
for %%F in (exit_setting grub_profile theme settings chat send refresh) do (
    if not exist "assets\icons\%%F.png" echo [INFO] assets\icons\%%F.png tidak ada ^(dipakai ikon cadangan^).
)

if not exist assets\fonts (
    echo [PERINGATAN] Folder "assets\fonts" tidak ada: aplikasi akan memakai font sistem.
)

if "%FRESH%"=="1" (
    echo [INFO] Mode clean: menghapus .venv, build_nuitka, dist_nuitka...
    if exist .venv rmdir /s /q .venv
    if exist build_nuitka rmdir /s /q build_nuitka
    if exist dist_nuitka  rmdir /s /q dist_nuitka
)

echo.
echo [2/5] Menyiapkan virtual environment...
if not exist .venv\Scripts\python.exe (
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3 -m venv .venv || goto :fail
    ) else (
        python -m venv .venv || goto :fail
    )
)
call .venv\Scripts\activate.bat || goto :fail

echo.
echo [3/5] Memasang dependensi & Nuitka...
python -m pip install --upgrade pip >nul
python -m pip install -r requirements.txt || goto :fail
python -m pip install nuitka zstandard ordered-set || goto :fail

echo.
echo [4/5] Mengompilasi %APP_NAME% dengan Nuitka...
echo [INFO] Proses compile C pertama kali memakan waktu 5-15 menit. Harap tunggu...
if exist dist_nuitka\main.dist rmdir /s /q dist_nuitka\main.dist

rem --standalone         : setara dengan --onedir di PyInstaller (menghasilkan folder .dist)
rem --enable-plugin=pyside6 : plugin resmi Nuitka untuk membungkus DLL & style Qt6 secara utuh
rem --assume-yes-for-downloads : otomatis mengunduh MinGW64 C compiler jika belum terpasang
set PYTHONPATH=%CD%\src
set DLL_OPT=
if exist native\explorer_cmd\GinkgoExplorerCmd.dll set DLL_OPT=--include-data-files="native\explorer_cmd\GinkgoExplorerCmd.dll=GinkgoExplorerCmd.dll"
python -m nuitka ^
    --standalone ^
    --assume-yes-for-downloads ^
    %CONSOLE_MODE% ^
    --enable-plugin=pyside6 ^
    --include-qt-plugins=multimedia ^
    --windows-icon-from-ico="assets\icons\icon.ico" ^
    --output-dir=dist_nuitka ^
    --output-filename=%APP_NAME%.exe ^
    --include-data-dir="assets=assets" ^
    --include-data-files="config\config.conf=config/config.conf" ^
    %DLL_OPT% ^
    --include-package=config ^
    --include-package=core ^
    --include-package=data ^
    --include-package=appearance ^
    --include-package=networking ^
    --include-package=ui ^
    --include-package=utils ^
    --include-package=win11toast ^
    --include-package=cryptography ^
    --include-module=win32net ^
    --include-module=win32netcon ^
    --include-module=win32api ^
    --include-module=pywintypes ^
    src\main.py || goto :fail

echo.
echo [5/5] Memeriksa hasil build Nuitka...
set OUT_DIR=dist_nuitka\main.dist
if not exist "%OUT_DIR%\%APP_NAME%.exe" ( echo [ERROR] %APP_NAME%.exe tidak terbentuk di %OUT_DIR%. & goto :fail )
if not exist "%OUT_DIR%\config\config.conf"     echo [PERINGATAN] config\config.conf tidak ada di hasil build.
if not exist "%OUT_DIR%\assets\icons\icon.ico"  echo [PERINGATAN] folder assets tidak ikut terbawa.
if not exist "%OUT_DIR%\GinkgoExplorerCmd.dll" echo [PERINGATAN] GinkgoExplorerCmd.dll tidak ikut terbawa ^(entri menu utama Windows 11 tidak aktif^).

echo.
echo ============================================================
echo  Build Nuitka Selesai!
echo  Hasil : %OUT_DIR%\%APP_NAME%.exe
echo  Kirim/pindahkan SELURUH folder %OUT_DIR% ke PC lain.
echo  Data pengguna tetap aman tersimpan di AppData\GinkgoApp.
echo ============================================================
pause
exit /b 0

:fail
echo.
echo Build Nuitka GAGAL. Lihat pesan error di atas.
pause
exit /b 1