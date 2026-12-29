"""Google Flow 页面核心交互驱动模块。

核心原则：
1. 严禁在代码中硬编码 CSS / XPath 选择器，所有定位规则均从 config/selectors.json 读取；
2. 全部交互依赖 Playwright CDP 原生事件；
3. 严禁尝试自动解决或绕过任何验证码/人机校验，一旦检测到验证码或额度耗尽立即熔断抛错。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from playwright.sync_api import Page

from src.browser_manager import BrowserConnectionError, BrowserManager, LoginRequiredError
from src.flow_sync import IMAGE_TYPES, SyncError, check_page, project_page, save_download
from src.config_loader import (
    AppSettings,
    DEFAULT_FLOW_URL,
    normalize_selector_list,
    resolve_project_path,
)
from src.models import (
    SelectorCheckItem,
    SelectorCheckReport,
    TaskItem,
    TaskResult,
    TaskStatus,
    utc_now_iso,
)


class FlowBridgeError(RuntimeError):
    """Flow-Local-Bridge 业务异常基类。"""


class CircuitBreakerError(FlowBridgeError):
    """必须立即挂起队列并等待人工介入的熔断级异常。"""


class CaptchaDetectedError(CircuitBreakerError):
    """检测到验证码或人机验证挑战，立即熔断（严禁自动绕过）。"""


class QuotaExceededError(CircuitBreakerError):
    """检测到账号额度/积分耗尽或频控上限，立即熔断。"""


class RetryableTaskError(FlowBridgeError):
    """可进行有限次自动重试的单条任务异常。"""


class SelectorNotFoundError(RetryableTaskError):
    """无法在当前页面找到目标选择器元素。"""


class SubmittedTaskError(FlowBridgeError):
    """已发出或可能已发出生成请求，禁止自动重新提交。"""

    submitted = True
    allow_auto_retry = False


class GenerationTimeoutError(SubmittedTaskError):
    """视频生成超出配置的最大等待时间。"""


class GenerationFailedError(SubmittedTaskError):
    """页面报告视频生成失败。"""


class DownloadFailedError(SubmittedTaskError):
    """成片下载监听或落盘失败。"""


class FlowDriver:
    """封装 Google Flow 单任务执行生命周期与选择器诊断能力。"""

    def __init__(
        self,
        browser_manager: BrowserManager,
        settings: AppSettings,
        selectors: Dict[str, Any],
        logger: Optional[logging.Logger] = None,
        interactive: bool = True,
        *,
        result_stable_seconds: float = 2.25,
    ) -> None:
        self.browser = browser_manager
        self.settings = settings
        self.selectors = selectors
        self.logger = logger or logging.getLogger("flow_local_bridge.driver")
        self.interactive = interactive
        self.result_stable_seconds = result_stable_seconds

    def _get_selector_group(self, key: str) -> List[str]:
        return normalize_selector_list(self.selectors.get(key, []))

    def _get_indicator_groups(self) -> Dict[str, List[str]]:
        """解析 error_or_captcha_indicators，兼容字典分类与平铺列表两种结构。"""
        raw = self.selectors.get("error_or_captcha_indicators", {})
        if isinstance(raw, dict):
            return {
                "captcha": normalize_selector_list(raw.get("captcha", [])),
                "quota": normalize_selector_list(raw.get("quota", [])),
                "error": normalize_selector_list(raw.get("error", [])),
            }
        return {
            "captcha": [],
            "quota": [],
            "error": normalize_selector_list(raw),
        }

    def _error_snapshot(self, page):
        # 按可见节点身份和标准化文本匹配，同文案的新节点也能识别。
        snapshot = {}
        for selector in self._get_indicator_groups()["error"]:
            for node in page.locator(selector).element_handles():
                if node.is_visible():
                    text = " ".join(node.inner_text().split())
                    snapshot.setdefault(text, []).append(node)
        return snapshot

    def detect_interrupt_or_error(self, page: Page, baseline=None, *, timeout_ms=250) -> None:
        """始终检查熔断。仅在给定基线时检查本次操作新增的普通错误。"""
        groups = self._get_indicator_groups()
        for key, error, message in (
            ("captcha", CaptchaDetectedError, "请在网页手动完成人机验证"),
            ("quota", QuotaExceededError, "额度或频率受限，请检查网页"),
        ):
            loc, _ = self.browser.find_first_locator(
                page, groups[key], timeout_ms=timeout_ms, require_visible=True
            )
            if loc is not None:
                raise error(message)
        if baseline is None:
            return
        for text, nodes in self._error_snapshot(page).items():
            old = baseline.get(text, [])
            for node in nodes:
                if not old or not node.evaluate("(el, old) => old.includes(el)", old):
                    raise GenerationFailedError("网页新增生成错误，请检查审核或网络提示")

    def _select_dropdown_option(
        self,
        page: Page,
        config_key: str,
        option_value: Optional[str],
        check_target: Callable[[], None],
    ) -> bool:
        """根据 selectors.json 中的 trigger + options 配置切换模式或画幅比例。"""
        if not option_value:
            return True

        section = self.selectors.get(config_key)
        if not section:
            return False

        # 若配置是纯列表，则直接尝试匹配并点击
        if isinstance(section, list):
            loc, _ = self.browser.find_first_locator(page, section, timeout_ms=2000)
            if loc is not None:
                self.browser.human_click(loc, before_click=check_target)
                return True
            return False

        if not isinstance(section, dict):
            return False

        options_map = section.get("options", {})
        option_selectors = normalize_selector_list(options_map.get(option_value, []))
        trigger_selectors = normalize_selector_list(section.get("trigger", []))

        # 先尝试在页面直接定位选项（某些界面采用平铺按钮组而非下拉框）
        if option_selectors:
            direct_loc, matched = self.browser.find_first_locator(
                page, option_selectors, timeout_ms=1000
            )
            if direct_loc is not None:
                self.logger.info("直接切换 %s -> %s (%s)", config_key, option_value, matched)
                self.browser.human_click(direct_loc, before_click=check_target)
                return True

        # 再点击触发器展开下拉菜单后选择
        if trigger_selectors:
            trigger_loc, trigger_sel = self.browser.find_first_locator(
                page, trigger_selectors, timeout_ms=2500
            )
            if trigger_loc is not None:
                self.logger.debug("展开 %s 触发器: %s", config_key, trigger_sel)
                self.browser.human_click(trigger_loc, before_click=check_target)
                if option_selectors:
                    opt_loc, opt_sel = self.browser.find_first_locator(
                        page, option_selectors, timeout_ms=3000
                    )
                    if opt_loc is not None:
                        self.logger.info("已选择 %s -> %s (%s)", config_key, option_value, opt_sel)
                        self.browser.human_click(opt_loc, before_click=check_target)
                        return True
                # 未找到目标选项时按 Esc 收起菜单避免遮挡后续元素
                check_target()
                page.keyboard.press("Escape")

        msg = f"未能定位 {config_key} 的目标选项 {option_value!r}"
        if self.settings.flow.strict_option_selection:
            raise SelectorNotFoundError(msg)
        self.logger.warning("%s（strict_option_selection=false，继续执行当前默认配置）", msg)
        return False

    def _upload_reference_images(self, page: Page, image_paths: List[str],
                                 expected_url: str = DEFAULT_FLOW_URL) -> None:
        """上传参考图或首尾帧，并等待缩略图渲染完成。"""
        if not image_paths:
            return

        def check_target():
            check_page(self.browser, page, expected_url)

        resolved_files: List[str] = []
        for raw_path in image_paths:
            file_path = resolve_project_path(raw_path)
            if not file_path.exists() or not file_path.is_file():
                raise FileNotFoundError(f"参考图文件不存在: {file_path}")
            resolved_files.append(str(file_path))

        self.logger.info("准备上传 %d 张参考图", len(resolved_files))

        upload_inputs = self._get_selector_group("upload_image_input")
        preview_selectors = self._get_selector_group("upload_preview_indicator")
        before_previews = self.browser.count_visible(page, preview_selectors)

        # 优先使用已挂载在 DOM 中的 <input type="file"> 直接 set_input_files
        file_input, matched = self.browser.find_first_locator(
            page, upload_inputs, timeout_ms=3000, require_visible=False
        )
        if file_input is not None:
            self.logger.info("通过原生 file input 上传参考图 (%s)", matched)
            file_input = file_input.element_handle(timeout=3000)
            check_target()
            file_input.set_input_files(resolved_files)
        else:
            # 若文件输入框动态创建，则原生点击上传按钮并通过 file_chooser 注入本地文件
            triggers = self._get_selector_group("upload_image_trigger")
            trigger_loc, trigger_sel = self.browser.find_first_locator(
                page, triggers, timeout_ms=4000, require_visible=True
            )
            if trigger_loc is None:
                raise SelectorNotFoundError(
                    "未找到参考图上传控件（upload_image_input 与 upload_image_trigger 均未命中），"
                    "请运行 check-selectors 校准 config/selectors.json。"
                )
            self.logger.info("通过原生文件选择器触发上传 (%s)", trigger_sel)
            with page.expect_file_chooser(timeout=10000) as fc_info:
                self.browser.human_click(trigger_loc, before_click=check_target)
                if trigger_sel in self._get_selector_group("upload_menu_trigger") and not fc_info.is_done():
                    choice, _ = self.browser.find_first_locator(
                        page, self._get_selector_group("upload_menu_option"), timeout_ms=1500
                    )
                    if choice is not None and not fc_info.is_done():
                        self.browser.human_click(choice, before_click=check_target)
            check_target()
            fc_info.value.set_files(resolved_files)

        # 等待缩略图渲染完成
        if preview_selectors:
            deadline = time.monotonic() + self.settings.flow.upload_wait_timeout_seconds
            while time.monotonic() < deadline:
                self.detect_interrupt_or_error(page)
                if self.browser.count_visible(page, preview_selectors) >= before_previews + len(resolved_files):
                    self.logger.info("参考图缩略图已渲染完成。")
                    self.browser.human_pause(400, 900)
                    return
                time.sleep(0.5)
            raise SelectorNotFoundError("等待参考图超时")
        else:
            self.browser.human_pause(800, 1500)

    def _visible_nodes(self, page, key):
        nodes = []
        for selector in self._get_selector_group(key):
            for item in page.locator(selector).element_handles():
                if item.is_visible() and not item.evaluate("(el, old) => old.includes(el)", nodes):
                    nodes.append(item)
        return nodes

    def _new_nodes(self, page, key, previous):
        return [node for node in self._visible_nodes(page, key)
                if not node.evaluate("(el, old) => old.includes(el)", previous)]

    def _wait_for_results(self, page, previous, baseline, expected_url):
        """以节点身份去重并等待新增按钮稳定，避免只取分批渲染的第一张。"""
        indicators = self._get_selector_group("generating_indicator")
        flow = self.settings.flow
        deadline = time.monotonic() + flow.generation_start_timeout_seconds + flow.task_timeout_seconds
        stable, since = [], 0
        while time.monotonic() < deadline:
            self.browser.bring_to_front(page)
            check_page(self.browser, page, expected_url)
            self.detect_interrupt_or_error(page, baseline)
            if self.browser.count_visible(page, indicators):
                stable = []
            else:
                current = self._visible_nodes(page, "download_button")
                new = [node for node in current
                       if not node.evaluate("(el, old) => old.includes(el)", previous)]
                if new and len(current) == len(previous) + len(new):
                    if len(new) != len(stable) or not all(
                        n.evaluate("(el, old) => old.includes(el)", stable) for n in new
                    ):
                        stable, since = new, time.monotonic()
                    elif time.monotonic() - since >= self.result_stable_seconds:
                        return new
                else:
                    stable = []
            time.sleep(0.2 if stable else min(flow.poll_interval_seconds, 1))
        raise GenerationTimeoutError("未能确认本次新增的下载入口，请先到 Flow 页面核对")

    def _download_once(self, page, button, target, is_image, check_target: Callable[[], None]):
        if not button.evaluate("""el => ['A', 'BUTTON'].includes(el.tagName)
                && !(el.form && el.type === 'submit') && el.getAttribute('type') !== 'submit'"""):
            raise DownloadFailedError("无法确认下载入口，未点击")
        # 下载阶段单独取基线。没有下载事件时也要及时发现验证、额度或本次下载失败。
        before = self._error_snapshot(page)
        with page.expect_download(timeout=int(self.settings.flow.download_timeout_seconds * 1000)) as event:
            self.browser.human_click(button, before_click=check_target)
            while not event.is_done():
                page.wait_for_timeout(150)
                if not event.is_done():
                    self.detect_interrupt_or_error(page, before, timeout_ms=0)
        return save_download(event.value, target, IMAGE_TYPES if is_image else (".mp4",))

    def _capture_results(self, page, task, previous, previews, baseline, result, output_dir,
                         is_image, should_screenshot, strict):
        expected_url = task.remote_url or DEFAULT_FLOW_URL
        buttons = self._wait_for_results(page, previous, baseline, expected_url)

        def check_target():
            check_page(self.browser, page, expected_url)
            self.detect_interrupt_or_error(page, timeout_ms=0)

        preview_nodes = []
        if strict and should_screenshot:
            try:
                preview_nodes = self._new_nodes(page, "image_preview" if is_image else "result_preview", previews)
            except Exception:
                self.logger.warning("未找到本次产物的预览")
        for index, original in enumerate(buttons):
            stem = task.id + (f"_{index+1:02}" if index else "")
            target = output_dir / (stem + (".png" if is_image else ".mp4"))
            button = original
            for attempt in range(2):
                # 生成已完成。上一个下载入口留下的普通提示不能终止整批候选。
                check_target()
                try:
                    if not button.is_visible():
                        # 按钮被重新渲染时，只允许一个可唯一归属的替代节点。
                        other = [b for i, b in enumerate(buttons) if i != index]
                        fresh = self._new_nodes(page, "download_button", previous + other)
                        if len(fresh) != 1 or not all(b.is_visible() for b in other):
                            raise DownloadFailedError("无法确认替换后的下载按钮")
                        buttons[index] = button = fresh[0]
                    saved = self._download_once(page, button, target, is_image, check_target)
                except (CircuitBreakerError, LoginRequiredError, BrowserConnectionError, SyncError):
                    raise
                except GenerationFailedError:
                    result.failed_downloads += 1
                except Exception:
                    check_target()
                    if attempt == 0:
                        time.sleep(0.5)
                        continue
                    result.failed_downloads += 1
                else:
                    result.output_paths.append(str(saved))
                    result.output_video_path = result.output_paths[0]
                    shot = None
                    if should_screenshot:
                        shot_path = output_dir / "screenshots" / (saved.stem + ".png")
                        try:
                            shot_path.parent.mkdir(parents=True, exist_ok=True)
                            if strict and len(preview_nodes) == len(buttons):
                                image = preview_nodes[index].screenshot(timeout=4000)
                            elif not strict and len(buttons) == 1:
                                image = page.screenshot(full_page=False)
                            else:
                                image = None
                            if image:
                                with shot_path.open("xb") as stream:
                                    stream.write(image)
                                shot = str(shot_path)
                        except Exception:
                            self.logger.warning("未获取唯一可用的留档截图，保留已下载文件")
                    result.screenshot_paths.append(shot)
                    result.screenshot_path = result.screenshot_paths[0]
                break
        check_target()
        if result.failed_downloads:
            raise DownloadFailedError("已生成但下载失败，请在 Flow 网页手动下载缺失版本")

    def execute_task(
        self,
        task: TaskItem,
        output_dir: Path,
        save_screenshot: Optional[bool] = None,
    ) -> TaskResult:
        """一次提交，按可见新增结果逐个下载。在点击后绝不返回提交流程。"""
        started_monotonic = time.monotonic()
        result = TaskResult(task_id=task.id, status=TaskStatus.RUNNING, attempts=1, started_at=utc_now_iso())
        should_screenshot = self.settings.queue.save_screenshot if save_screenshot is None else save_screenshot
        expected_url = task.remote_url or DEFAULT_FLOW_URL
        page = project_page(self.browser, task.remote_url) if task.remote_url else self.browser.ensure_flow_page()

        def check_target():
            check_page(self.browser, page, expected_url)

        self.browser.bring_to_front(page)
        self.browser.ensure_logged_in(page, interactive=self.interactive)
        check_target()
        self.detect_interrupt_or_error(page)

        is_image = task.mode in ("image", "character")
        strict = is_image or task.extra_options.get("studio") or bool(task.remote_url)
        if not self._select_dropdown_option(page, "mode_selector", task.mode, check_target) and strict:
            raise SelectorNotFoundError("未识别生成方式")
        check_target()
        if not self._select_dropdown_option(page, "aspect_ratio_selector", task.aspect_ratio, check_target) and strict:
            raise SelectorNotFoundError("未识别画幅")
        if strict and self.browser.count_visible(page, self._get_selector_group("generating_indicator")):
            raise RetryableTaskError("页面正在生成，请等待当前结果")
        check_target()
        if task.reference_images:
            self._upload_reference_images(page, task.reference_images, expected_url)

        prompt_loc, _ = self.browser.find_first_locator(
            page, self._get_selector_group("prompt_input"), timeout_ms=6000, require_visible=True
        )
        if prompt_loc is None:
            raise SelectorNotFoundError("未定位提示词输入框，请检查页面适配")
        check_target()
        self.browser.human_input_text(page, prompt_loc, task.prompt, before_input=check_target)
        check_target()
        gen_loc, _ = self.browser.find_first_locator(
            page, self._get_selector_group("generate_button"), timeout_ms=5000, require_visible=True
        )
        if gen_loc is None:
            raise SelectorNotFoundError("未定位生成按钮，请检查页面适配")
        self.detect_interrupt_or_error(page)
        previews = (self._visible_nodes(page, "image_preview" if is_image else "result_preview")
                    if strict and should_screenshot else [])
        previous = self._visible_nodes(page, "download_button")
        baseline = self._error_snapshot(page)
        # 固定提交节点并在滚动、等待结束后再次核验，避免 SPA 切页后重新匹配另一张表单。
        gen_loc = gen_loc.element_handle(timeout=3000)
        check_target()
        try:
            self.browser.human_click(gen_loc, before_click=check_target)
            self._capture_results(page, task, previous, previews, baseline, result, output_dir,
                                  is_image, should_screenshot, strict)
            result.status = TaskStatus.COMPLETED
            result.finished_at = utc_now_iso()
            result.duration_seconds = round(time.monotonic() - started_monotonic, 2)
            return result
        except Exception as exc:
            error = (exc if isinstance(exc, (SubmittedTaskError, CircuitBreakerError, LoginRequiredError, SyncError))
                     else SubmittedTaskError("提交结果未知，请先到 Flow 网页核对"))
            if result.output_paths:
                result.status = TaskStatus.FAILED
                result.finished_at = utc_now_iso()
                error.partial_result = result
            if error is exc:
                raise
            raise error from exc

    def check_selectors(self, dump_dom: bool = False) -> SelectorCheckReport:
        """检测 config/selectors.json 中各元素在当前页面的匹配情况，用于前端改版排错与校准。"""
        page = self.browser.ensure_flow_page(for_inspection=True)
        self.browser.bring_to_front(page)

        is_login = self.browser.is_login_page(page)
        title = ""
        try:
            title = page.title()
        except Exception:
            pass

        fields_to_check: List[Tuple[str, List[str], bool]] = [
            ("prompt_input", self._get_selector_group("prompt_input"), True),
            ("upload_image_input", self._get_selector_group("upload_image_input"), False),
            ("upload_image_trigger", self._get_selector_group("upload_image_trigger"), True),
            ("upload_preview_indicator", self._get_selector_group("upload_preview_indicator"), True),
            ("generate_button", self._get_selector_group("generate_button"), True),
            ("generating_indicator", self._get_selector_group("generating_indicator"), True),
            ("download_button", self._get_selector_group("download_button"), True),
        ]

        for group_key in ("mode_selector", "aspect_ratio_selector"):
            section = self.selectors.get(group_key)
            if isinstance(section, dict):
                fields_to_check.append(
                    (f"{group_key}.trigger", normalize_selector_list(section.get("trigger", [])), True)
                )
            elif isinstance(section, list):
                fields_to_check.append((group_key, normalize_selector_list(section), True))

        indicator_groups = self._get_indicator_groups()
        for sub_key, sels in indicator_groups.items():
            fields_to_check.append((f"error_or_captcha_indicators.{sub_key}", sels, True))

        items: List[SelectorCheckItem] = []
        for field_name, candidates, prefer_visible in fields_to_check:
            items.append(self._probe_selector_field(page, field_name, candidates, prefer_visible))

        dom_hints: Optional[List[Dict[str, Any]]] = None
        if dump_dom and not is_login:
            dom_hints = self._extract_safe_dom_hints(page)

        return SelectorCheckReport(
            page_url=page.url,
            page_title=title,
            is_login_page=is_login,
            items=items,
            dom_hints=dom_hints,
        )

    def _probe_selector_field(
        self,
        page: Page,
        name: str,
        candidates: List[str],
        prefer_visible: bool,
    ) -> SelectorCheckItem:
        """探测单个字段的候选列表并返回首个命中统计。"""
        for selector in candidates:
            try:
                locator = page.locator(selector)
                total = locator.count()
                if total <= 0:
                    continue
                visible = 0
                for idx in range(min(total, 10)):
                    if locator.nth(idx).is_visible():
                        visible += 1
                if not prefer_visible or visible > 0:
                    return SelectorCheckItem(
                        name=name,
                        found=True,
                        matched_selector=selector,
                        match_count=total,
                        visible_count=visible,
                        candidates_checked=candidates,
                    )
            except Exception:
                continue

        return SelectorCheckItem(
            name=name,
            found=False,
            matched_selector=None,
            match_count=0,
            visible_count=0,
            candidates_checked=candidates,
            note="当前页面未匹配（可能是状态性元素，如生成中/报错/下载按钮尚未出现）",
        )

    def _extract_safe_dom_hints(self, page: Page) -> List[Dict[str, Any]]:
        """只读提取当前页面可见交互控件的结构摘要，仅用于辅助校准 selectors.json（不读取凭据/Cookie）。"""
        js = """
        () => {
          const nodes = document.querySelectorAll(
            'textarea, input[type="file"], button, a[download], [role="textbox"], [role="button"], [role="combobox"], [contenteditable="true"]'
          );
          const results = [];
          for (const el of nodes) {
            const rect = el.getBoundingClientRect();
            const isFile = el.tagName === 'INPUT' && el.type === 'file';
            if (!isFile && (rect.width === 0 || rect.height === 0)) continue;
            const text = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
            results.push({
              tag: el.tagName.toLowerCase(),
              type: el.getAttribute('type') || null,
              role: el.getAttribute('role') || null,
              aria_label: el.getAttribute('aria-label') || null,
              placeholder: el.getAttribute('placeholder') || null,
              data_testid: el.getAttribute('data-testid') || null,
              accept: el.getAttribute('accept') || null,
              text: text || null
            });
            if (results.length >= 60) break;
          }
          return results;
        }
        """
        try:
            data = page.evaluate(js)
            return data if isinstance(data, list) else []
        except Exception as exc:
            self.logger.warning("提取页面交互元素摘要失败: %s", exc)
            return []
