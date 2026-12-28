"""独立 Chrome 实例探测、多账号 Profile 管理、健康检查与一键打开 Google Flow 网页。

安全红线：
1. 严禁读取 Chrome Cookie 数据库或任何密码文件；
2. 仅与本机回环调试地址（127.0.0.1 / localhost）通信；
3. 所有独立用户数据目录均存放在已被 .gitignore 屏蔽的 chrome_profile/ 下。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from src.config_loader import PROJECT_ROOT, validate_local_cdp_endpoint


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


def get_profile_dir(profile_name: str = "default", project_root: Optional[Path] = None) -> Path:
    """返回隔离的本地 Chrome 用户数据目录（全部位于 chrome_profile/ 下，已被 .gitignore 屏蔽）。"""
    root = project_root or PROJECT_ROOT
    base = root / "chrome_profile"
    safe = sanitize_profile_name(profile_name)
    target = base if safe == "default" else (base / "profiles" / safe)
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


def _fetch_cdp_tabs(endpoint: str, timeout_seconds: float = 1.5) -> List[Dict[str, Any]]:
    req = Request(f"{endpoint}/json/list", headers={"Accept": "application/json"})
    with urlopen(req, timeout=timeout_seconds) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return data if isinstance(data, list) else []


def check_cdp_status(
    endpoint: str,
    profile_name: str = "default",
    url_patterns: Optional[List[str]] = None,
    login_patterns: Optional[List[str]] = None,
    timeout_seconds: float = 1.5,
) -> ChromeStatus:
    """查询本地 Chrome 调试端口及 Flow / 登录标签页状态（仅限本机回环）。"""
    validated = validate_local_cdp_endpoint(endpoint)
    chrome_exe = detect_chrome_executable()
    safe_profile = sanitize_profile_name(profile_name)
    profile_dir = str(get_profile_dir(safe_profile))
    flow_pats = [p.lower() for p in (url_patterns or ["flow.google.com", "labs.google/fx/tools/flow", "labs.google/fx/zh/tools/flow"])]
    login_pats = [p.lower() for p in (login_patterns or ["accounts.google.com", "accounts.youtube.com"])]

    try:
        req = Request(f"{validated}/json/version", headers={"Accept": "application/json"})
        with urlopen(req, timeout=timeout_seconds) as resp:
            version_info = json.loads(resp.read().decode("utf-8"))

        open_tabs = 0
        flow_tab_open = False
        login_tab_open = False
        active_flow_url: Optional[str] = None

        try:
            tabs = _fetch_cdp_tabs(validated, timeout_seconds=timeout_seconds)
            for item in tabs:
                if item.get("type") != "page":
                    continue
                open_tabs += 1
                url = str(item.get("url") or "")
                low = url.lower()
                if any(pat in low for pat in flow_pats):
                    flow_tab_open = True
                    active_flow_url = url
                if any(pat in low for pat in login_pats):
                    login_tab_open = True
        except Exception:
            pass

        return ChromeStatus(
            running=True,
            endpoint=validated,
            chrome_exe=str(chrome_exe) if chrome_exe else None,
            profile_name=safe_profile,
            profile_dir=profile_dir,
            browser_version=version_info.get("Browser"),
            open_tabs=open_tabs,
            flow_tab_open=flow_tab_open,
            login_tab_open=login_tab_open,
            active_flow_url=active_flow_url,
        )
    except Exception as exc:
        return ChromeStatus(
            running=False,
            endpoint=validated,
            chrome_exe=str(chrome_exe) if chrome_exe else None,
            profile_name=safe_profile,
            profile_dir=profile_dir,
            error=str(exc),
        )


def launch_isolated_chrome(
    endpoint: str = "http://127.0.0.1:9222",
    start_url: str = "https://labs.google/fx/tools/flow",
    profile_name: str = "default",
    wait_ready_seconds: float = 8.0,
) -> ChromeStatus:
    """一键启动独立 Profile + 调试端口的 Chrome 并自动打开 Google Flow 网页。"""
    validated = validate_local_cdp_endpoint(endpoint)
    safe_profile = sanitize_profile_name(profile_name)
    current = check_cdp_status(validated, profile_name=safe_profile)
    if current.running:
        return current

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

    subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creation_flags,
        close_fds=True,
    )

    deadline = time.monotonic() + max(1.0, wait_ready_seconds)
    while time.monotonic() < deadline:
        status = check_cdp_status(validated, profile_name=safe_profile, timeout_seconds=1.0)
        if status.running:
            return status
        time.sleep(0.35)

    return check_cdp_status(validated, profile_name=safe_profile, timeout_seconds=1.0)


def extract_visible_account_from_page(page: Any) -> Dict[str, Optional[str]]:
    """仅从 Flow 页面右上角公开可见的 Google 头像元素读取账号展示文本（零 Cookie 接触、绝不落盘）。"""
    js = """
    () => {
      const candidates = document.querySelectorAll(
        'a[aria-label*="Google" i], button[aria-label*="Google" i], a[aria-label*="@"], button[aria-label*="@"], img[alt*="@"], [data-email]'
      );
      for (const el of candidates) {
        const raw = (
          el.getAttribute('aria-label') ||
          el.getAttribute('data-email') ||
          el.getAttribute('alt') ||
          el.getAttribute('title') ||
          ''
        ).trim();
        if (!raw) continue;
        const emailMatch = raw.match(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}/);
        if (emailMatch) {
          const email = emailMatch[0];
          const cleanedName = raw
            .replace(/Google\\s*(Account|账号|帳戶|帳號)[:：]?/i, '')
            .replace(email, '')
            .replace(/[()\\n\\r]+/g, ' ')
            .trim();
          return { display_name: cleanedName || email.split('@')[0], email };
        }
      }
      return { display_name: null, email: null };
    }
    """
    try:
        res = page.evaluate(js)
        if isinstance(res, dict):
            return {
                "display_name": res.get("display_name"),
                "email": res.get("email"),
            }
    except Exception:
        pass
    return {"display_name": None, "email": None}
