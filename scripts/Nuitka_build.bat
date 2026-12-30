@echo off
setlocal EnableExtensions
cd /d "%~dp0\.."

rem ============================================================
rem  Build Ginkgo App (Nuitka, standalone / folder mode)
rem    Nuitka_build.bat            -> standard build (no console window)
rem    Nuitka_build.bat console    -> console build (to view errors while testing)
rem    Nuitka_build.bat clean      -> remove .venv, build_nuitka, dist_nuitka and rebuild
rem    (can be combined: Nuitka_build.bat clean console)
rem ============================================================

set "APP_NAME=GinkgoApp"
set "CONSOLE_MODE=--windows-console-mode=disable"
set "FRESH=0"
set "BOUND_FLAG="
set "ISOLATION_FLAG="
for %%A in (%*) do (
    if /i "%%~A"=="console" set "CONSOLE_MODE=--windows-console-mode=force"
    if /i "%%~A"=="release" (
        for %%K in ("%CD%\..\GinkgoPrivate\release\release.pem") do set "GINKGO_RELEASE_KEY=%%~fK"
        set "BOUND_FLAG=--release"
        set "ISOLATION_FLAG=--python-flag=isolated"
    )
    if /i "%%~A"=="clean"   set "FRESH=1"
)

echo.
echo [1/5] Checking required files...
if not exist src\main.py          ( echo [ERROR] src\main.py not found.          & goto :fail )
if not exist requirements.txt     ( echo [ERROR] requirements.txt not found.     & goto :fail )
if not exist config\config.conf   ( echo [ERROR] config\config.conf not found.   & goto :fail )
if not exist assets\icons\icon.ico ( echo [ERROR] assets\icons\icon.ico not found. & goto :fail )

rem Optional icons: if missing, the app uses fallbacks (emoji / text) -> info only.
for %%F in (exit_setting group_icon theme settings chat send refresh phone close_phone screen disable_screen) do (
    if not exist "assets\icons\%%F.png" echo [INFO] assets\icons\%%F.png not found ^(using fallback icon^).
)

if not exist assets\fonts (
    echo [WARN] Folder "assets\fonts" not found: the app will use system fonts.
)

if "%FRESH%"=="1" (
    echo [INFO] Clean mode: removing .venv, build_nuitka, dist_nuitka...
    if exist .venv        ( echo [INFO]   removing .venv...        & rmdir /s /q .venv )
    if exist build_nuitka ( echo [INFO]   removing build_nuitka... & rmdir /s /q build_nuitka )
    if exist dist_nuitka  ( echo [INFO]   removing dist_nuitka...  & rmdir /s /q dist_nuitka )
    if exist .venv (
        echo [ERROR] Failed to fully remove .venv. Make sure no GinkgoApp/python.exe process is still running.
        goto :fail
    )
)

echo.
echo [2/5] Preparing virtual environment...
set "VENV_PY=%CD%\.venv\Scripts\python.exe"
if exist "%VENV_PY%" (
    echo [INFO] Using existing .venv: "%VENV_PY%"
    "%VENV_PY%" --version || (
        echo [WARN] .venv is broken or cannot run, recreating .venv...
        rmdir /s /q .venv
    )
)

if exist "%VENV_PY%" goto :venv_ready

call :find_base_python
if not defined BASE_PY (
    echo [ERROR] Python 3 not found ^(or only the Microsoft Store alias is present^).
    echo [ERROR] Install Python 3.10+ from python.org or ensure it is on PATH.
    goto :fail
)
echo [INFO] Using base Python: "%BASE_PY%"
"%BASE_PY%" --version
echo [INFO] Creating a new .venv ^(venv + ensurepip usually takes 10-60 seconds, please wait^)...
"%BASE_PY%" -m venv .venv || (
    echo [ERROR] Failed to create virtual environment in .venv.
    goto :fail
)
if not exist "%VENV_PY%" (
    echo [ERROR] .venv finished without creating "%VENV_PY%".
    goto :fail
)
echo [INFO] Virtual environment created successfully.

:venv_ready

rem Prepend .venv\Scripts to PATH (avoiding activate.bat, which can fail on paths with # / spaces).
set "VIRTUAL_ENV=%CD%\.venv"
set "PATH=%CD%\.venv\Scripts;%PATH%"
echo [INFO] Active Python:
"%VENV_PY%" -c "import sys; print('       ', sys.executable, '-', sys.version.split()[0])" || goto :fail

echo.
echo [3/5] Installing dependencies ^& Nuitka...
echo [3a] Checking pip...
"%VENV_PY%" -m pip install --disable-pip-version-check --upgrade pip || goto :fail
echo [3b] Installing packages from requirements.txt...
"%VENV_PY%" -m pip install --disable-pip-version-check -r requirements.txt || goto :fail
echo [3c] Installing nuitka, zstandard, ordered-set...
"%VENV_PY%" -m pip install --disable-pip-version-check nuitka zstandard ordered-set || goto :fail
if defined BOUND_FLAG (
    "%VENV_PY%" -B scripts\release_keys.py check || goto :fail
)

echo.
echo [4/5] Compiling %APP_NAME% with Nuitka...
echo [4a] Compiling call audio C extension ^(_call_audio_native^)...
"%VENV_PY%" scripts\build_call_audio.py --bootstrap || goto :fail
echo [4b] Compiling screen sharing C++ extension ^(_screen_share_native^)...
"%VENV_PY%" scripts\build_screen_share.py --bootstrap || goto :fail
echo [4c] Compiling networking C++ extension ^(_net_native^)...
"%VENV_PY%" scripts\build_net_native.py --bootstrap || goto :fail
echo [4d] Compiling chat search C++ extension ^(_search_native^)...
"%VENV_PY%" scripts\build_search_native.py --bootstrap || goto :fail
echo [4e] Compiling SQLite + OpenSSL EVP history C++ extension ^(_history_native^)...
"%VENV_PY%" scripts\build_history_native.py --bootstrap %BOUND_FLAG% || goto :fail
echo [4f] Cleaning previous dist_nuitka\main.dist output...
if exist dist_nuitka\main.dist rmdir /s /q dist_nuitka\main.dist

rem --standalone               : equivalent to --onedir in PyInstaller (produces a .dist folder)
rem --jobs                     : use all logical CPU cores for parallel C compilation
rem --lto=no                   : disable LTO so linking does not bottleneck on 1-2 cores
rem --enable-plugin=pyside6    : official Nuitka plugin to bundle Qt6 DLLs & styles completely
rem --assume-yes-for-downloads : automatically download MinGW64 C compiler & ccache if not installed
set "PYTHONPATH=%CD%\src"
echo [4g] Running Nuitka with %NUMBER_OF_PROCESSORS% CPU threads ^(LTO OFF^)...
echo [INFO] The initial phase ^(Python -^> C analysis^) is single-core; the C compilation phase uses all cores.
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
echo [5/5] Verifying Nuitka build output...
set "OUT_DIR=dist_nuitka\main.dist"
if not exist "%OUT_DIR%\%APP_NAME%.exe" ( echo [ERROR] %APP_NAME%.exe was not created in %OUT_DIR%. & goto :fail )
if not exist "%OUT_DIR%\sqlite3.dll" (
    "%VENV_PY%" -c "import os, shutil, sys; src = os.path.join(sys.base_prefix, 'DLLs', 'sqlite3.dll'); shutil.copy2(src, r'%OUT_DIR%\sqlite3.dll') if os.path.isfile(src) else None"
)
if not exist "%OUT_DIR%\sqlite3.dll" ( echo [ERROR] sqlite3.dll is missing in %OUT_DIR% ^(required by _history_native^). & goto :fail )
if not exist "%OUT_DIR%\config\config.conf"     echo [WARN] config\config.conf is missing from the build output.
if not exist "%OUT_DIR%\about.json"             echo [WARN] about.json is missing from the build output.
if not exist "%OUT_DIR%\assets\icons\icon.ico"  echo [WARN] assets folder was not included in the build output.

if defined BOUND_FLAG (
    > "%OUT_DIR%\.bound_build" echo bound
) else (
    if exist "%OUT_DIR%\.bound_build" del /f /q "%OUT_DIR%\.bound_build"
)

echo.
echo ============================================================
echo  Nuitka Build Complete!
echo  Output: %OUT_DIR%\%APP_NAME%.exe
if defined BOUND_FLAG (
    echo  Note  : Release ^(bound^) build requires the signed Release installer ^(Program Files + GinkgoVault^).
) else (
    echo  Copy/move the ENTIRE %OUT_DIR% folder to another PC.
)
echo  Portable preferences use Roaming. Device data uses Local.
if defined BOUND_FLAG (
    "%VENV_PY%" -B scripts\sign_release.py || goto :fail
)
echo ============================================================
pause
exit /b 0

:find_base_python
set "BASE_PY="
rem 1. Try the py launcher first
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

rem 2. Search for python.exe on PATH while ignoring the Microsoft Store alias (WindowsApps)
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

rem 3. Fallback to standard python.org per-user / system install locations
for %%V in (Python310 Python311 Python312 Python313) do (
    if not defined BASE_PY if exist "%LOCALAPPDATA%\Programs\Python\%%V\python.exe" set "BASE_PY=%LOCALAPPDATA%\Programs\Python\%%V\python.exe"
    if not defined BASE_PY if exist "C:\%%V\python.exe" set "BASE_PY=C:\%%V\python.exe"
)
exit /b 0

:fail
echo.
echo Nuitka build FAILED. See the error message above.
pause
exit /b 1
