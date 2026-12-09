@echo off
setlocal EnableExtensions
cd /d "%~dp0\.."

rem ============================================================
rem  Build TEST Ginkgo App (PyInstaller, onedir + console debug)
rem    build_test.bat        -> build uji coba (dengan jendela konsol)
rem    build_test.bat clean  -> hapus .venv, build, dist lalu build ulang
rem ============================================================

set APP_NAME=GinkgoApp_Test
set MODE=--console
set FRESH=0
if /i "%~1"=="clean" set FRESH=1

echo.
echo [1/5] Memeriksa file yang dibutuhkan...
if not exist src\main.py           ( echo [ERROR] src\main.py tidak ada.           & goto :fail )
if not exist requirements.txt      ( echo [ERROR] requirements.txt tidak ada.      & goto :fail )
if not exist config\config.conf    ( echo [ERROR] config\config.conf tidak ada.    & goto :fail )
if not exist assets\icons\icon.ico ( echo [ERROR] assets\icons\icon.ico tidak ada. & goto :fail )

for %%F in (exit_setting grub_profile theme settings chat send refresh) do (
    if not exist "assets\icons\%%F.png" echo [INFO] assets\icons\%%F.png tidak ada ^(dipakai ikon cadangan^).
)

if not exist assets\fonts (
    echo [PERINGATAN] Folder "assets\fonts" tidak ada: aplikasi akan memakai font sistem.
)

if "%FRESH%"=="1" (
    echo [INFO] Mode clean: menghapus .venv, build, dist...
    if exist .venv rmdir /s /q .venv
    if exist build rmdir /s /q build
    if exist dist  rmdir /s /q dist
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
echo [3/5] Memasang dependensi (requirements.txt)...
python -m pip install --upgrade pip >nul
python -m pip install -r requirements.txt || goto :fail

echo.
echo [4/5] Membangun %APP_NAME% (Mode Test / Console)...
if exist dist\%APP_NAME% rmdir /s /q dist\%APP_NAME%

rem Perubahan khusus di build_test.bat:
rem 1. --console selalu aktif agar traceback Python langsung terlihat
rem 2. --collect-all cryptography & pywin32 mencegah DLL hilang di PC bersih
rem 3. --hidden-import pywintypes & win32api untuk stabilitas UNC path
pyinstaller --noconfirm --clean %MODE% --name %APP_NAME% ^
    --paths src ^
    --icon "assets\icons\icon.ico" ^
    --add-data "assets;assets" ^
    --add-data "config\config.conf;config" ^
    --collect-submodules config ^
    --collect-submodules core ^
    --collect-submodules data ^
    --collect-submodules appearance ^
    --collect-submodules networking ^
    --collect-submodules ui ^
    --collect-submodules utils ^
    --collect-all win11toast ^
    --collect-all cryptography ^
    --collect-all pywin32 ^
    --hidden-import win32net ^
    --hidden-import win32netcon ^
    --hidden-import win32api ^
    --hidden-import pywintypes ^
    src\main.py || goto :fail

echo.
echo [5/5] Memeriksa & melengkapi file hasil build...
if not exist dist\%APP_NAME%\%APP_NAME%.exe ( echo [ERROR] %APP_NAME%.exe tidak terbentuk. & goto :fail )

set DATA=dist\%APP_NAME%\_internal
if not exist "%DATA%" set DATA=dist\%APP_NAME%

if not exist "%DATA%\config\config.conf"     echo [PERINGATAN] config\config.conf tidak ada di _internal.
if not exist "%DATA%\assets\icons\icon.ico"  echo [PERINGATAN] folder assets tidak ikut terbawa.

rem Salin config.conf ke root folder exe sebagai cadangan jika kode mencari di os.path.dirname(sys.executable)
copy /y "config\config.conf" "dist\%APP_NAME%\config.conf" >nul

echo.
echo ============================================================
echo  Build TEST Selesai!
echo  Hasil : dist\%APP_NAME%\%APP_NAME%.exe
echo  Salin SELURUH folder dist\%APP_NAME% ke PC lain untuk diuji.
echo  Jangan tutup jendela konsol hitam saat menjalankan exe-nya.
echo ============================================================
pause
exit /b 0

:fail
echo.
echo Build TEST GAGAL. Lihat pesan error di atas.
pause
exit /b 1