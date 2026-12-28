"""本地 HTTP REST API 与可选 MCP Server 入口。

安全红线：
1. HTTP 服务强制仅绑定 127.0.0.1 / localhost，严禁绑定 0.0.0.0；
2. 内部采用单工作线程 + FIFO 队列，严格保证对本地 Chrome 的 Concurrency = 1 串行操作；
3. 不收集、不外传任何用户提示词、账号信息或本地产物。
"""

from __future__ import annotations

import logging
import queue
import random
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, Optional

from fastapi import FastAPI, HTTPException

from src.browser_manager import BrowserManager, LoginRequiredError
from src.config_loader import (
    AppSettings,
    load_selectors,
    load_settings,
    resolve_project_path,
    setup_logging,
    validate_local_host,
)
from src.flow_driver import CircuitBreakerError, FlowDriver
from src.models import (
    GenerateRequest,
    GenerateResponse,
    SelectorCheckReport,
    TaskItem,
    TaskResult,
    TaskStatus,
    utc_now_iso,
)


@dataclass
class _QueuedWorkItem:
    """投递到单工作线程的任务封装。"""

    kind: str  # "generate" | "check_selectors"
    done_event: threading.Event
    payload: Dict[str, Any]
    result: Any = None
    error: Optional[Exception] = None


class LocalBridgeService:
    """线程安全的单并发本地服务引擎（专职线程持有 Playwright CDP 会话）。"""

    def __init__(
        self,
        settings: AppSettings,
        selectors: Dict[str, Any],
        logger: Optional[logging.Logger] = None,
        driver_factory: Optional[Callable[[], Any]] = None,
        enable_inter_task_delay: bool = True,
    ) -> None:
        self.settings = settings
        self.selectors = selectors
        self.logger = logger or logging.getLogger("flow_local_bridge.server")
        self._driver_factory = driver_factory
        self._enable_inter_task_delay = enable_inter_task_delay

        self._lock = threading.Lock()
        self._tasks: Dict[str, TaskResult] = {}
        self._work_queue: "queue.Queue[Optional[_QueuedWorkItem]]" = queue.Queue()
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._last_task_finished_at: Optional[float] = None

    def start(self) -> None:
        """启动后台单并发工作线程。"""
        with self._lock:
            if self._worker_thread is not None and self._worker_thread.is_alive():
                return
            self._stop_event.clear()
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="flow-bridge-serial-worker",
                daemon=True,
            )
            self._worker_thread.start()
            self.logger.info("本地单并发工作线程已启动 (Concurrency = 1)。")

    def stop(self) -> None:
        """优雅停止工作线程。"""
        self._stop_event.set()
        self._work_queue.put(None)
        if self._worker_thread is not None:
            self._worker_thread.join(timeout=5.0)
            self._worker_thread = None

    def _build_runtime_driver(self) -> tuple[Optional[BrowserManager], Any]:
        if self._driver_factory is not None:
            return None, self._driver_factory()
        browser = BrowserManager(self.settings, self.selectors, logger=self.logger)
        browser.connect()
        driver = FlowDriver(
            browser_manager=browser,
            settings=self.settings,
            selectors=self.selectors,
            logger=self.logger,
            interactive=False,
        )
        return browser, driver

    def _worker_loop(self) -> None:
        """严格串行消费队列中的生成任务与选择器诊断请求。"""
        browser: Optional[BrowserManager] = None
        driver: Any = None

        try:
            while not self._stop_event.is_set():
                item = self._work_queue.get()
                if item is None:
                    break

                try:
                    if driver is None:
                        browser, driver = self._build_runtime_driver()

                    if item.kind == "check_selectors":
                        item.result = driver.check_selectors(
                            dump_dom=bool(item.payload.get("dump_dom", False))
                        )
                    elif item.kind == "generate":
                        self._handle_generate_work(driver, item)
                except Exception as exc:
                    item.error = exc
                    if item.kind == "generate":
                        task_id = item.payload["task"].id
                        status = (
                            TaskStatus.PAUSED
                            if isinstance(exc, (CircuitBreakerError, LoginRequiredError))
                            else TaskStatus.FAILED
                        )
                        with self._lock:
                            prev = self._tasks.get(task_id)
                            self._tasks[task_id] = TaskResult(
                                task_id=task_id,
                                status=status,
                                attempts=(prev.attempts if prev else 0) or 1,
                                started_at=prev.started_at if prev else utc_now_iso(),
                                finished_at=utc_now_iso(),
                                error_type=type(exc).__name__,
                                error_message=str(exc),
                            )
                finally:
                    item.done_event.set()
                    self._work_queue.task_done()
        finally:
            if browser is not None:
                browser.disconnect()

    def _handle_generate_work(self, driver: Any, item: _QueuedWorkItem) -> None:
        task: TaskItem = item.payload["task"]
        output_dir: Path = item.payload["output_dir"]
        save_screenshot: bool = item.payload["save_screenshot"]

        # 保障连续任务间遵守防风控随机最小间隔
        if self._enable_inter_task_delay and self._last_task_finished_at is not None:
            low, high = self.settings.humanize.inter_task_delay_seconds
            required_gap = random.uniform(low, high)
            elapsed = time.monotonic() - self._last_task_finished_at
            if elapsed < required_gap:
                sleep_sec = required_gap - elapsed
                self.logger.info("服务串行限流：休眠 %.1f 秒后执行任务 [%s]", sleep_sec, task.id)
                time.sleep(sleep_sec)

        with self._lock:
            self._tasks[task.id] = TaskResult(
                task_id=task.id,
                status=TaskStatus.RUNNING,
                attempts=1,
                started_at=utc_now_iso(),
            )

        result = driver.execute_task(
            task=task,
            output_dir=output_dir,
            save_screenshot=save_screenshot,
        )
        self._last_task_finished_at = time.monotonic()

        with self._lock:
            self._tasks[task.id] = result
        item.result = result

    def submit_generate(self, req: GenerateRequest) -> GenerateResponse:
        """提交单条视频生成任务，支持异步入队或同步阻塞等待。"""
        self.start()
        task_id = (req.id or f"task_{uuid.uuid4().hex[:10]}").strip()
        task = TaskItem(
            id=task_id,
            prompt=req.prompt,
            mode=req.mode,
            aspect_ratio=req.aspect_ratio,
            reference_images=req.reference_images,
        )

        with self._lock:
            if task.id in self._tasks and self._tasks[task.id].status in {
                TaskStatus.PENDING,
                TaskStatus.RUNNING,
            }:
                raise ValueError(f"任务 ID 已在队列中执行: {task.id}")
            self._tasks[task.id] = TaskResult(task_id=task.id, status=TaskStatus.PENDING)

        base_outputs = resolve_project_path(self.settings.paths.outputs_dir)
        subdir = req.output_subdir.strip() if req.output_subdir else "api_service"
        if ".." in subdir or any(ch in subdir for ch in '/\\:*?"<>|'):
            raise ValueError(f"非法输出子目录名称: {subdir!r}")
        output_dir = base_outputs / subdir
        output_dir.mkdir(parents=True, exist_ok=True)

        save_screenshot = (
            self.settings.queue.save_screenshot
            if req.save_screenshot is None
            else req.save_screenshot
        )

        work = _QueuedWorkItem(
            kind="generate",
            done_event=threading.Event(),
            payload={
                "task": task,
                "output_dir": output_dir,
                "save_screenshot": save_screenshot,
            },
        )
        self._work_queue.put(work)

        if req.wait:
            work.done_event.wait()
            current = self.get_task_status(task.id)
            return GenerateResponse(
                task_id=task.id,
                status=current.status if current else TaskStatus.FAILED,
                result=current,
                message="任务执行结束" if work.error is None else str(work.error),
            )

        return GenerateResponse(
            task_id=task.id,
            status=TaskStatus.PENDING,
            result=self.get_task_status(task.id),
            message="任务已进入本地串行队列（Concurrency = 1）",
        )

    def check_selectors(self, dump_dom: bool = False) -> SelectorCheckReport:
        """在工作线程中同步执行一次选择器诊断。"""
        self.start()
        work = _QueuedWorkItem(
            kind="check_selectors",
            done_event=threading.Event(),
            payload={"dump_dom": dump_dom},
        )
        self._work_queue.put(work)
        work.done_event.wait(timeout=60.0)
        if work.error is not None:
            raise work.error
        if work.result is None:
            raise TimeoutError("等待选择器检测超时")
        return work.result

    def get_task_status(self, task_id: str) -> Optional[TaskResult]:
        with self._lock:
            result = self._tasks.get(task_id)
            return result.model_copy(deep=True) if result else None

    def list_tasks(self) -> Dict[str, TaskResult]:
        with self._lock:
            return {k: v.model_copy(deep=True) for k, v in self._tasks.items()}


def create_app(
    settings: Optional[AppSettings] = None,
    selectors: Optional[Dict[str, Any]] = None,
    service: Optional[LocalBridgeService] = None,
) -> FastAPI:
    """构建仅限本机访问的 FastAPI 应用。"""
    app_settings = settings or load_settings()
    app_selectors = selectors or load_selectors(app_settings.paths.selectors_file)
    logger = setup_logging(app_settings, log_filename="flow_server.log")
    bridge_service = service or LocalBridgeService(
        settings=app_settings,
        selectors=app_selectors,
        logger=logger,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        bridge_service.start()
        try:
            yield
        finally:
            bridge_service.stop()

    app = FastAPI(
        title="Flow-Local-Bridge Local API",
        description="纯本地 Google Flow 浏览器自动化桥接服务（仅监听 127.0.0.1，严禁暴露公网）",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.bridge_service = bridge_service

    @app.get("/health")
    def health() -> Dict[str, Any]:
        return {
            "status": "ok",
            "local_only": True,
            "cdp_endpoint": app_settings.cdp.endpoint,
        }

    @app.get("/api/v1/selectors/check")
    def api_check_selectors(dump_dom: bool = False) -> Dict[str, Any]:
        try:
            report = bridge_service.check_selectors(dump_dom=dump_dom)
            return report.model_dump(mode="json")
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.post("/api/v1/generate", response_model=GenerateResponse)
    def api_generate(req: GenerateRequest) -> GenerateResponse:
        try:
            return bridge_service.submit_generate(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/v1/status/{task_id}", response_model=TaskResult)
    def api_status(task_id: str) -> TaskResult:
        result = bridge_service.get_task_status(task_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"未找到任务: {task_id}")
        return result

    @app.get("/api/v1/tasks")
    def api_list_tasks() -> Dict[str, Any]:
        return {
            "tasks": {
                tid: res.model_dump(mode="json")
                for tid, res in bridge_service.list_tasks().items()
            }
        }

    return app


class EmbeddedAPIServer:
    """可由桌面 GUI 一键启停的内嵌本地 HTTP 服务器（严格仅限 127.0.0.1）。"""

    def __init__(
        self,
        settings: AppSettings,
        selectors: Dict[str, Any],
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.settings = settings
        self.selectors = selectors
        self.logger = logger or logging.getLogger("flow_local_bridge.server")
        self._thread: Optional[threading.Thread] = None
        self._uvicorn_server: Any = None
        self._bridge_service: Optional[LocalBridgeService] = None
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    @property
    def base_url(self) -> str:
        host = validate_local_host(self.settings.server.host)
        return f"http://{host}:{self.settings.server.port}"

    def list_tasks(self) -> Dict[str, TaskResult]:
        if self._bridge_service is None:
            return {}
        return self._bridge_service.list_tasks()

    def start(self, settings: Optional[AppSettings] = None, selectors: Optional[Dict[str, Any]] = None) -> str:
        """在后台线程启动本地 uvicorn REST API 服务。"""
        import uvicorn

        if self.is_running:
            return self.base_url

        if settings is not None:
            self.settings = settings
        if selectors is not None:
            self.selectors = selectors

        bind_host = validate_local_host(self.settings.server.host)
        bind_port = self.settings.server.port

        self._bridge_service = LocalBridgeService(
            settings=self.settings,
            selectors=self.selectors,
            logger=self.logger,
        )
        app = create_app(
            settings=self.settings,
            selectors=self.selectors,
            service=self._bridge_service,
        )
        config = uvicorn.Config(
            app=app,
            host=bind_host,
            port=bind_port,
            log_level=self.settings.logging.level.lower(),
            log_config=None,
        )
        self._uvicorn_server = uvicorn.Server(config)
        self._uvicorn_server.install_signal_handlers = lambda: None

        def _serve() -> None:
            try:
                self._uvicorn_server.run()
            finally:
                self._running = False

        self._running = True
        self._thread = threading.Thread(
            target=_serve,
            name="flow-bridge-http-server",
            daemon=True,
        )
        self._thread.start()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if getattr(self._uvicorn_server, "started", False):
                break
            if not self._thread.is_alive():
                self._running = False
                raise RuntimeError(f"本地 API 服务启动失败，请检查端口 {bind_port} 是否被占用。")
            time.sleep(0.1)

        self.logger.info("内嵌本地 HTTP 服务已启动: %s", self.base_url)
        return self.base_url

    def stop(self) -> None:
        """优雅停止内嵌本地 HTTP 服务。"""
        if self._uvicorn_server is not None:
            self._uvicorn_server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self._thread = None
        self._uvicorn_server = None
        self._running = False
        self.logger.info("内嵌本地 HTTP 服务已停止。")


def run_http_server(
    config_path: Optional[str] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
) -> None:
    """启动本地 uvicorn 服务（强校验仅监听本机回环地址）。"""
    import uvicorn

    settings = load_settings(config_path)
    bind_host = validate_local_host(host or settings.server.host)
    bind_port = port or settings.server.port
    app = create_app(settings=settings)
    uvicorn.run(app, host=bind_host, port=bind_port, log_level=settings.logging.level.lower())


def create_mcp_server(
    settings: Optional[AppSettings] = None,
    selectors: Optional[Dict[str, Any]] = None,
    service: Optional[LocalBridgeService] = None,
) -> tuple[Any, LocalBridgeService]:
    """构建标准 MCP Server 实例（兼容 mcp 2.x MCPServer 与 mcp 1.x FastMCP）。"""
    try:
        from mcp.server.mcpserver import MCPServer as _MCPServerClass
    except ImportError:
        try:
            from mcp.server.fastmcp import FastMCP as _MCPServerClass
        except ImportError as exc:
            raise RuntimeError(
                "未安装 mcp 依赖，无法启动 MCP Server。请先执行: pip install mcp"
            ) from exc

    app_settings = settings or load_settings()
    app_selectors = selectors or load_selectors(app_settings.paths.selectors_file)
    logger = setup_logging(app_settings, log_filename="flow_mcp.log")
    bridge_service = service or LocalBridgeService(
        settings=app_settings,
        selectors=app_selectors,
        logger=logger,
    )

    mcp = _MCPServerClass("flow-local-bridge")

    @mcp.tool()
    def flow_check_selectors(dump_dom: bool = False) -> Dict[str, Any]:
        """检测当前本地 Chrome 中 Google Flow 页面与 config/selectors.json 的匹配状态。"""
        return bridge_service.check_selectors(dump_dom=dump_dom).model_dump(mode="json")

    @mcp.tool()
    def flow_generate_video(
        prompt: str,
        task_id: str = "",
        mode: str = "text_to_video",
        aspect_ratio: str = "16:9",
        reference_images: Optional[list[str]] = None,
        save_screenshot: bool = True,
        wait: bool = True,
    ) -> Dict[str, Any]:
        """向本地 Google Flow 串行队列提交一条视频生成任务并返回本地 MP4 文件路径。"""
        req = GenerateRequest(
            id=task_id or None,
            prompt=prompt,
            mode=mode,
            aspect_ratio=aspect_ratio,
            reference_images=reference_images or [],
            save_screenshot=save_screenshot,
            output_subdir="mcp_outputs",
            wait=wait,
        )
        return bridge_service.submit_generate(req).model_dump(mode="json")

    @mcp.tool()
    def flow_get_task_status(task_id: str) -> Dict[str, Any]:
        """查询已提交任务的执行状态与本地输出路径。"""
        res = bridge_service.get_task_status(task_id)
        if res is None:
            return {"found": False, "task_id": task_id}
        return {"found": True, "task": res.model_dump(mode="json")}

    return mcp, bridge_service


def run_mcp_server(config_path: Optional[str] = None) -> None:
    """以本地 stdio 模式启动标准 MCP Server，供上游 AI Agent 直接调用。"""
    settings = load_settings(config_path)
    mcp, bridge_service = create_mcp_server(settings=settings)
    bridge_service.start()
    try:
        mcp.run(transport="stdio")
    finally:
        bridge_service.stop()
