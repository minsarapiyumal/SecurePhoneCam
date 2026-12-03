@echo off
setlocal enabledelayedexpansion

echo ========================================================
echo   SecurePhoneCam Windows Production Release Builder
echo ========================================================

REM Auto-detect Windows Python (avoid MSYS2 python without pip)
set "PY_CMD=python"
if exist "%LOCALAPPDATA%\Programs\Python\Python314\python.exe" set "PY_CMD=%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PY_CMD=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY_CMD=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" set "PY_CMD=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
echo Using Python: %PY_CMD%

REM 1. Build Standalone C++ DirectShow Virtual Camera DLL (64-bit, /MT static)
echo.
echo [1/4] Building SecurePhoneCamDriver.dll...
mkdir dist\driver 2>nul
cmake -S driver -B driver\build -A x64
if errorlevel 1 exit /b 1
cmake --build driver\build --config Release
if errorlevel 1 exit /b 1
copy /Y driver\build\Release\SecurePhoneCamDriver.dll dist\driver\SecurePhoneCamDriver.dll >nul

REM 2. Bundle ADB binaries if installed on build PC (so end users need zero ADB setup)
echo.
echo [2/4] Checking for ADB to bundle for end users...
mkdir dist\adb 2>nul
for /f "delims=" %%I in ('where adb 2^>nul') do (
    set "ADB_DIR=%%~dpI"
    goto :found_adb
)
:found_adb
if defined ADB_DIR (
    echo Bundling ADB from %ADB_DIR%
    copy /Y "%ADB_DIR%adb.exe" dist\adb\ >nul 2>&1
    copy /Y "%ADB_DIR%AdbWinApi.dll" dist\adb\ >nul 2>&1
    copy /Y "%ADB_DIR%AdbWinUsbApi.dll" dist\adb\ >nul 2>&1
) else (
    echo Note: adb.exe not found in PATH — USB bundling skipped.
)

REM 3. Build Standalone Windows Desktop App (PyInstaller) with Custom Icon
echo.
echo [3/4] Building SecurePhoneCam.exe...
"%PY_CMD%" -m pip install -r desktop\requirements.txt
if errorlevel 1 exit /b 1

"%PY_CMD%" -m PyInstaller --clean --noconfirm --windowed --name SecurePhoneCam ^
    --icon "desktop\assets\icon.ico" ^
    --add-data "desktop\web;web" ^
    --add-data "desktop\assets;assets" ^
    --distpath dist\desktop ^
    --workpath desktop\build ^
    desktop\app.py
if errorlevel 1 exit /b 1

REM 4. Build Single-Click Windows Installer (Inno Setup)
echo.
echo [4/4] Building SecurePhoneCam-Setup.exe...
set "ISCC_CMD="
for /f "delims=" %%I in ('where iscc 2^>nul') do set "ISCC_CMD=%%I"
if not defined ISCC_CMD if exist "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" set "ISCC_CMD=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not defined ISCC_CMD if exist "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" set "ISCC_CMD=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not defined ISCC_CMD if exist "%ProgramFiles%\Inno Setup 6\ISCC.exe" set "ISCC_CMD=%ProgramFiles%\Inno Setup 6\ISCC.exe"

if defined ISCC_CMD (
    "%ISCC_CMD%" installer\SecurePhoneCam.iss
    echo.
    echo SUCCESS! Share this single file with other users:
    echo   dist\installer\SecurePhoneCam-Setup.exe
) else (
    echo Inno Setup (ISCC.exe) not found. Install it via: winget install -e --id JRSoftware.InnoSetup
)

endlocal
