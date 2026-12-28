# 可选：将 Flow-Local-Bridge 打包为独立 Windows 桌面可执行文件 (.exe)
# 输出产物位于 dist\FlowLocalBridge\（已被 .gitignore 屏蔽）

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectRoot

$PythonExe = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    $PythonExe = "python"
}

& $PythonExe -m pip install pyinstaller
& $PythonExe -m PyInstaller `
    --noconfirm `
    --windowed `
    --name "FlowLocalBridge" `
    --icon "assets\app_icon.ico" `
    --add-data "config;config" `
    --add-data "assets;assets" `
    --add-data "examples;examples" `
    --add-data "src\ui_web;src\ui_web" `
    "Flow-Local-Bridge.pyw"

Write-Output "打包完成：$(Join-Path $ProjectRoot 'dist\FlowLocalBridge\FlowLocalBridge.exe')"
