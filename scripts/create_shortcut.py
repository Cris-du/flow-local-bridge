"""Register matching shortcuts on the current user's desktop and Start Menu."""
import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

from pythoncom import VT_LPWSTR
from win32com.client import Dispatch
from win32com.propsys import propsys, pscon
from win32com.shell import shell as shell_api, shellcon


APP_ID = "FlowLocalBridge.DesktopApp.1"


def _copy_to_programs(source: Path, destination: Path) -> None:
    # Microsoft Store Python redirects writes under %APPDATA% into its own
    # LocalCache. Copy the finished shortcut with the system PowerShell there.
    if "windowsapps" in sys.base_prefix.lower() and destination.is_relative_to(Path(os.environ["APPDATA"])):
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command",
             "$ErrorActionPreference='Stop'\n"
             "Copy-Item -LiteralPath $env:FLOW_LINK_SOURCE -Destination $env:FLOW_LINK_TARGET -Force\n"
             "if ((Get-FileHash -LiteralPath $env:FLOW_LINK_SOURCE).Hash -ne "
             "(Get-FileHash -LiteralPath $env:FLOW_LINK_TARGET).Hash) {throw 'Shortcut copy failed'}"],
            env={**os.environ, "FLOW_LINK_SOURCE": str(source), "FLOW_LINK_TARGET": str(destination)},
            creationflags=subprocess.CREATE_NO_WINDOW, check=True,
        )
    else:
        destination.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(source, destination)


def create_shortcut(desktop=None, programs=None):
    root = Path(__file__).resolve().parent.parent
    shell = Dispatch("WScript.Shell")
    path = Path(desktop or shell.SpecialFolders("Desktop")) / "Flow Local Bridge.lnk"
    menu = Path(programs or shell.SpecialFolders("Programs")) / path.name
    path.parent.mkdir(exist_ok=True, parents=True)
    link = shell.CreateShortcut(str(path))
    link.TargetPath = str(root / ".venv" / "Scripts" / "pythonw.exe")
    link.Arguments = f'"{root / "Flow-Local-Bridge.pyw"}"'
    link.WorkingDirectory = str(root)
    link.IconLocation = f"{root / 'assets' / 'app_icon.ico'},0"
    link.Save()
    store = propsys.SHGetPropertyStoreFromParsingName(
        str(path), None, 2, propsys.IID_IPropertyStore
    )
    store.SetValue(pscon.PKEY_AppUserModel_ID, propsys.PROPVARIANTType(APP_ID, VT_LPWSTR))
    store.Commit()
    del store
    _copy_to_programs(path, menu)
    for item in (path, menu):
        shell_api.SHChangeNotify(shellcon.SHCNE_UPDATEITEM, shellcon.SHCNF_PATHW, str(item), None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--desktop")
    parser.add_argument("--programs")
    create_shortcut(**vars(parser.parse_args()))
