@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
set "DRY=0"
if /i "%~1"=="--dry-run" set "DRY=1"
set "PY=.venv\Scripts\python.exe"
set "GUI=.venv\Scripts\pythonw.exe"
set "CHECK=import sys; sys.exit(sys.version_info[:2] < (3,10))"
if not exist "Flow-Local-Bridge.pyw" goto missing
if not exist "scripts\create_desktop_shortcut.ps1" goto missing
if not exist "assets\app_icon.ico" goto missing
if not exist "requirements.txt" goto missing
if exist ".venv" goto existing

echo [1/3] 正在检测 Python 3.10 或更高版本...
set "BASE=py -3"
py -3 -B -c "%CHECK%" >nul 2>&1
if not errorlevel 1 goto create
set "BASE=python"
python -B -c "%CHECK%" >nul 2>&1
if errorlevel 1 goto nopy
:create
if "%DRY%"=="1" goto preview
echo 正在创建独立环境...
%BASE% -m venv .venv
if errorlevel 1 goto broken
goto install

:existing
if not exist "%PY%" goto broken
if not exist "%GUI%" goto broken
"%PY%" -B -c "%CHECK%" >nul 2>&1
if errorlevel 1 goto broken
echo [1/3] 复用已有 Python 环境。
"%PY%" -B -c "import win32com.client, webview, playwright, pydantic, yaml, fastapi, uvicorn, mcp, pytest, httpx; import src.app" >nul 2>&1
if errorlevel 1 goto install
echo 环境检查通过，跳过安装。
if "%DRY%"=="1" goto preview
goto shortcut

:install
if "%DRY%"=="1" goto preview
echo 正在联网安装依赖，请保持窗口打开...
"%PY%" -m pip install --upgrade pip
if errorlevel 1 goto failed
"%PY%" -m pip install -r requirements.txt
if errorlevel 1 goto failed
"%PY%" -B -c "import src.app"
if errorlevel 1 goto failed

:shortcut
echo [2/3] 正在创建桌面快捷方式...
powershell.exe -NoProfile -File "scripts\create_desktop_shortcut.ps1" >nul 2>&1
if not errorlevel 1 goto launch
echo 正在使用 Windows 快捷方式接口...
"%PY%" -B "scripts\create_shortcut.py"
if errorlevel 1 goto linkerror
:launch
echo [3/3] 正在打开 Flow Local Bridge...
start "" "%GUI%" "Flow-Local-Bridge.pyw"
if errorlevel 1 goto failed
goto ok

:preview
echo DRY-RUN OK - 未安装、未创建快捷方式、未启动软件。
:ok
popd
exit /b 0

:nopy
echo 请到 https://www.python.org/downloads/windows/ 安装 Python 3.10 或更高版本。
echo 安装时勾选 Add python.exe to PATH，安装完成后重新双击本文件。
goto fail
:missing
echo 文件不完整。请先将压缩包全部解压，再双击安装脚本。
goto fail
:broken
echo 独立环境无法使用。请确认 Python 版本，或将原压缩包解压到新目录后重试。
goto fail
:linkerror
echo 未能创建桌面快捷方式，请检查桌面写入权限和 PowerShell 设置。
goto fail
:failed
echo 安装或启动失败，请查看上方提示，检查网络和目录写入权限后重试。
:fail
if "%DRY%"=="0" pause
popd
exit /b 1
