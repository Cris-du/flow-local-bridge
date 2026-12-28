"""桌面客户端统一本地后端（100% 仅绑定 127.0.0.1）。

职责：
1. 为原生 Edge WebView2 桌面窗口提供纯本地静态资源与控制 API（/ui/api/*）；
2. 提供「登录 Google Flow」与「自动在电脑打开 Flow 网页」能力，并在内存中识别当前接管账号；
3. 编排单任务/批量串行队列（Concurrency = 1）、断点续传、安全停止、选择器在线校准与热配置保存；
4. 可一键启停对外给上游 AI Agent 使用的独立本地 REST API 服务（127.0.0.1:8765）。
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from collections import deque
from dataclasses import asdict
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from .studio import Studio
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src.browser_manager import BrowserManager
from src.chrome_launcher import (
    ChromeStatus,
    check_cdp_status,
    extract_visible_account_from_page,
    launch_isolated_chrome,
    list_profiles,
    sanitize_profile_name,
)
from src.config_loader import (
    PROJECT_ROOT,
    AppSettings,
    load_selectors,
    load_settings,
    normalize_selector_list,
    resolve_project_path,
    save_selectors,
    save_settings,
    setup_logging,
    validate_local_host,
)
from src.flow_driver import FlowDriver
from src.models import BatchConfig, TaskItem, TaskResult, TaskStatus, utc_now_iso
from src.queue_runner import QueueRunner
from src.server import EmbeddedAPIServer


UI_WEB_DIR = PROJECT_ROOT / "src" / "ui_web"


class _MemoryLogHandler(logging.Handler):
    """在内存中保留最近 400 条脱敏运行日志供桌面端实时拉取。"""

    def __init__(self, max_entries: int = 400) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._entries: Deque[Dict[str, Any]] = deque(maxlen=max_entries)
        self._seq = 0
        self.setFormatter(logging.Formatter(fmt="%(asctime)s | %(levelname)-7s | %(message)s", datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = self.format(record)
            with self._lock:
                self._seq += 1
                self._entries.append({"seq": self._seq, "level": record.levelname, "text": text})
        except Exception:
            pass

    def snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


# --- 桌面控制 API 请求模型 ---

class SwitchProfileRequest(BaseModel):
    profile_name: str = Field(..., min_length=1, max_length=40)


class AddTaskRequest(BaseModel):
    id: Optional[str] = None
    prompt: str = Field(..., min_length=1)
    mode: str = "text_to_video"
    aspect_ratio: str = "16:9"
    reference_images: List[str] = Field(default_factory=list)


class RunQueueRequest(BaseModel):
    batch_id: str = "desktop_batch_001"
    output_dir: Optional[str] = None
    save_screenshot: bool = True
    resume: bool = True


class RunSingleRequest(BaseModel):
    id: Optional[str] = None
    prompt: str = Field(..., min_length=1)
    mode: str = "text_to_video"
    aspect_ratio: str = "16:9"
    reference_images: List[str] = Field(default_factory=list)
    output_dir: Optional[str] = None
    save_screenshot: bool = True


class LoadBatchPathRequest(BaseModel):
    path: str


class ExportBatchPathRequest(BaseModel):
    path: str
    batch_id: str = "desktop_batch_001"
    save_screenshot: bool = True


class CheckSelectorsRequest(BaseModel):
    dump_dom: bool = True


class SaveSelectorsRequest(BaseModel):
    selectors: Dict[str, Any]


class SaveSettingsRequest(BaseModel):
    settings: Dict[str, Any]


class OpenPathRequest(BaseModel):
    path: str


class DesktopStateManager:
    """桌面端全局状态与后台串行执行管理器。"""

    def __init__(self, config_path: Optional[str | Path] = None) -> None:
        self.config_path = config_path
        self.settings: AppSettings = load_settings(config_path)
        self.selectors: Dict[str, Any] = load_selectors(self.settings.paths.selectors_file)
        self.logger = setup_logging(self.settings, log_filename="flow_desktop.log")

        self.log_handler = _MemoryLogHandler()
        self.logger.addHandler(self.log_handler)

        self._state_lock = threading.Lock()
        self._browser_lock = threading.Lock()
        self.studio = Studio(self)
        self._stop_event = threading.Event()
        self._login_monitor_stop = threading.Event()

        # 当前账号与登录状态（仅存内存，绝不落盘）
        self.active_profile: str = "default"
        self.auth_state: str = "disconnected"  # disconnected | waiting_login | connected
        self.account_display_name: Optional[str] = None
        self.account_email: Optional[str] = None
        self.last_chrome_status: Optional[ChromeStatus] = None
        self.last_selector_report: Optional[Dict[str, Any]] = None

        # 队列工作台状态
        self.batch_id: str = "desktop_batch_001"
        self.output_dir: str = str(self._default_outputs_dir() / self.batch_id)
        self.tasks: List[TaskItem] = []
        self.task_results: Dict[str, TaskResult] = {}
        self.queue_running: bool = False
        self.queue_halted: bool = False
        self.queue_halt_reason: Optional[str] = None
        self.queue_status_text: str = "就绪 · 严格串行防风控模式"
        self.cooldown_remaining: float = 0.0
        self.busy_message: str = ""

        # 对外给 Agent 使用的独立 REST API 服务
        self.api_server = EmbeddedAPIServer(self.settings, self.selectors, logger=self.logger)

    def _default_outputs_dir(self) -> Path:
        path = resolve_project_path(self.settings.paths.outputs_dir)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def shutdown(self) -> None:
        self.studio.stop.set()
        self._stop_event.set()
        self._login_monitor_stop.set()
        if self.api_server.is_running:
            self.api_server.stop()
        try:
            self.logger.removeHandler(self.log_handler)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 状态快照（供前端轻量轮询渲染）
    # ------------------------------------------------------------------

    def get_snapshot(self) -> Dict[str, Any]:
        # 轻量探测本地 Chrome 9222 端口（不抢占 Playwright 锁）
        url_pats = normalize_selector_list(self.selectors.get("url_patterns", []))
        login_pats = normalize_selector_list(self.selectors.get("login_url_patterns", ["accounts.google.com"]))
        chrome = check_cdp_status(
            self.settings.cdp.endpoint,
            profile_name=self.active_profile,
            url_patterns=url_pats,
            login_patterns=login_pats,
            timeout_seconds=0.8,
        )

        with self._state_lock:
            self.last_chrome_status = chrome
            if not chrome.running:
                self.auth_state = "disconnected"
                self.account_display_name = None
                self.account_email = None
            elif chrome.flow_tab_open and not chrome.login_tab_open:
                self.auth_state = "connected"
            elif chrome.login_tab_open:
                self.auth_state = "waiting_login"
            elif self.auth_state == "disconnected":
                self.auth_state = "waiting_login"

            tasks_view = []
            completed_count = 0
            for task in self.tasks:
                res = self.task_results.get(task.id) or TaskResult(task_id=task.id, status=TaskStatus.PENDING)
                if res.status == TaskStatus.COMPLETED:
                    completed_count += 1
                tasks_view.append(
                    {
                        "task": task.model_dump(mode="json"),
                        "result": res.model_dump(mode="json"),
                    }
                )

            return {
                "ts": utc_now_iso(),
                "project_root": str(PROJECT_ROOT),
                "python_exe": str(PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"),
                "chrome": asdict(chrome),
                "auth": {
                    "state": self.auth_state,
                    "profile": self.active_profile,
                    "profiles": list_profiles(),
                    "display_name": self.account_display_name,
                    "email": self.account_email,
                    "default_url": self.settings.flow.default_url,
                },
                "queue": {
                    "batch_id": self.batch_id,
                    "output_dir": self.output_dir,
                    "running": self.queue_running,
                    "halted": self.queue_halted,
                    "halt_reason": self.queue_halt_reason,
                    "status_text": self.queue_status_text,
                    "cooldown_remaining": self.cooldown_remaining,
                    "completed": completed_count,
                    "total": len(self.tasks),
                    "items": tasks_view,
                },
                "busy_message": self.busy_message,
                "selector_report": self.last_selector_report,
                "api_service": {
                    "running": self.api_server.is_running,
                    "base_url": self.api_server.base_url,
                    "port": self.settings.server.port,
                    "tasks": {k: v.model_dump(mode="json") for k, v in self.api_server.list_tasks().items()},
                },
                "logs": self.log_handler.snapshot()[-160:],
            }

    # ------------------------------------------------------------------
    # App 内「登录 Google Flow」& 自动在电脑上打开 Flow 网页
    # ------------------------------------------------------------------

    def login_or_open_flow(self, force_reopen: bool = False) -> Dict[str, Any]:
        """点击「登录 Google Flow / 打开 Flow 网页」：拉起独立 Chrome 并自动打开/置顶 Flow 页面。"""
        with self._state_lock:
            self.busy_message = "正在电脑上启动独立浏览器并打开 Google Flow 网页..."
            profile = self.active_profile

        try:
            status = launch_isolated_chrome(
                endpoint=self.settings.cdp.endpoint,
                start_url=self.settings.flow.default_url,
                profile_name=profile,
                wait_ready_seconds=8.0,
            )
            if not status.running:
                raise RuntimeError("独立 Chrome 尚未开放 9222 调试端口，请检查是否有其他调试实例占用了该端口。")

            # 若浏览器已在运行，则通过 Playwright 轻量连接确保 Flow 标签页打开并置顶到前台，顺便读取公开账号显示名
            if self._browser_lock.acquire(timeout=2.0):
                try:
                    with BrowserManager(self.settings, self.selectors, logger=self.logger) as browser:
                        page = browser.ensure_flow_page()
                        if force_reopen and not browser.is_login_page(page):
                            browser.bring_to_front(page)
                        else:
                            browser.bring_to_front(page)

                        if not browser.is_login_page(page):
                            acct = extract_visible_account_from_page(page)
                            with self._state_lock:
                                self.auth_state = "connected"
                                if acct.get("display_name") or acct.get("email"):
                                    self.account_display_name = acct.get("display_name")
                                    self.account_email = acct.get("email")
                        else:
                            with self._state_lock:
                                self.auth_state = "waiting_login"
                finally:
                    self._browser_lock.release()

            self._start_login_watcher_async()
            return {"ok": True, "auth_state": self.auth_state, "profile": profile}
        finally:
            with self._state_lock:
                self.busy_message = ""

    def _start_login_watcher_async(self) -> None:
        """用户点击登录后，后台轻量监听最多 3 分钟：一旦登录完成进入 Flow，自动识别当前账号并更新 UI。"""
        self._login_monitor_stop.set()
        self._login_monitor_stop = threading.Event()
        stop_flag = self._login_monitor_stop

        def _watch() -> None:
            deadline = time.monotonic() + 180.0
            url_pats = normalize_selector_list(self.selectors.get("url_patterns", []))
            login_pats = normalize_selector_list(self.selectors.get("login_url_patterns", ["accounts.google.com"]))

            while time.monotonic() < deadline and not stop_flag.is_set():
                time.sleep(2.5)
                if stop_flag.is_set():
                    return
                st = check_cdp_status(
                    self.settings.cdp.endpoint,
                    profile_name=self.active_profile,
                    url_patterns=url_pats,
                    login_patterns=login_pats,
                    timeout_seconds=1.0,
                )
                if not st.running:
                    return
                if st.flow_tab_open and not st.login_tab_open:
                    # 尝试读取一次当前页面的公开头像账号名（不抢占正在运行的队列）
                    if self._browser_lock.acquire(blocking=False):
                        try:
                            with BrowserManager(self.settings, self.selectors, logger=self.logger) as browser:
                                page = browser.ensure_flow_page()
                                if not browser.is_login_page(page):
                                    acct = extract_visible_account_from_page(page)
                                    with self._state_lock:
                                        self.auth_state = "connected"
                                        if acct.get("display_name") or acct.get("email"):
                                            self.account_display_name = acct.get("display_name")
                                            self.account_email = acct.get("email")
                                    self.logger.info("已检测到 Google Flow 登录就绪。")
                                    return
                        except Exception:
                            pass
                        finally:
                            self._browser_lock.release()

        threading.Thread(target=_watch, name="flow-login-watcher", daemon=True).start()

    def refresh_account_identity(self) -> Dict[str, Any]:
        """手动刷新当前接管的 Flow 账号信息（仅内存读取可见头像标签，不读 Cookie）。"""
        if not self._browser_lock.acquire(blocking=False):
            return {"ok": False, "message": "当前浏览器正在执行任务，稍后再刷新。"}
        try:
            with BrowserManager(self.settings, self.selectors, logger=self.logger) as browser:
                page = browser.ensure_flow_page()
                if browser.is_login_page(page):
                    with self._state_lock:
                        self.auth_state = "waiting_login"
                        self.account_display_name = None
                        self.account_email = None
                    return {"ok": True, "auth_state": "waiting_login"}
                acct = extract_visible_account_from_page(page)
                with self._state_lock:
                    self.auth_state = "connected"
                    self.account_display_name = acct.get("display_name")
                    self.account_email = acct.get("email")
                return {"ok": True, "auth_state": "connected", "account": acct}
        finally:
            self._browser_lock.release()

    def switch_profile(self, profile_name: str) -> Dict[str, Any]:
        """切换或新建独立的本地 Chrome 账号 Profile。"""
        safe = sanitize_profile_name(profile_name)
        chrome = check_cdp_status(self.settings.cdp.endpoint, profile_name=self.active_profile)
        if safe != self.active_profile and (chrome.running or self.studio.busy):
            return {"ok": False, "profile": self.active_profile, "profiles": list_profiles(),
                    "note": "请先停止生成并关闭独立浏览器，再切换账号配置。"}
        with self._state_lock:
            changed = safe != self.active_profile
            self.active_profile = safe
            if changed:
                self.account_display_name = None
                self.account_email = None
        note = ""
        return {"ok": True, "profile": safe, "profiles": list_profiles(), "note": note}

    # ------------------------------------------------------------------
    # 任务管理与串行队列执行
    # ------------------------------------------------------------------

    def _next_task_id(self) -> str:
        existing = {t.id for t in self.tasks}
        idx = len(self.tasks) + 1
        while f"clip_{idx:03d}" in existing:
            idx += 1
        return f"clip_{idx:03d}"

    def add_task(self, req: AddTaskRequest) -> TaskItem:
        with self._state_lock:
            tid = (req.id or "").strip() or self._next_task_id()
            if any(t.id == tid for t in self.tasks):
                raise ValueError(f"任务 ID 已存在: {tid}")
            task = TaskItem(
                id=tid,
                prompt=req.prompt,
                mode=req.mode,
                aspect_ratio=req.aspect_ratio,
                reference_images=req.reference_images,
            )
            self.tasks.append(task)
            self.task_results[task.id] = TaskResult(task_id=task.id, status=TaskStatus.PENDING)
            return task

    def delete_task(self, task_id: str) -> None:
        with self._state_lock:
            if self.queue_running:
                raise RuntimeError("队列运行中无法删除任务，请先点击停止。")
            self.tasks = [t for t in self.tasks if t.id != task_id]
            self.task_results.pop(task_id, None)

    def clear_tasks(self) -> None:
        with self._state_lock:
            if self.queue_running:
                raise RuntimeError("队列运行中无法清空，请先点击停止。")
            self.tasks.clear()
            self.task_results.clear()
            self.queue_halted = False
            self.queue_halt_reason = None
            self.queue_status_text = "队列已清空"

    def load_batch_from_file(self, path: Path) -> Dict[str, Any]:
        batch = BatchConfig.model_validate(json.loads(path.read_text(encoding="utf-8")))
        out_dir = self._default_outputs_dir() / batch.batch_id
        with self._state_lock:
            self.batch_id = batch.batch_id
            self.output_dir = str(out_dir)
            self.tasks = list(batch.tasks)
            self.task_results = {t.id: TaskResult(task_id=t.id, status=TaskStatus.PENDING) for t in self.tasks}
            state_file = out_dir / "batch_state.json"
            if state_file.exists():
                try:
                    raw = json.loads(state_file.read_text(encoding="utf-8"))
                    for tid, res in raw.get("tasks", {}).items():
                        if tid in self.task_results:
                            self.task_results[tid] = TaskResult.model_validate(res)
                except Exception:
                    pass
            self.queue_status_text = f"已载入批次 [{batch.batch_id}]，共 {len(self.tasks)} 条任务"
        return {"batch_id": batch.batch_id, "count": len(self.tasks), "output_dir": str(out_dir)}

    def export_batch_to_file(self, path: Path, batch_id: str, save_screenshot: bool) -> Path:
        with self._state_lock:
            if not self.tasks:
                raise ValueError("当前队列为空，无法导出。")
            batch = BatchConfig(
                batch_id=batch_id or self.batch_id,
                save_screenshot=save_screenshot,
                delay_range_seconds=self.settings.humanize.inter_task_delay_seconds,
                max_retries=self.settings.queue.max_retries,
                tasks=list(self.tasks),
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(batch.model_dump(mode="json"), ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def start_batch_async(self, req: RunQueueRequest) -> None:
        with self._state_lock:
            if not self.tasks:
                raise ValueError("请先添加至少一条任务，或加载示例任务。")
            batch = BatchConfig(
                batch_id=req.batch_id.strip() or self.batch_id,
                save_screenshot=req.save_screenshot,
                delay_range_seconds=self.settings.humanize.inter_task_delay_seconds,
                max_retries=self.settings.queue.max_retries,
                tasks=list(self.tasks),
            )
            out_dir = Path(req.output_dir.strip()) if req.output_dir else (self._default_outputs_dir() / batch.batch_id)
            self.batch_id = batch.batch_id
            self.output_dir = str(out_dir)

        self._launch_queue_worker(batch=batch, output_dir=out_dir, resume=req.resume)

    def start_single_async(self, req: RunSingleRequest) -> TaskItem:
        task = self.add_task(
            AddTaskRequest(
                id=req.id,
                prompt=req.prompt,
                mode=req.mode,
                aspect_ratio=req.aspect_ratio,
                reference_images=req.reference_images,
            )
        )
        out_dir = Path(req.output_dir.strip()) if req.output_dir else (self._default_outputs_dir() / self.batch_id)
        batch = BatchConfig(
            batch_id=f"single_{task.id}",
            save_screenshot=req.save_screenshot,
            delay_range_seconds=self.settings.humanize.inter_task_delay_seconds,
            max_retries=self.settings.queue.max_retries,
            tasks=[task],
        )
        self._launch_queue_worker(batch=batch, output_dir=out_dir, resume=False)
        return task

    def _launch_queue_worker(self, batch: BatchConfig, output_dir: Path, resume: bool) -> None:
        if not self._browser_lock.acquire(blocking=False):
            raise RuntimeError("当前已有浏览器任务或选择器扫描正在运行，请等待完成。")

        self._stop_event.clear()
        with self._state_lock:
            self.queue_running = True
            self.queue_halted = False
            self.queue_halt_reason = None
            self.cooldown_remaining = 0.0
            self.queue_status_text = f"正在串行执行批次 [{batch.batch_id}]..."

        def _on_event(kind: str, payload: Dict[str, Any]) -> None:
            with self._state_lock:
                if kind == "batch_initialized":
                    for tid, res in payload["state"].get("tasks", {}).items():
                        self.task_results[tid] = TaskResult.model_validate(res)
                elif kind == "task_updated":
                    res = TaskResult.model_validate(payload["result"])
                    self.task_results[res.task_id] = res
                    self.cooldown_remaining = 0.0
                    self.queue_status_text = f"正在处理 [{res.task_id}] ({payload.get('index')}/{payload.get('total')})"
                elif kind == "cooldown_tick":
                    self.cooldown_remaining = float(payload.get("remaining_seconds", 0.0))
                    label = "防风控随机休眠" if payload.get("reason") == "inter_task_delay" else "重试退避等待"
                    self.queue_status_text = f"{label}：剩余 {self.cooldown_remaining:.0f} 秒"
                elif kind == "batch_halted":
                    self.queue_halted = True
                    self.queue_halt_reason = payload.get("reason")
                    self.queue_status_text = f"已触发安全熔断：{self.queue_halt_reason}"
                elif kind == "batch_stopped":
                    self.queue_status_text = "已安全停止（断点已保存，可随时续跑）"

        def _worker() -> None:
            try:
                # 若尚未打开独立 Chrome，先自动帮用户拉起
                st = check_cdp_status(self.settings.cdp.endpoint, profile_name=self.active_profile)
                if not st.running:
                    launch_isolated_chrome(
                        endpoint=self.settings.cdp.endpoint,
                        start_url=self.settings.flow.default_url,
                        profile_name=self.active_profile,
                    )
                with BrowserManager(self.settings, self.selectors, logger=self.logger) as browser:
                    driver = FlowDriver(
                        browser_manager=browser,
                        settings=self.settings,
                        selectors=self.selectors,
                        logger=self.logger,
                        interactive=False,
                    )
                    runner = QueueRunner(
                        driver=driver,
                        settings=self.settings,
                        logger=self.logger,
                        on_event=_on_event,
                        stop_event=self._stop_event,
                    )
                    state = runner.run_batch(batch=batch, output_dir=output_dir, resume=resume)
                    with self._state_lock:
                        if not state.halted and not self._stop_event.is_set():
                            done = sum(1 for v in state.tasks.values() if v.status == TaskStatus.COMPLETED)
                            self.queue_status_text = f"执行完成（{done}/{len(state.tasks)}），成片目录：{output_dir}"
            except Exception as exc:
                self.logger.error("队列运行异常: %s", exc)
                with self._state_lock:
                    self.queue_halted = True
                    self.queue_halt_reason = str(exc)
                    self.queue_status_text = f"执行中止：{exc}"
            finally:
                with self._state_lock:
                    self.queue_running = False
                    self.cooldown_remaining = 0.0
                self._browser_lock.release()

        threading.Thread(target=_worker, name="desktop-queue-worker", daemon=True).start()

    def stop_queue(self) -> None:
        self._stop_event.set()
        with self._state_lock:
            self.queue_status_text = "正在安全停止，等待当前步骤收尾..."
        self.logger.warning("收到用户安全停止队列指令。")

    # ------------------------------------------------------------------
    # 选择器校准与设置保存
    # ------------------------------------------------------------------

    def check_selectors(self, dump_dom: bool = True) -> Dict[str, Any]:
        if not self._browser_lock.acquire(blocking=False):
            raise RuntimeError("当前浏览器正忙，请等待任务结束后再检测选择器。")
        with self._state_lock:
            self.busy_message = "正在扫描当前 Google Flow 页面选择器..."
        try:
            with BrowserManager(self.settings, self.selectors, logger=self.logger) as browser:
                driver = FlowDriver(
                    browser_manager=browser,
                    settings=self.settings,
                    selectors=self.selectors,
                    logger=self.logger,
                    interactive=False,
                )
                report = driver.check_selectors(dump_dom=dump_dom)
                if not report.is_login_page:
                    acct = extract_visible_account_from_page(browser.page)
                    with self._state_lock:
                        self.auth_state = "connected"
                        if acct.get("display_name") or acct.get("email"):
                            self.account_display_name = acct.get("display_name")
                            self.account_email = acct.get("email")
                report_dict = report.model_dump(mode="json")
                report_dict["critical_ok"] = report.critical_ok
                with self._state_lock:
                    self.last_selector_report = report_dict
                return report_dict
        finally:
            with self._state_lock:
                self.busy_message = ""
            self._browser_lock.release()

    def update_selectors(self, new_selectors: Dict[str, Any]) -> str:
        import shutil
        target = resolve_project_path(self.settings.paths.selectors_file)
        if target.exists():
            backup = target.with_suffix(".json.bak")
            shutil.copyfile(target, backup)
            if backup.read_bytes() != target.read_bytes():
                raise ValueError("适配配置备份未通过校验")
        saved = save_selectors(new_selectors, self.settings.paths.selectors_file)
        with self._state_lock:
            self.selectors = new_selectors
        self.logger.info("选择器配置已保存并热生效: %s", saved)
        return str(saved)

    def update_settings(self, raw_settings: Dict[str, Any]) -> str:
        validated = AppSettings.model_validate(raw_settings)
        saved = save_settings(validated, self.config_path)
        with self._state_lock:
            self.settings = validated
            self.selectors = load_selectors(validated.paths.selectors_file)
        self.logger.setLevel(getattr(logging, validated.logging.level.upper(), logging.INFO))
        self.logger.info("全局配置已保存并热生效: %s", saved)
        return str(saved)

    def toggle_api_service(self) -> Dict[str, Any]:
        if self.api_server.is_running:
            self.api_server.stop()
        else:
            self.api_server.start(settings=self.settings, selectors=self.selectors)
        return {"running": self.api_server.is_running, "base_url": self.api_server.base_url}


def create_desktop_fastapi(manager: DesktopStateManager) -> FastAPI:
    """构建仅供本机桌面 WebView2 窗口访问的 FastAPI 应用。"""
    app = FastAPI(title="Flow Local Bridge Desktop Backend", docs_url=None, redoc_url=None)
    app.state.manager = manager

    if UI_WEB_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(UI_WEB_DIR)), name="static")

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(UI_WEB_DIR / "index.html")

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        from fastapi.responses import Response
        host = request.url.hostname
        origin = request.headers.get("origin")
        if host not in ("127.0.0.1", "localhost") and not (host == "testserver" and request.client and request.client.host == "testclient") or (
            origin and origin != f"http://{request.headers.get('host')}"
        ):
            return Response(status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/studio")
    def studio_state():
        return dict(**manager.studio.snapshot(), auth=manager.get_snapshot()["auth"])

    @app.post("/studio")
    def studio_command(cmd: Dict[str, Any]):
        try:
            manager.studio.command(cmd)
            return {"ok": True}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(400, "操作失败，请检查项目文件和目录权限") from exc

    @app.get("/media")
    def studio_media(project: str, file: str):
        studio = manager.studio
        with studio.lock:
            if project == studio.name and any(
                file in (v["file"], v["shot"]) for r in studio.data["rows"] for v in r["versions"]
            ):
                try:
                    return FileResponse(studio.media(file))
                except (ValueError, OSError):
                    pass
        raise HTTPException(404)

    @app.get("/ui/api/state")
    def api_state() -> Dict[str, Any]:
        return manager.get_snapshot()

    @app.post("/ui/api/auth/login")
    def api_auth_login() -> Dict[str, Any]:
        try:
            return manager.login_or_open_flow(force_reopen=False)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/ui/api/auth/open-flow")
    def api_auth_open_flow() -> Dict[str, Any]:
        try:
            return manager.login_or_open_flow(force_reopen=True)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/ui/api/auth/refresh-account")
    def api_refresh_account() -> Dict[str, Any]:
        try:
            return manager.refresh_account_identity()
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/ui/api/auth/switch-profile")
    def api_switch_profile(req: SwitchProfileRequest) -> Dict[str, Any]:
        return manager.switch_profile(req.profile_name)

    @app.post("/ui/api/tasks/add")
    def api_add_task(req: AddTaskRequest) -> Dict[str, Any]:
        try:
            task = manager.add_task(req)
            return {"ok": True, "task": task.model_dump(mode="json")}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/ui/api/tasks/{task_id}")
    def api_delete_task(task_id: str) -> Dict[str, Any]:
        try:
            manager.delete_task(task_id)
            return {"ok": True}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/ui/api/tasks/clear")
    def api_clear_tasks() -> Dict[str, Any]:
        try:
            manager.clear_tasks()
            return {"ok": True}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/ui/api/tasks/load-sample")
    def api_load_sample() -> Dict[str, Any]:
        sample = PROJECT_ROOT / "examples" / "sample_tasks.json"
        if not sample.exists():
            raise HTTPException(status_code=404, detail=f"未找到示例文件: {sample}")
        try:
            return manager.load_batch_from_file(sample)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/ui/api/tasks/import-path")
    def api_import_path(req: LoadBatchPathRequest) -> Dict[str, Any]:
        try:
            return manager.load_batch_from_file(Path(req.path))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/ui/api/tasks/export-path")
    def api_export_path(req: ExportBatchPathRequest) -> Dict[str, Any]:
        try:
            saved = manager.export_batch_to_file(Path(req.path), req.batch_id, req.save_screenshot)
            return {"ok": True, "path": str(saved)}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/ui/api/tasks/run-queue")
    def api_run_queue(req: RunQueueRequest) -> Dict[str, Any]:
        try:
            manager.start_batch_async(req)
            return {"ok": True}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/ui/api/tasks/run-single")
    def api_run_single(req: RunSingleRequest) -> Dict[str, Any]:
        try:
            task = manager.start_single_async(req)
            return {"ok": True, "task_id": task.id}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/ui/api/tasks/stop")
    def api_stop_queue() -> Dict[str, Any]:
        manager.stop_queue()
        return {"ok": True}

    @app.get("/ui/api/selectors")
    def api_get_selectors() -> Dict[str, Any]:
        return {"selectors": load_selectors(manager.settings.paths.selectors_file)}

    @app.post("/ui/api/selectors/check")
    def api_check_selectors(req: CheckSelectorsRequest) -> Dict[str, Any]:
        try:
            return manager.check_selectors(dump_dom=req.dump_dom)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/ui/api/selectors/save")
    def api_save_selectors(req: SaveSelectorsRequest) -> Dict[str, Any]:
        try:
            saved = manager.update_selectors(req.selectors)
            return {"ok": True, "path": saved}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/ui/api/settings")
    def api_get_settings() -> Dict[str, Any]:
        return {"settings": json.loads(manager.settings.model_dump_json())}

    @app.post("/ui/api/settings/save")
    def api_save_settings(req: SaveSettingsRequest) -> Dict[str, Any]:
        try:
            saved = manager.update_settings(req.settings)
            return {"ok": True, "path": saved}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/ui/api/service/toggle")
    def api_toggle_service() -> Dict[str, Any]:
        try:
            return manager.toggle_api_service()
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/ui/api/logs/clear")
    def api_clear_logs() -> Dict[str, Any]:
        manager.log_handler.clear()
        return {"ok": True}

    @app.post("/ui/api/system/open-path")
    def api_open_path(req: OpenPathRequest) -> Dict[str, Any]:
        target = Path(req.path)
        if not target.exists():
            if not target.suffix:
                target.mkdir(parents=True, exist_ok=True)
            else:
                raise HTTPException(status_code=404, detail=f"本地路径不存在: {target}")
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        return {"ok": True}

    return app


def pick_free_local_port() -> int:
    """在 127.0.0.1 上分配一个临时空闲端口，仅用于桌面窗口本地渲染通信。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class DesktopLocalServer:
    """托管桌面窗口专属 127.0.0.1 本地 HTTP 后端线程。"""

    def __init__(self, manager: DesktopStateManager) -> None:
        self.manager = manager
        self.host = validate_local_host("127.0.0.1")
        self.port = pick_free_local_port()
        self._server: Any = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> str:
        import uvicorn

        app = create_desktop_fastapi(self.manager)
        config = uvicorn.Config(
            app=app,
            host=self.host,
            port=self.port,
            log_level="warning",
            log_config=None,
        )
        self._server = uvicorn.Server(config)
        self._server.install_signal_handlers = lambda: None
        self._thread = threading.Thread(target=self._server.run, name="desktop-ui-server", daemon=True)
        self._thread.start()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if getattr(self._server, "started", False):
                return self.url
            time.sleep(0.05)
        return self.url

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        self.manager.shutdown()
