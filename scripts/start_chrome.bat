@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul

REM ============================================================================
REM Flow-Local-Bridge: Launch isolated local Chrome with CDP debugging enabled
REM - Strictly binds to local debugging port (default 9222)
REM - Uses isolated profile directory under <project_root>\chrome_profile
REM - Never touches your daily Chrome profile or credentials
REM ============================================================================

set "DEBUG_PORT=9222"
if not "%~1"=="" set "DEBUG_PORT=%~1"

set "START_URL=https://labs.google/fx/tools/flow"
if not "%~2"=="" set "START_URL=%~2"

REM Resolve project root directory relative to this script
for %%I in ("%~dp0..") do set "PROJECT_ROOT=%%~fI"
set "PROFILE_DIR=%PROJECT_ROOT%\chrome_profile"

if not exist "%PROFILE_DIR%" (
    mkdir "%PROFILE_DIR%"
)

REM Auto-detect Chrome installation paths on Windows
set "CHROME_EXE="
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" (
    set "CHROME_EXE=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
) else if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" (
    set "CHROME_EXE=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
) else if exist "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" (
    set "CHROME_EXE=%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"
)

if "%CHROME_EXE%"=="" (
    echo [ERROR] Google Chrome executable not found in standard locations:
    echo         - %ProgramFiles%\Google\Chrome\Application\chrome.exe
    echo         - %ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe
    echo         - %LOCALAPPDATA%\Google\Chrome\Application\chrome.exe
    echo Please install Google Chrome or set CHROME_EXE manually in this script.
    pause
    exit /b 1
)

echo ============================================================================
echo  Flow-Local-Bridge Chrome Launcher
echo ============================================================================
echo  Chrome Path : %CHROME_EXE%
echo  Debug Port  : 127.0.0.1:%DEBUG_PORT%
echo  Profile Dir : %PROFILE_DIR%
echo  Start URL   : %START_URL%
echo ============================================================================
echo.
echo [INFO] Launching isolated Chrome window...
echo [INFO] Please sign in to your Google account manually in the opened window
echo        and enter the Google Flow workspace before running CLI / calibration.
echo.

start "" "%CHROME_EXE%" ^
  --remote-debugging-port=%DEBUG_PORT% ^
  --user-data-dir="%PROFILE_DIR%" ^
  --no-first-run ^
  --no-default-browser-check ^
  "%START_URL%"

echo [OK] Chrome launch command issued.
echo      Verify CDP endpoint at: http://127.0.0.1:%DEBUG_PORT%/json/version
echo.
endlocal
