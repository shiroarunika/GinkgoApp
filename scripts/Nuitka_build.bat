@echo off
setlocal EnableExtensions
cd /d "%~dp0\.."

rem ============================================================
rem  Build Ginkgo App (Nuitka, mode standalone / folder)
rem    Nuitka_build.bat            -> build biasa (tanpa jendela konsol)
rem    Nuitka_build.bat console    -> build dengan konsol (untuk melihat error saat uji)
rem    Nuitka_build.bat clean      -> hapus .venv, build_nuitka, dist_nuitka lalu build ulang
rem    (bisa digabung: Nuitka_build.bat clean console)
rem ============================================================

set "APP_NAME=GinkgoApp"
set "CONSOLE_MODE=--windows-console-mode=disable"
set "FRESH=0"
set "BOUND_FLAG="
set "ISOLATION_FLAG="
for %%A in (%*) do (
    if /i "%%~A"=="console" set "CONSOLE_MODE=--windows-console-mode=force"
    if /i "%%~A"=="release" (
        set "BOUND_FLAG=--release"
        set "ISOLATION_FLAG=--python-flag=isolated"
    )
    if /i "%%~A"=="clean"   set "FRESH=1"
)

if defined BOUND_FLAG (
    if not defined GINKGO_SIGN_THUMBPRINT goto :fail
    if not defined GINKGO_TIMESTAMP_URL goto :fail
)
echo.
echo [1/5] Memeriksa file yang dibutuhkan...
if not exist src\main.py          ( echo [ERROR] src\main.py tidak ada.          & goto :fail )
if not exist requirements.txt     ( echo [ERROR] requirements.txt tidak ada.     & goto :fail )
if not exist config\config.conf   ( echo [ERROR] config\config.conf tidak ada.   & goto :fail )
if not exist assets\icons\icon.ico ( echo [ERROR] assets\icons\icon.ico tidak ada. & goto :fail )

rem Ikon opsional: kalau tidak ada, aplikasi memakai cadangan (emoji / teks) -> hanya peringatan.
for %%F in (exit_setting group_icon theme settings chat send refresh phone close_phone screen disable_screen) do (
    if not exist "assets\icons\%%F.png" echo [INFO] assets\icons\%%F.png tidak ada ^(dipakai ikon cadangan^).
)

if not exist assets\fonts (
    echo [PERINGATAN] Folder "assets\fonts" tidak ada: aplikasi akan memakai font sistem.
)

if "%FRESH%"=="1" (
    echo [INFO] Mode clean: menghapus .venv, build_nuitka, dist_nuitka...
    if exist .venv        ( echo [INFO]   menghapus .venv...        & rmdir /s /q .venv )
    if exist build_nuitka ( echo [INFO]   menghapus build_nuitka... & rmdir /s /q build_nuitka )
    if exist dist_nuitka  ( echo [INFO]   menghapus dist_nuitka...  & rmdir /s /q dist_nuitka )
    if exist .venv (
        echo [ERROR] Gagal menghapus .venv sepenuhnya. Pastikan tidak ada GinkgoApp/python.exe yang masih berjalan.
        goto :fail
    )
)

echo.
echo [2/5] Menyiapkan virtual environment...
set "VENV_PY=%CD%\.venv\Scripts\python.exe"
if exist "%VENV_PY%" (
    echo [INFO] Menggunakan .venv yang sudah ada: "%VENV_PY%"
    "%VENV_PY%" --version || (
        echo [PERINGATAN] .venv rusak/tidak bisa dijalankan, membuat ulang .venv...
        rmdir /s /q .venv
    )
)

if exist "%VENV_PY%" goto :venv_ready

call :find_base_python
if not defined BASE_PY (
    echo [ERROR] Python 3 tidak ditemukan ^(atau hanya alias Microsoft Store^).
    echo [ERROR] Install Python 3.10+ dari python.org atau pastikan ada di PATH.
    goto :fail
)
echo [INFO] Menggunakan base Python: "%BASE_PY%"
"%BASE_PY%" --version
echo [INFO] Membuat .venv baru ^(proses venv + ensurepip biasanya 10-60 detik, mohon tunggu^)...
"%BASE_PY%" -m venv .venv || (
    echo [ERROR] Gagal membuat virtual environment di .venv.
    goto :fail
)
if not exist "%VENV_PY%" (
    echo [ERROR] .venv selesai tanpa menghasilkan "%VENV_PY%".
    goto :fail
)
echo [INFO] Virtual environment berhasil dibuat.

:venv_ready

rem Tambahkan .venv\Scripts ke awal PATH (tanpa activate.bat yang rentan error di path ber-# / spasi).
set "VIRTUAL_ENV=%CD%\.venv"
set "PATH=%CD%\.venv\Scripts;%PATH%"
echo [INFO] Python aktif:
"%VENV_PY%" -c "import sys; print('       ', sys.executable, '-', sys.version.split()[0])" || goto :fail

echo.
echo [3/5] Memasang dependensi ^& Nuitka...
echo [3a] Memeriksa pip...
"%VENV_PY%" -m pip install --disable-pip-version-check --upgrade pip || goto :fail
echo [3b] Memasang paket dari requirements.txt...
"%VENV_PY%" -m pip install --disable-pip-version-check -r requirements.txt || goto :fail
echo [3c] Memasang nuitka, zstandard, ordered-set...
"%VENV_PY%" -m pip install --disable-pip-version-check nuitka zstandard ordered-set || goto :fail

echo.
echo [4/5] Mengompilasi %APP_NAME% dengan Nuitka...
echo [4a] Mengompilasi ekstensi C audio panggilan ^(_call_audio_native^)...
"%VENV_PY%" scripts\build_call_audio.py --bootstrap || goto :fail
echo [4b] Mengompilasi ekstensi C++ screen sharing ^(_screen_share_native^)...
"%VENV_PY%" scripts\build_screen_share.py --bootstrap || goto :fail
echo [4c] Mengompilasi ekstensi C++ networking ^(_net_native^)...
"%VENV_PY%" scripts\build_net_native.py --bootstrap || goto :fail
echo [4d] Mengompilasi ekstensi C++ pencarian chat ^(_search_native^)...
"%VENV_PY%" scripts\build_search_native.py --bootstrap || goto :fail
echo [4e] Mengompilasi ekstensi C++ histori SQLite + OpenSSL EVP ^(_history_native^)...
"%VENV_PY%" scripts\build_history_native.py --bootstrap %BOUND_FLAG% || goto :fail
echo [4f] Membersihkan output dist_nuitka\main.dist sebelumnya...
if exist dist_nuitka\main.dist rmdir /s /q dist_nuitka\main.dist

rem --standalone         : setara dengan --onedir di PyInstaller (menghasilkan folder .dist)
rem --jobs               : pakai seluruh logical CPU core untuk compile C paralel
rem --lto=no             : matikan LTO agar tahap linking tidak bottleneck di 1-2 core
rem --enable-plugin=pyside6 : plugin resmi Nuitka untuk membungkus DLL & style Qt6 secara utuh
rem --assume-yes-for-downloads : otomatis mengunduh MinGW64 C compiler & ccache jika belum terpasang
set "PYTHONPATH=%CD%\src"
echo [4g] Menjalankan Nuitka dengan %NUMBER_OF_PROCESSORS% CPU thread ^(LTO OFF^)...
echo [INFO] Fase awal ^(analisis Python -^> C^) memang 1 core; fase compile C berikutnya pakai semua core.
"%VENV_PY%" -m nuitka ^
    --standalone ^
    %ISOLATION_FLAG% ^
    --jobs=%NUMBER_OF_PROCESSORS% ^
    --lto=no ^
    --assume-yes-for-downloads ^
    %CONSOLE_MODE% ^
    --enable-plugin=pyside6 ^
    --include-qt-plugins=multimedia ^
    --windows-icon-from-ico="assets\icons\icon.ico" ^
    --output-dir=dist_nuitka ^
    --output-filename=%APP_NAME%.exe ^
    --include-data-dir="assets=assets" ^
    --include-data-files="config\config.conf=config/config.conf" ^
    --include-data-files="about.json=about.json" ^
    --include-package=config ^
    --include-package=core ^
    --include-package=data ^
    --include-package=appearance ^
    --include-package=networking ^
    --include-package=ui ^
    --include-module=ui.chat._call_audio_native ^
    --include-module=ui.chat._screen_share_native ^
    --include-module=networking._net_native ^
    --include-module=data._search_native ^
    --include-module=data._history_native ^
    --include-module=_sqlite3 ^
    --include-package=utils ^
    --include-package=win11toast ^
    --include-package=cryptography ^
    --include-module=win32net ^
    --include-module=win32netcon ^
    --include-module=win32api ^
    --include-module=win32com.shell.shell ^
    --include-module=win32com.shell.shellcon ^
    --include-module=pywintypes ^
    src\main.py || goto :fail

echo.
echo [5/5] Memeriksa hasil build Nuitka...
set "OUT_DIR=dist_nuitka\main.dist"
if not exist "%OUT_DIR%\%APP_NAME%.exe" ( echo [ERROR] %APP_NAME%.exe tidak terbentuk di %OUT_DIR%. & goto :fail )
if not exist "%OUT_DIR%\sqlite3.dll" (
    "%VENV_PY%" -c "import os, shutil, sys; src = os.path.join(sys.base_prefix, 'DLLs', 'sqlite3.dll'); shutil.copy2(src, r'%OUT_DIR%\sqlite3.dll') if os.path.isfile(src) else None"
)
if not exist "%OUT_DIR%\sqlite3.dll" ( echo [ERROR] sqlite3.dll tidak ada di %OUT_DIR% ^(dibutuhkan oleh _history_native^). & goto :fail )
if not exist "%OUT_DIR%\config\config.conf"     echo [PERINGATAN] config\config.conf tidak ada di hasil build.
if not exist "%OUT_DIR%\about.json"             echo [PERINGATAN] about.json tidak ada di hasil build.
if not exist "%OUT_DIR%\assets\icons\icon.ico"  echo [PERINGATAN] folder assets tidak ikut terbawa.

if defined BOUND_FLAG (
    > "%OUT_DIR%\.bound_build" echo bound
) else (
    if exist "%OUT_DIR%\.bound_build" del /f /q "%OUT_DIR%\.bound_build"
)

echo.
echo ============================================================
echo  Build Nuitka Selesai!
echo  Hasil : %OUT_DIR%\%APP_NAME%.exe
if defined BOUND_FLAG (
    echo  Note  : Release ^(bound^) build requires the signed Release installer ^(Program Files + GinkgoVault^).
) else (
    echo  Kirim/pindahkan SELURUH folder %OUT_DIR% ke PC lain.
)
echo  Portable preferences use Roaming. Device data uses Local.
if defined BOUND_FLAG (
    if not defined GINKGO_SIGN_THUMBPRINT goto :fail
    if not defined GINKGO_TIMESTAMP_URL goto :fail
    "%VENV_PY%" -B scripts\sign_release.py || goto :fail
)
echo ============================================================
pause
exit /b 0

:find_base_python
set "BASE_PY="
rem 1. Coba py launcher dulu
where py >nul 2>nul
if not errorlevel 1 (
    for /f "usebackq delims=" %%P in (`py -3 -c "import sys; print(sys.executable)" 2^>nul`) do (
        if not defined BASE_PY if exist "%%~P" (
            "%%~P" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
            if not errorlevel 1 set "BASE_PY=%%~P"
        )
    )
)
if defined BASE_PY exit /b 0

rem 2. Cari python.exe di PATH sambil mengabaikan alias Microsoft Store (WindowsApps)
for /f "usebackq delims=" %%P in (`where python 2^>nul`) do (
    echo "%%~P" | findstr /i "WindowsApps" >nul
    if errorlevel 1 (
        if not defined BASE_PY if exist "%%~P" (
            "%%~P" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul
            if not errorlevel 1 set "BASE_PY=%%~P"
        )
    )
)
if defined BASE_PY exit /b 0

rem 3. Fallback ke lokasi instalasi standar python.org per-user / system
for %%V in (Python310 Python311 Python312 Python313) do (
    if not defined BASE_PY if exist "%LOCALAPPDATA%\Programs\Python\%%V\python.exe" set "BASE_PY=%LOCALAPPDATA%\Programs\Python\%%V\python.exe"
    if not defined BASE_PY if exist "C:\%%V\python.exe" set "BASE_PY=C:\%%V\python.exe"
)
exit /b 0

:fail
echo.
echo Build Nuitka GAGAL. Lihat pesan error di atas.
pause
exit /b 1
