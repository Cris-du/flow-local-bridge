# 在当前用户桌面创建无黑框快捷方式 "Flow Local Bridge.lnk"
# 同步在当前用户开始菜单注册同一图标与 AppUserModelID

$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $Python)) {
    $Python = (Get-Command python.exe -ErrorAction Stop).Source
}
& $Python -B (Join-Path $PSScriptRoot "create_shortcut.py") --desktop ([Environment]::GetFolderPath('DesktopDirectory')) --programs ([Environment]::GetFolderPath('Programs'))
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
