"""独立 Chrome 实例探测、多账号 Profile 管理、健康检查与一键打开 Google Flow 网页。

安全红线：
1. 严禁读取 Chrome Cookie 数据库或任何密码文件；
2. 仅与本机回环调试地址（127.0.0.1 / localhost）通信；
3. 所有独立用户数据目录均存放在已被 .gitignore 屏蔽的 chrome_profile/ 下。
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import struct
import subprocess
import threading
import time
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from src.config_loader import DEFAULT_FLOW_URL, PROJECT_ROOT, validate_local_cdp_endpoint


FLOW_PATTERNS = ["flow.google.com", "labs.google/fx/tools/flow", "labs.google/fx/zh/tools/flow"]
LOGIN_PATTERNS = ["accounts.google.com", "accounts.youtube.com"]
logger = logging.getLogger("flow_local_bridge.chrome")


class BrowserConnectionError(RuntimeError):
    """无法连接本地独立 Chrome。"""


class LoginRequiredError(RuntimeError):
    """需要用户在独立 Chrome 中确认账号后才能继续。"""


class ProfileOwnershipError(BrowserConnectionError, LoginRequiredError):
    """两个队列均须暂停，不能自动重试到其他账号。"""

    def __init__(self) -> None:
        super().__init__("无法确认独立 Chrome 属于当前配置。请先关闭当前运行的其他账号独立 Chrome 窗口，再使用当前配置启动。")


@dataclass
class ChromeStatus:
    """本地独立 Chrome CDP 实时状态快照。"""

    running: bool
    endpoint: str
    chrome_exe: Optional[str]
    profile_name: str
    profile_dir: str
    browser_version: Optional[str] = None
    open_tabs: int = 0
    flow_tab_open: bool = False
    login_tab_open: bool = False
    active_flow_url: Optional[str] = None
    error: Optional[str] = None
    target_id: Optional[str] = None


def sanitize_profile_name(name: str) -> str:
    """规整账号配置名，防止路径穿越。"""
    cleaned = re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]+", "_", (name or "").strip()).strip("_")
    if not cleaned:
        return "default"
    return cleaned[:40]


def detect_chrome_executable() -> Optional[Path]:
    """自动探测 Windows 本机安装的 Google Chrome 可执行文件路径。"""
    candidates = [
        Path(os.environ[key]) / "Google" / "Chrome" / "Application" / "chrome.exe"
        for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
        if os.environ.get(key)
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def get_profile_dir(profile_name: str = "default", project_root: Optional[Path] = None,
                    *, create: bool = True) -> Path:
    """返回隔离的本地 Chrome 用户数据目录（全部位于 chrome_profile/ 下，已被 .gitignore 屏蔽）。"""
    root = project_root or PROJECT_ROOT
    base = root / "chrome_profile"
    safe = sanitize_profile_name(profile_name)
    target = base if safe == "default" else (base / "profiles" / safe)
    if target.resolve() != root.resolve() / target.relative_to(root):
        raise ValueError("独立浏览器目录不能重定向到其他位置。")
    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def list_profiles(project_root: Optional[Path] = None) -> List[str]:
    """列出所有本地已创建的独立账号配置名。"""
    root = project_root or PROJECT_ROOT
    profiles = ["default"]
    extra_root = root / "chrome_profile" / "profiles"
    if extra_root.exists():
        for child in sorted(extra_root.iterdir()):
            if child.is_dir() and child.name not in profiles:
                profiles.append(child.name)
    return profiles


def extract_cdp_port(endpoint: str) -> int:
    """校验本地 CDP endpoint 并解析调试端口号。"""
    validated = validate_local_cdp_endpoint(endpoint)
    parsed = urlparse(validated)
    return parsed.port or 9222


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _cdp_request(endpoint: str, path: str, timeout: float, method: str = "GET") -> bytes:
    """所有 CDP HTTP 操作只允许直连回环地址，不跟随重定向。"""
    base = validate_local_cdp_endpoint(endpoint)
    request = Request(f"{base}/json/{path}", method=method, headers={"Accept": "application/json"})
    with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=timeout) as response:
        return response.read()


def _fetch_cdp_tabs(endpoint: str, timeout_seconds: float = 1.5) -> List[Dict[str, Any]]:
    data = json.loads(_cdp_request(endpoint, "list", timeout_seconds))
    if not isinstance(data, list):
        raise ValueError("独立 Chrome 返回的标签页列表无效。")
    return data


def matches_url(url: str, patterns: List[str]) -> bool:
    """仅检查主机名与路径，忽略登录跳转参数中的 Flow 链接。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    for pattern in patterns:
        rule = urlparse(pattern.lower() if "://" in pattern else "//" + pattern.lower())
        prefix = rule.path.rstrip("/")
        path = parsed.path.lower()
        if parsed.hostname == rule.hostname and (not prefix or path == prefix or path.startswith(prefix + "/")):
            return True
    return False


def idle_chrome_status(endpoint: str, profile_name: str) -> ChromeStatus:
    exe = detect_chrome_executable()
    return ChromeStatus(
        running=False, endpoint=validate_local_cdp_endpoint(endpoint),
        chrome_exe=str(exe) if exe else None, profile_name=sanitize_profile_name(profile_name),
        profile_dir=str(get_profile_dir(profile_name, create=False)),
    )


def _listener_pid(endpoint: str) -> Optional[int]:
    """查询指定回环端口的监听者。只有成功查表且没有监听时才返回 None。"""
    if os.name != "nt":
        raise ProfileOwnershipError()
    import ctypes
    from ctypes import wintypes

    parsed = urlparse(validate_local_cdp_endpoint(endpoint))
    host, port = parsed.hostname, parsed.port
    if not port:
        raise ProfileOwnershipError()
    owners = set()
    try:
        query = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
        query.argtypes = (ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                          wintypes.ULONG, ctypes.c_int, wintypes.ULONG)
        query.restype = wintypes.DWORD
        # MIB_TCPROW_OWNER_PID / MIB_TCP6ROW_OWNER_PID。仅请求 LISTENER 表。
        for family, loopback, row in (
            (socket.AF_INET, "127.0.0.1", struct.Struct("=4x4sH10xI")),
            (socket.AF_INET6, "::1", struct.Struct("=16s4xH30xI")),
        ):
            if host not in ("localhost", loopback):
                continue
            size = wintypes.DWORD()
            table = None
            for _ in range(4):
                result = query(table, ctypes.byref(size), False, family, 3, 0)
                if result == 0:
                    break
                if result != 122:  # ERROR_INSUFFICIENT_BUFFER
                    raise ProfileOwnershipError()
                table = ctypes.create_string_buffer(size.value)
            else:
                raise ProfileOwnershipError()
            count, = struct.unpack_from("=I", table)
            address = socket.inet_pton(family, loopback)
            for index in range(count):
                local, net_port, pid = row.unpack_from(table, 4 + index * row.size)
                if socket.ntohs(net_port) != port:
                    continue
                if local == bytes(len(address)):  # 通配监听无法确认仅限回环
                    raise ProfileOwnershipError()
                if local == address:
                    owners.add(pid)
    except ProfileOwnershipError:
        raise
    except Exception as exc:
        raise ProfileOwnershipError() from exc
    if 0 in owners or len(owners) > 1:
        raise ProfileOwnershipError()
    return next(iter(owners), None)


def require_same_listener(endpoint: str, pid: int) -> None:
    """耗时操作之前和之后分别核对已验证的监听进程。"""
    if not pid or _listener_pid(endpoint) != pid:
        raise ProfileOwnershipError()


def check_cdp_status(
    endpoint: str,
    profile_name: str = "default",
    url_patterns: Optional[List[str]] = None,
    login_patterns: Optional[List[str]] = None,
    timeout_seconds: float = 1.5,
    *,
    version_only: bool = False,
) -> ChromeStatus:
    """先判断端口是否就绪。标签页还在初始化时不能重复拉起 Chrome。"""
    status = idle_chrome_status(endpoint, profile_name)
    if _listener_pid(status.endpoint) is None:
        return status
    owner = require_profile_chrome(status)
    try:
        version = json.loads(_cdp_request(endpoint, "version", timeout_seconds))
        status.browser_version = version["Browser"]
        status.running = True
        require_same_listener(status.endpoint, owner)
        if version_only:
            return status
        for tab in _fetch_cdp_tabs(endpoint, timeout_seconds):
            if tab.get("type") != "page":
                continue
            status.open_tabs += 1
            url = tab.get("url") or ""
            login = matches_url(url, login_patterns or LOGIN_PATTERNS)
            flow = matches_url(url, url_patterns or FLOW_PATTERNS)
            if login:
                if not status.login_tab_open:
                    status.target_id = tab.get("id")
                status.login_tab_open = True
            if flow:
                status.flow_tab_open = True
                # 仅保留站点，绝不向 UI 回传跳转参数或项目标识。
                status.active_flow_url = f"{urlparse(url).scheme}://{urlparse(url).hostname}/"
                if not status.login_tab_open and not status.target_id:
                    status.target_id = tab.get("id")
        require_same_listener(status.endpoint, owner)
    except (OSError, HTTPException, ValueError, KeyError, TypeError, AttributeError) as exc:
        status.error = ("读取独立 Chrome 标签页失败" if status.running else "独立 Chrome 调试端口未就绪")
        logger.debug("%s (%s)", status.error, type(exc).__name__)
    return status


def profile_chrome_pid(status: ChromeStatus) -> Optional[int]:
    """限定到实际监听进程。WMI 只返回 PID，不取回或记录进程命令行。"""
    pid = _listener_pid(status.endpoint)
    expected = get_profile_dir(status.profile_name, create=False)
    if pid is None or Path(status.profile_dir) != expected:
        return None
    if (_matches_profile_process(pid, expected, extract_cdp_port(status.endpoint))
            and _listener_pid(status.endpoint) == pid):
        return pid
    return None


def _matches_profile_process(pid: int, expected: Path, port: int) -> bool:
    """核对进程名和完整参数边界，禁止目录前缀或多个配置目录参数匹配。"""
    import pythoncom
    from win32com.client import GetObject

    directory = str(expected).replace("\\", "\\\\").replace("'", "\\'")
    directory = directory.replace("[", "[[]").replace("_", "[_]").replace("%", "[%]")
    arguments = [f'"--user-data-dir={directory}"', f'--user-data-dir="{directory}"']
    if not any(c.isspace() for c in directory):
        arguments.append(f"--user-data-dir={directory}")
    directory_match = " OR ".join(
        f"CommandLine LIKE '% {arg} %' OR CommandLine LIKE '% {arg}'" for arg in arguments
    )
    query = (
        f"SELECT ProcessId FROM Win32_Process WHERE ProcessId={pid} AND Name='chrome.exe' "
        f"AND (CommandLine LIKE '% --remote-debugging-port={port} %' "
        f"OR CommandLine LIKE '% --remote-debugging-port={port}') "
        f"AND ({directory_match}) AND NOT (CommandLine LIKE '%--user-data-dir=%--user-data-dir=%')"
    )
    pythoncom.CoInitialize()
    try:
        result = GetObject("winmgmts:").ExecQuery(query)
        return any(int(proc.ProcessId) == pid for proc in result)
    finally:
        pythoncom.CoUninitialize()


def require_profile_chrome(status: ChromeStatus) -> int:
    try:
        pid = profile_chrome_pid(status)
    except Exception as exc:
        raise ProfileOwnershipError() from exc
    if not isinstance(pid, int) or pid <= 0:
        raise ProfileOwnershipError()
    return pid


def foreground_chrome(pid: Optional[int]) -> bool:
    """只还原并前置目标进程的 Chrome 窗口，遵守 Windows 前台切换限制。"""
    if os.name != "nt" or not pid:
        return False
    import win32con
    import win32gui
    import win32process

    windows = []

    def collect(hwnd, _):
        if (win32process.GetWindowThreadProcessId(hwnd)[1] == pid
                and win32gui.IsWindowVisible(hwnd)
                and win32gui.GetClassName(hwnd) == "Chrome_WidgetWin_1"):
            windows.append(hwnd)

    try:
        win32gui.EnumWindows(collect, None)
        if windows:
            hwnd = windows[0]
            if win32gui.GetForegroundWindow() == hwnd:
                return True
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(hwnd)
            return win32gui.GetForegroundWindow() == hwnd
    except win32gui.error:
        logger.debug("Windows 暂未允许独立 Chrome 前置。")
    return False


def _foreground_on_start(process: subprocess.Popen) -> None:
    """调试端口可能先于窗口就绪。仅在本应用仍处于前台时短暂重试。"""
    import win32gui
    import win32process

    deadline = time.monotonic() + 2.5
    while process.poll() is None and time.monotonic() < deadline:
        try:
            hwnd = win32gui.GetForegroundWindow()
            if not hwnd or win32process.GetWindowThreadProcessId(hwnd)[1] != os.getpid():
                return
        except win32gui.error:
            return
        if foreground_chrome(process.pid):
            return
        time.sleep(0.1)


def activate_or_open_flow(status: ChromeStatus, start_url: str) -> bool:
    """优先激活登录页，避免旧 Flow 标签遮盖登录提示。"""
    pid = require_profile_chrome(status)
    if status.error:
        raise RuntimeError(status.error + "，请稍后重试。")
    try:
        if status.target_id:
            _cdp_request(status.endpoint, "activate/" + quote(status.target_id, safe=""), 2.0)
        else:
            _cdp_request(status.endpoint, "new?" + quote(start_url, safe=""), 2.0, "PUT")
    except (OSError, HTTPException) as exc:
        raise RuntimeError("无法激活或打开 Flow 标签页，请检查独立 Chrome 后重试。") from exc
    return foreground_chrome(pid)


def launch_isolated_chrome(
    endpoint: str = "http://127.0.0.1:9222",
    start_url: str = DEFAULT_FLOW_URL,
    profile_name: str = "default",
    wait_ready_seconds: float = 12.0,
) -> ChromeStatus:
    """一键启动独立 Profile + 调试端口的 Chrome 并自动打开 Google Flow 网页。"""
    validated = validate_local_cdp_endpoint(endpoint)
    safe_profile = sanitize_profile_name(profile_name)
    current = check_cdp_status(validated, profile_name=safe_profile, timeout_seconds=0.25)
    if current.running:
        activate_or_open_flow(current, start_url)
        return current
    if _listener_pid(validated) is not None:
        require_profile_chrome(current)
        raise BrowserConnectionError("独立 Chrome 调试端口尚未就绪，请稍后重试。")

    chrome_exe = detect_chrome_executable()
    if chrome_exe is None:
        raise FileNotFoundError(
            "未在标准目录检测到 Google Chrome（Program Files / Program Files (x86) / LOCALAPPDATA）。"
        )

    port = extract_cdp_port(validated)
    profile_dir = get_profile_dir(safe_profile)

    cmd = [
        str(chrome_exe),
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        start_url,
    ]

    creation_flags = 0
    if os.name == "nt":
        creation_flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP

    process = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creation_flags,
        close_fds=True,
    )

    status = current
    deadline = time.monotonic() + max(1.0, wait_ready_seconds)
    while time.monotonic() < deadline:
        status = check_cdp_status(validated, profile_name=safe_profile, timeout_seconds=0.3,
                                  version_only=True)
        if status.running:
            if require_profile_chrome(status) != process.pid:
                raise ProfileOwnershipError()
            if os.name == "nt":
                threading.Thread(target=_foreground_on_start, args=(process,),
                                 name="flow-chrome-window", daemon=True).start()
            return status
        time.sleep(0.12)

    return status


def extract_visible_account_from_page(page: Any) -> Dict[str, Any]:
    """仅接受可见的 Google 账号控件，邮箱和页面原文均不离开页面。"""
    return page.evaluate(r"""
    () => {
      for (const el of document.querySelectorAll('a[aria-label], button[aria-label], [role=button][aria-label]')) {
        const rect = el.getBoundingClientRect();
        if (!rect.width || !rect.height || rect.right < 0 || rect.bottom < 0 ||
            rect.left >= innerWidth || rect.top >= innerHeight ||
            el.closest('[hidden], [aria-hidden=true]') ||
            !el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})) continue;
        const label = el.getAttribute('aria-label').trim();
        const match = label.match(/^Google\s*(?:Account|[账帐帳][户戶号號])\s*[:：]\s*(.+)$/is);
        if (!match) continue;
        const name = match[1].split(/[\n\r(（]/)[0].trim();
        return {logged_in: true, display_name: name && !name.includes('@') ? name : null};
      }
      return {logged_in: false, display_name: null};
    }
    """)
