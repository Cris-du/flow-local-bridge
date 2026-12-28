"""Create the same Windows shortcut if the PowerShell helper is unavailable."""
from pathlib import Path

from win32com.client import Dispatch


def create_shortcut(desktop=None):
    root = Path(__file__).resolve().parent.parent
    shell = Dispatch("WScript.Shell")
    folder = Path(desktop or shell.SpecialFolders("Desktop"))
    link = shell.CreateShortcut(str(folder / "Flow Local Bridge.lnk"))
    link.TargetPath = str(root / ".venv" / "Scripts" / "pythonw.exe")
    link.Arguments = f'"{root / "Flow-Local-Bridge.pyw"}"'
    link.WorkingDirectory = str(root)
    link.IconLocation = str(root / "assets" / "app_icon.ico")
    link.Save()


if __name__ == "__main__":
    create_shortcut()
