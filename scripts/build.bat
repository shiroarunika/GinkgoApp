@echo off
setlocal EnableExtensions
cd /d "%~dp0\.."

rem ============================================================
rem  Build Ginkgo App (PyInstaller, mode folder / onedir)
rem    build.bat            -> build biasa (tanpa jendela konsol)
rem    build.bat console    -> build dengan konsol (untuk melihat error saat uji)
rem    build.bat clean      -> hapus .venv, build, dist lalu build ulang dari nol
rem ============================================================

set APP_NAME=GinkgoApp
set MODE=--windowed
set FRESH=0
if /i "%~1"=="console" set MODE=--console
if /i "%~1"=="clean"   set FRESH=1

echo.
echo [1/5] Memeriksa file yang dibutuhkan...
if not exist src\main.py           ( echo [ERROR] src\main.py tidak ada.           & goto :fail )
if not exist requirements.txt      ( echo [ERROR] requirements.txt tidak ada.      & goto :fail )
if not exist config\config.conf    ( echo [ERROR] config\config.conf tidak ada.    & goto :fail )
if not exist assets\icons\icon.ico ( echo [ERROR] assets\icons\icon.ico tidak ada. & goto :fail )

rem Ikon opsional: kalau tidak ada, aplikasi memakai cadangan (emoji / teks) -> hanya peringatan.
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
echo [4/5] Membangun %APP_NAME% dengan PyInstaller...
if exist dist\%APP_NAME% rmdir /s /q dist\%APP_NAME%

rem --collect-submodules : paket chat/networking/appearance dimuat lengkap (mixin dll.)
rem --collect-all win11toast : notifikasi Windows (modul dimuat dinamis)
rem --hidden-import win32net/win32netcon : pencarian share UNC (pywin32); winreg bawaan Python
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
    --hidden-import win32net ^
    --hidden-import win32netcon ^
    src\main.py || goto :fail

echo.
echo [5/5] Memeriksa hasil build...
if not exist dist\%APP_NAME%\%APP_NAME%.exe ( echo [ERROR] %APP_NAME%.exe tidak terbentuk. & goto :fail )
set DATA=dist\%APP_NAME%\_internal
if not exist "%DATA%" set DATA=dist\%APP_NAME%
if not exist "%DATA%\config\config.conf"     echo [PERINGATAN] config\config.conf tidak ada di hasil build.
if not exist "%DATA%\assets\icons\icon.ico"  echo [PERINGATAN] folder assets tidak ikut terbawa.

echo.
echo Selesai.
echo Hasil : dist\%APP_NAME%\%APP_NAME%.exe
echo Kirim/pindahkan SELURUH folder dist\%APP_NAME%, bukan exe-nya saja.
echo Data pengguna tidak ikut di folder ini (disimpan di AppData\GinkgoApp).
pause
exit /b 0

:fail
echo.
echo Build GAGAL. Lihat pesan error di atas.
pause
exit /b 1
