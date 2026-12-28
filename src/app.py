"""Flow-Local-Bridge Apple 风格原生 Windows 桌面客户端主入口。

架构：
- 使用 pywebview 调用 Windows 系统原生 Edge WebView2 渲染高质感 Apple 风格界面；
- 内嵌仅绑定 127.0.0.1 的本地 FastAPI 后端（零外网资源、零 CDN、零遥测）；
- 通过 JS Bridge 提供真正的 Windows 原生文件/文件夹选择对话框。
"""

from __future__ import annotations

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


def launch_desktop_app(config_path: Optional[str] = None) -> int:
    """启动内嵌本地后端并打开原生 Apple 风格 Edge WebView2 桌面窗口。"""
    manager = DesktopStateManager(config_path=config_path)
    server = DesktopLocalServer(manager)
    base_url = server.start()

    bridge = NativeDesktopBridge()
    window = webview.create_window(
        title="Flow Local Bridge",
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

    icon_path = PROJECT_ROOT / "assets" / "app_icon.ico"
    icon_arg = str(icon_path) if icon_path.exists() else None

    try:
        webview.start(gui="edgechromium", icon=icon_arg, private_mode=False)
    finally:
        server.stop()

    return 0


if __name__ == "__main__":
    raise SystemExit(launch_desktop_app())
