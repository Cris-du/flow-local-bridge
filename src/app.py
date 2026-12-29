"""Flow-Local-Bridge Apple 风格原生 Windows 桌面客户端主入口。

架构：
- 使用 pywebview 调用 Windows 系统原生 Edge WebView2 渲染高质感 Apple 风格界面；
- 内嵌仅绑定 127.0.0.1 的本地 FastAPI 后端（零外网资源、零 CDN、零遥测）；
- 通过 JS Bridge 提供真正的 Windows 原生文件/文件夹选择对话框。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, List, Optional

import webview

from src.config_loader import PROJECT_ROOT
from src.desktop_backend import DesktopLocalServer, DesktopStateManager


class NativeDesktopBridge:
    """暴露给前端 window.pywebview.api 的系统原生对话框桥接。"""

    def __init__(self) -> None:
        self._window: Optional[Any] = None

    def bind_window(self, window: Any) -> None:
        self._window = window

    @staticmethod
    def _dialog_type(kind: str) -> Any:
        fd = getattr(webview, "FileDialog", None)
        if fd is not None:
            return getattr(fd, kind)
        fallback = {
            "OPEN": getattr(webview, "OPEN_DIALOG", 10),
            "FOLDER": getattr(webview, "FOLDER_DIALOG", 20),
            "SAVE": getattr(webview, "SAVE_DIALOG", 30),
        }
        return fallback[kind]

    def pick_images(self) -> List[str]:
        """打开原生多选文件框选择参考图或首尾帧图片。"""
        if self._window is None:
            return []
        result = self._window.create_file_dialog(
            self._dialog_type("OPEN"),
            allow_multiple=True,
            file_types=("图片文件 (*.png;*.jpg;*.jpeg;*.webp)", "所有文件 (*.*)"),
        )
        return list(result) if result else []

    def pick_directory(self) -> Optional[str]:
        """打开原生目录选择框选择视频输出目录。"""
        if self._window is None:
            return None
        result = self._window.create_file_dialog(
            self._dialog_type("FOLDER"),
            directory=str(PROJECT_ROOT / "outputs"),
        )
        if isinstance(result, (list, tuple)) and result:
            return str(result[0])
        return str(result) if result else None

    def pick_json_open(self) -> Optional[str]:
        """选择要导入的批量任务 JSON 文件。"""
        if self._window is None:
            return None
        result = self._window.create_file_dialog(
            self._dialog_type("OPEN"),
            directory=str(PROJECT_ROOT / "examples"),
            allow_multiple=False,
            file_types=("JSON 队列文件 (*.json)", "所有文件 (*.*)"),
        )
        if isinstance(result, (list, tuple)) and result:
            return str(result[0])
        return str(result) if result else None

    def pick_json_save(self, default_name: str = "tasks.json") -> Optional[str]:
        """选择批量任务 JSON 的导出保存位置。"""
        if self._window is None:
            return None
        result = self._window.create_file_dialog(
            self._dialog_type("SAVE"),
            directory=str(PROJECT_ROOT / "examples"),
            save_filename=default_name,
            file_types=("JSON 队列文件 (*.json)",),
        )
        if isinstance(result, (list, tuple)) and result:
            return str(result[0])
        return str(result) if result else None


APP_ID = "FlowLocalBridge.DesktopApp.1"
APP_NAME = "Flow Local Bridge"
ICON_PATH = PROJECT_ROOT / "assets" / "app_icon.ico"


def _set_window_properties(hwnd: int) -> None:
    from pythoncom import VT_LPWSTR
    from win32com.propsys import propsys, pscon

    pythonw = PROJECT_ROOT / ".venv" / "Scripts" / "pythonw.exe"
    entry = PROJECT_ROOT / "Flow-Local-Bridge.pyw"
    properties = (
        (pscon.PKEY_AppUserModel_RelaunchCommand, f'"{pythonw}" "{entry}"'),
        (pscon.PKEY_AppUserModel_RelaunchDisplayNameResource, APP_NAME),
        (pscon.PKEY_AppUserModel_RelaunchIconResource, f"{ICON_PATH},0"),
        (pscon.PKEY_AppUserModel_ID, APP_ID),
    )
    store = propsys.SHGetPropertyStoreForWindow(hwnd, propsys.IID_IPropertyStore)
    for key, value in properties:
        store.SetValue(key, propsys.PROPVARIANTType(value, VT_LPWSTR))
    store.Commit()
    if any(store.GetValue(key).GetValue() != value for key, value in properties):
        raise RuntimeError("窗口任务栏属性绑定校验失败。")


def _bind_window_icons(window: Any) -> None:
    """在 WinForms 的同步 before_show 回调中完成窗口注册。"""
    from System import Action
    from System.Drawing import Icon

    form = window.native
    if form is None or form.IsDisposed:
        return

    def apply() -> None:
        import ctypes
        import win32api
        import win32con as c
        import win32gui

        if form.IsDisposed or getattr(window, "_desktop_icons", None):
            return
        hwnd = form.Handle.ToInt64()
        _set_window_properties(hwnd)
        form.Icon = Icon(str(ICON_PATH))
        user = ctypes.WinDLL("user32", use_last_error=True)
        set_class = user.SetClassLongPtrW if sys.maxsize > 2**32 else user.SetClassLongW
        set_class.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)
        set_class.restype = ctypes.c_void_p
        get_class = user.GetClassLongPtrW if sys.maxsize > 2**32 else user.GetClassLongW
        get_class.argtypes = (ctypes.c_void_p, ctypes.c_int)
        get_class.restype = ctypes.c_void_p
        handles = []
        for kind, index, metric in ((c.ICON_BIG, c.GCL_HICON, c.SM_CXICON),
                                    (c.ICON_SMALL, c.GCL_HICONSM, c.SM_CXSMICON)):
            size = win32api.GetSystemMetrics(metric)
            handle = win32gui.LoadImage(0, str(ICON_PATH), c.IMAGE_ICON,
                                        size, size, c.LR_LOADFROMFILE)
            handles.append(handle)
            win32gui.SendMessage(hwnd, c.WM_SETICON, kind, handle)
            set_class(hwnd, index, handle)
            if get_class(hwnd, index) != handle:
                raise RuntimeError("Window class icon did not update")
        # The window class can outlive the form. Keep HICONs until process exit.
        window._desktop_icons = (form.Icon, *handles)

    if form.InvokeRequired:
        form.Invoke(Action(apply))
    else:
        apply()


def launch_desktop_app(config_path: Optional[str] = None) -> int:
    """启动内嵌本地后端并打开原生 Apple 风格 Edge WebView2 桌面窗口。"""
    if sys.platform == "win32":
        from win32com.shell import shell
        shell.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    manager = DesktopStateManager(config_path=config_path)
    server = DesktopLocalServer(manager)
    base_url = server.start()

    bridge = NativeDesktopBridge()
    window = webview.create_window(
        title=APP_NAME,
        hidden=sys.platform == "win32",
        url=base_url,
        js_api=bridge,
        width=1280,
        height=840,
        min_size=(1020, 680),
        resizable=True,
        background_color="#F5F5F7",
        text_select=True,
    )
    bridge.bind_window(window)

    icon_arg = str(ICON_PATH) if ICON_PATH.exists() else None
    on_start = None
    if sys.platform == "win32":
        # WinForms 对 hidden 窗口也会先透明 Show/Hide 一次。before_show 同步
        # 发生在此之前，shown 只用于等待 pywebview 允许调用 show()。
        window.events.before_show += _bind_window_icons

        def on_start() -> None:
            window.events.shown.wait()
            if not getattr(window, "_desktop_icons", None):
                manager.logger.error("窗口首次显示前未完成任务栏图标绑定。")
            window.show()

    try:
        webview.start(func=on_start, gui="edgechromium", icon=icon_arg, private_mode=False)
    finally:
        server.stop()

    return 0


if __name__ == "__main__":
    raise SystemExit(launch_desktop_app())
