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
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import Locator, Page

from src.browser_manager import BrowserManager, LoginRequiredError
from src.config_loader import (
    AppSettings,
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
    ) -> None:
        self.browser = browser_manager
        self.settings = settings
        self.selectors = selectors
        self.logger = logger or logging.getLogger("flow_local_bridge.driver")
        self.interactive = interactive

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

    def detect_interrupt_or_error(self, page: Page, baseline=None) -> None:
        """提交前只检查熔断，提交后只处理本次新增的普通错误。"""
        groups = self._get_indicator_groups()
        for key, error, message in (
            ("captcha", CaptchaDetectedError, "请在网页手动完成人机验证"),
            ("quota", QuotaExceededError, "额度或频率受限，请检查网页"),
        ):
            loc, _ = self.browser.find_first_locator(
                page, groups[key], timeout_ms=250, require_visible=True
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
                self.browser.human_click(loc)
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
                self.browser.human_click(direct_loc)
                return True

        # 再点击触发器展开下拉菜单后选择
        if trigger_selectors:
            trigger_loc, trigger_sel = self.browser.find_first_locator(
                page, trigger_selectors, timeout_ms=2500
            )
            if trigger_loc is not None:
                self.logger.debug("展开 %s 触发器: %s", config_key, trigger_sel)
                self.browser.human_click(trigger_loc)
                if option_selectors:
                    opt_loc, opt_sel = self.browser.find_first_locator(
                        page, option_selectors, timeout_ms=3000
                    )
                    if opt_loc is not None:
                        self.logger.info("已选择 %s -> %s (%s)", config_key, option_value, opt_sel)
                        self.browser.human_click(opt_loc)
                        return True
                # 未找到目标选项时按 Esc 收起菜单避免遮挡后续元素
                page.keyboard.press("Escape")

        msg = f"未能定位 {config_key} 的目标选项 {option_value!r}"
        if self.settings.flow.strict_option_selection:
            raise SelectorNotFoundError(msg)
        self.logger.warning("%s（strict_option_selection=false，继续执行当前默认配置）", msg)
        return False

    def _upload_reference_images(self, page: Page, image_paths: List[str]) -> None:
        """上传参考图或首尾帧，并等待缩略图渲染完成。"""
        if not image_paths:
            return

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
                self.browser.human_click(trigger_loc)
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

    def _fresh_node(self, page, key, previous):
        candidates = [node for node in self._visible_nodes(page, key)
                      if not node.evaluate("(el, old) => old.includes(el)", previous)]
        if len(candidates) != 1:
            raise DownloadFailedError("无法唯一识别本次新增结果")
        return candidates[0]

    def _find_latest_download_button(self, page: Page) -> Tuple[Optional[Locator], Optional[str]]:
        """查找当前页面最新可见的下载按钮（通常为列表首位或末位可见项）。"""
        download_selectors = self._get_selector_group("download_button")
        for selector in download_selectors:
            try:
                locator = page.locator(selector)
                total = locator.count()
                if total <= 0:
                    continue
                visible_items: List[Locator] = []
                for idx in range(total):
                    item = locator.nth(idx)
                    if item.is_visible():
                        visible_items.append(item)
                if visible_items:
                    # Flow 生成列表通常最新条目在最前或最后，默认取首个可见按钮，后续校准可按序精确匹配
                    return visible_items[0], selector
            except Exception:
                continue
        return None, None

    def _wait_for_generation_and_download(
        self,
        page: Page,
        before_download_count: int,
        target_video_path: Path,
        previous=None,
        baseline=None,
    ) -> Path:
        """轮询等待视频生成结束，并通过 Playwright expect_download 原生接管下载。"""
        generating_selectors = self._get_selector_group("generating_indicator")
        download_selectors = self._get_selector_group("download_button")

        # 第 1 阶段：短暂等待“生成中”状态出现
        start_deadline = time.monotonic() + self.settings.flow.generation_start_timeout_seconds
        seen_generating = False
        while time.monotonic() < start_deadline:
            self.browser.bring_to_front(page)
            self.detect_interrupt_or_error(page, baseline)
            if self.browser.count_visible(page, generating_selectors) > 0:
                seen_generating = True
                self.logger.info("已检测到任务进入生成中状态，开始轮询等待完成...")
                break
            if self.browser.count_visible(page, download_selectors) > before_download_count:
                self.logger.info("已直接检测到新增下载按钮，跳过等待生成指示器。")
                break
            time.sleep(1.0)

        if not seen_generating:
            self.logger.info("未显式捕获到 generating_indicator，继续轮询下载按钮直至超时。")

        # 第 2 阶段：持续轮询直至生成结束且出现可用下载按钮
        timeout_sec = self.settings.flow.task_timeout_seconds
        poll_interval = self.settings.flow.poll_interval_seconds
        deadline = time.monotonic() + timeout_sec

        while time.monotonic() < deadline:
            self.browser.bring_to_front(page)
            self.detect_interrupt_or_error(page, baseline)

            is_generating = self.browser.count_visible(page, generating_selectors) > 0
            current_download_count = self.browser.count_visible(page, download_selectors)

            if not is_generating and current_download_count > before_download_count:
                self.logger.info(
                    "检测到视频生成完成（下载按钮数量 %d -> %d）。",
                    before_download_count,
                    current_download_count,
                )
                break

            if seen_generating and not is_generating and current_download_count > 0:
                self.logger.info("生成指示器已消失且页面存在可见下载按钮，准备下载成片。")
                break

            time.sleep(poll_interval)
        else:
            raise GenerationTimeoutError(f"等待视频生成超时（>{timeout_sec} 秒）")

        # 结果已出现，仅恢复下载。每次都重新定位入口，绝不回到生成步骤。
        for attempt in range(2):
            self.detect_interrupt_or_error(page, baseline)
            try:
                return self._download_once(page, target_video_path, previous)
            except (CircuitBreakerError, LoginRequiredError):
                raise
            except Exception as exc:
                if attempt:
                    raise DownloadFailedError("已生成但下载失败，请在 Flow 网页手动下载") from exc
                time.sleep(0.5)

    def _download_once(self, page, target_video_path, previous):
        if previous is not None:
            dl_button = self._fresh_node(page, "download_button", previous)
            matched_sel = "新增下载按钮"
        else:
            dl_button, matched_sel = self._find_latest_download_button(page)
        if dl_button is None:
            raise DownloadFailedError(
                "生成似乎已完成，但未能定位可见的 download_button，请校准 selectors.json。"
            )

        target_video_path.parent.mkdir(parents=True, exist_ok=True)
        download_timeout_ms = int(self.settings.flow.download_timeout_seconds * 1000)

        self.logger.info("点击下载按钮 (%s) 并监听浏览器下载事件...", matched_sel)
        try:
            with page.expect_download(timeout=download_timeout_ms) as download_info:
                self.browser.human_click(dl_button)
            download = download_info.value
            failure = download.failure()
            if failure:
                raise DownloadFailedError(f"浏览器报告下载失败: {failure}")
            if target_video_path.suffix == ".png":
                suffix = Path(download.suggested_filename).suffix.lower()
                if suffix not in (".png", ".jpg", ".jpeg", ".webp"):
                    raise DownloadFailedError("未获取有效图片")
                target_video_path = target_video_path.with_suffix(suffix)
            elif previous is not None and Path(download.suggested_filename).suffix.lower() != ".mp4":
                raise DownloadFailedError("未获取 MP4 视频")
            download.save_as(str(target_video_path))
        except DownloadFailedError:
            raise
        except Exception as exc:
            raise DownloadFailedError(f"等待或保存下载文件失败: {exc}") from exc

        if not target_video_path.exists() or target_video_path.stat().st_size == 0:
            raise DownloadFailedError(f"下载文件不存在或为空: {target_video_path}")

        self.logger.info(
            "下载成功 (%.2f MB)",
            target_video_path.stat().st_size / (1024 * 1024),
        )
        return target_video_path

    def execute_task(
        self,
        task: TaskItem,
        output_dir: Path,
        save_screenshot: Optional[bool] = None,
    ) -> TaskResult:
        """执行单条 Google Flow 视频生成任务并返回完整结果。"""
        started_monotonic = time.monotonic()
        result = TaskResult(
            task_id=task.id,
            status=TaskStatus.RUNNING,
            attempts=1,
            started_at=utc_now_iso(),
        )
        should_screenshot = (
            self.settings.queue.save_screenshot if save_screenshot is None else save_screenshot
        )

        page = self.browser.ensure_flow_page()
        self.browser.bring_to_front(page)
        self.browser.ensure_logged_in(page, interactive=self.interactive)
        self.detect_interrupt_or_error(page)

        # 1. 模式与画幅配置切换
        is_image = task.mode in ("image", "character")
        strict = is_image or task.extra_options.get("studio")
        if not self._select_dropdown_option(page, "mode_selector", task.mode) and strict:
            raise SelectorNotFoundError("未识别生成方式")
        if not self._select_dropdown_option(page, "aspect_ratio_selector", task.aspect_ratio) and strict:
            raise SelectorNotFoundError("未识别画幅")

        # 2. 参考图上传（可选）
        if strict and self.browser.count_visible(page, self._get_selector_group("generating_indicator")):
            raise RetryableTaskError("页面正在生成，请等待当前结果")
        if task.reference_images:
            self._upload_reference_images(page, task.reference_images)

        # 3. 定位提示词输入框并执行拟人化输入
        prompt_selectors = self._get_selector_group("prompt_input")
        prompt_loc, prompt_sel = self.browser.find_first_locator(
            page, prompt_selectors, timeout_ms=6000, require_visible=True
        )
        if prompt_loc is None:
            raise SelectorNotFoundError(
                "未能在页面定位提示词输入框 (prompt_input)，请运行 check-selectors 校准 selectors.json。"
            )
        self.logger.info("已定位提示词输入框 (%s)，正在拟人化输入提示词...", prompt_sel)
        self.browser.human_input_text(page, prompt_loc, task.prompt)

        # 4. 记录提交前的下载按钮数量，点击生成按钮
        before_download_count = self.browser.count_visible(
            page, self._get_selector_group("download_button")
        )
        gen_selectors = self._get_selector_group("generate_button")
        gen_loc, gen_sel = self.browser.find_first_locator(
            page, gen_selectors, timeout_ms=5000, require_visible=True
        )
        if gen_loc is None:
            raise SelectorNotFoundError(
                "未能在页面定位生成按钮 (generate_button)，请运行 check-selectors 校准 selectors.json。"
            )
        self.logger.info("点击生成按钮 (%s) 提交任务 [%s]...", gen_sel, task.id)
        previous = self._visible_nodes(page, "download_button") if strict else None
        previews = self._visible_nodes(page, "result_preview") if strict and should_screenshot else []
        self.detect_interrupt_or_error(page)
        baseline = self._error_snapshot(page)
        # 浏览器可能在点击已送达后才报错，从调用点击开始保守处理。
        try:
            self.browser.human_click(gen_loc)
            video_path = output_dir / (task.id + (".png" if is_image else ".mp4"))
            saved_video = self._wait_for_generation_and_download(
                page, before_download_count, video_path, previous, baseline
            )
        except (SubmittedTaskError, CircuitBreakerError, LoginRequiredError):
            raise
        except Exception as exc:
            raise SubmittedTaskError("提交结果未知，请先到 Flow 网页核对") from exc
        result.output_video_path = str(saved_video)

        # 6. 可选截图留档
        if should_screenshot:
            screenshots_dir = output_dir / "screenshots"
            screenshot_path = screenshots_dir / f"{task.id}.png"
            try:
                screenshots_dir.mkdir(parents=True, exist_ok=True)
                if strict:
                    preview = self._fresh_node(page, "result_preview", previews)
                    preview.screenshot(path=str(screenshot_path), timeout=5000)
                else:
                    page.screenshot(path=str(screenshot_path), full_page=False)
                result.screenshot_path = str(screenshot_path)
                self.logger.info("已保存留档截图")
            except Exception as exc:
                self.logger.warning("未获取唯一可用的截图，保留已下载视频")

        result.status = TaskStatus.COMPLETED
        result.finished_at = utc_now_iso()
        result.duration_seconds = round(time.monotonic() - started_monotonic, 2)
        return result

    def check_selectors(self, dump_dom: bool = False) -> SelectorCheckReport:
        """检测 config/selectors.json 中各元素在当前页面的匹配情况，用于前端改版排错与校准。"""
        page = self.browser.ensure_flow_page()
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
