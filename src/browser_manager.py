"""本地 Chrome CDP 接管与拟人化交互管理模块。

严格遵守纯本地安全原则：
1. 仅允许连接 127.0.0.1 / localhost 调试端口；
2. 零凭证接触：不读取、不存储、不导出任何账号密码与 Cookie；
3. 所有页面交互均使用 Playwright 原生定位器与 CDP 底层事件（isTrusted=true）；
4. 支持桌面 GUI 回调式登录人工介入，彻底解除对命令行 input() 的强耦合。
"""

from __future__ import annotations

import inspect
import logging
import os
import random
import re
import sys
import time
import traceback
from typing import Any, Callable, Dict, List, Optional, Tuple

from playwright.sync_api import Browser, BrowserContext, Locator, Page, Playwright, sync_playwright
from pydantic import Field

from src.chrome_launcher import (
    FLOW_PATTERNS, LOGIN_PATTERNS, BrowserConnectionError, LoginRequiredError,
    ProfileOwnershipError, idle_chrome_status, matches_url, require_profile_chrome, require_same_listener,
)
from src.config_loader import (
    AppSettings,
    DEFAULT_FLOW_URL,
    normalize_selector_list,
    validate_local_cdp_endpoint,
)


def _bypass_loopback_proxy() -> None:
    """让随后启动的 Playwright 驱动继承回环例外，保留已有的代理配置。"""
    rules = [rule.strip() for key in ("NO_PROXY", "no_proxy")
             for rule in os.environ.get(key, "").split(",") if rule.strip()]
    value = "*" if "*" in rules else ",".join(dict.fromkeys([*rules, "127.0.0.1", "localhost", "::1"]))
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = value


def _connection_trace(exc: Exception) -> str:
    """保留调用链和异常类型，不记录浏览器调试地址、代理详情或请求头。"""
    trace = "".join(traceback.format_exception(exc))
    trace = re.sub(r"(?i)(?:https?|wss?)://\S+|\b(?:\d{1,3}\.){3}\d{1,3}\b", "[地址]", trace)
    return re.sub(r"(?im)^.*(?:authorization|cookie|token|password|proxy|@).*$", "[已隐藏]", trace)


class ProfileSettings(AppSettings):
    """内嵌 API 的运行时配置。账号选择不进入配置文件或响应。"""

    active_profile: str = Field(exclude=True)


class BrowserManager:
    """管理与本地独立 Chrome 实例的 Playwright CDP 会话。"""

    def __init__(
        self,
        settings: AppSettings,
        selectors: Dict[str, Any],
        logger: Optional[logging.Logger] = None,
        login_wait_callback: Optional[Callable[[str], bool]] = None,
        *,
        observe_only: bool = False,
        profile_name: str = "default",
    ) -> None:
        self.settings = settings
        self.selectors = selectors
        self.logger = logger or logging.getLogger("flow_local_bridge.browser")
        self.login_wait_callback = login_wait_callback
        self._observe_only = observe_only
        self._profile_name = profile_name
        self._owner_pid: Optional[int] = None
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None

    def update_runtime_config(self, settings: AppSettings, selectors: Dict[str, Any]) -> None:
        """热更新配置与选择器，供桌面端修改设置或校准后即时生效。"""
        self.settings = settings
        self.selectors = selectors

    @property
    def page(self) -> Page:
        """返回当前已绑定的 Flow 页面实例。"""
        if self._page is not None:
            self.connect()
            if (self._page is not None and not self._page.is_closed()
                    and (self._page.url == DEFAULT_FLOW_URL or self.is_login_page(self._page))):
                return self._page
        return self.ensure_flow_page()

    def _current_profile(self) -> str:
        if isinstance(self.settings, ProfileSettings):
            return self.settings.active_profile
        return self._profile_name

    def __enter__(self) -> "BrowserManager":
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.disconnect()

    def connect(self) -> Browser:
        """在首次连接、连接完成和复用连接时都确认当前端口所属的账号配置。"""
        endpoint = validate_local_cdp_endpoint(self.settings.cdp.endpoint)
        try:
            profile = self._current_profile()
            status = idle_chrome_status(endpoint, profile)
            if status.profile_name != profile:
                raise ProfileOwnershipError()
            owner = require_profile_chrome(status)
            if self._browser is not None and self._browser.is_connected():
                if owner != self._owner_pid or profile != self._current_profile():
                    raise ProfileOwnershipError()
                return self._browser
            if self._playwright is not None:
                self.disconnect()
            self.logger.info("正在通过 CDP 连接本地 Chrome")
            _bypass_loopback_proxy()
            self._playwright = sync_playwright().start()
            connect = self._playwright.chromium.connect_over_cdp
            options = {}
            timeout = self.settings.cdp.connect_timeout_ms
            if self._observe_only:
                timeout = min(timeout, 3000)
                if "no_defaults" in inspect.signature(connect).parameters:
                    options["no_defaults"] = True
            # Playwright 驱动启动期间，用户可能关窗、切换账号或重新打开浏览器。
            require_same_listener(endpoint, owner)
            if profile != self._current_profile():
                raise ProfileOwnershipError()
            self._browser = connect(endpoint, timeout=timeout, **options)
            if require_profile_chrome(status) != owner or profile != self._current_profile():
                raise ProfileOwnershipError()
            self._owner_pid = owner
            if self._browser.contexts:
                self._context = self._browser.contexts[0]
            elif not self._observe_only:
                self._context = self._browser.new_context(accept_downloads=True)
        except BrowserConnectionError as exc:
            self.disconnect()
            # MCP 2 仅向调用方透传预期的工具错误。只标记固定的归属提示，
            # 不向客户端暴露底层异常，也不让桌面启动依赖可选的 MCP SDK。
            if isinstance(exc, ProfileOwnershipError) and "mcp.server.mcpserver.exceptions" in sys.modules:
                from mcp.server.mcpserver.exceptions import ToolError

                class ProfileToolError(ProfileOwnershipError, ToolError):
                    pass

                raise ProfileToolError() from exc
            raise
        except Exception as exc:
            self.logger.error("连接独立 Chrome 失败\n%s", _connection_trace(exc))
            self.disconnect()
            raise BrowserConnectionError(
                "无法连接独立 Chrome，请在桌面工具中重新打开 Flow 网页。"
            ) from exc

        if self._context is not None:
            self.logger.info("已成功接管本地 Chrome，当前标签页数量: %d", len(self._context.pages))
        return self._browser

    def disconnect(self) -> None:
        """仅断开 Playwright 客户端连接，不关闭用户手动启动的 Chrome 窗口。"""
        self._owner_pid = None
        self._page = None
        self._context = None
        self._browser = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception as exc:
                self.logger.warning("断开浏览器连接失败\n%s", _connection_trace(exc))
            self._playwright = None

    def find_flow_page(self) -> Optional[Page]:
        """后台观测只读现有 Flow 页面，不抢焦点、不新建标签页。"""
        if self._context is None:
            return None
        patterns = normalize_selector_list(self.selectors.get("url_patterns")) or FLOW_PATTERNS
        return next((page for page in self._context.pages
                     if not page.is_closed() and matches_url(page.url, patterns)), None)

    def ensure_flow_page(self, *, for_inspection: bool = False) -> Page:
        """本地生成只用规范首页。仅只读检测可匹配现有项目页，登录页始终优先。"""
        context = self.connect().contexts[0]

        for existing in context.pages:
            if not existing.is_closed() and self.is_login_page(existing):
                self._page = existing
                self.bring_to_front(self._page)
                self.logger.warning("发现当前标签页停留在 Google 登录页")
                return self._page

        existing = self.find_flow_page() if for_inspection else next(
            (p for p in context.pages if not p.is_closed() and p.url == DEFAULT_FLOW_URL), None
        )
        if existing is not None:
            self._page = existing
            self.bring_to_front(existing)
            self.logger.info("复用已打开的 Google Flow 标签页")
            return existing

        self.logger.info("未检测到已打开的 Flow 标签页，正在打开")
        page = context.new_page()
        page.goto(DEFAULT_FLOW_URL, wait_until="domcontentloaded", timeout=60000)
        self._page = page
        self.bring_to_front(page)
        return page

    def bring_to_front(self, page: Optional[Page] = None) -> None:
        """激活目标标签页到前台，防止 Chrome 后台标签页定时器降频导致轮询超时。"""
        target = page or self._page
        if target is None or target.is_closed():
            return
        try:
            target.bring_to_front()
        except Exception as exc:
            self.logger.debug("激活标签页前台失败（可忽略）: %s", exc)

    def is_login_page(self, page: Optional[Page] = None) -> bool:
        """判断当前页面是否处于 Google 登录跳转页。"""
        target = page or self.page
        login_patterns = normalize_selector_list(self.selectors.get("login_url_patterns")) or LOGIN_PATTERNS
        return matches_url(target.url, login_patterns)

    def ensure_logged_in(self, page: Optional[Page] = None, interactive: bool = True) -> None:
        """检查登录态；如未登录则触发 GUI 弹窗回调或交互提示，严禁自动触碰凭据。"""
        target = page or self.page
        if not self.is_login_page(target):
            return

        self.bring_to_front(target)

        if self.login_wait_callback is not None:
            self.logger.warning("检测到 Google 登录页，已暂停并通知桌面界面等待用户手动登录。")
            should_continue = self.login_wait_callback(target.url)
            if not should_continue:
                raise LoginRequiredError("用户取消了登录等待，任务已安全暂停。")
        elif interactive:
            self.logger.warning("检测到 Google 登录页，已暂停自动化流程等待人工登录。")
            print("\n" + "=" * 72)
            print("[需要人工登录] 检测到当前页面位于 Google 登录页。")
            print("请直接在已打开的独立 Chrome 窗口中手动完成登录并进入 Google Flow 主界面。")
            print("程序不会读取或保存您的任何账号密码与 Cookie。")
            print("=" * 72)
            input("完成登录并确认已进入 Flow 页面后，请按 Enter 键继续...")
        else:
            raise LoginRequiredError(
                "检测到页面跳转至登录页。请在本地独立 Chrome 窗口中手动完成登录。"
            )

        self.bring_to_front(target)
        if self.is_login_page(target):
            target = self.ensure_flow_page()
        if self.is_login_page(target):
            raise LoginRequiredError("复检仍处于 Google 登录页，请确认已完成登录并进入 Flow 工作区。")

    def human_pause(
        self,
        min_ms: Optional[int] = None,
        max_ms: Optional[int] = None,
    ) -> float:
        """执行拟人化随机短停顿，返回实际停顿秒数。"""
        cfg_min, cfg_max = self.settings.humanize.action_delay_ms_range
        low = cfg_min if min_ms is None else min_ms
        high = cfg_max if max_ms is None else max_ms
        seconds = random.uniform(low, high) / 1000.0
        time.sleep(seconds)
        return seconds

    def find_first_locator(
        self,
        page: Page,
        selectors: List[str],
        timeout_ms: int = 2500,
        require_visible: bool = True,
    ) -> Tuple[Optional[Locator], Optional[str]]:
        """按备选选择器列表顺序探测首个匹配元素，返回 (locator, matched_selector)。"""
        candidates = normalize_selector_list(selectors)
        if not candidates:
            return None, None

        per_selector_timeout = max(250, min(timeout_ms, 1500))
        deadline = time.monotonic() + (timeout_ms / 1000.0)

        while True:
            for selector in candidates:
                try:
                    locator = page.locator(selector)
                    count = locator.count()
                    if count <= 0:
                        continue
                    if not require_visible:
                        return locator.first, selector
                    for idx in range(min(count, 5)):
                        candidate = locator.nth(idx)
                        if candidate.is_visible():
                            return candidate, selector
                except Exception as exc:
                    self.logger.debug("探测选择器 %r 时跳过异常: %s", selector, exc)

            if time.monotonic() >= deadline:
                break
            time.sleep(min(0.25, per_selector_timeout / 1000.0))

        return None, None

    def count_visible(self, page: Page, selectors: List[str]) -> int:
        """统计备选选择器列表中首个命中项当前可见的元素数量。"""
        for selector in normalize_selector_list(selectors):
            try:
                locator = page.locator(selector)
                total = locator.count()
                if total <= 0:
                    continue
                visible = 0
                for idx in range(total):
                    if locator.nth(idx).is_visible():
                        visible += 1
                if visible > 0:
                    return visible
            except Exception:
                continue
        return 0

    def human_click(self, locator: Locator, timeout_ms: int = 10000, *,
                    before_click: Optional[Callable[[], None]] = None) -> None:
        """通过 Playwright CDP 原生点击事件触发交互（保证 isTrusted=true）。"""
        locator.scroll_into_view_if_needed(timeout=timeout_ms)
        self.human_pause(120, 320)
        if before_click:
            before_click()
        locator.click(timeout=timeout_ms)
        self.human_pause()

    def human_input_text(self, page: Page, locator: Locator, text: str, *,
                         before_input: Optional[Callable[[], None]] = None) -> None:
        """清空输入框残留文本并执行拟人化原生输入。"""
        locator.scroll_into_view_if_needed(timeout=10000)
        if before_input:
            before_input()
        locator.click(timeout=10000)
        self.human_pause(100, 260)

        if before_input:
            before_input()
        page.keyboard.press("Control+A")
        self.human_pause(60, 140)
        if before_input:
            before_input()
        page.keyboard.press("Backspace")
        self.human_pause(120, 260)

        if before_input:
            before_input()
        if self.settings.humanize.typing_mode == "fill":
            try:
                locator.fill(text)
            except Exception:
                if before_input:
                    before_input()
                self._type_with_random_delay(page, text)
        else:
            self._type_with_random_delay(page, text)

        self.human_pause()

    def _type_with_random_delay(self, page: Page, text: str) -> None:
        """按配置的随机逐字延时模拟人类键入，长文本适度控制耗时。"""
        low_ms, high_ms = self.settings.humanize.typing_delay_ms_range
        avg_delay = random.randint(min(low_ms, high_ms), max(low_ms, high_ms))
        if len(text) > 300:
            avg_delay = min(avg_delay, 25)
        page.keyboard.type(text, delay=avg_delay)
