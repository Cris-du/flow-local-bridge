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
import struct
import tempfile
import threading
import time
from collections import deque
from dataclasses import asdict
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from .studio import Studio
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src.browser_manager import BrowserConnectionError, BrowserManager, LoginRequiredError, ProfileSettings
from src import flow_sync
from src.chrome_launcher import (
    ChromeStatus,
    ProfileOwnershipError,
    activate_or_open_flow,
    check_cdp_status,
    extract_visible_account_from_page,
    get_profile_dir,
    idle_chrome_status,
    launch_isolated_chrome,
    list_profiles,
    require_profile_chrome,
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

class ProfileRequest(BaseModel):
    profile: Optional[str] = None
    profile_revision: Optional[int] = None


class SwitchProfileRequest(ProfileRequest):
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


class CheckSelectorsRequest(ProfileRequest):
    dump_dom: bool = True


class SaveSelectorsRequest(BaseModel):
    selectors: Dict[str, Any]


class SaveSettingsRequest(BaseModel):
    settings: Dict[str, Any]


class OpenPathRequest(BaseModel):
    path: str


def _display_name(value: Any) -> Optional[str]:
    if not isinstance(value, str) or any(c in value for c in ("@", "://", "\n", "\r")):
        return None
    return value.strip()[:80] or None


def _read_session(profile: str) -> tuple[bool, Optional[str]]:
    path = get_profile_dir(profile, create=False) / ".flow_session_meta.json"
    if path.is_symlink():
        return False, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("logged_in") is True:
            return True, _display_name(data.get("display_name"))
    except (OSError, ValueError):
        pass
    return False, None


def _save_session(profile: str, logged_in: bool, name: Optional[str]) -> None:
    folder = get_profile_dir(profile)
    target = folder / ".flow_session_meta.json"
    data = {"logged_in": logged_in, "display_name": _display_name(name) if logged_in else None,
            "updated_at": utc_now_iso()}
    tmp = tempfile.NamedTemporaryFile(dir=folder, mode="w", encoding="utf-8", delete=False)
    try:
        with tmp:
            json.dump(data, tmp, ensure_ascii=False)
        os.replace(tmp.name, target)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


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
        self._open_lock = threading.Lock()
        self.studio = Studio(self)
        self._stop_event = threading.Event()
        self._login_monitor_stop = threading.Event()
        self._login_wake = threading.Event()
        self._login_thread: Optional[threading.Thread] = None
        self._profile_revision = 0
        self._next_identity_check = 0.0
        self._session_dirty = False

        # 本地标记仅表示上次在此 Profile 中看到了已登录的工作区。
        self.active_profile: str = "default"
        self._saved, self.account_display_name = _read_session(self.active_profile)
        self.auth_state = "saved" if self._saved else "disconnected"
        self.last_chrome_status = idle_chrome_status(self.settings.cdp.endpoint, self.active_profile)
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
        self._login_wake.set()
        if self._login_thread is not None:
            self._login_thread.join(timeout=2.0)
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
        # 轮询只读取 watcher 的快照，网页加载和账号识别不占用 HTTP 请求。
        with self._state_lock:
            chrome = asdict(self.last_chrome_status)
            chrome.pop("target_id")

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
                "chrome": chrome,
                "auth": {
                    "state": self.auth_state,
                    "profile": self.active_profile,
                    "profile_revision": self._profile_revision,
                    "profiles": list_profiles(),
                    "display_name": self.account_display_name,
                    "email": None,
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

    def _probe_chrome(self, profile: str, timeout: float = 0.8) -> ChromeStatus:
        return check_cdp_status(
            self.settings.cdp.endpoint, profile_name=profile,
            url_patterns=normalize_selector_list(self.selectors.get("url_patterns")),
            login_patterns=normalize_selector_list(self.selectors.get("login_url_patterns")),
            timeout_seconds=timeout,
        )

    def _checked_chrome(self, profile: Optional[str] = None) -> ChromeStatus:
        """不依赖登录标记。只有确认端口空闲时才允许后续冷启动。"""
        if profile is None:
            profile = self.active_profile
        status = self._probe_chrome(profile)
        self._validate_profile_status(status, profile)
        return status

    def _validate_profile_status(self, status: ChromeStatus, profile: str) -> None:
        if (status.profile_name != profile or profile != self.active_profile
                or status.endpoint != self.settings.cdp.endpoint):
            raise ProfileOwnershipError()
        if status.running:
            require_profile_chrome(status)
        if status.error:
            raise BrowserConnectionError(status.error + "，请稍后重试。")

    def _reserve_browser(self) -> ChromeStatus:
        """先锁定所选配置再校验，校验失败时不入队、不启动后台任务。"""
        if not self._browser_lock.acquire(blocking=False):
            raise BrowserConnectionError("当前浏览器正忙，请等待任务结束后再试。")
        try:
            return self._checked_chrome()
        except BaseException:
            self._browser_lock.release()
            raise

    def login_or_open_flow(self, force_reopen: bool = False, *, profile=None, profile_revision=None) -> Dict[str, Any]:
        """两个按钮均复用匹配的标签页。冷启动只等本地调试端口。"""
        if not self._open_lock.acquire(blocking=False):
            raise RuntimeError("独立浏览器正在打开或切换配置，请稍候。")
        try:
            self.require_profile(profile, profile_revision)
            profile = self.active_profile
            with self._state_lock:
                self.busy_message = "正在打开独立 Chrome…"
            status = self._checked_chrome()
            if status.running:
                front = activate_or_open_flow(status, self.settings.flow.default_url)
                message = "已打开 Flow 网页。" if front else "已打开网页，请切换到独立 Chrome。"
            else:
                status = launch_isolated_chrome(
                    endpoint=self.settings.cdp.endpoint, start_url=self.settings.flow.default_url,
                    profile_name=profile, wait_ready_seconds=12.0,
                )
                if not status.running:
                    raise BrowserConnectionError("独立 Chrome 调试端口未就绪。请先打开独立 Chrome，在 Flow 网页完成登录后重试")
                self._validate_profile_status(status, profile)
                message = "已在电脑打开独立 Chrome，请完成登录或直接使用"
            self._start_login_watcher_async()
            return {"ok": True, "auth_state": self.auth_state, "profile": profile, "message": message}
        except (RuntimeError, FileNotFoundError):
            raise
        except Exception as exc:
            self.logger.error("独立 Chrome 启动或激活失败 (%s)", type(exc).__name__)
            raise RuntimeError("无法打开独立 Chrome，请检查安装位置和独立目录权限。") from exc
        finally:
            with self._state_lock:
                self.busy_message = ""
            self._open_lock.release()

    def _start_login_watcher_async(self) -> None:
        """只保留一个监测线程，打开、切换、刷新均唤醒它。"""
        with self._state_lock:
            if self._login_monitor_stop.is_set():
                return
            if self._login_thread and self._login_thread.is_alive():
                self._login_wake.set()
                return
            self._login_thread = threading.Thread(
                target=self._watch_login, name="flow-login-watcher", daemon=True,
            )
            self._login_thread.start()

    def _watch_login(self) -> None:
        while not self._login_monitor_stop.is_set():
            force = self._login_wake.is_set()
            self._login_wake.clear()
            try:
                self._observe_login(force)
            except Exception as exc:
                self.logger.warning("独立 Chrome 状态暂不可用 (%s)", type(exc).__name__)
            if not self._login_monitor_stop.is_set():
                self._login_wake.wait(2.5)

    def _visible_identity(self) -> Optional[Dict[str, Any]]:
        # 观测端有独立的只读连接，不占用任务锁；任务运行中不额外连接。
        if self._browser_lock.locked() or self._login_monitor_stop.is_set():
            return None
        with BrowserManager(self.settings, self.selectors, logger=self.logger,
                            profile_name=self.active_profile, observe_only=True) as browser:
            page = browser.find_flow_page()
            if page is None:
                return None
            identity = extract_visible_account_from_page(page)
            # 未显示头像的工作区须同时存在可见输入区与生成控件。
            if not identity.get("logged_in"):
                identity["logged_in"] = all(
                    browser.count_visible(page, self.selectors.get(key, []))
                    for key in ("prompt_input", "generate_button")
                )
            return identity

    def _observe_login(self, force: bool = False) -> None:
        with self._state_lock:
            profile, revision = self.active_profile, self._profile_revision
            previous = self.last_chrome_status
        status = self._checked_chrome(profile)
        identity = None
        login = status.login_tab_open
        if status.running and status.flow_tab_open and not login and (
            force or not previous.flow_tab_open or previous.login_tab_open
            or status.target_id != previous.target_id or time.monotonic() >= self._next_identity_check
        ):
            try:
                identity = self._visible_identity()
            except Exception as exc:
                self.logger.debug("页面切换中，稍后再检查 (%s)", type(exc).__name__)

        with self._state_lock:
            if (self._login_monitor_stop.is_set() or revision != self._profile_revision
                    or status.endpoint != self.settings.cdp.endpoint):
                return
            self.last_chrome_status = status
            if identity is not None:
                self._next_identity_check = time.monotonic() + (45 if identity.get("logged_in") else 5)
            if not status.running or not (status.login_tab_open or status.flow_tab_open):
                self.auth_state = "saved" if self._saved else "disconnected"
            elif login:
                self.auth_state = "waiting_login"
                self._remember_login(False, None)
            elif identity and identity.get("logged_in"):
                self.auth_state = "connected"
                self._remember_login(True, _display_name(identity.get("display_name")) or self.account_display_name)
            elif identity or not self._saved:
                self.auth_state = "waiting_login"
            if self._session_dirty:
                try:
                    _save_session(profile, self._saved, self.account_display_name)
                    self._session_dirty = False
                except OSError:
                    self.logger.warning("无法保存本地状态，请检查独立浏览器目录权限。")

    def _remember_login(self, logged_in: bool, name: Optional[str]) -> None:
        """仅在已确认的账号状态发生改变时写入三个非敏感字段。"""
        if (self._saved, self.account_display_name) == (logged_in, name):
            return
        self._saved, self.account_display_name = logged_in, name
        self._session_dirty = True

    def refresh_account_identity(self) -> Dict[str, Any]:
        self._checked_chrome()
        self._start_login_watcher_async()
        return {"ok": True, "auth_state": self.auth_state, "message": "正在刷新 Flow 状态。"}

    def require_profile(self, profile=None, profile_revision=None) -> None:
        """调用方持有阻止切换的锁。配置切回原名时，旧请求仍不能复用。"""
        if ((profile is not None and profile != self.active_profile)
                or (profile_revision is not None and profile_revision != self._profile_revision)):
            raise ProfileOwnershipError()

    def switch_profile(self, profile_name: str, *, profile=None, profile_revision=None) -> Dict[str, Any]:
        safe = sanitize_profile_name(profile_name)
        with self.studio.lock, self._open_lock:
            self.require_profile(profile, profile_revision)
            if safe != self.active_profile:
                def blocked(note: str) -> Dict[str, Any]:
                    return {"ok": False, "profile": self.active_profile, "profiles": list_profiles(),
                            "note": note}

                busy = "请先停止同步或生成并关闭独立浏览器，再切换账号配置。"
                if not self._browser_lock.acquire(blocking=False):
                    return blocked(busy)
                try:
                    if self._checked_chrome().running or any(
                        t.status in (TaskStatus.PENDING, TaskStatus.RUNNING)
                        for t in self.api_server.list_tasks().values()
                    ):
                        return blocked(busy)
                    get_profile_dir(safe)
                    with self._state_lock:
                        self._profile_revision += 1
                        self.last_selector_report = None
                        self.busy_message = ""
                        self.log_handler.clear()
                        self._next_identity_check = 0.0
                        self._session_dirty = False
                        self.active_profile = safe
                        if self.studio.data.get("source") == "flow":
                            self.studio.clear_selection()
                        else:
                            self.studio.sync_progress = self.studio.sync_result = None
                        if isinstance(self.api_server.settings, ProfileSettings):
                            self.api_server.settings.active_profile = safe
                        self._saved, self.account_display_name = _read_session(safe)
                        self.auth_state = "saved" if self._saved else "disconnected"
                        self.last_chrome_status = idle_chrome_status(self.settings.cdp.endpoint, safe)
                except BrowserConnectionError as exc:
                    return blocked(str(exc))
                finally:
                    self._browser_lock.release()
                self._start_login_watcher_async()
        return {"ok": True, "profile": safe, "profiles": list_profiles(), "note": ""}

    def flow_action(self, cmd):
        """只由用户点击发起。目标仅从已核验的本地项目读取，不接受调用方传入地址。"""
        studio = self.studio
        op = cmd["op"]
        if op not in ("sync_projects", "sync_project_media", "open_project") or any(
            key in cmd for key in ("url", "remote_url", "remote_id", "remote_profile")
        ):
            raise ValueError("请从项目列表选择同步目标")
        release_browser = False
        try:
            with studio.lock:
                if studio.busy or studio.syncing:
                    raise flow_sync.SyncError("请等待当前操作完成")
                self.require_profile(cmd.get("profile"), cmd.get("profile_revision"))
                profile, revision = self.active_profile, self._profile_revision
                binding = studio.binding()
                if op != "sync_projects" and (not studio.name or studio.name != cmd.get("project")
                                              or binding.source != "flow"):
                    raise flow_sync.SyncError("请选择当前配置中的 Flow 项目")
                # 预留失败由 _reserve_browser 清理。成功后直到线程启动，释放责任在本调用。
                status = self._reserve_browser()
                release_browser = True
                studio.syncing = True
                progress = studio.begin_media_sync() if op == "sync_project_media" else None
            # 唤起会获取 _open_lock，必须先退出 studio.lock。启动后再次核验归属和登录页。
            if not status.running:
                self._ensure_profile_browser()
            self._check_sync_browser(profile, revision)
            if progress is not None:
                with studio.lock:
                    if studio.sync_progress is not progress or studio.binding() != binding:
                        raise flow_sync.SyncError("项目已变更，请重新同步")
                    studio.worker = threading.Thread(
                        target=self._sync_media_worker, args=(binding, studio.name, profile, revision, progress),
                        name="flow-media-sync", daemon=True,
                    )
                    studio.worker.start()
                    release_browser = False
                return {"started": True}
            with BrowserManager(self.settings, self.selectors, logger=self.logger,
                                profile_name=profile, observe_only=True) as browser:
                if op == "sync_projects":
                    projects = flow_sync.sync_projects(browser, profile)
                    browser.connect()
                    result = studio.merge_projects(projects)
                    # 项目列表还保留旧缓存，自动选择只匹配本次实际读取的项目。
                    return dict(**result, synced_ids=[p.remote_id for p in projects])
                page = flow_sync.project_page(browser, binding.remote_url)
                browser.bring_to_front(page)
                return {}
        except BrowserConnectionError:
            raise
        except (LoginRequiredError, flow_sync.SyncError) as exc:
            raise ValueError(str(exc)) from None
        except Exception:
            # Playwright 异常可能包含页面文字或导航地址，不进入日志或 API。
            raise ValueError("未能完成 Flow 操作。请检查登录、页面适配和本地目录，已入库的素材会保留") from None
        finally:
            if release_browser:
                with studio.lock:
                    studio.sync_progress = None
                    studio.syncing = False
                    self._browser_lock.release()

    def _check_sync_browser(self, profile, revision):
        self.require_profile(profile, revision)
        status = self._checked_chrome(profile)
        if not status.running or status.login_tab_open:
            raise BrowserConnectionError("请先打开独立 Chrome，在 Flow 网页完成登录后重试")

    def _sync_media_worker(self, binding, project, profile, revision, progress):
        """Playwright 连接和页面句柄只能由本线程创建、使用、断开。"""
        studio = self.studio
        error = ""
        result = {}

        try:
            def update(counts):
                with studio.lock:
                    progress.update(counts)

            with studio.lock:
                if studio.sync_progress is not progress or studio.name != project or studio.binding() != binding:
                    return
                folder = studio.folder
            receiver = studio.media_receiver(stop_event=studio.stop)
            if studio.stop.is_set():
                return
            self._check_sync_browser(profile, revision)
            with BrowserManager(self.settings, self.selectors, logger=self.logger,
                                profile_name=profile, observe_only=False) as browser:
                result = flow_sync.sync_project_media(
                    browser, binding.remote_url, folder, receiver, stop_event=studio.stop, on_progress=update
                )
        except ProfileOwnershipError:
            error = "无法确认独立 Chrome 属于当前配置，已停止同步"
        except (BrowserConnectionError, LoginRequiredError):
            error = "请检查独立 Chrome 连接，在 Flow 网页完成登录后重试"
        except flow_sync.SyncError as exc:
            error = str(exc)
        except Exception:
            # 不向日志或界面转发可能带有页面内容、文件名或下载地址的异常。
            error = "素材同步未完成，请检查登录、页面适配和本地目录，已入库的素材会保留"
        finally:
            with studio.lock:
                try:
                    if (studio.sync_progress is progress and studio.name == project
                            and (self.active_profile, self._profile_revision) == (profile, revision)):
                        counts = {key: result.get(key, progress[key])
                                  for key in ("saved_images", "saved_videos", "skipped", "failed")}
                        studio.sync_result = dict(
                            id=progress["id"], project=project, profile_revision=revision, **counts,
                            saved=counts["saved_images"] + counts["saved_videos"],
                            stopped=studio.stop.is_set() or result.get("stopped", False),
                            error=error, limit=result.get("limit", flow_sync.MAX_MEDIA),
                        )
                finally:
                    studio.sync_progress = None
                    studio.syncing = False
                    self._browser_lock.release()

    def _ensure_profile_browser(self) -> None:
        """后台真正执行时再次核验，覆盖排队、冷却和重试期间的端口变化。"""
        try:
            if not self._checked_chrome().running:
                self.login_or_open_flow()
        except BrowserConnectionError:
            raise
        except Exception as exc:
            raise BrowserConnectionError("请检查当前账号配置和独立 Chrome 端口。") from exc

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
        self._reserve_browser()
        with self._state_lock:
            self.batch_id = batch.batch_id
            self.output_dir = str(out_dir)

        self._launch_queue_worker(batch=batch, output_dir=out_dir, resume=req.resume)

    def start_single_async(self, req: RunSingleRequest) -> TaskItem:
        self._reserve_browser()
        try:
            task = self.add_task(AddTaskRequest.model_validate(req.model_dump()))
            out_dir = Path(req.output_dir.strip()) if req.output_dir else (self._default_outputs_dir() / self.batch_id)
            batch = BatchConfig(
                batch_id=f"single_{task.id}",
                save_screenshot=req.save_screenshot,
                delay_range_seconds=self.settings.humanize.inter_task_delay_seconds,
                max_retries=self.settings.queue.max_retries,
                tasks=[task],
            )
        except Exception:
            self._browser_lock.release()
            raise
        self._launch_queue_worker(batch=batch, output_dir=out_dir, resume=False)
        return task

    def _launch_queue_worker(self, batch: BatchConfig, output_dir: Path, resume: bool) -> None:
        # 入口已经校验并持有 _browser_lock，工作线程负责释放。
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
                self._ensure_profile_browser()
                with BrowserManager(self.settings, self.selectors, logger=self.logger,
                                    profile_name=self.active_profile) as browser:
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

        try:
            threading.Thread(target=_worker, name="desktop-queue-worker", daemon=True).start()
        except Exception:
            with self._state_lock:
                self.queue_running = False
            self._browser_lock.release()
            raise

    def stop_queue(self) -> None:
        self._stop_event.set()
        with self._state_lock:
            self.queue_status_text = "正在安全停止，等待当前步骤收尾..."
        self.logger.warning("收到用户安全停止队列指令。")

    # ------------------------------------------------------------------
    # 选择器校准与设置保存
    # ------------------------------------------------------------------

    def check_selectors(self, dump_dom: bool = True, *, profile=None, profile_revision=None) -> Dict[str, Any]:
        with self._state_lock:
            self.require_profile(profile, profile_revision)
            profile, revision = self.active_profile, self._profile_revision
        status = self._reserve_browser()
        try:
            with self._state_lock:
                self.require_profile(profile, revision)
                self.busy_message = "正在扫描当前 Google Flow 页面选择器..."
                self.last_selector_report = None
            if not status.running:
                raise BrowserConnectionError("请先打开当前配置的独立 Chrome，再检测选择器。")
            with BrowserManager(self.settings, self.selectors, logger=self.logger,
                                profile_name=profile) as browser:
                driver = FlowDriver(
                    browser_manager=browser,
                    settings=self.settings,
                    selectors=self.selectors,
                    logger=self.logger,
                    interactive=False,
                )
                report = driver.check_selectors(dump_dom=dump_dom)
                if not self._checked_chrome(profile).running:
                    raise BrowserConnectionError("独立 Chrome 已关闭，请重新检测")
                report_dict = report.model_dump(mode="json")
                report_dict["critical_ok"] = report.critical_ok
                with self._state_lock:
                    self.require_profile(profile, revision)
                    self.last_selector_report = report_dict
                self._start_login_watcher_async()
                return report_dict
        finally:
            with self._state_lock:
                if revision == self._profile_revision:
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
            with self._open_lock:
                self._checked_chrome()
                bound = ProfileSettings(**self.settings.model_dump(), active_profile=self.active_profile)
                self.api_server.start(settings=bound, selectors=self.selectors)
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

    @app.get("/favicon.ico")
    def favicon() -> FileResponse:
        return FileResponse(PROJECT_ROOT / "assets" / "app_icon.ico", media_type="image/x-icon")

    @app.get("/app-icon.png")
    def sidebar_icon() -> Response:
        """WebView 直接显示同一 ICO 的 64px PNG 帧，不在磁盘上另存图标。"""
        icon = (PROJECT_ROOT / "assets" / "app_icon.ico").read_bytes()
        for index in range(struct.unpack_from("<H", icon, 4)[0]):
            width, size, offset = struct.unpack_from("<B7xII", icon, 6 + index * 16)
            if width == 64 and icon[offset:offset+8] == b"\x89PNG\r\n\x1a\n":
                return Response(icon[offset:offset+size], media_type="image/png")
        raise HTTPException(404)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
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
        with manager.studio.lock:
            return dict(**manager.studio.snapshot(), auth=manager.get_snapshot()["auth"])

    @app.post("/studio")
    def studio_command(cmd: Dict[str, Any]):
        try:
            result = manager.studio.command(cmd)
            return {"ok": True, **(result or {})}
        except (ValueError, BrowserConnectionError) as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(400, "操作失败，请检查项目文件和目录权限") from exc

    @app.get("/media")
    def studio_media(project: str, file: str, profile_revision: Optional[int] = None):
        studio = manager.studio
        with studio.lock:
            try:
                manager.require_profile(profile_revision=profile_revision)
                studio.binding()
            except (ValueError, ProfileOwnershipError):
                raise HTTPException(404) from None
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
    def api_auth_open_flow(req: Optional[ProfileRequest] = None) -> Dict[str, Any]:
        try:
            return manager.login_or_open_flow(force_reopen=True, **(req.model_dump() if req else {}))
        except ProfileOwnershipError as exc:
            raise HTTPException(400, str(exc)) from exc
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
        try:
            return manager.switch_profile(**req.model_dump())
        except ProfileOwnershipError as exc:
            raise HTTPException(400, str(exc)) from exc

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
            return manager.check_selectors(**req.model_dump())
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

        self.manager._start_login_watcher_async()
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
