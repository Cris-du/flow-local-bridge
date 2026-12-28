# 在当前用户桌面创建无黑框快捷方式 "Flow Local Bridge.lnk"
# 双击桌面图标即可直接打开原生桌面窗口，无需打开命令行或手动运行脚本

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonW = Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"
$EntryScript = Join-Path $ProjectRoot "Flow-Local-Bridge.pyw"
$IconFile = Join-Path $ProjectRoot "assets\app_icon.ico"

if (-not (Test-Path $PythonW)) {
    $PythonW = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
}
if (-not $PythonW -or -not (Test-Path $PythonW)) {
    throw "未找到 pythonw.exe，请先创建 .venv 或安装 Python 3.10+。"
}

$DesktopPath = [Environment]::GetFolderPath("Desktop")
$ShortcutPath = Join-Path $DesktopPath "Flow Local Bridge.lnk"

$WshShell = New-Object -ComObject WScript.Shell
$Shortcut = $WshShell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = $PythonW
$Shortcut.Arguments = "`"$EntryScript`""
$Shortcut.WorkingDirectory = $ProjectRoot
$Shortcut.Description = "Flow Local Bridge - 纯本地 Google Flow 桌面自动化控制台"
if (Test-Path $IconFile) {
    $Shortcut.IconLocation = $IconFile
}
$Shortcut.Save()

Write-Output "SHORTCUT_CREATED=$ShortcutPath"
Write-Output "TARGET=$PythonW `"$EntryScript`""
