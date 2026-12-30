"""Flow-Local-Bridge 核心引擎、Apple 风格桌面后端与安全红线单元测试。

覆盖内容：
1. 纯本地安全红线（禁止非本机 CDP 地址、禁止绑定 0.0.0.0）；
2. 配置与选择器原子保存/热重载；
3. 独立 Chrome 探测、端口解析与多账号 Profile 命名清洗；
4. Pydantic 任务与批次数据模型校验；
5. QueueRunner 严格串行、随机延时、失败自动重试、断点续传、安全停止、验证码/额度熔断；
6. LocalBridgeService、FastAPI REST API 与 MCP Server 构建校验；
7. 桌面 WebView2 本地后端接口（静态页面、状态快照、任务增删、多 Profile 切换、安全校验）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from src import browser_manager, chrome_launcher as chrome, desktop_backend as desktop, flow_sync
from src.chrome_launcher import check_cdp_status, extract_cdp_port, sanitize_profile_name
from src.config_loader import (
    PROJECT_ROOT,
    SecurityViolationError,
    load_selectors,
    load_settings,
    save_selectors,
    save_settings,
    validate_local_cdp_endpoint,
    validate_local_host,
)
from src.desktop_backend import DesktopStateManager, create_desktop_fastapi
from src.flow_driver import (CaptchaDetectedError, GenerationTimeoutError, QuotaExceededError,
                             DownloadFailedError, GenerationFailedError, SelectorNotFoundError,
                             SubmittedTaskError, FlowDriver)
from src.models import (
    BatchConfig,
    SelectorCheckItem,
    SelectorCheckReport,
    StudioProject,
    TaskItem,
    TaskResult,
    TaskStatus,
    utc_now_iso,
)
from src.queue_runner import QueueRunner
from src.server import LocalBridgeService, create_app, create_mcp_server


@pytest.fixture(autouse=True)
def isolated_profiles(tmp_path, monkeypatch):
    """隔离所有桌面用例，绝不读取工作目录中的用户 Profile。"""
    monkeypatch.setattr(chrome, "PROJECT_ROOT", tmp_path)
    settings = load_settings()
    settings.paths.logs_dir = str(tmp_path / "logs")
    settings.paths.outputs_dir = str(tmp_path / "outputs")
    monkeypatch.setattr(desktop, "load_settings", lambda *_: settings)


@pytest.fixture
def manager(monkeypatch):
    current = DesktopStateManager()
    monkeypatch.setattr(desktop, "require_profile_chrome", lambda _: 123)
    # 状态机测试由用例逐次推进，禁止真实连接、启动 Chrome。
    monkeypatch.setattr(current, "_start_login_watcher_async", lambda: None)
    monkeypatch.setattr(current, "_probe_chrome", lambda *a, **kw: current.last_chrome_status)
    monkeypatch.setattr(desktop, "launch_isolated_chrome", lambda **kw: pytest.fail("unexpected Chrome launch"))
    monkeypatch.setattr(desktop, "BrowserManager", lambda *a, **kw: pytest.fail("unexpected CDP connection"))
    try:
        yield current
    finally:
        current.shutdown()


# ---------------------------------------------------------------------------
# 1. 安全红线测试
# ---------------------------------------------------------------------------

def test_security_local_host_validation() -> None:
    assert validate_local_host("127.0.0.1") == "127.0.0.1"
    assert validate_local_host("localhost") == "localhost"

    for forbidden in ("0.0.0.0", "192.168.1.10", "example.com", "*"):
        with pytest.raises(SecurityViolationError):
            validate_local_host(forbidden)


def test_security_local_cdp_endpoint_validation() -> None:
    assert validate_local_cdp_endpoint("http://127.0.0.1:9222") == "http://127.0.0.1:9222"
    assert validate_local_cdp_endpoint("http://localhost:9222/") == "http://localhost:9222"
    assert extract_cdp_port("http://127.0.0.1:9333") == 9333
    assert sanitize_profile_name("../work 01") == "work_01"
    assert sanitize_profile_name("   ") == "default"

    for forbidden in (
        "http://0.0.0.0:9222",
        "http://192.168.1.5:9222",
        "https://remote-host.example/cdp",
        "ftp://127.0.0.1:9222",
    ):
        with pytest.raises(SecurityViolationError):
            validate_local_cdp_endpoint(forbidden)
        with pytest.raises(SecurityViolationError):
            check_cdp_status(forbidden)


# ---------------------------------------------------------------------------
# 2. 配置、热保存与模型校验
# ---------------------------------------------------------------------------

def test_default_configs_save_reload_and_sample_tasks(tmp_path: Path) -> None:
    settings = load_settings()
    assert settings.flow.default_url == desktop.AppSettings().flow.default_url == "https://flow.google.com/"
    assert settings.cdp.endpoint == "http://127.0.0.1:9222"
    assert settings.server.host == "127.0.0.1"

    tmp_yaml = tmp_path / "settings.yaml"
    settings.flow.task_timeout_seconds = 360
    save_settings(settings, tmp_yaml)
    reloaded = load_settings(tmp_yaml)
    assert reloaded.flow.task_timeout_seconds == 360

    selectors = load_selectors(settings.paths.selectors_file)
    assert {"flow.google.com", "labs.google/fx/tools/flow"}.issubset(selectors["url_patterns"])
    tmp_sel = tmp_path / "selectors.json"
    save_selectors(selectors, tmp_sel)
    reloaded_sel = load_selectors(tmp_sel)
    assert "prompt_input" in reloaded_sel
    assert {tile.strip() for tile in reloaded_sel["sync"]["media_tile"].split(",")} == {
        "flow-video-tile", "flow-image-tile",
    }

    with pytest.raises(ValueError):
        save_selectors({"url_patterns": ["labs.google"]}, tmp_sel)

    sample_path = PROJECT_ROOT / "examples" / "sample_tasks.json"
    batch = BatchConfig.model_validate(json.loads(sample_path.read_text(encoding="utf-8")))
    assert batch.batch_id == "test_batch_001"
    assert len(batch.tasks) == 2


def test_model_rejects_invalid_task_id_and_duplicate_ids() -> None:
    with pytest.raises(ValueError):
        TaskItem(id="../escape", prompt="hello")

    with pytest.raises(ValueError):
        BatchConfig(
            batch_id="dup_batch",
            tasks=[
                TaskItem(id="same_id", prompt="prompt 1"),
                TaskItem(id="same_id", prompt="prompt 2"),
            ],
        )


# ---------------------------------------------------------------------------
# 3. QueueRunner 串行、事件回调、安全停止、断点续传与熔断测试
# ---------------------------------------------------------------------------

class _FakeDriver:
    """可控行为的模拟驱动，用于无浏览器验证队列状态机。"""

    def __init__(self, plan: dict[str, list[object]]) -> None:
        self.plan = {k: list(v) for k, v in plan.items()}
        self.executed_order: List[str] = []

    def execute_task(
        self,
        task: TaskItem,
        output_dir: Path,
        save_screenshot: Optional[bool] = None,
    ) -> TaskResult:
        self.executed_order.append(task.id)
        actions = self.plan.get(task.id, ["ok"])
        action = actions.pop(0) if actions else "ok"
        if isinstance(action, Exception):
            raise action

        video = output_dir / f"{task.id}.mp4"
        video.write_bytes(b"fake-mp4-content")
        screenshot = None
        if save_screenshot:
            sc_dir = output_dir / "screenshots"
            sc_dir.mkdir(parents=True, exist_ok=True)
            sc_file = sc_dir / f"{task.id}.png"
            sc_file.write_bytes(b"fake-png")
            screenshot = str(sc_file)

        return TaskResult(
            task_id=task.id,
            status=TaskStatus.COMPLETED,
            output_video_path=str(video),
            screenshot_path=screenshot,
            attempts=1,
            started_at=utc_now_iso(),
            finished_at=utc_now_iso(),
            duration_seconds=0.1,
        )

    def check_selectors(self, dump_dom: bool = False) -> SelectorCheckReport:
        return SelectorCheckReport(
            page_url="https://labs.google/fx/tools/flow",
            page_title="Flow",
            is_login_page=False,
            items=[
                SelectorCheckItem(name="prompt_input", found=True, matched_selector="textarea", match_count=1, visible_count=1),
                SelectorCheckItem(name="generate_button", found=True, matched_selector="button", match_count=1, visible_count=1),
            ],
            dom_hints=[] if dump_dom else None,
        )


def test_queue_runner_retry_delay_events_and_resume(tmp_path: Path) -> None:
    settings = load_settings()
    sleeps: List[float] = []
    events: List[Tuple[str, Dict[str, Any]]] = []

    batch = BatchConfig(
        batch_id="batch_retry",
        save_screenshot=True,
        delay_range_seconds=(2.0, 2.0),
        max_retries=2,
        tasks=[
            TaskItem(id="t1", prompt="scene one"),
            TaskItem(id="t2", prompt="scene two"),
        ],
    )

    driver = _FakeDriver(
        plan={
            "t1": [SelectorNotFoundError("提交前未找到控件"), "ok"],
            "t2": ["ok"],
        }
    )
    runner = QueueRunner(
        driver=driver,
        settings=settings,
        sleep_fn=sleeps.append,
        rand_fn=lambda lo, hi: (lo + hi) / 2.0,
        on_event=lambda kind, payload: events.append((kind, payload)),
    )

    state = runner.run_batch(batch, tmp_path)
    assert not state.halted
    assert state.tasks["t1"].status == TaskStatus.COMPLETED
    assert state.tasks["t1"].attempts == 2
    assert state.tasks["t2"].status == TaskStatus.COMPLETED
    assert driver.executed_order == ["t1", "t1", "t2"]
    assert any(kind == "cooldown_tick" for kind, _ in events)
    assert any(kind == "batch_finished" for kind, _ in events)

    driver2 = _FakeDriver(plan={})
    runner2 = QueueRunner(driver=driver2, settings=settings, sleep_fn=sleeps.append)
    state2 = runner2.run_batch(batch, tmp_path, resume=True)
    assert driver2.executed_order == []
    assert state2.tasks["t1"].status == TaskStatus.COMPLETED
    assert state2.tasks["t2"].status == TaskStatus.COMPLETED


def test_queue_runner_stop_event_pauses_cleanly(tmp_path: Path) -> None:
    settings = load_settings()
    stop_event = threading.Event()
    batch = BatchConfig(
        batch_id="batch_stop",
        delay_range_seconds=(10.0, 10.0),
        tasks=[
            TaskItem(id="t1", prompt="scene one"),
            TaskItem(id="t2", prompt="scene two"),
        ],
    )
    driver = _FakeDriver(plan={"t1": ["ok"], "t2": ["ok"]})

    def _on_event(kind: str, payload: Dict[str, Any]) -> None:
        if kind == "cooldown_tick":
            stop_event.set()

    runner = QueueRunner(
        driver=driver,
        settings=settings,
        sleep_fn=lambda _: None,
        on_event=_on_event,
        stop_event=stop_event,
    )
    state = runner.run_batch(batch, tmp_path)
    assert state.tasks["t1"].status == TaskStatus.COMPLETED
    assert state.tasks["t2"].status == TaskStatus.PENDING
    assert driver.executed_order == ["t1"]


@pytest.mark.parametrize(
    "breaker_error",
    [
        CaptchaDetectedError("reCAPTCHA appeared"),
        QuotaExceededError("daily limit reached"),
    ],
)
def test_queue_runner_circuit_breaker_halts_immediately(
    tmp_path: Path,
    breaker_error: Exception,
) -> None:
    settings = load_settings()
    batch = BatchConfig(
        batch_id="batch_halt",
        max_retries=2,
        delay_range_seconds=(10.0, 15.0),
        tasks=[
            TaskItem(id="t1", prompt="scene one"),
            TaskItem(id="t2", prompt="scene two"),
        ],
    )
    driver = _FakeDriver(plan={"t1": [breaker_error], "t2": ["ok"]})
    runner = QueueRunner(driver=driver, settings=settings, sleep_fn=lambda _: None)

    state = runner.run_batch(batch, tmp_path)
    assert state.halted is True
    assert state.halt_reason is not None
    assert state.tasks["t1"].status == TaskStatus.PAUSED
    assert state.tasks["t1"].attempts == 1
    assert state.tasks["t2"].status == TaskStatus.PENDING
    assert driver.executed_order == ["t1"]


# ---------------------------------------------------------------------------
# 4. 本地 FastAPI 服务、MCP Server 与桌面 WebView2 后端测试
# ---------------------------------------------------------------------------

def test_local_api_endpoints_and_serial_execution(tmp_path: Path) -> None:
    settings = load_settings()
    settings.paths.outputs_dir = str(tmp_path)
    settings.paths.logs_dir = str(tmp_path / "logs")
    selectors = load_selectors(settings.paths.selectors_file)
    fake_driver = _FakeDriver(plan={"api_clip_1": ["ok"]})

    service = LocalBridgeService(
        settings=settings,
        selectors=selectors,
        driver_factory=lambda: fake_driver,
        enable_inter_task_delay=False,
    )
    app = create_app(settings=settings, selectors=selectors, service=service)

    with TestClient(app) as client:
        r_health = client.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["local_only"] is True

        r_check = client.get("/api/v1/selectors/check")
        assert r_check.status_code == 200
        assert r_check.json()["is_login_page"] is False

        r_gen = client.post(
            "/api/v1/generate",
            json={
                "id": "api_clip_1",
                "prompt": "Sunset over ocean waves",
                "mode": "text_to_video",
                "aspect_ratio": "16:9",
                "wait": True,
            },
        )
        assert r_gen.status_code == 200
        payload = r_gen.json()
        assert payload["status"] == "completed"
        assert Path(payload["result"]["output_video_path"]).exists()

        r_status = client.get("/api/v1/status/api_clip_1")
        assert r_status.status_code == 200
        assert r_status.json()["status"] == "completed"


def test_mcp_server_builds_cleanly(tmp_path: Path) -> None:
    settings = load_settings()
    settings.paths.outputs_dir = str(tmp_path)
    settings.paths.logs_dir = str(tmp_path / "logs")
    selectors = load_selectors(settings.paths.selectors_file)
    fake_driver = _FakeDriver(plan={})
    service = LocalBridgeService(
        settings=settings,
        selectors=selectors,
        driver_factory=lambda: fake_driver,
        enable_inter_task_delay=False,
    )
    mcp, _ = create_mcp_server(settings=settings, selectors=selectors, service=service)
    assert mcp is not None


def test_desktop_webview_backend_serves_apple_ui_and_state() -> None:
    manager = DesktopStateManager()
    app = create_desktop_fastapi(manager)
    try:
        with TestClient(app) as client:
            r_home = client.get("/")
            assert r_home.status_code == 200
            assert 'rel="icon" href="/favicon.ico"' in r_home.text
            icon = client.get("/favicon.ico")
            assert icon.status_code == 200
            assert icon.content == (Path(__file__).resolve().parents[1] / "assets/app_icon.ico").read_bytes()
            assert icon.content[:6] == bytes((0, 0, 1, 0, 7, 0))
            assert "登录 Google Flow" in r_home.text

            r_css = client.get("/static/styles.css")
            assert r_css.status_code == 200
            assert "--apple-blue" in r_css.text

            r_state = client.get("/ui/api/state")
            assert r_state.status_code == 200
            snap = r_state.json()
            assert "auth" in snap and "queue" in snap

            r_add = client.post(
                "/ui/api/tasks/add",
                json={"prompt": "A serene sunrise over alpine lake", "mode": "text_to_video", "aspect_ratio": "16:9"},
            )
            assert r_add.status_code == 200
            tid = r_add.json()["task"]["id"]

            r_del = client.delete(f"/ui/api/tasks/{tid}")
            assert r_del.status_code == 200

            # 安全红线：拒绝通过桌面设置界面将监听地址改为 0.0.0.0
            raw_settings = client.get("/ui/api/settings").json()["settings"]
            raw_settings["server"]["host"] = "0.0.0.0"
            r_bad = client.post("/ui/api/settings/save", json={"settings": raw_settings})
            assert r_bad.status_code == 400
    finally:
        manager.shutdown()


@pytest.fixture
def studio(tmp_path, monkeypatch):
    from src.studio import STUDIO_DELAYS
    monkeypatch.setitem(STUDIO_DELAYS, "标准", (0, 0))
    m = DesktopStateManager()
    m.last_chrome_status.running = True
    monkeypatch.setattr(m, "_probe_chrome", lambda *_: m.last_chrome_status)
    monkeypatch.setattr(desktop, "require_profile_chrome", lambda _: 123)
    s = m.studio
    s.root = tmp_path
    s.command(dict(op="create", name="测试"))
    try:
        yield s
    finally:
        m.shutdown()


def studio_run(s, zone, **kw):
    s.command(dict(op="run", project="测试", zone=zone, **kw))
    s.worker.join(3)
    assert not s.busy


def fake_output(s, row):
    folder, ext = ("01_images", ".png") if row["zone"] == 1 else ("02_videos", ".mp4")
    name = f"{folder}/{row['id']}_v{len(row['versions'])+1}{ext}"
    with (s.folder / name).open("xb") as dest:
        dest.write(row["prompt"].encode())
    return dict(file=name, shot=None, prompt=row["prompt"])


def test_studio_import_and_reopen(studio):
    import base64
    s = studio
    s.command(dict(op="import", project="测试", name="场景.png",
                   content=base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()))
    s.command(dict(op="edit", project="测试", id="image_001", tag="场景", star=True))
    s.command(dict(op="add", project="测试", zone=1, mode="character", prompt="雪\n\n光", ratio="16:9"))
    s.row("image_002")["status"] = "running"
    s.save()
    s.select("第二项目", True)
    assert not s.data["rows"]
    s.select("测试", False)
    assert s.row("image_001")["star"] and s.row("image_001")["tag"] == "场景"
    assert s.row("image_002")["status"] == "pending"
    assert s.row("image_003")["prompt"] == "光"
    with pytest.raises(ValueError):
        s.select("../escape", True)


@pytest.mark.parametrize("zone,mode", [(1, "image"), (2, "text_to_video")])
def test_studio_retry_edit_and_versions(studio, zone, mode):
    s = studio
    s.command(dict(op="add", project="测试", zone=zone, mode=mode, prompt="坏\n好", ratio="16:9"))
    calls = []

    def generate(row):
        calls.append(row["prompt"])
        if row["prompt"] == "坏":
            raise SelectorNotFoundError
        return fake_output(s, row)

    s.generate = generate
    studio_run(s, zone)
    a, b = s.data["rows"]
    assert calls == ["坏"] * (1+s.manager.settings.queue.max_retries) + ["好"]
    assert "控件" in a["error"] and b["status"] == "done"
    s.command(dict(op="edit", project="测试", id=a["id"], prompt="修改"))
    studio_run(s, zone, failed=True)
    studio_run(s, zone, id=a["id"])
    assert len(a["versions"]) == 2 and len(b["versions"]) == 1
    if zone == 2:
        for r in [a,b]:
            s.command(dict(op="choose", project="测试", id=r["id"], index=0))
        s.command(dict(op="choose", project="测试", id=a["id"], index=1))
        s.command(dict(op="move", project="测试", id=b["id"], step=-1))
        out = s.export()
        assert (out / "01_shot_002.mp4").read_bytes() == "好".encode()
        assert (out / "02_shot_001.mp4").read_bytes() == "修改".encode()
        assert a["chosen"] == 1


def test_studio_halt(studio):
    s = studio
    s.command(dict(op="add", project="测试", zone=1, mode="image", prompt="一\n二", ratio="16:9"))

    def blocked(row):
        raise CaptchaDetectedError

    s.generate = blocked
    studio_run(s, 1)
    assert s.notice and s.row("image_002")["status"] == "pending"


def test_studio_attached_files_and_safe_stop(studio, monkeypatch):
    from src import studio as module
    from contextlib import nullcontext
    s = studio
    image = s.add(1, "参考图", "image", "16:9")
    image["versions"].append(fake_output(s, image))
    ref = image["versions"][0]["file"]
    a = s.add(2, "首镜", "frames_to_video", "9:16")
    b = s.add(2, "后镜", "text_to_video", "16:9")
    s.command(dict(op="edit", project=s.name, id=a["id"], refs=[ref]))
    calls = []

    def execute(self, task, directory, screenshot):
        calls.append(task)
        path = directory / (task.id + ".mp4")
        path.write_bytes(b"test")
        s.command(dict(op="stop"))
        return TaskResult(task_id=task.id, output_video_path=str(path), status=TaskStatus.COMPLETED)

    monkeypatch.setattr(module, "BrowserManager", lambda *args, **kw: nullcontext(None))
    monkeypatch.setattr(module.FlowDriver, "execute_task", execute)
    studio_run(s, 2)
    assert calls[0].reference_images == [str(s.folder / ref)]
    assert calls[0].aspect_ratio == "9:16"
    assert a["status"] == "done" and b["status"] == "pending"
    studio_run(s, 2)
    assert [t.prompt for t in calls] == ["首镜", "后镜"]


@pytest.fixture(scope="module")
def offline_edge():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True)
        try:
            yield browser
        finally:
            browser.close()


@pytest.fixture
def offline_flow(offline_edge, monkeypatch, tmp_path):
    from src.browser_manager import BrowserManager
    context = offline_edge.new_context(offline=True, service_workers="block")
    context.route("**/*", lambda r: r.fulfill(body="<main></main>", content_type="text/html"))
    page = context.new_page()
    page.goto(chrome.DEFAULT_FLOW_URL)
    page.set_content("""
        <div role="alert">生成失败</div>
        <button>制作视频</button><button>16:9</button>
        <div role="textbox" contenteditable="true"></div>
        <button type="submit" aria-label="开始生成" id="submit">Run</button>
        <script>
        window.sent = window.saved = 0;
        document.querySelector('#submit').onclick = () => {
            window.sent++;
            const link = document.createElement('a');
            link.download = 'result.mp4';
            link.href = 'data:text/plain,offline';
            link.textContent = 'Download';
            link.onclick = () => window.saved++;
            document.body.append(link);
        };
        </script>
    """)
    settings = load_settings()
    settings.flow.download_timeout_seconds = 2
    settings.flow.task_timeout_seconds = 2
    settings.flow.generation_start_timeout_seconds = 1
    selectors = load_selectors(settings.paths.selectors_file)
    browser = BrowserManager(settings, selectors)
    monkeypatch.setattr(browser, "connect", lambda: SimpleNamespace(contexts=[context]))
    monkeypatch.setattr(browser, "human_pause", lambda *args: None)
    driver = FlowDriver(browser, settings, selectors, interactive=False, result_stable_seconds=0.25)
    task = TaskItem(id="offline", prompt="scene", extra_options={"studio": True})

    def execute():
        return driver.execute_task(task, tmp_path, False)

    try:
        yield page, driver, execute
    finally:
        page.context.close()


@pytest.mark.parametrize("change", [
    "document.querySelector('[role=alert]').textContent='审核未通过'",
    "document.body.append(document.querySelector('[role=alert]').cloneNode(true))",
])
def test_new_alert_after_submission(offline_flow, change):
    page, driver, execute = offline_flow
    page.evaluate("document.querySelector('#submit').addEventListener('click',()=>{" + change + "})")
    with pytest.raises(GenerationFailedError):
        execute()
    assert page.evaluate("[sent,saved]") == [1, 0]


@pytest.mark.parametrize("message,error", [("人机验证", CaptchaDetectedError), ("额度不足", QuotaExceededError)])
def test_breaker_before_and_after_submit(offline_flow, message, error):
    page, driver, execute = offline_flow
    baseline = driver._error_snapshot(page)
    page.locator("[role=alert]").evaluate("(el,text)=>el.textContent=text", message)
    with pytest.raises(error):
        driver.detect_interrupt_or_error(page, baseline)
    with pytest.raises(error):
        execute()
    assert page.evaluate("sent") == 0


@pytest.mark.parametrize("permanent", [False, True])
def test_old_alert_and_download_recovery(offline_flow, permanent):
    page, driver, execute = offline_flow
    # 首次阻止下载事件，重试必须重新定位入口，既有失败提示保持可见。
    page.evaluate("""always => document.addEventListener('click', e => {
        if (e.target.tagName === 'A' && (always || window.saved === 1)) {
            e.preventDefault();
            const next = e.target.cloneNode(true);
            next.onclick = () => window.saved++;
            e.target.replaceWith(next);
        }
    })""", permanent)
    if permanent:
        with pytest.raises(DownloadFailedError, match="已生成但下载失败"):
            execute()
    else:
        result = execute()
        assert Path(result.output_video_path).read_bytes() == b"offline"
    assert page.evaluate("[sent,saved]") == [1, 2]


@pytest.mark.parametrize("error,hint", [
    (GenerationTimeoutError, "超时"), (DownloadFailedError, "下载失败"),
    (SubmittedTaskError, "结果未知"), (GenerationFailedError, "审核"),
])
def test_no_second_submission_in_either_queue(studio, monkeypatch, error, hint):
    from contextlib import nullcontext
    from src import studio as module
    calls = []

    def fail(self, task, *args):
        calls.append(task.prompt)
        raise error("提交后失败")

    monkeypatch.setattr(module, "BrowserManager", lambda *args, **kw: nullcontext(None))
    monkeypatch.setattr(FlowDriver, "execute_task", fail)
    studio.add(2, "镜头", "text_to_video", "16:9")
    studio_run(studio, 2)
    row = json.loads((studio.folder / "project_state.json").read_text(encoding="utf8"))["rows"][0]
    assert calls == ["镜头"] and row["attempt"] == 1
    assert row["status"] == "failed" and hint in row["error"]

    fake = _FakeDriver(plan={"a": [error("提交后失败"), "ok"], "b": ["ok"]})
    batch = BatchConfig(batch_id="once", max_retries=2, delay_range_seconds=(0, 0),
                        tasks=[TaskItem(id=k, prompt=k) for k in ("a", "b")])
    runner = QueueRunner(driver=fake, settings=load_settings(), sleep_fn=lambda _: None)
    state = runner.run_batch(batch, studio.root / "legacy")
    assert fake.executed_order == ["a", "b"]
    assert state.tasks["a"].attempts == 1 and state.tasks["a"].status == TaskStatus.FAILED
    assert state.tasks["b"].status == TaskStatus.COMPLETED


def test_offline_timeout_never_clicks_twice(offline_flow):
    page, driver, execute = offline_flow
    page.evaluate("() => { document.querySelector('#submit').onclick = () => {window.sent++} }")
    assert page.evaluate("sent") == 0
    with pytest.raises(GenerationTimeoutError) as err:
        execute()
    assert not err.value.allow_auto_retry
    assert page.evaluate("[sent,saved]") == [1, 0]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows foreground policy")
def test_cold_window_retry_stops_on_focus_change(monkeypatch):
    import win32gui
    import win32process

    attempts = []
    proc = SimpleNamespace(pid=321, poll=lambda: None)
    monkeypatch.setattr(win32gui, "GetForegroundWindow", lambda: 42)
    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda _: (1, os.getpid()))
    monkeypatch.setattr(chrome, "foreground_chrome", lambda pid: attempts.append(pid) or len(attempts) == 2)
    chrome._foreground_on_start(proc)
    assert attempts == [321, 321]

    attempts.clear()
    monkeypatch.setattr(win32process, "GetWindowThreadProcessId",
                        lambda _: (1, os.getpid() + int(bool(attempts))))
    chrome._foreground_on_start(proc)
    assert attempts == [321]


def test_temporary_session_write_failure_is_retried(manager, monkeypatch, tmp_path):
    marker = tmp_path / "chrome_profile" / ".flow_session_meta.json"
    status = manager.last_chrome_status
    status.running = status.flow_tab_open = True
    monkeypatch.setattr(manager, "_visible_identity", lambda: {"logged_in": True, "display_name": "模拟甲"})
    with monkeypatch.context() as transient:
        def locked(*args):
            raise PermissionError("temporary")

        transient.setattr(desktop.os, "replace", locked)
        manager._observe_login(force=True)
    assert manager.auth_state == "connected" and not list(marker.parent.iterdir())
    status.running = status.flow_tab_open = False
    manager._observe_login()
    assert manager.auth_state == "saved" and desktop._read_session("default") == (True, "模拟甲")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Shell and WinForms")
def test_hidden_window_properties_icons_and_shortcuts(tmp_path):
    import clr
    import win32con
    import win32gui
    from win32com.client import Dispatch
    from win32com.propsys import propsys, pscon
    from scripts.create_shortcut import create_shortcut
    from src import app

    clr.AddReference("System.Windows.Forms")
    from System.Windows.Forms import Form
    form = Form()
    try:
        window = SimpleNamespace(native=form)
        app._bind_window_icons(window)
        assert not form.Visible
        hwnd = form.Handle.ToInt64()
        store = propsys.SHGetPropertyStoreForWindow(hwnd, propsys.IID_IPropertyStore)
        values = {
            pscon.PKEY_AppUserModel_ID: app.APP_ID,
            pscon.PKEY_AppUserModel_RelaunchIconResource: f"{app.ICON_PATH},0",
            pscon.PKEY_AppUserModel_RelaunchDisplayNameResource: app.APP_NAME,
            pscon.PKEY_AppUserModel_RelaunchCommand:
                f'"{PROJECT_ROOT / ".venv/Scripts/pythonw.exe"}" "{PROJECT_ROOT / "Flow-Local-Bridge.pyw"}"',
        }
        for key, expected in values.items():
            assert store.GetValue(key).GetValue() == expected
        for kind, handle in zip((win32con.ICON_BIG, win32con.ICON_SMALL), window._desktop_icons[1:]):
            assert handle and win32gui.SendMessage(hwnd, win32con.WM_GETICON, kind, 0) == handle
    finally:
        form.Dispose()

    folders = (tmp_path / "Desktop", tmp_path / "Programs")
    create_shortcut(*folders)
    for folder in folders:
        path = folder / "Flow Local Bridge.lnk"
        link = Dispatch("WScript.Shell").CreateShortcut(str(path))
        assert Path(link.TargetPath) == PROJECT_ROOT / ".venv/Scripts/pythonw.exe"
        assert link.Arguments == f'"{PROJECT_ROOT / "Flow-Local-Bridge.pyw"}"'
        assert link.IconLocation.replace(", ", ",") == f"{app.ICON_PATH},0"
        link_store = propsys.SHGetPropertyStoreFromParsingName(str(path), None, 0, propsys.IID_IPropertyStore)
        assert link_store.GetValue(pscon.PKEY_AppUserModel_ID).GetValue() == app.APP_ID
        del link_store


def test_login_button_states_and_error_toast(offline_edge):
    page = offline_edge.new_page()
    try:
        page.context.set_offline(True)
        ui = PROJECT_ROOT / "src/ui_web"
        page.set_content((ui / "index.html").read_text(encoding="utf-8"))
        page.add_style_tag(path=str(ui / "styles.css"))
        page.evaluate("""() => {
            window.session = {state:'disconnected'};
            window.fetch = async url => url==='/studio'
              ? {ok:true, json:async()=>({auth:session,rows:[],busy:false,projects:[],name:'',order:[]})}
              : {ok:false, status:500, json:async()=>({detail:'调试端口暂不可用，请重试'})};
        }""")
        page.add_script_tag(path=str(ui / "app.js"))
        for state, label in [
            ("disconnected", "登录 Google Flow"), ("waiting_login", "请在浏览器完成登录"),
            ("connected", "已连接 Flow"), ("saved", "已保存登录 · 待唤起"),
        ]:
            page.evaluate("s => {session.state=s;return refresh()}", state)
            assert page.locator("#login").get_attribute("data-state") == state
            assert page.locator("#login span").text_content() == label
        assert "关闭网页不会退出" in page.locator("#login").get_attribute("title")
        assert page.locator("#login i").evaluate("el => getComputedStyle(el).backgroundColor") == "rgb(0, 113, 227)"
        assert page.locator("#login span").evaluate("el => el.scrollWidth <= el.clientWidth")
        page.evaluate("() => {session.display_name='模拟甲';return refresh()}")
        assert page.locator("#login span").text_content() == "已登录 · 待唤起"
        title = page.locator("#login").get_attribute("title")
        assert "模拟甲" in title and "执行生成或同步时也会自动唤起" in title
        page.locator("#login").click()
        page.locator("#toast").wait_for(state="visible", timeout=2000)
        assert page.locator("#toast").text_content() == "调试端口暂不可用，请重试"
        assert page.locator("#login").is_enabled()
    finally:
        page.close()


@pytest.fixture
def offline_settings(offline_edge):
    page = offline_edge.new_page(offline=True, service_workers="block")
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    ui = PROJECT_ROOT / "src/ui_web"
    try:
        page.set_content((ui / "index.html").read_text(encoding="utf-8"))
        page.add_style_tag(path=str(ui / "styles.css"))
        page.evaluate("""() => {
            window.rejections=[]
            window.addEventListener('unhandledrejection',e=>rejections.push(String(e.reason)))
            window.calls=[]
            window.mode='pending'
            window.reply=data=>({ok:true,json:async()=>data})
            window.failed={ok:false,status:503,json:async()=>({detail:'虚构状态暂不可用'})}
            window.snapshot=(profile,profile_revision,name='')=>({
                auth:{state:'disconnected',profiles:['default','other'],profile,profile_revision},
                name,projects:name?[name]:[],rows:[],busy:false,order:[],pace:'标准'
            })
            window.current=snapshot('default',0,'虚构旧项目')
            window.fetch=async(url,opts)=>{
                calls.push([url,JSON.parse(opts.body||'{}')])
                if(url==='/studio'){
                    if(mode==='pending')return new Promise(resolve=>window.finishState=resolve)
                    return mode==='failed'?failed:reply(current)
                }
                if(url==='/ui/api/selectors')return reply({selectors:{}})
                if(url==='/ui/api/selectors/check')return new Promise(resolve=>window.finishCheck=resolve)
                if(url==='/ui/api/auth/switch-profile'){
                    await new Promise(resolve=>window.finishSwitch=resolve)
                    window.current=snapshot('other',1)
                    window.mode='failed'
                    return reply({ok:true,profile:'other'})
                }
                throw Error('意外请求')
            }
        }""")
        page.add_script_tag(path=str(ui / "app.js"))
        yield page
        assert not errors and not page.evaluate("rejections")
    finally:
        page.close()


def test_sync_ui_contract():
    ui = PROJECT_ROOT / "src/ui_web"
    html = (ui / "index.html").read_text(encoding="utf-8")
    css = (ui / "styles.css").read_text(encoding="utf-8")
    js = (ui / "app.js").read_text(encoding="utf-8")
    assert "#login[data-state=saved] i {background:var(--apple-blue)}" in css
    assert "已保存登录 · 待唤起" in js and "已登录 · 待唤起" in js
    button = html.split('id="syncMedia"', 1)[1].split("</button>", 1)[0]
    assert 'data-icon="sync"' in button and "<span>同步素材</span>" in button and "hidden" in button
    assert "同步此项目已有素材" in js and "return syncMedia()" in js
    sync = js.split("async function syncFlow(cmd)", 1)[1].split("$('sync').onclick", 1)[0]
    assert sync.index("sync_projects") < sync.index("op:'select'") < sync.index("可按需拉取图片与视频")
    assert "sync_project_media" not in sync and "return act('sync_project_media')" in js
    assert "showSyncedMedia(result)" in js and "result.saved_images" in js and "result.saved_videos" in js
    assert "if(visible)return" in js and "zone=next" in js
    assert 'id="stopSync"' in html and "停止同步" in html and "act('stop_sync'" in js
    assert 'sync_progress' in js and 'sync_result' in js and 'state?.syncing?1000:' in js


@pytest.fixture
def sync_ui(offline_settings):
    page = offline_settings
    page.evaluate("""() => {
        const project=id=>({name:'项目'+id,remote_id:id,source:'flow',remote_profile:'default',images:0,videos:0})
        window.cached=project('缓存')
        window.first=project('甲')
        window.second=project('乙')
        window.current={...snapshot('default',0,'本地样例'),source:'local',project_list:[cached]}
        window.commands=[]
        window.mode='ready'
        window.addZone=2
        window.sequence=0
        window.addMedia=zone=>{
            const id='item'+current.rows.length
            current.rows.push({id,zone,status:'done',prompt:'',refs:[],local:true,
                versions:[{file:id+(zone===2?'.mp4':'.png')}],mode:zone===2?'text_to_video':'image'})
            const p=current.sync_progress
            p.current++
            p[zone===1?'saved_images':'saved_videos']++
        }
        window.fetch=async(url,opts)=>{
            if(url!=='/studio')throw Error('意外请求')
            if(!opts.body)return reply(structuredClone(current))
            const cmd=JSON.parse(opts.body)
            commands.push(cmd)
            if(cmd.op==='sync_projects'){
                if(mode==='none')return reply({found:0,added:0,synced_ids:[]})
                if(mode==='switched')current.auth.profile_revision++
                current.project_list=[cached,second,first]
                return reply({found:2,added:1,synced_ids:[first.remote_id,second.remote_id]})
            }
            if(cmd.op==='select'){
                Object.assign(current,mode==='changed'?second:current.project_list.find(p=>p.name===cmd.name))
                return reply({ok:true})
            }
            if(cmd.op==='stop_sync'){
                current.sync_progress.stopping=true
                return reply({ok:true})
            }
            if(cmd.op!=='sync_project_media')throw Error('意外操作')
            if(mode==='failed')return failed
            current.syncing=true
            current.sync_result=null
            current.sync_progress={id:++sequence,total:10,current:0,saved_images:0,saved_videos:0,
                                   skipped:0,failed:0,stopping:false}
            window.finishMedia=(error='')=>{
                if(addZone)addMedia(addZone)
                const p=current.sync_progress
                current.sync_result={id:p.id,project:cmd.project,profile_revision:cmd.profile_revision,
                    saved_images:p.saved_images,saved_videos:p.saved_videos,skipped:2,failed:1,
                    stopped:p.stopping,error,limit:32}
                current.syncing=false
                current.sync_progress=null
            }
            if(mode!=='wait')finishMedia()
            return reply({ok:true,started:true})
        }
        finishState(reply(structuredClone(current)))
    }""")
    page.wait_for_function("!polling && state?.source==='local'")
    return page


def test_sync_ui_auto_select_once_and_show_video(sync_ui):
    page = sync_ui
    assert page.locator("#syncMedia,.empty button").evaluate_all("els=>els.every(e=>e.hidden)")
    page.evaluate("mode='wait'")
    page.locator("#sync").click()
    page.wait_for_function("!working")
    assert page.evaluate("commands.map(c=>c.op)") == ["sync_projects", "select"]
    assert page.locator("#syncMedia").is_enabled() and page.locator(".empty button").is_enabled()
    assert "已同步 2 个项目（新增 1 个）" in page.locator("#toast").inner_text()
    assert "点击顶部或页面中的「同步素材」可按需拉取图片与视频" in page.locator("#toast").inner_text()
    page.locator(".empty button").click()
    page.wait_for_function("!working && !!window.finishMedia && state.syncing")
    assert page.locator("#sync").is_disabled() and page.locator("#syncMedia").is_disabled()
    assert page.locator(".empty button").is_disabled()
    page.evaluate("() => { $('sync').click(); $('syncMedia').click(); finishMedia() }")
    page.wait_for_function("!working && !state.syncing", timeout=3000)
    commands = page.evaluate("commands")
    assert [c["op"] for c in commands] == ["sync_projects", "select", "sync_project_media"]
    assert commands[1]["name"] == commands[2]["project"] == "项目甲"
    assert all(c["profile"] == "default" and c["profile_revision"] == 0 for c in commands)
    assert page.locator("#sectionTitle").inner_text() == "视频生成"
    assert page.locator("#syncMedia span").inner_text() == "同步素材"
    text = page.locator("#toast").inner_text()
    assert "新增 0 张图片、1 个视频" in text and "跳过 2 项，失败 1 项" in text and "最多检查 32 项" in text
    page.evaluate("mode='ready'; addZone=1")
    page.locator("#syncMedia").click()
    page.wait_for_function("!working")
    assert page.locator("#sectionTitle").inner_text() == "视频生成"  # 当前分区已有内容
    assert "新增 1 张图片、0 个视频，跳过 2 项，失败 1 项" in page.locator("#toast").inner_text()


def test_sync_ui_preserves_selection_and_recovers_from_media_failure(sync_ui):
    page = sync_ui
    page.evaluate("() => {Object.assign(current,second);mode='failed';return refresh(true)}")
    page.locator("#sync").click()
    page.wait_for_function("!working")
    assert page.evaluate("commands.map(c=>c.op)") == ["sync_projects"]
    assert "已同步 2 个项目" in page.locator("#toast").inner_text()
    assert page.evaluate("state.name===second.name")
    page.locator("#syncMedia").click()
    page.wait_for_function("!working")
    assert page.evaluate("commands.map(c=>c.op)") == ["sync_projects", "sync_project_media"]
    assert page.evaluate("commands[1].project") == "项目乙"
    assert page.locator("#projects button").count() == 3
    text = page.locator("#toast").inner_text()
    assert "虚构状态暂不可用" in text and page.locator("#syncMedia").is_enabled()
    page.evaluate("mode='ready';addZone=1")
    page.locator('[data-zone="2"]').click()
    page.locator(".empty button").click()
    page.wait_for_function("!working")
    assert page.evaluate("commands.length===3 && zone===1")
    page.evaluate("addZone=0")
    page.locator('[data-zone="2"]').click()
    page.locator("#syncMedia").click()
    page.wait_for_function("!working")
    assert page.evaluate("commands.length===4 && zone===2")  # 零新增不自动跳转


@pytest.mark.parametrize("mode", ["none", "switched", "changed"])
def test_sync_ui_no_download_on_empty_stale_or_changed_target(sync_ui, mode):
    page = sync_ui
    page.evaluate("m => {mode=m;current.name='';return refresh(true)}", mode)
    page.locator("#sync").click()
    page.wait_for_function("!working")
    assert page.evaluate("commands.map(c=>c.op)") == (["sync_projects", "select"] if mode == "changed" else ["sync_projects"])


def test_sync_ui_skips_cached_selection_missing_from_synced_ids(sync_ui):
    page = sync_ui
    page.evaluate("""() => {
        Object.assign(current,cached)
        const original=window.fetch
        window.fetch=async(url,opts)=>{
            const cmd=opts.body && JSON.parse(opts.body)
            if(cmd?.op!=='sync_projects')return original(url,opts)
            commands.push(cmd)
            current.project_list=[cached,second]
            return reply({found:1,added:1,synced_ids:[second.remote_id]})
        }
        return refresh(true)
    }""")
    page.locator("#sync").click()
    page.wait_for_function("!working")
    assert page.evaluate("commands.map(c=>c.op)") == ["sync_projects"]
    assert page.evaluate("state.remote_id===cached.remote_id && current.name===cached.name")
    assert page.locator('#projects [aria-current="true"]').get_attribute("data-project") == "项目缓存"
    assert page.locator('#projects [data-project="项目乙"]').is_visible()
    text = page.locator("#toast").inner_text()
    assert "已同步 1 个项目" in text and "未在本次同步列表中" in text
    assert "已保留当前选择" in text and "同步素材" in text
    assert page.locator("#syncMedia").is_enabled()


def test_sync_ui_keeps_counts_when_media_refresh_fails(sync_ui):
    page = sync_ui
    page.evaluate("""() => {
        const original=window.fetch
        let failNext=false
        window.refreshFailures=0
        window.fetch=async(url,opts)=>{
            if(url==='/studio'&&!opts.body&&failNext){
                failNext=false
                refreshFailures++
                return failed
            }
            const res=await original(url,opts)
            if(res.ok&&opts.body&&JSON.parse(opts.body).op==='sync_project_media')failNext=true
            return res
        }
    }""")
    page.locator("#sync").click()
    page.wait_for_function("!working")
    assert page.evaluate("commands.map(c=>c.op)") == ["sync_projects", "select"]
    assert "已同步 2 个项目" in page.locator("#toast").inner_text()
    for button, zone, counts in [
        (".empty button", 2, "新增 0 张图片、1 个视频"),
        ("#syncMedia", 1, "新增 1 张图片、0 个视频"),
    ]:
        page.evaluate("n=>{commands.length=0;addZone=n}", zone)
        page.locator(button).click()
        page.wait_for_function("!working")
        assert page.evaluate("commands.map(c=>c.op)") == ["sync_project_media"]
        assert page.evaluate("refreshFailures") == (1 if button == ".empty button" else 2)
        text = page.locator("#toast").inner_text()
        assert "素材同步未完成" not in text
        assert "已同步 2 个项目" not in text
        assert counts in text and "跳过 2 项，失败 1 项" in text
        assert "刷新界面失败" in text and "虚构状态暂不可用" in text and "已保存" in text
        assert page.evaluate("!locked()")
        assert all(page.locator(selector).is_enabled() for selector in ("#sync", "#syncMedia", "#settings"))


def test_sync_ui_polls_streams_and_stops_once(sync_ui):
    page = sync_ui
    page.evaluate("""async () => {
        Object.assign(current,first)
        mode='wait'
        addZone=0
        await refresh(true)
        window.messages=[]
        const original=toast
        toast=message=>{messages.push(message);original(message)}
    }""")
    page.locator("#syncMedia").click()
    page.wait_for_function("!working && state.syncing")
    assert page.locator("#stopSync").is_enabled() and page.locator("#actions").is_hidden()
    page.evaluate("addMedia(2)")
    page.wait_for_function("document.querySelector('#progress').textContent==='同步素材 1 / 10 · 新增 1'",
                           timeout=2500)
    assert page.locator("#cards video").count() == 1 and page.evaluate("zone") == 2
    page.evaluate("window.playing=document.querySelector('#cards video'); addMedia(2); addMedia(2)")
    page.wait_for_function("document.querySelectorAll('#cards video').length===3", timeout=2500)
    assert page.evaluate("playing===document.querySelector('#cards video')")
    assert page.locator("#progress").inner_text() == "同步素材 3 / 10 · 新增 3"
    for width in (1280, 1020, 960, 840, 1280):
        page.set_viewport_size(dict(width=width, height=840))
        assert page.evaluate("""() => {
            const [a,b,c,d]=['.current','nav','#progress','#stopSync'].map(s=>document.querySelector(s).getBoundingClientRect())
            return a.right<=b.left && b.right<=c.left && c.right<=d.left && d.right<=innerWidth
        }""")
    page.locator("#stopSync").click()
    page.wait_for_function("!working && state.sync_progress.stopping")
    assert page.locator("#progress").inner_text() == "本条完成后停止同步"
    assert page.locator("#stopSync").is_disabled() and page.locator("#syncMedia").is_disabled()
    assert page.evaluate("commands.map(c=>c.op)") == ["sync_project_media", "stop_sync"]
    assert page.evaluate("commands[1].sync_id===1 && commands[1].project===first.name")
    page.evaluate("finishMedia()")
    page.wait_for_function("!state.syncing", timeout=2500)
    assert page.locator("#stopSync").is_hidden() and page.locator("#syncMedia").is_enabled()
    assert "已停止同步。当前项目新增 0 张图片、3 个视频，跳过 2 项，失败 1 项" in page.locator("#toast").inner_text()
    page.evaluate("async()=>{await refresh(true);await refresh()}")
    assert page.evaluate("messages.length") == 1 and page.evaluate("playing.isConnected")


def test_sync_ui_stop_requires_valid_progress_id(sync_ui):
    page = sync_ui
    page.evaluate("""async () => {
        Object.assign(current,first)
        mode='wait'
        await refresh(true)
        const send=window.fetch
        window.fetch=async(url,opts)=>{
            const response=await send(url,opts)
            if(opts.body && current.syncing)delete current.sync_progress.id
            return response
        }
        await syncMedia()
    }""")
    stop = page.locator("#stopSync")
    assert stop.is_visible() and stop.is_disabled()
    assert page.evaluate("""async () => {
        const button=document.querySelector('#stopSync')
        for(const id of [undefined,null,true,false,'1',0,-1,1.5,Number.MAX_SAFE_INTEGER+1]){
            current.sync_progress.id=id
            await refresh()
            if(!button.disabled)return false
            button.dispatchEvent(new Event('click'))
            if(working||commands.length!==1)return false
        }
        current.sync_progress.id=7
        await refresh()
        return !button.disabled
    }""")
    stop.click()
    page.wait_for_function("!working && state.sync_progress.stopping")
    assert page.evaluate("commands.length===2 && commands[1].op==='stop_sync' && commands[1].sync_id===7")


def test_sync_ui_keeps_player_during_digest_backfill(sync_ui):
    page = sync_ui
    page.evaluate("""async () => {
        Object.assign(current,first)
        mode='wait'
        addZone=0
        await refresh(true)
        await syncMedia()
        addMedia(2)
        await refresh()
        window.playing=document.querySelector('#cards video')
        const canvas=document.createElement('canvas')
        playing.muted=true
        playing.srcObject=canvas.captureStream(5)
        const started=playing.play()
        canvas.getContext('2d').fillRect(0,0,10,10)
        await started
    }""")
    assert page.evaluate("""async () => {
        const uninterrupted=()=>playing===document.querySelector('#cards video')&&playing.isConnected&&!playing.paused
        const version=current.rows[0].versions[0]
        Object.assign(version,{remote_key:'a'.repeat(64),digest:'b'.repeat(64)})
        current.rows[0].digest='d'.repeat(64)
        await refresh()
        if(!uninterrupted())return false
        version.remote_aliases=['c'.repeat(64)]
        addMedia(2)
        await refresh(true)
        if(!uninterrupted()||document.querySelectorAll('#cards video').length!==2)return false
        finishMedia()
        await refresh()
        return uninterrupted()
    }""")
    page.evaluate("""async () => {
        playing.srcObject.getTracks().forEach(t=>t.stop())
        current.rows[0].versions[0].file='replacement.mp4'
        await refresh()
    }""")
    assert page.evaluate("!playing.isConnected && document.querySelector('#cards video').src.includes('replacement.mp4')")


def test_sync_ui_error_and_stale_results_never_replay(sync_ui):
    page = sync_ui
    page.evaluate("""async () => {
        Object.assign(current,first)
        await refresh(true)
        window.messages=[]
        toast=message=>messages.push(message)
        current.sync_result={id:1,project:first.name,profile_revision:0,stopped:false,error:'离线同步失败',
                             saved_images:0,saved_videos:0,skipped:1,failed:1,limit:32}
        await refresh()
        await refresh(true)
        Object.assign(current.sync_result,{id:2,project:second.name,error:'其他项目'})
        await refresh()
        Object.assign(current.sync_result,{id:3,project:first.name,profile_revision:1,error:'过期结果'})
        await refresh()
        current.auth.profile_revision=1
        await refresh()
        await refresh()
    }""")
    assert len(page.evaluate("messages")) == 1
    assert "离线同步失败" in page.evaluate("messages[0]") and "跳过 1 项，失败 1 项" in page.evaluate("messages[0]")


def test_settings_safe_before_first_state_and_after_failure(offline_settings):
    page = offline_settings
    for phase in ("pending", "failed"):
        if phase == "failed":
            page.evaluate("mode='failed';finishState(failed)")
            page.wait_for_function("!polling && document.querySelector('#toast').textContent==='虚构状态暂不可用'")
        page.locator("#settings").click()
        assert "尚未就绪" in page.locator("#toast").inner_text()
        for button in ("new", "login", "sync", "files"):
            page.evaluate("id=>document.getElementById(id).dispatchEvent(new Event(id==='files'?'change':'click'))",
                          button)
        assert page.locator("dialog[open]").count() == 0
        assert page.evaluate("calls.every(([url])=>url==='/studio')")
    page.evaluate("() => {mode='ready';return refresh()}")
    page.locator("#settings").click()
    assert page.locator("#drawer").is_visible() and page.locator("#profiles").input_value() == "default"


def test_switch_ignores_late_studio_and_selector_responses(offline_settings):
    page = offline_settings
    page.evaluate("mode='ready';finishState(reply(current))")
    page.wait_for_function("!polling && state?.auth.profile==='default'")
    page.locator("#settings").click()
    page.locator("#check").click()
    page.wait_for_function("!!window.finishCheck")
    page.evaluate("() => {mode='pending';refresh();window.stale=finishState}")
    page.locator("#profiles").select_option("other")
    page.locator("#switch").click()
    page.wait_for_function("!!window.finishSwitch")
    page.locator("#drawer [aria-label='关闭设置']").click()
    assert page.locator("#add").is_disabled() and page.locator("#new").is_disabled()
    assert page.locator("#login").is_disabled() and page.locator("#sync").is_disabled()
    page.evaluate("finishSwitch()")
    page.wait_for_function("!working && !document.querySelector('#drawer').open")
    assert page.evaluate("typeof state") == "undefined"
    page.evaluate("""() => {
        stale(reply(snapshot('default',0,'迟到旧项目')))
        finishCheck(reply({critical_ok:true}))
    }""")
    page.locator("#settings").click()
    assert "尚未就绪" in page.locator("#toast").inner_text()
    assert "旧项目" not in page.locator("body").inner_text()
    page.evaluate("() => {mode='ready';return refresh()}")
    page.locator("#settings").click()
    assert page.locator("#profiles").input_value() == "other"
    assert page.locator("#report").text_content() == ""
    requests = page.evaluate("calls.filter(([url])=>url.endsWith('/check')||url.endsWith('switch-profile'))")
    assert len(requests) == 2
    assert all(body["profile"] == "default" and body["profile_revision"] == 0 for _, body in requests)


def test_only_visible_account_controls_can_confirm_login(offline_edge):
    page = offline_edge.new_page()
    try:
        page.context.set_offline(True)
        page.set_content('<button aria-label="Google Account: 模拟账号 (ignored@example.invalid)" hidden></button>')
        assert not chrome.extract_visible_account_from_page(page)["logged_in"]
        page.locator("button").evaluate("el => el.hidden=false")
        assert chrome.extract_visible_account_from_page(page) == {"logged_in": True, "display_name": "模拟账号"}
        page.locator("button").evaluate("el => el.setAttribute('aria-label', 'Google Account: ignored@example.invalid')")
        assert chrome.extract_visible_account_from_page(page) == {"logged_in": True, "display_name": None}
    finally:
        page.close()


def test_studio_wakes_saved_profile_before_worker(manager, monkeypatch):
    from contextlib import nullcontext
    from src import studio as module

    events = []
    manager._saved = True
    manager.auth_state = "saved"
    manager.studio.select("离线唤起", True)
    row = manager.studio.add(2, "离线测试", "text_to_video", "16:9")

    def execute(self, task, directory, screenshot):
        events.append("worker")
        path = directory / "offline.mp4"
        path.write_bytes(b"offline")
        return TaskResult(task_id=task.id, status=TaskStatus.COMPLETED, output_video_path=str(path))

    monkeypatch.setattr(manager, "login_or_open_flow", lambda: events.append("open"))
    monkeypatch.setattr(module, "BrowserManager", lambda *a, **kw: nullcontext(None))
    monkeypatch.setattr(FlowDriver, "execute_task", execute)
    manager.studio.generate(row)
    assert events == ["open", "worker"]


def test_cdp_loopback_bypasses_proxies_and_only_activates_flow(monkeypatch):
    from urllib import request
    calls, tabs = [], []
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.setenv(key, "http://127.0.0.1:1")
    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(request, "proxy_bypass", lambda _: False)
    if sys.platform != "win32":
        monkeypatch.setattr(chrome, "_listener_pid", lambda _: os.getpid())
    monkeypatch.setattr(chrome, "_matches_profile_process", lambda pid, *_: pid == os.getpid())
    monkeypatch.setattr(chrome, "foreground_chrome", lambda pid: pid == os.getpid())

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append((self.command, unquote(self.path)))
            self.send_response(200)
            self.end_headers()
            result = tabs if self.path == "/json/list" else {"Browser": "offline"}
            self.wfile.write(json.dumps(result).encode())

        do_PUT = do_GET

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{httpd.server_port}"
            tabs.extend([
                dict(type="page", id="other", url="https://example.invalid/?next=flow.google.com"),
                dict(type="page", id="login", url="https://accounts.google.com/?next=https://flow.google.com/"),
            ])
            status = check_cdp_status(url)
            assert status.running and status.login_tab_open and not status.flow_tab_open
            assert chrome.activate_or_open_flow(status, chrome.DEFAULT_FLOW_URL)
            assert calls == [("GET", "/json/version"), ("GET", "/json/list"), ("GET", "/json/activate/login")]
            for address in ("https://flow.google.com/", "https://labs.google/fx/tools/flow/project/123"):
                tabs[:] = [dict(type="page", id="flow", url=address)]
                status = check_cdp_status(url)
                assert status.flow_tab_open and not status.login_tab_open
                assert chrome.activate_or_open_flow(status, chrome.DEFAULT_FLOW_URL)
                assert calls[-1] == ("GET", "/json/activate/flow")
            tabs.clear()
            status = check_cdp_status(url.replace("127.0.0.1", "localhost"))
            assert status.running and not status.flow_tab_open
            assert chrome.activate_or_open_flow(status, chrome.DEFAULT_FLOW_URL)
            assert calls[-1] == ("PUT", "/json/new?https://flow.google.com/")
        finally:
            httpd.shutdown()
            thread.join(2)


def test_playwright_loopback_exceptions_and_redacted_trace(monkeypatch, caplog):
    monkeypatch.setattr(browser_manager, "require_profile_chrome", lambda _: 123)
    monkeypatch.setattr(chrome, "_listener_pid", lambda _: 123)
    monkeypatch.setenv("NO_PROXY", "internal.invalid")
    monkeypatch.setenv("no_proxy", "internal.invalid")
    steps = []

    def verified(step):
        for key in ("NO_PROXY", "no_proxy"):
            rules = os.environ[key].split(",")
            assert {"internal.invalid", "127.0.0.1", "localhost", "::1"}.issubset(rules)
        steps.append(step)

    def connect(*args, **kwargs):
        verified("connect")
        raise OSError("simulated failure ws://localhost:9222/private-path")

    def start():
        verified("start")
        return SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connect),
                               stop=lambda: steps.append("stopped"))

    monkeypatch.setattr(browser_manager, "sync_playwright", lambda: SimpleNamespace(start=start))
    with caplog.at_level(logging.ERROR), pytest.raises(browser_manager.BrowserConnectionError):
        browser_manager.BrowserManager(load_settings(), {}).connect()
    assert steps == ["start", "connect", "stopped"]
    assert "Traceback" in caplog.text and "OSError: simulated failure" in caplog.text
    # Tracebacks include source lines, which must also be sanitized.
    assert "private-path" not in caplog.text


def test_login_click_does_not_wait_for_page_or_browser_lock(manager, monkeypatch):
    events = []

    def launch(**kwargs):
        events.append(kwargs)
        status = chrome.idle_chrome_status(kwargs["endpoint"], kwargs["profile_name"])
        status.running = True
        return status

    monkeypatch.setattr(desktop, "launch_isolated_chrome", launch)
    monkeypatch.setattr(manager, "_start_login_watcher_async", lambda: events.append("watch"))
    with TestClient(create_desktop_fastapi(manager)) as client, manager._browser_lock:
        result = client.post("/ui/api/auth/login").json()
        assert result["ok"] and "已在电脑打开独立 Chrome" in result["message"]
        assert events == [dict(endpoint="http://127.0.0.1:9222", start_url="https://flow.google.com/",
                               profile_name="default", wait_ready_seconds=12.0), "watch"]
        manager.last_chrome_status.running = True
        monkeypatch.setattr(desktop, "activate_or_open_flow", lambda status, url: events.append("activate") or True)
        assert client.post("/ui/api/auth/open-flow").json()["ok"]
        assert events[2:] == ["activate", "watch"]
        with manager._open_lock:
            response = client.post("/ui/api/auth/login")
        assert "正在打开" in response.json()["detail"]
        assert not manager.busy_message


def test_session_close_restart_reopen_switch_and_signout(manager, monkeypatch, tmp_path):
    marker = tmp_path / "chrome_profile" / ".flow_session_meta.json"
    observed = chrome.idle_chrome_status(manager.settings.cdp.endpoint, "default")
    monkeypatch.setattr(manager, "_probe_chrome",
                        lambda profile: observed if profile == "default" else
                        chrome.idle_chrome_status(manager.settings.cdp.endpoint, profile))
    identity = {"logged_in": False, "display_name": None}
    monkeypatch.setattr(manager, "_visible_identity", lambda: identity)
    with TestClient(create_desktop_fastapi(manager)) as client:
        def verify(expected, name=None):
            manager._observe_login(force=True)
            for route in ("/studio", "/ui/api/state"):
                auth = client.get(route).json()["auth"]
                assert (auth["state"], auth["display_name"], auth["email"]) == (expected, name, None)

        verify("disconnected")
        observed.running = observed.flow_tab_open = True
        verify("waiting_login")  # 仅命中公开 Flow 网址不能假定已登录
        assert not marker.exists()
        identity.update(logged_in=True, display_name="模拟甲", email="ignored@example.invalid")
        verify("connected", "模拟甲")
        data = json.loads(marker.read_text(encoding="utf-8"))
        assert set(data) == {"display_name", "logged_in", "updated_at"}
        assert data["logged_in"] is True and data["display_name"] == "模拟甲"
        verify("connected", "模拟甲")
        assert json.loads(marker.read_text(encoding="utf-8")) == data
        assert "模拟甲" not in str(manager.log_handler.snapshot())

        observed.running = observed.flow_tab_open = False
        verify("saved", "模拟甲")
        restarted = DesktopStateManager()
        try:
            assert restarted.auth_state == "saved" and restarted.account_display_name == "模拟甲"
        finally:
            restarted.shutdown()

        assert manager.switch_profile("isolated")["ok"]
        verify("disconnected")
        assert manager.switch_profile("default")["ok"]
        verify("saved", "模拟甲")
        launches = []

        def launch(**kwargs):
            launches.append(kwargs)
            observed.running = observed.flow_tab_open = True
            return observed

        monkeypatch.setattr(desktop, "launch_isolated_chrome", launch)
        assert client.post("/ui/api/auth/open-flow").json()["ok"]
        assert launches[0]["profile_name"] == "default" and launches[0]["start_url"] == chrome.DEFAULT_FLOW_URL
        verify("connected", "模拟甲")
        assert not manager.switch_profile("other")["ok"]
        observed.flow_tab_open = False
        observed.login_tab_open = True
        verify("waiting_login")
        signed_out = json.loads(marker.read_text(encoding="utf-8"))
        assert signed_out["logged_in"] is False and signed_out["display_name"] is None
        observed.running = observed.login_tab_open = False
        verify("disconnected")


def test_passive_monitor_stops_and_never_writes_a_stale_profile(tmp_path, monkeypatch):
    current = DesktopStateManager()
    original = current.last_chrome_status
    active = chrome.idle_chrome_status(current.settings.cdp.endpoint, "default")
    active.running = active.flow_tab_open = True
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(desktop, "require_profile_chrome", lambda _: 123)

    def identity():
        entered.set()
        release.wait(3)
        return dict(logged_in=True, display_name="模拟旧窗口")

    monkeypatch.setattr(current, "_visible_identity", identity)
    monkeypatch.setattr(current, "_probe_chrome", lambda *_: original if entered.is_set() else active)
    try:
        current._start_login_watcher_async()
        assert entered.wait(2)
        worker = current._login_thread
        assert current.switch_profile("different")["ok"]
        assert current._login_thread is worker
    finally:
        release.set()
        current.shutdown()
    assert not worker.is_alive()
    assert current.auth_state == "disconnected" and current.account_display_name is None
    assert not list(tmp_path.rglob(".flow_session_meta.json"))


def test_unmarked_default_rejects_foreign_and_unknown_cdp_owner(monkeypatch, tmp_path):
    """另一进程即使有匹配的启动参数，也不能替实际的 9222 监听者通过检查。"""
    from src import cli

    manager = DesktopStateManager()
    endpoint = manager.settings.cdp.endpoint
    default = tmp_path / "chrome_profile"
    other = default / "profiles" / "other"
    refused = "请先关闭当前运行的其他账号独立 Chrome 窗口，再使用当前配置启动"
    attempted = []

    def unexpected(*_args, **_kwargs):
        attempted.append("unexpected")
        raise AssertionError("不应启动、接管、激活或提交")

    def matches(pid, expected, port):
        if pid == 303:
            raise PermissionError("无法确认进程归属")
        return port == 9222 and {101: default, 202: other}.get(pid) == expected

    monkeypatch.setattr(chrome, "_listener_pid", lambda _: owner)
    monkeypatch.setattr(chrome, "_matches_profile_process", matches)
    monkeypatch.setattr(chrome, "_cdp_request", unexpected)
    monkeypatch.setattr(desktop, "launch_isolated_chrome", unexpected)
    monkeypatch.setattr(browser_manager, "sync_playwright", unexpected)
    monkeypatch.setattr(FlowDriver, "execute_task", unexpected)
    monkeypatch.setattr(FlowDriver, "check_selectors", unexpected)
    monkeypatch.setattr(cli, "load_settings", lambda _: manager.settings)
    monkeypatch.setattr(cli, "setup_logging", lambda _: manager.logger)
    assert manager.active_profile == "default" and not manager._saved
    manager.studio.select("隔离项目", True)
    row = manager.studio.add(2, "离线", "text_to_video", "16:9")
    run = dict(op="run", project=manager.studio.name, zone=2)
    manager.add_task(desktop.AddTaskRequest(prompt="离线批次"))
    routes = [
        ("/studio", run), ("/studio", dict(run, id=row["id"])),
        ("/ui/api/tasks/run-queue", {}), ("/ui/api/tasks/run-single", {"prompt": "离线"}),
        ("/ui/api/selectors/check", {"dump_dom": False}),
        ("/ui/api/auth/login", {}), ("/ui/api/auth/open-flow", {}),
        ("/ui/api/auth/refresh-account", {}), ("/ui/api/service/toggle", {}),
    ]
    try:
        with TestClient(create_desktop_fastapi(manager)) as client:
            for owner in (202, 303):
                for route, payload in routes:
                    response = client.post(route, json=payload)
                    assert response.is_error and refused in response.json()["detail"], route
                    assert not manager._browser_lock.locked() and not manager._open_lock.locked()
                assert not manager.studio.busy and row["status"] == "pending"
                assert not manager.queue_running and len(manager.tasks) == 1
                assert not manager.switch_profile("other")["ok"]
                for call in (
                    lambda: manager.studio.generate(row), manager._ensure_profile_browser,
                    manager._observe_login, lambda: chrome.launch_isolated_chrome(endpoint),
                    lambda: chrome.activate_or_open_flow(manager.last_chrome_status, chrome.DEFAULT_FLOW_URL),
                    lambda: browser_manager.BrowserManager(manager.settings, {}, observe_only=True).connect(),
                    lambda: cli.main(["check-selectors"]), lambda: cli.main(["single", "--prompt", "离线"]),
                    lambda: cli.main(["run", "--input", "examples/sample_tasks.json"]),
                ):
                    with pytest.raises(chrome.ProfileOwnershipError, match=refused):
                        call()

                # REST 和 MCP 共享同一工作线程，拒绝发生在创建驱动之前。
                with TestClient(create_app(manager.settings, manager.selectors)) as api:
                    response = api.post("/api/v1/generate", json={"prompt": "离线", "wait": True})
                    assert response.json()["status"] == "paused" and refused in response.json()["message"]
                    api.post("/api/v1/generate", json={"id": "queued", "prompt": "离线", "wait": False})
                    response = api.get("/api/v1/selectors/check")
                    assert response.status_code == 503 and refused in response.json()["detail"]
                    pending = api.get("/api/v1/status/queued").json()
                    assert pending["status"] == "paused" and refused in pending["error_message"]

            # 任务入队后端口换人，后台重查同样必须在真正调用驱动前终止。
            owner = 101
            reserve = manager._reserve_browser

            def reserve_then_swap():
                nonlocal owner
                status = reserve()
                owner = 202
                return status

            def offline_cdp(_endpoint, path, _timeout):
                assert owner == 101
                return b'{"Browser":"offline"}' if path == "version" else b'[]'

            with monkeypatch.context() as race:
                race.setattr(manager, "_reserve_browser", reserve_then_swap)
                race.setattr(chrome, "_cdp_request", offline_cdp)
                manager.studio.command(run)
                manager.studio.worker.join(3)
                assert not manager.studio.busy and refused in manager.studio.notice
                assert row["attempt"] == 1 and row["status"] == "failed"

            # 初始化 Playwright 期间换人时，连 connect_over_cdp 都不得调用。
            owner = 101
            stopped = []

            def start_driver():
                nonlocal owner
                owner = 202
                return SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=unexpected),
                                       stop=lambda: stopped.append(True))

            with monkeypatch.context() as race:
                race.setattr(browser_manager, "sync_playwright", lambda: SimpleNamespace(start=start_driver))
                with pytest.raises(chrome.ProfileOwnershipError, match=refused):
                    browser_manager.BrowserManager(manager.settings, {}).connect()
                assert stopped == [True]

            # 长驻连接已经存在也不能跳过校验。非默认账号需使用实际选择的配置。
            cached = browser_manager.BrowserManager(manager.settings, {})
            cached._owner_pid = 101
            cached._browser = SimpleNamespace(is_connected=lambda: True)
            with pytest.raises(chrome.ProfileOwnershipError, match=refused):
                cached.ensure_flow_page()
            assert cached._browser is None
            bound = browser_manager.ProfileSettings(**manager.settings.model_dump(), active_profile="other")
            assert "active_profile" not in bound.model_dump()
            cached = browser_manager.BrowserManager(bound, {})
            cached._owner_pid = 202
            cached._browser = SimpleNamespace(is_connected=lambda: True)
            assert cached.connect() is cached._browser
            bound.active_profile = "default"
            with pytest.raises(chrome.ProfileOwnershipError, match=refused):
                cached.connect()
            assert not attempted and not list(tmp_path.rglob(".flow_session_meta.json"))
    finally:
        manager.shutdown()


def test_login_tab_after_old_flow_clears_saved_profile(monkeypatch, tmp_path):
    tabs = [dict(type="page", id="old", url="https://flow.google.com/")]
    owner = 101
    monkeypatch.setattr(chrome, "_listener_pid", lambda _: owner)
    monkeypatch.setattr(chrome, "_matches_profile_process", lambda *args: True)
    monkeypatch.setattr(chrome, "_cdp_request", lambda *args: b'{"Browser":"offline"}')
    monkeypatch.setattr(chrome, "_fetch_cdp_tabs", lambda *_: tabs)
    desktop._save_session("default", True, "模拟旧账号")
    desktop._save_session("other", True, "模拟其他账号")
    current = DesktopStateManager()
    try:
        assert current.auth_state == "saved"
        monkeypatch.setattr(current, "_visible_identity",
                            lambda: dict(logged_in=True, display_name="模拟旧账号"))
        current._observe_login()
        assert current.auth_state == "connected"
        tabs.append(dict(type="page", id="login", url="https://accounts.google.com/"))
        monkeypatch.setattr(current, "_visible_identity", lambda: pytest.fail("不能读取旧 Flow 页的账号"))
        with TestClient(create_desktop_fastapi(current)) as client:
            for _ in range(2):
                current._observe_login(force=True)
                status = current.last_chrome_status
                assert status.flow_tab_open and status.login_tab_open and status.target_id == "login"
                for route in ("/studio", "/ui/api/state"):
                    auth = client.get(route).json()["auth"]
                    assert auth["state"] == "waiting_login" and auth["display_name"] is None
                tabs.reverse()
            marker = tmp_path / "chrome_profile" / ".flow_session_meta.json"
            data = json.loads(marker.read_text(encoding="utf-8"))
            assert data["logged_in"] is False and data["display_name"] is None
            assert desktop._read_session("other") == (True, "模拟其他账号")
            owner = None
            current._observe_login()
            assert current.auth_state == "disconnected" and not current._saved
    finally:
        current.shutdown()


def test_no_proxy_wildcard_preserved(monkeypatch):
    from urllib.request import proxy_bypass_environment

    # Windows 的 os.environ 不区分大小写，另用独立映射覆盖两种拼写同时存在的情形。
    for rules in ({"NO_PROXY": "*"}, {"NO_PROXY": "elsewhere.invalid", "no_proxy": "  internal.invalid, * , localhost "}):
        monkeypatch.setattr(browser_manager, "os", SimpleNamespace(environ=rules))
        browser_manager._bypass_loopback_proxy()
        assert rules["NO_PROXY"] == rules["no_proxy"] == "*"
        assert proxy_bypass_environment("offline.invalid", {"no": rules["NO_PROXY"]})


FAKE_ID = "12345678-1234-4abc-8abc-123456789abc"
FAKE_PROJECT = "https://flow.google.com/project/" + FAKE_ID


def remote(title="离线画册", profile="default"):
    return StudioProject(title=title, remote_id=FAKE_ID, remote_url=FAKE_PROJECT,
                         source="flow", remote_profile=profile)


@pytest.mark.parametrize("existing_home", [False, True])
def test_local_submission_uses_home_only(offline_flow, existing_home):
    page, driver, execute = offline_flow
    context = page.context
    markup = page.content()
    context.route("**/*", lambda r: r.fulfill(body=markup, content_type="text/html; charset=utf-8"))
    page.goto(FAKE_PROJECT)
    if existing_home:
        home = context.new_page()
        home.goto(chrome.DEFAULT_FLOW_URL)
    driver.settings.flow.default_url = FAKE_PROJECT
    driver.settings.flow.task_timeout_seconds = 6
    result = execute()
    assert result.status == TaskStatus.COMPLETED
    # Edge 可能额外打开内置下载面板，仅统计业务页，并核实已有首页被原样复用。
    assert [p for p in context.pages if p.url == FAKE_PROJECT] == [page]
    assert page.url == FAKE_PROJECT and page.evaluate("[sent,saved]") == [0, 0]
    assert page.locator("[role=textbox]").inner_text() == ""
    root, = (p for p in context.pages if p.url == chrome.DEFAULT_FLOW_URL)
    if existing_home:
        assert root == home
    assert root.url == chrome.DEFAULT_FLOW_URL and root.evaluate("[sent,saved]") == [1, 1]
    assert root.locator("[role=textbox]").inner_text() == "scene"


@pytest.mark.parametrize("stage", ["mode", "focus", "submit"])
def test_local_redirect_blocks_input_or_submit(offline_flow, monkeypatch, stage):
    page, driver, execute = offline_flow
    page.evaluate("""() => {
        window.modes=0
        document.querySelector('button').addEventListener('click',()=>window.modes++)
    }""")
    assert page.evaluate("modes") == 0
    if stage == "focus":
        page.locator("[role=textbox]").evaluate(
            "(el,url)=>el.addEventListener('focus',()=>history.replaceState({},'',url))", FAKE_PROJECT)
    else:
        def redirect_before_click(*delay):
            if delay == (120, 320) and (stage == "mode" or page.locator("[role=textbox]").inner_text() == "scene"):
                page.evaluate("url=>history.replaceState({},'',url)", FAKE_PROJECT)

        monkeypatch.setattr(driver.browser, "human_pause", redirect_before_click)
    with pytest.raises(flow_sync.SyncError, match="已跳转") as exc:
        execute()
    assert not exc.value.allow_auto_retry
    assert page.url == FAKE_PROJECT and page.evaluate("[sent,saved]") == [0, 0]
    assert page.evaluate("modes") == int(stage != "mode")
    assert page.locator("[role=textbox]").inner_text() == ("scene" if stage == "submit" else "")


@pytest.mark.parametrize("message,error", [
    ("下载失败", DownloadFailedError), ("人机验证", CaptchaDetectedError), ("额度不足", QuotaExceededError),
])
def test_download_alert_continues_except_breakers(offline_flow, message, error):
    page, driver, execute = offline_flow
    driver.settings.flow.task_timeout_seconds = 6
    page.evaluate("""message => {
        window.clicks = [0,0,0]
        document.querySelector('#submit').onclick = () => {
            sent++
            for(let i=0;i<3;i++){
                const link = document.createElement('a')
                link.href = 'data:text/plain,result'+i
                link.download = 'result.mp4'
                link.textContent = 'Download'
                link.onclick = event => {
                    clicks[i]++
                    if(i!==1)return
                    event.preventDefault()
                    const alert=document.createElement('div')
                    alert.setAttribute('role','alert')
                    alert.textContent=message
                    document.body.append(alert)
                }
                document.body.append(link)
            }
        }
    }""", message)
    with pytest.raises(error) as exc:
        execute()
    result = exc.value.partial_result
    ordinary = error is DownloadFailedError
    assert page.evaluate("[sent,clicks]") == [1, [1, 1, int(ordinary)]]
    assert [Path(p).read_bytes() for p in result.output_paths] == (
        [b"result0", b"result2"] if ordinary else [b"result0"])
    if ordinary:
        assert result.failed_downloads == 1 and not exc.value.allow_auto_retry


def test_default_stability_captures_late_download_without_indicator(offline_flow, tmp_path):
    page, fast_driver, _ = offline_flow
    driver = FlowDriver(fast_driver.browser, fast_driver.settings, fast_driver.selectors, interactive=False)
    assert 2 <= driver.result_stable_seconds <= 2.5
    driver.settings.flow.task_timeout_seconds = 10
    page.evaluate("""() => document.querySelector('#submit').addEventListener('click',()=>{
        setTimeout(()=>{
            const late=document.querySelector('a').cloneNode(true)
            late.href='data:text/plain,late'
            late.onclick=()=>window.saved++
            document.body.append(late)
        },2000)
    })""")
    task = TaskItem(id="staggered", prompt="scene", extra_options={"studio": True})
    result = driver.execute_task(task, tmp_path, False)
    assert page.evaluate("[sent,saved]") == [1, 2]
    assert [Path(p).read_bytes() for p in result.output_paths] == [b"offline", b"late"]


def test_studio_blank_edit_delete_and_skip_empty(studio):
    s = studio
    for zone in (1, 2, 1, 1):
        s.command(dict(op="add_blank", zone=zone, project=s.name))
    assert s.row("shot_001")["mode"] == "text_to_video"
    with pytest.raises(ValueError, match="提示词"):
        s.command(dict(op="run", zone=1, project=s.name))
    assert not s.manager._browser_lock.locked()
    s.command(dict(op="delete", id="image_002", project=s.name))
    s.command(dict(op="add_blank", project=s.name))
    s.command(dict(op="edit", project=s.name, id="image_004", prompt="雪山\n小屋", tag="场景"))
    s.select(s.name, False)
    assert s.row("image_004")["prompt"] == "雪山\n小屋"
    s.generate = lambda row: fake_output(s, row)
    studio_run(s, 1)
    assert [r["id"] for r in s.data["rows"] if r["status"] == "done"] == ["image_004"]
    ref = s.row("image_004")["versions"][0]["file"]
    s.command(dict(op="edit", project=s.name, id="shot_001", mode="frames_to_video", refs=[ref]))
    with pytest.raises(ValueError, match="解除挂载"):
        s.command(dict(op="delete", id="image_004", project=s.name))
    s.command(dict(op="edit", project=s.name, id="image_004", prompt=""))
    assert s.media(ref).exists() and not s.row("image_004")["prompt"]


def test_flow_merge_preserves_local_and_profile_isolation(studio, monkeypatch):
    s, m = studio, studio.manager
    s.add(1, "本地", "image", "16:9")
    s.save()
    local = s.folder / "project_state.json"
    before = local.read_bytes()
    assert s.merge_projects([remote(s.name), remote(s.name)])["added"] == 1
    assert len(s.projects()) == 2 and local.read_bytes() == before
    name = next(p["name"] for p in s.project_list() if p["source"] == "flow")
    s.select(name, False)
    for directory in ("01_images", "02_videos", "03_selected"):
        assert (s.folder / directory).is_dir()
    s.command(dict(op="add_blank", project=s.name))
    assert s.merge_projects([remote("改名/不会改变目录")])["added"] == 0
    assert s.snapshot()["title"] == "改名/不会改变目录"
    s.select(name, False)
    assert s.row("image_001") and s.data["remote_url"] == FAKE_PROJECT
    m.last_chrome_status.running = False
    monkeypatch.setattr(m, "_start_login_watcher_async", lambda: None)
    assert m.switch_profile("other")["ok"]
    assert s.name == "" and s.projects() == ["测试"]
    with pytest.raises(chrome.ProfileOwnershipError):
        s.select(name, False)
    with pytest.raises(chrome.ProfileOwnershipError):
        s.command(dict(op="select", name="测试", profile="default"))
    assert s.merge_projects([remote(profile="other")])["added"] == 1
    assert name not in s.projects() and len(s.projects()) == 2


def test_flow_binding_private_on_disk_legacy_read_and_profile_guard(studio):
    from src.studio import Studio
    s = studio
    s.merge_projects([remote("虚构云端名称")])
    s.select("Flow-" + FAKE_ID, False)
    assert s.data["title"] == "虚构云端名称" and s.data["remote_url"] == FAKE_PROJECT
    path = s.folder / "project_state.json"
    record = path.read_text(encoding="utf8")
    assert not any(raw in record for raw in ("虚构云端名称", "://", "default", "remote_url", "remote_profile"))
    other = Studio(s.manager)
    other.root = s.root
    other.select(s.name, False)
    assert other.binding().remote_url == FAKE_PROJECT and other.binding().remote_profile == "default"
    assert "虚构云端名称" not in other.data["title"]
    other.merge_projects([remote("会话内标题")])
    assert other.snapshot()["title"] == "会话内标题"
    damaged = json.loads(record)
    damaged["remote_id"] = FAKE_ID[:-1] + "d"
    path.write_text(json.dumps(damaged), encoding="utf8")
    with pytest.raises(chrome.ProfileOwnershipError):
        other.select(s.name, False)
    # 模拟从旧格式读取，不将旧格式原文保存至测试磁盘。
    legacy = dict(rows=[], order=[], pace="标准", **remote().model_dump())
    data = other._read_project(SimpleNamespace(read_text=lambda **kw: json.dumps(legacy)))
    assert other.binding(data) == remote()
    data["remote_url"] += "?invalid"
    with pytest.raises(ValueError):
        other.binding(data)


def test_flow_title_survives_restart_in_ignored_project_state(manager, tmp_path, monkeypatch):
    from src.studio import Studio
    monkeypatch.setattr("src.studio.PROJECT_ROOT", tmp_path)
    s = manager.studio
    assert s.root == (tmp_path / "outputs").resolve()
    name = "Flow-" + FAKE_ID
    title = "虚构画册/仅展示"
    s.merge_projects([remote(title)])
    path = s.root / name / "project_state.json"
    record = path.read_text(encoding="utf8")
    assert json.loads(record)["title"] == title
    assert not any(raw in record for raw in ("://", "default", "remote_url", "remote_profile"))
    assert [folder.name for folder in s.root.iterdir()] == [name]
    restarted = Studio(manager)
    assert restarted.project_list()[0]["title"] == title
    restarted.select(name, False)
    assert restarted.snapshot()["title"] == title and restarted.binding().remote_url == FAKE_PROJECT
    updated = "离线更名/仍用原目录"
    restarted.merge_projects([remote(updated)])
    assert Studio(manager).project_list()[0]["title"] == updated
    assert restarted.folder == path.parent and not list(path.parent.glob("*.tmp"))
    # 替换失败后，旧状态保持可读，带标题的临时副本不残留。
    def fail_replace(source, dest):
        assert source.parent == path.parent and dest == path
        raise OSError("离线模拟替换失败")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_replace)
        with pytest.raises(OSError, match="替换失败"):
            restarted.merge_projects([remote("虚构失败更名")])
    assert not list(path.parent.glob("*.tmp")) and Studio(manager).project_list()[0]["title"] == updated
    assert not any(label in str(manager.log_handler.snapshot()) for label in (title, updated))
    # 仍可读取曾经只保存绑定摘要的项目。
    old = json.loads(record)
    del old["title"]
    path.write_text(json.dumps(old), encoding="utf8")
    assert Studio(manager).project_list()[0]["title"] == "Flow 项目 " + FAKE_ID[:8]


def test_flow_title_rejects_other_outputs_and_redirects(manager, tmp_path, monkeypatch):
    from src.studio import STATE, Studio

    project = tmp_path / "sandbox"
    monkeypatch.setattr("src.config_loader.PROJECT_ROOT", project)
    monkeypatch.setattr("src.studio.PROJECT_ROOT", project)
    name = "Flow-" + FAKE_ID
    title, updated = "虚构画册/会话展示", "虚构画册/会话更名"

    def check_private(configured):
        manager.settings.paths.outputs_dir = str(configured)
        s = Studio(manager)
        s.merge_projects([remote(title)])
        path = s.root / name / STATE

        def check_record():
            record = path.read_text(encoding="utf8")
            assert "title" not in json.loads(record)
            assert not any(raw in record for raw in (title, updated, "://", "default", "remote_url", "remote_profile"))
            assert not list(path.parent.glob("*.tmp"))

        check_record()
        assert s.project_list()[0]["title"] == title
        s.select(name, False)
        assert s.snapshot()["title"] == title
        check_record()
        s.merge_projects([remote(updated)])
        check_record()
        s.save()
        check_record()
        assert s.snapshot()["title"] == updated
        assert Studio(manager).project_list()[0]["title"] == "Flow 项目 " + FAKE_ID[:8]

    def redirect(link, target):
        target.mkdir(parents=True, exist_ok=True)
        link.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
        assert link.resolve(strict=True) == target

    for other in ("config/outputs", "src/ui_web/outputs", tmp_path / "outputs"):
        check_private(other)

    # 配置路径指回默认根时，单看 resolve 后的路径会误放行。
    root = project / "outputs"
    redirect(project / "alias" / "outputs", root)
    check_private("alias/outputs")

    # 合法名称的项目目录指向同样合法的另一目录，不能覆盖目标的状态。
    manager.settings.paths.outputs_dir = "outputs"
    direct = Studio(manager)
    direct.select(name, False)
    direct.merge_projects([remote(title)])
    state = root / name / STATE
    before = state.read_bytes()
    assert json.loads(before)["title"] == title
    for invalid in (Path("nested") / name, Path(name + "-invalid")):
        (root / invalid).mkdir(parents=True)
        direct._write(invalid, direct.data)
        assert "title" not in json.loads((root / invalid / STATE).read_bytes())
    alias = root / (name + "-1234abcd")
    redirect(alias, root / name)
    direct.name = alias.name
    direct.data["title"] = updated
    with pytest.raises(ValueError, match="项目记录路径无效"):
        direct.save()
    assert state.read_bytes() == before

    # 默认根本身也可能是指向另一个同名目录的重定向。
    redirected = tmp_path / "redirected"
    monkeypatch.setattr("src.config_loader.PROJECT_ROOT", redirected)
    monkeypatch.setattr("src.studio.PROJECT_ROOT", redirected)
    redirect(redirected / "outputs", tmp_path / "target" / "outputs")
    check_private("outputs")


def test_invalid_project_urls_never_navigate(studio, monkeypatch):
    m = studio.manager
    monkeypatch.setattr(m, "_reserve_browser", lambda: pytest.fail("不应接管"))
    for address in (
        FAKE_PROJECT + "?q=1", FAKE_PROJECT + "#x", FAKE_PROJECT + "/more", FAKE_PROJECT + "\n",
        FAKE_PROJECT.replace("https:", "http:"), FAKE_PROJECT.replace(".com/", ".com.invalid/"),
        FAKE_PROJECT.replace(".com/", ".com:444/"), FAKE_PROJECT.replace(".com/", ".com@invalid/"),
        FAKE_PROJECT.replace("/project/", "/../project/"), FAKE_PROJECT[:-1], "/project/" + FAKE_ID,
    ):
        with pytest.raises(ValueError):
            TaskItem(id="x", prompt="离线", remote_url=address)
        with pytest.raises(ValueError):
            studio.command(dict(op="sync_project_media", project=studio.name, remote_url=address))
    with pytest.raises(ValueError):
        studio.binding(dict(remote().model_dump(), remote_id="other"))
    with pytest.raises(ValueError):
        studio.binding(dict(remote().model_dump(), source="local"))


def test_switch_clears_report_and_rejects_previous_profile_requests(manager, monkeypatch):
    from contextlib import nullcontext
    m, s = manager, manager.studio
    name = "Flow-" + FAKE_ID
    s.merge_projects([remote()])
    s.select(name, False)  # 端口空闲，允许访问本配置的本地缓存。
    row = s.add(1, "虚构内容", "image", "16:9")
    version = fake_output(s, row)
    row["versions"].append(version)
    s.save()
    with TestClient(create_desktop_fastapi(m)) as client:
        scope = dict(profile="default", profile_revision=0)
        params = dict(project=name, file=version["file"], profile_revision=0)
        assert client.get("/media", params=params).content == "虚构内容".encode()
        m.last_chrome_status.running = True
        with monkeypatch.context() as fake:
            fake.setattr(desktop, "BrowserManager", lambda *a, **kw: nullcontext(None))
            fake.setattr(FlowDriver, "check_selectors", lambda *a, **kw: SelectorCheckReport(
                page_url=FAKE_PROJECT, page_title="旧账号检测", dom_hints=[{"text": "虚构提示"}]))
            assert client.post("/ui/api/selectors/check", json=scope).status_code == 200
        assert client.get("/ui/api/state").json()["selector_report"]["page_url"] == FAKE_PROJECT
        m.last_chrome_status.running = False
        m.busy_message = "旧账号检测"
        switch = "/ui/api/auth/switch-profile"
        assert client.post(switch, json=dict(profile_name="other", **scope)).json()["ok"]
        snapshot = client.get("/ui/api/state")
        assert m.last_selector_report is None and not m.busy_message
        assert snapshot.json()["selector_report"] is None
        assert all(value not in snapshot.text for value in [FAKE_PROJECT, "旧账号检测", "虚构提示"])
        current = client.get("/studio").json()
        assert not current["name"] and name not in current["projects"]
        assert current["auth"]["profile_revision"] == 1
        assert client.get("/media", params=params).status_code == 404
        assert client.post("/studio", json=dict(op="select", name=name)).status_code == 400
        for op in ("select", "open", "open_project", "sync_projects", "sync_project_media", "run", "export"):
            response = client.post("/studio", json=dict(op=op, project=name, name=name, zone=1, **scope))
            assert response.status_code == 400 and "其他账号" in response.json()["detail"]
        # 切回同名配置后，也不能执行第一次切换前的在途请求。
        assert client.post(switch, json=dict(profile_name="default")).json()["ok"]
        s.select(name, False)
        assert client.get("/media", params=params).status_code == 404
        assert client.get("/media", params=dict(params, profile_revision=2)).status_code == 200
        assert client.post("/studio", json=dict(op="sync_projects", **scope)).status_code == 400
        assert client.post(switch, json=dict(profile_name="other", **scope)).status_code == 400
        assert client.post("/ui/api/auth/open-flow", json=scope).status_code == 400
        assert client.post("/ui/api/selectors/check", json=scope).status_code == 503
        assert m.last_selector_report is None and not m._browser_lock.locked()


def test_selector_check_revalidates_after_switch_before_reservation(manager, monkeypatch):
    reserve = manager._reserve_browser

    def switch_before_lock():
        assert manager.switch_profile("other")["ok"]
        assert manager.switch_profile("default")["ok"]
        manager.last_selector_report = {"page_title": "新检测"}
        manager.busy_message = "新状态"
        return reserve()

    monkeypatch.setattr(manager, "_reserve_browser", switch_before_lock)
    with pytest.raises(chrome.ProfileOwnershipError):
        manager.check_selectors(dump_dom=False)
    assert manager.last_selector_report == {"page_title": "新检测"}
    assert manager.busy_message == "新状态" and not manager._browser_lock.locked()


def test_cloud_selection_open_export_and_run_reject_unverified_listener(manager, monkeypatch):
    s = manager.studio
    s.select("本地", True)
    s.merge_projects([remote()])
    name = "Flow-" + FAKE_ID
    manager.last_chrome_status.running = True

    def refuse(_):
        raise chrome.ProfileOwnershipError()

    monkeypatch.setattr(desktop, "require_profile_chrome", refuse)
    monkeypatch.setattr(os, "startfile", lambda *_: pytest.fail("不应打开目录"))
    with pytest.raises(chrome.ProfileOwnershipError):
        s.command(dict(op="select", name=name))
    assert s.name == "本地"
    manager.last_chrome_status.running = False
    s.select(name, False)
    row = s.add(1, "虚构画面", "image", "16:9")
    manager.last_chrome_status.running = True
    for op in ("open", "export", "run", "open_project", "sync_projects", "sync_project_media"):
        with pytest.raises(chrome.ProfileOwnershipError):
            s.command(dict(op=op, project=name, zone=1))
        assert not manager._browser_lock.locked() and not s.busy and not s.syncing
        assert row["status"] == "pending"


@pytest.mark.parametrize("op", ["sync_projects", "sync_project_media", "open_project"])
@pytest.mark.parametrize("after", ["ready", "login", "offline", "conflict"])
def test_flow_action_cold_start_rechecks_browser(manager, monkeypatch, op, after):
    from contextlib import nullcontext

    s = manager.studio
    s.merge_projects([remote()])
    s.select("Flow-" + FAKE_ID, False)
    events = []
    ensure = manager._ensure_profile_browser

    def wake():
        assert manager._browser_lock.locked() and s.syncing and not s.lock._is_owned()
        events.append("wake")
        ensure()

    def launch(**kwargs):
        assert kwargs["profile_name"] == "default"
        events.append("launch")
        status = manager.last_chrome_status
        status.running = after != "offline"
        status.login_tab_open = after == "login"
        if after == "conflict":
            status.profile_name = "other"
        return status

    monkeypatch.setattr(manager, "_ensure_profile_browser", wake)
    monkeypatch.setattr(desktop, "launch_isolated_chrome", launch)
    cmd = dict(op=op, project=s.name, profile="default", profile_revision=0)
    if after == "ready":
        client = SimpleNamespace(connect=lambda: None, bring_to_front=lambda _: None)
        monkeypatch.setattr(desktop, "BrowserManager", lambda *a, **kw: nullcontext(client))
        monkeypatch.setattr(flow_sync, "sync_projects", lambda *_: events.append("sync_projects") or [])
        monkeypatch.setattr(flow_sync, "sync_project_media",
                            lambda *a, **kw: events.append("sync_project_media") or {})
        monkeypatch.setattr(flow_sync, "project_page", lambda *_: events.append("open_project"))
        answer = s.command(cmd)
        if op == "sync_project_media":
            assert answer == {"started": True}
            s.worker.join(3)
            assert not s.sync_result["error"]
        assert events == ["wake", "launch", op]
    else:
        error = "其他账号" if after == "conflict" else "请先打开独立 Chrome，在 Flow 网页完成登录后重试"
        with pytest.raises(desktop.BrowserConnectionError, match=error):
            s.command(cmd)
        assert events == ["wake", "launch"]
    assert not s.syncing and not manager._browser_lock.locked() and not manager._open_lock.locked()


def test_sync_rejects_foreign_listener_and_revalidates(studio, monkeypatch):
    s, m = studio, studio.manager
    s.merge_projects([remote()])
    s.select("Flow-" + FAKE_ID, False)
    monkeypatch.setattr(desktop, "BrowserManager", lambda *a, **kw: pytest.fail("不应连接"))
    monkeypatch.setattr(m, "_ensure_profile_browser", lambda: pytest.fail("端口已有监听，不应唤起"))
    with TestClient(create_desktop_fastapi(m)) as client:
        for op in ("sync_projects", "sync_project_media", "open_project"):
            for allowed_checks in (0, 1):
                checks = []

                def check(status):
                    if len(checks) >= allowed_checks:
                        raise chrome.ProfileOwnershipError()
                    checks.append(1)
                    return 123

                monkeypatch.setattr(desktop, "require_profile_chrome", check)
                res = client.post("/studio", json=dict(op=op, project=s.name))
                assert res.status_code == 400 and "其他账号" in res.json()["detail"]
                assert not m._browser_lock.locked() and not s.syncing


def test_async_sync_partial_progress_stop_and_profile_isolation(manager, monkeypatch, tmp_path):
    s = manager.studio
    s.merge_projects([remote()])
    s.select("Flow-" + FAKE_ID, False)
    manager.last_chrome_status.running = True
    cmd = dict(op="sync_project_media", project=s.name, profile="default", profile_revision=0)
    first, release = threading.Event(), threading.Event()
    events = []
    fake = tmp_path / "offline.png"
    fake.write_bytes(b"\x89PNG\r\n\x1a\n")

    @contextmanager
    def connect(*args, **kwargs):
        events.append(("connect", threading.current_thread(), kwargs["profile_name"]))
        assert manager._browser_lock.locked() and not kwargs["observe_only"]
        yield object()
        events.append(("disconnect", threading.current_thread(), manager._browser_lock.locked()))

    def sync(browser, url, folder, accept, *, stop_event, on_progress):
        assert url == FAKE_PROJECT and folder == s.folder and stop_event is s.stop
        assert threading.current_thread() is s.worker and not stop_event.is_set()
        on_progress(dict(current=0, total=3))
        assert accept(fake, flow_sync.media_digest(fake), remote_key="a"*64)
        on_progress(dict(current=1, total=3, saved_images=1))
        first.set()
        assert release.wait(8) and stop_event.is_set()
        return dict(saved_images=1, stopped=True)

    monkeypatch.setattr(desktop, "BrowserManager", connect)
    monkeypatch.setattr(flow_sync, "sync_project_media", sync)
    with TestClient(create_desktop_fastapi(manager)) as client:
        assert client.post("/studio", json=cmd).json() == {"ok": True, "started": True}
        try:
            assert first.wait(4)
            snap = client.get("/studio").json()
            assert snap["syncing"] and not snap["busy"] and snap["sync_result"] is None
            assert snap["sync_progress"] == dict(id=1, current=1, total=3, saved_images=1, saved_videos=0,
                                                skipped=0, failed=0, stopping=False)
            version = snap["rows"][0]["versions"][0]
            assert client.get("/media", params=dict(project=s.name, file=version["file"],
                                                   profile_revision=0)).content == fake.read_bytes()
            assert client.post("/studio", json=cmd).status_code == 400
            assert client.post("/studio", json=dict(cmd, op="select", name=s.name)).status_code == 400
            assert not manager.switch_profile("other")["ok"]
            stop = dict(cmd, op="stop_sync", sync_id=1)
            for change in (dict(project="other"), dict(profile_revision=1), dict(sync_id=0)):
                assert client.post("/studio", json=dict(stop, **change)).status_code == 400
                assert not s.stop.is_set()
            assert client.post("/studio", json=stop).json()["ok"]
            assert client.get("/studio").json()["sync_progress"]["stopping"]
            assert not snap["sync_progress"]["stopping"]
        finally:
            release.set()
            s.worker.join(5)
        assert events == [("connect", s.worker, "default"), ("disconnect", s.worker, True)]
        done = client.get("/studio").json()
        assert not done["syncing"] and done["sync_progress"] is None and not manager._browser_lock.locked()
        assert done["sync_result"] == dict(id=1, project=s.name, profile_revision=0, saved=1, saved_images=1,
                                           saved_videos=0, skipped=0, failed=0, stopped=True, error="", limit=32)
        assert s.media(version["file"]).read_bytes() == fake.read_bytes()
        assert client.post("/studio", json=stop).status_code == 400
        manager.last_chrome_status.running = False
        assert manager.switch_profile("other")["ok"]
        switched = client.get("/studio").json()
        assert not switched["name"] and switched["sync_progress"] is None and switched["sync_result"] is None
        assert switched["auth"]["profile_revision"] == 1


def test_stop_sync_requires_current_positive_integer(manager):
    s = manager.studio
    s.merge_projects([remote()])
    s.select("Flow-" + FAKE_ID, False)
    cmd = dict(op="stop_sync", project=s.name, profile="default", profile_revision=0)
    with TestClient(create_desktop_fastapi(manager)) as client:
        for current in (1, 2):
            with s.lock:
                s.syncing = True
                progress = s.begin_media_sync()
            assert progress["id"] == current
            for bad in [{}, *(dict(sync_id=x) for x in (None, False, True, 0, -1, current-1, current+1,
                                                          str(current), float(current), 1.5, [], {}))]:
                assert client.post("/studio", json=dict(cmd, **bad)).status_code == 400
                assert not s.stop.is_set() and not progress["stopping"]
            assert client.post("/studio", json=dict(cmd, sync_id=current)).json()["ok"]
            assert s.stop.is_set() and progress["stopping"]
            s.syncing, s.sync_progress = False, None


def test_sync_init_failure_releases_only_owned_lock(manager, monkeypatch):
    from contextlib import nullcontext
    s = manager.studio
    s.merge_projects([remote()])
    s.select("Flow-" + FAKE_ID, False)
    manager.last_chrome_status.running = True
    cmd = dict(op="sync_project_media", project=s.name)
    begin = s.begin_media_sync

    def fail(*args, **kwargs):
        assert manager._browser_lock.locked()
        raise RuntimeError("离线初始化异常")

    def partial():
        begin()
        assert s.syncing and s.sync_progress is not None
        fail()

    with manager._browser_lock:
        with pytest.raises(desktop.BrowserConnectionError):
            s.command(cmd)
        assert manager._browser_lock.locked() and not s.syncing
    for target, name, error in [
        (manager, "_checked_chrome", fail), (s, "begin_media_sync", fail),
        (s, "begin_media_sync", partial), (manager, "_check_sync_browser", fail),
        (threading, "Thread", fail),
    ]:
        with monkeypatch.context() as patch:
            patch.setattr(target, name, error)
            with pytest.raises(ValueError, match="未能完成 Flow 操作"):
                s.command(cmd)
        assert not manager._browser_lock.locked() and not s.syncing and s.sync_progress is None
    with monkeypatch.context() as patch:
        patch.setattr(s, "media_receiver", fail)
        assert s.command(cmd)["started"]
        s.worker.join(3)
        assert not s.worker.is_alive() and s.sync_result["error"]
        assert not manager._browser_lock.locked() and not s.syncing and s.sync_progress is None
    monkeypatch.setattr(desktop, "BrowserManager", lambda *a, **kw: nullcontext(object()))
    monkeypatch.setattr(flow_sync, "sync_project_media", lambda *a, **kw: {})
    assert s.command(cmd)["started"]
    s.worker.join(3)
    assert not s.sync_result["error"] and not s.syncing and not manager._browser_lock.locked()


def test_sync_worker_error_sanitized_and_start_failure_unlocks(studio, monkeypatch):
    from contextlib import nullcontext
    s, m = studio, studio.manager
    s.merge_projects([remote()])
    s.select("Flow-" + FAKE_ID, False)
    cmd = dict(op="sync_project_media", project=s.name, profile="default", profile_revision=0)
    monkeypatch.setattr(desktop, "BrowserManager", lambda *args, **kw: nullcontext(object()))

    def fail(*args, **kw):
        raise RuntimeError("模拟隐私文字")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail)
        with pytest.raises(ValueError, match="未能完成 Flow 操作"):
            s.command(cmd)
        assert not m._browser_lock.locked() and not s.syncing and s.sync_progress is None

    def partial(*args, **kw):
        assert not kw["stop_event"].is_set()
        kw["on_progress"](dict(current=2, total=4, skipped=1, failed=1))
        fail()

    monkeypatch.setattr(flow_sync, "sync_project_media", partial)
    s.stop.set()
    for _ in range(2):
        previous = s.sync_result
        assert s.command(cmd)["started"]
        s.worker.join(4)
        done = s.snapshot()["sync_result"]
        assert not m._browser_lock.locked() and not s.syncing and s.sync_progress is None
        assert not done["stopped"] and done["skipped"] == done["failed"] == 1
        assert done["error"] and "模拟隐私文字" not in str(done) + str(m.log_handler.snapshot())
        assert previous is None or done["id"] > previous["id"]
    s.clear_selection()
    assert s.sync_result is s.sync_progress is None


def test_sync_worker_rechecks_ownership_before_connect(studio, monkeypatch):
    s, m = studio, studio.manager
    s.merge_projects([remote()])
    s.select("Flow-" + FAKE_ID, False)
    entered = []

    def check(status):
        if threading.current_thread() is not threading.main_thread():
            raise chrome.ProfileOwnershipError()
        return 123

    monkeypatch.setattr(desktop, "require_profile_chrome", check)
    monkeypatch.setattr(desktop, "BrowserManager", lambda *a, **kw: entered.append(True))
    assert s.command(dict(op="sync_project_media", project=s.name))["started"]
    s.worker.join(4)
    assert not entered and "当前配置" in s.sync_result["error"]
    assert not s.syncing and not m._browser_lock.locked()


@pytest.fixture
def offline_sync(offline_edge, tmp_path):
    routes = {}
    with _isolated_sync_browser(offline_edge.browser_type, tmp_path / "sync-browser", routes) as browser:
        yield browser, routes


@contextmanager
def _isolated_sync_browser(browser_type, directory, routes):
    """所有导航只在隔离的离线浏览器内由内存响应供给，禁止访问真实服务。"""
    visited = []

    def fulfill(route):
        visited.append(route.request.url)
        route.fulfill(body=routes.get(route.request.url, ""), content_type="text/html; charset=utf-8")

    settings = load_settings()
    browser = browser_manager.BrowserManager(settings, load_selectors(settings.paths.selectors_file))
    with browser_type.launch_persistent_context(
        directory, channel="msedge", headless=True,
        args=["--disable-background-networking"], service_workers="block",
    ) as context:
        context.set_offline(True)
        context.route("**/*", fulfill)
        browser.connect = lambda: context.browser
        yield browser
        assert set(visited) <= set(routes)


def test_offline_sync_visible_projects_and_downloads(studio, offline_sync, monkeypatch, tmp_path):
    from playwright.sync_api import sync_playwright
    browser, routes = offline_sync
    context = browser.connect().contexts[0]
    active = context.pages[0]
    active.set_content("<input value='untouched'>")
    home = f"""
        <button role="tab" onclick="document.querySelector('main').hidden=false">项目</button>
        <main hidden>
        <a href="/project/{FAKE_ID}"><h3>离线云项目</h3></a>
        <a href="{FAKE_PROJECT}">重复</a>
        <a href="{FAKE_PROJECT}?other">错误地址</a>
        <a href="https://flow.google.com.invalid/project/{FAKE_ID}">外部</a>
        </main>"""
    project = """
        <script>
        function save(name, text) {
            const el = document.createElement("a")
            el.download=name
            el.href="data:application/octet-stream;base64,"+text
            el.click()
        }
        </script>
        <article><img width="40" height="40"><button aria-label="下载"
          onclick="save('a.png','iVBORw0KGgo=')">下载</button></article>
        <article><img width="40" height="40"><button aria-label="下载"
          onclick="save('a.png','iVBORw0KGgo=')">下载</button></article>
        <article><video></video><button aria-label="Download"
          onclick="save('b.mp4','AAAAHGZ0eXBpc29t')">Download</button></article>
        <article><img width="40" height="40"><button aria-label="下载"
          onclick="save('invalid.txt','YQ==')">下载</button></article>
        <article><img width="40" height="40"><button aria-label="下载"
          onclick="save('invalid.png','YQ==')">下载</button></article>
        <button type="submit" aria-label="开始生成" onclick="alert('禁止提交')">生成</button>"""
    routes.update({chrome.DEFAULT_FLOW_URL: home, FAKE_PROJECT: project})
    s, m = studio, studio.manager
    threads = []

    @contextmanager
    def connect(*args, **kwargs):
        if kwargs["observe_only"]:
            yield browser
            return
        # 后台线程不能沿用主线程的 Playwright 驱动或页面。
        threads.append(threading.current_thread())
        with sync_playwright() as pw, _isolated_sync_browser(
            pw.chromium, tmp_path / f"worker-{len(threads)}", routes
        ) as isolated:
            owned = isolated.connect().contexts[0]
            original = owned.pages[0]
            original.set_content("<input value='untouched'>")
            yield isolated
            assert [p for p in owned.pages if p.url != "edge://downloads-hub/"] == [original]
            assert original.locator("input").input_value() == "untouched"

    def sync():
        assert s.command(dict(op="sync_project_media", project=s.name)) == {"started": True}
        s.worker.join(75)
        assert not s.worker.is_alive() and threads[-1] is s.worker
        assert not s.syncing and not m._browser_lock.locked() and s.sync_progress is None
        assert s.sync_result["id"] == len(threads) and not s.sync_result["stopped"]
        return s.sync_result

    with monkeypatch.context() as patch:
        patch.setattr(desktop, "BrowserManager", connect)
        assert s.command(dict(op="sync_projects")) == {"added": 1, "found": 1, "synced_ids": [FAKE_ID]}
        s.select("Flow-" + FAKE_ID, False)
        assert s.data["title"] == "离线云项目"
        first = sync()
        assert first == dict(id=1, project=s.name, profile_revision=0, stopped=False, error="",
                             saved=2, saved_images=1, saved_videos=1, skipped=1, failed=2, limit=flow_sync.MAX_MEDIA)
        second = sync()
        assert not second["error"] and second["failed"] == 2
        assert second["saved"] == second["saved_images"] == second["saved_videos"] == 0
        assert second["skipped"] == 3 and len(s.data["rows"]) == 2
        assert s.media(s.row("image_001")["versions"][0]["file"]).suffix == ".png"
        assert s.media(s.row("shot_001")["versions"][0]["file"]).suffix == ".mp4"
        # Edge 自行打开内置下载浮层，该浮层不是同步创建的业务页，不能主动关闭。
        assert [p for p in context.pages if p.url != "edge://downloads-hub/"] == [active]
        assert active.locator("input").input_value() == "untouched"
        routes[FAKE_PROJECT] = "<script>history.replaceState({},'', '/other')</script>"
        assert "已跳转" in sync()["error"]
        assert [p for p in context.pages if p.url != "edge://downloads-hub/"] == [active]
        assert not s.syncing and not m._browser_lock.locked()
        routes[FAKE_PROJECT] = "<main>离线预览</main>"
        for _ in range(2):
            s.command(dict(op="open_project", project=s.name))
        assert len([p for p in context.pages if p.url == FAKE_PROJECT]) == 1
        assert active.locator("input").input_value() == "untouched"


def test_offline_sync_icon_tab_and_home_query(offline_sync):
    browser, routes = offline_sync
    other = FAKE_ID[:-1] + "d"
    routes[chrome.DEFAULT_FLOW_URL] = f"""
        <script>history.replaceState(null, '', '?pli=1')</script>
        <button role="tab">spark\n快速流程</button>
        <button>新建项目</button>
        <a role="tab" href="/other">项目</a>
        <form><button role="tab">项目</button></form>
        <button type="SUBMIT" role="tab">Projects</button>
        <button role="tab" style="white-space:pre-line"
                onclick="document.querySelector('main').hidden=false">grid_view\n项目</button>
        <main hidden>
          <a href="/project/{FAKE_ID}">画册一</a>
          <a href="/project/{other}">画册二</a>
          <a href="{FAKE_PROJECT}?pli=1">不规范的绑定</a>
        </main>"""
    projects = flow_sync.sync_projects(browser, "default")
    assert [(p.remote_id, p.title) for p in projects] == [(FAKE_ID, "画册一"), (other, "画册二")]


def test_offline_sync_empty_project_links_and_clean_titles(offline_sync):
    browser, routes = offline_sync
    first, second, third, fourth = [FAKE_ID[:-1] + digit for digit in "abcd"]
    routes[chrome.DEFAULT_FLOW_URL] = f"""
        <style>.project-card a {{ display:block; width:100px; height:30px }}</style>
        <button role="tab" aria-selected="true"><i class="material-symbols-outlined">folder</i>
            <span aria-hidden="true">icon</span>Projects</button>
        <div class="project-card agent-homepage">
          <a href="/project/{first}" aria-label="Open project 过期标题"></a>
          <button>更多操作</button><div hidden>隐藏标题</div><div>卡片标题</div>
        </div>
        <div class="project-card">
          <a href="/project/{second}" aria-label="Open project 次选"></a>
          <span>更新时间</span><h3>标题优先</h3>
        </div>
        <div class="project-card"><a href="/project/{third}" aria-label="Open project 英文回退"></a></div>
        <div class="project-card"><a href="/project/{fourth}" aria-label="打开项目：中文回退"></a></div>"""
    projects = flow_sync.sync_projects(browser, "default")
    assert [p.title for p in projects] == ["卡片标题", "标题优先", "英文回退", "中文回退"]


def test_offline_sync_seven_level_hover_download(offline_sync, tmp_path):
    browser, routes = offline_sync
    routes[FAKE_PROJECT] = """
        <style>
          flow-video-tile { display:block; width:320px; height:200px; margin-top:120vh }
          flow-hotbar-container { display:none }
          flow-video-tile:hover flow-hotbar-container { display:block }
        </style>
        <script>
          history.replaceState(null, '', '?hl=zh-CN&pli=1')
          function save() {
            const link = document.createElement('a')
            link.download = 'offline.mp4'
            link.href = 'data:application/octet-stream;base64,AAAAHGZ0eXBpc29t'
            link.click()
          }
        </script>
        <flow-video-tile>
          <div><video></video><div><div><div><div>
            <flow-hotbar-container><button aria-label="下载" onclick="save()">下载</button></flow-hotbar-container>
          </div></div></div></div></div>
        </flow-video-tile>"""
    received = []

    def accept(path, digest):
        assert path.suffix == ".mp4" and digest == flow_sync.media_digest(path)
        received.append(path.read_bytes())
        return True

    result = flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, accept)
    assert result == dict(saved=1, saved_images=0, saved_videos=1, skipped=0, failed=0, limit=32)
    assert received == [b"\x00\x00\x00\x1cftypisom"]


@pytest.mark.parametrize("ready,expected", [(2, 2), (None, 12)])
def test_sync_reflow_polls_and_recaptures(monkeypatch, ready, expected):
    waits, checks, detached = [], [], []
    old, fresh = object(), object()

    def evaluate_all(*args):
        checks.append(1)
        return len(checks) == ready

    controls = SimpleNamespace(send=lambda *args: None, detach=lambda: detached.append(1))
    items = SimpleNamespace(evaluate_all=evaluate_all, element_handles=lambda: [fresh])
    page = SimpleNamespace(context=SimpleNamespace(new_cdp_session=lambda page: controls),
                           evaluate=lambda *args: True, wait_for_timeout=waits.append, locator=lambda _: items)
    monkeypatch.setattr(flow_sync, "_settled_items", lambda *args: [old])
    monkeypatch.setattr(flow_sync, "check_page", lambda *args: None)
    with flow_sync._media_buttons(None, page, FAKE_PROJECT, dict(download="button", media_tile="tile")) as buttons:
        assert buttons == [fresh]
    assert waits == [150] * expected and len(checks) == expected and detached == [1]


def test_offline_sync_narrow_image_tile_reflows_only_temporary_page(offline_sync, tmp_path):
    browser, routes = offline_sync
    context = browser.connect().contexts[0]
    active = context.pages[0]
    default_size = active.evaluate("getComputedStyle(document.documentElement).fontSize")
    events = []
    context.expose_function("recordClick", events.append)
    routes[FAKE_PROJECT] = """
        <style>
          flow-image-tile { display:block; width:170px; height:110px }
          flow-hotbar-container { display:flex; container-type:inline-size; width:145px; visibility:hidden }
          flow-image-tile:hover flow-hotbar-container { visibility:visible }
          @container (max-width:11.5rem) { button { display:none } }
        </style>
        <script>
          function downloadImage(){
            recordClick('image')
            const link=document.createElement('a')
            link.download='offline.PNG'
            link.href='data:application/octet-stream;base64,iVBORw0KGgo='
            link.click()
          }
        </script>
        <flow-image-tile>
          <img width="40" height="40"><flow-hotbar-container>
            <button aria-label="Download" aria-haspopup="" onclick="downloadImage()">下载</button>
          </flow-hotbar-container>
        </flow-image-tile>
        <flow-image-tile>
          <img width="40" height="40"><flow-hotbar-container>
            <button aria-label="下载" onclick="recordClick('unsafe')">重复控件</button>
            <button aria-label="下载" hidden>另一个下载</button>
          </flow-hotbar-container>
        </flow-image-tile>
        <flow-image-tile onmouseenter="this.parentNode.setAttribute('role','toolbar')">
          <img width="40" height="40"><flow-hotbar-container>
            <button aria-label="下载" onclick="recordClick('unsafe')">归属已变更</button>
          </flow-hotbar-container>
        </flow-image-tile>"""
    paths = []

    def accept(path, digest):
        assert path.suffix == ".png" and path.read_bytes() == b"\x89PNG\r\n\x1a\n"
        assert digest == flow_sync.media_digest(path)
        assert active.evaluate("getComputedStyle(document.documentElement).fontSize") == default_size
        paths.append(path)
        return True

    result = flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, accept)
    assert result == dict(saved=1, saved_images=1, saved_videos=0, skipped=3, failed=0, limit=32)
    assert events == ["image"] and len(paths) == 1 and not paths[0].exists()


def test_offline_sync_waits_for_video_poster_and_rechecks_ownership(offline_sync, tmp_path):
    browser, routes = offline_sync
    events = []
    browser.connect().contexts[0].expose_function("recordClick", events.append)
    routes[FAKE_PROJECT] = """
        <style>flow-video-tile { display:block; width:340px; height:190px } img,video { width:80px; height:80px }</style>
        <script>
          function preview(tile) {
            tile.onmouseenter=null
            const poster=tile.querySelector('img')
            poster.hidden=true
            tile.prepend(document.createElement('video'))
            if(tile.id==='moved')tile.parentElement.setAttribute('role','toolbar')
            if(tile.id==='ambiguous')tile.prepend(document.createElement('video'))
            if(tile.id==='ready')setTimeout(()=>poster.remove(),400)
          }
          function save(tile) {
            recordClick(tile.id)
            const link=document.createElement('a')
            link.download='offline.mp4'
            link.href='data:application/octet-stream;base64,AAAAHGZ0eXBpc29t'
            link.click()
          }
        </script>
    """ + "".join(f"""
        <div><flow-video-tile id="{key}" onmouseenter="preview(this)">
          <img><button aria-label="下载" onclick="save(this.parentElement)">下载</button>
        </flow-video-tile></div>""" for key in ("ready", "moved", "ambiguous", "with-poster"))
    result = flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, lambda *_: True)
    assert result == dict(saved=2, saved_images=0, saved_videos=2, skipped=2, failed=0, limit=32)
    assert events == ["ready", "with-poster"]


def test_remote_key_normalization_and_poster_priority(offline_edge):
    tile = "flow-video-tile"
    src = "https://ASSETS.invalid/clip/Frame=s512-rw?example=one#frame"
    expected = hashlib.sha256(b"flow-video-tile:assets.invalid/clip/Frame").hexdigest()
    assert flow_sync._remote_key(tile, src) == expected
    assert flow_sync._remote_key(tile, "http://assets.invalid/clip/Frame=w1024-h768?example=two") == expected
    assert flow_sync._remote_key(tile, "https://assets.invalid/clip/Frame") == expected
    assert flow_sync._remote_key("flow-image-tile", src) != expected
    assert flow_sync._remote_key(tile, src.replace("Frame", "frame")) != expected
    for bad in (None, "", "blob:offline", "data:image/png,example", "/clip", "https:///clip",
                "https://[invalid", "https://assets.invalid:bad/a", "https://assets.invalid/?example=clip",
                "file:///offline.png"):
        assert flow_sync._remote_key(tile, bad) is None
    page = offline_edge.new_page(offline=True)
    try:
        page.set_content(f'<flow-video-tile><video poster="https://assets.invalid/other"></video>'
                         f'<img src="{src}"></flow-video-tile>')
        card = page.query_selector(tile)
        assert flow_sync._card_remote_key(card) == expected
        page.evaluate("document.querySelector('img').remove()")
        assert flow_sync._card_remote_key(card) == flow_sync._remote_key(tile, "https://assets.invalid/other")
    finally:
        page.close()


def test_video_card_requires_one_tile_button_and_visible_media(offline_edge):
    page = offline_edge.new_page(offline=True)
    rules = load_selectors(load_settings().paths.selectors_file)["sync"]
    button = '<button aria-label="下载">下载</button>'
    try:
        for tag, media, allowed in [
            ("flow-video-tile", "<video></video><img>", True),
            ("flow-video-tile", "<video hidden></video><img>", True),
            ("flow-video-tile", "<video></video><img hidden>", True),
            ("flow-video-tile", "<video hidden></video><img hidden>", False),
            ("flow-video-tile", "<video></video><video hidden></video>", False),
            ("flow-video-tile", "<img><img hidden>", False),
            ("flow-video-tile", "<img><video></video><img hidden>", False),
            ("flow-video-tile", "<img><flow-image-tile></flow-image-tile>", False),
            ("flow-video-tile", "<img><video></video>" + button, False),
            ("flow-image-tile", "<video></video><img>", False),
            ("article", "<video></video><img>", False),
        ]:
            page.set_content(f"<style>img,video{{width:40px;height:40px}}</style><{tag}>{media}{button}</{tag}>")
            assert (flow_sync._media_card(page.query_selector("button"), rules) is not None) == allowed
        for outer in ("flow-video-tile", "flow-image-tile", "form", "nav", "header", "footer",
                      'div role="toolbar"', 'div role="menubar"'):
            page.set_content(f"<{outer}><flow-video-tile><video></video><img>{button}</flow-video-tile>")
            assert flow_sync._media_card(page.query_selector("button"), rules) is None
    finally:
        page.close()


def test_offline_incremental_skips_hover_and_repairs_deleted_media(studio, offline_sync, tmp_path):
    browser, routes = offline_sync
    events = []
    browser.connect().contexts[0].expose_function("recordEvent", events.append)
    src = "https://assets.invalid/demo=s512-rw?example=preview"
    routes[src] = ""
    routes[FAKE_PROJECT] = f"""
        <flow-image-tile style="display:block;width:200px;height:120px" onmouseenter="recordEvent('hover')">
        <img width="40" height="40" src="{src}">
        <button aria-label="下载" onclick="save()">下载</button></flow-image-tile>
        <script>
          function save(){{
            recordEvent('click')
            const link=document.createElement('a')
            link.download='offline.png'
            link.href='data:application/octet-stream;base64,iVBORw0KGgo='
            link.click()
          }}
        </script>"""
    key = flow_sync._remote_key("flow-image-tile", src)
    s = studio
    s.merge_projects([remote()])
    s.select("Flow-" + FAKE_ID, False)

    def sync(receiver):
        return flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, receiver)

    receiver = s.media_receiver()
    assert sync(receiver)["saved_images"] == 1
    assert receiver.has_remote_key(key)
    assert s.data["rows"][0]["versions"][0]["remote_key"] == key
    record = (s.folder / "project_state.json").read_text(encoding="utf8")
    assert key in record and all(part not in record for part in ("assets.invalid", "demo=s512", "example=preview"))
    assert sync(receiver)["skipped"] == sync(s.media_receiver())["skipped"] == 1
    assert events == ["hover", "click"]
    s.media(s.data["rows"][0]["versions"][0]["file"]).unlink()
    assert not receiver.has_remote_key(key)
    assert sync(s.media_receiver())["saved_images"] == 1
    assert events == ["hover", "click"] * 2
    row = s.data["rows"][-1]
    old = s.media(row["versions"][0]["file"])
    s.command(dict(op="delete", project=s.name, id=row["id"]))
    assert old.is_file() and not s.media_receiver().has_remote_key(key)
    assert sync(s.media_receiver())["saved_images"] == 1
    assert events == ["hover", "click"] * 3
    version = s.data["rows"][-1]["versions"][0]
    del version["remote_key"], version["digest"]
    s.save()
    assert sync(s.media_receiver())["skipped"] == 1
    assert version["remote_key"] == key and version["digest"] == flow_sync.media_digest(old)
    s.select(s.name, False)
    assert sync(s.media_receiver())["skipped"] == 1
    assert events == ["hover", "click"] * 4


def test_receiver_aliases_rollback_and_missing_file(studio, tmp_path, monkeypatch):
    file = tmp_path / "example.png"
    file.write_bytes(b"\x89PNG\r\n\x1a\n")
    digest = flow_sync.media_digest(file)
    accept = studio.media_receiver()
    for bad in ("example", "G"*64, "A"*64, "a"*63):
        with pytest.raises(ValueError, match="指纹"):
            accept(file, digest, remote_key=bad)
    assert accept(file, digest)
    version = studio.data["rows"][0]["versions"][0]
    with monkeypatch.context() as patch:
        patch.setattr(studio, "save", lambda: (_ for _ in ()).throw(OSError("模拟写入失败")))
        with pytest.raises(OSError):
            accept(file, digest, remote_key="a"*64)
        assert "remote_key" not in version and not accept.has_remote_key("a"*64)
        with pytest.raises(OSError):
            accept(file, "b"*64, remote_key="c"*64)
        assert len(studio.data["rows"]) == 1 and len(list((studio.folder / "01_images").iterdir())) == 1
    for key in ("a"*64, "b"*64):
        assert not accept(file, digest, remote_key=key)
    receiver = studio.media_receiver()
    assert all(receiver.has_remote_key(k*64) for k in "ab")
    studio.media(version["file"]).unlink()
    assert not any(receiver.has_remote_key(k*64) for k in "ab")
    assert receiver(file, digest, remote_key="b"*64)


def test_offline_stop_between_items_keeps_first_file(studio, offline_sync, tmp_path):
    browser, routes = offline_sync
    events, progress = [], []
    browser.connect().contexts[0].expose_function("clicked", events.append)
    routes[FAKE_PROJECT] = """
        <script>function save(i){
            clicked(i)
            const link=document.createElement('a')
            link.download='offline.mp4'
            link.href='data:application/octet-stream;base64,AAAAHGZ0eXBpc29t'
            link.click()
        }</script>""" + "".join(f"""
        <flow-video-tile style="display:block"><video></video>
        <button aria-label="下载" onclick="save({i})">下载</button></flow-video-tile>""" for i in range(3))
    stop = threading.Event()

    def update(counts):
        progress.append(counts)
        if counts["current"] == 1:
            stop.set()

    result = flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, studio.media_receiver(),
                                          stop_event=stop, on_progress=update)
    assert events == [0] and [p["current"] for p in progress] == [0, 1] and all(p["total"] == 3 for p in progress)
    assert result == dict(saved=1, saved_images=0, saved_videos=1, skipped=0, failed=0, stopped=True, limit=32)
    assert flow_sync._matches_media_type(studio.media(studio.data["rows"][0]["versions"][0]["file"]))
    assert flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, studio.media_receiver(),
                                        stop_event=stop)["stopped"] and events == [0]


def test_offline_sync_rejects_unsafe_media_controls(offline_sync, tmp_path):
    browser, routes = offline_sync
    routes[FAKE_PROJECT] = """
        <style>flow-image-tile {display:block; height:60px} img {width:30px;height:30px}</style>
        <script>document.onclick = () => history.replaceState(null, '', '/unexpected')</script>
        <flow-image-tile><img><button type="SUBMIT" aria-label="下载">提交</button></flow-image-tile>
        <form><img><button aria-label="下载">默认提交</button></form>
        <flow-image-tile><img><img><button aria-label="下载">多项</button></flow-image-tile>
        <flow-image-tile><div><img><button aria-label="下载">多按钮</button></div>
            <button hidden aria-label="Download">更多</button></flow-image-tile>
        <div role="toolbar"><img><button aria-label="下载">工具栏</button></div>
        <flow-image-tile onmouseenter="this.querySelector('button').type='submit'">
            <img><button aria-label="下载">悬停后变为提交</button></flow-image-tile>"""
    result = flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, lambda *_: pytest.fail("误下载"))
    assert result == dict(saved=0, saved_images=0, saved_videos=0, skipped=7, failed=0, limit=32)


def test_offline_sync_rejects_recycled_tile_and_reparented_button(offline_sync, tmp_path, monkeypatch):
    browser, routes = offline_sync
    routes[FAKE_PROJECT] = """
        <style>flow-image-tile {display:block;height:80px} img {width:40px;height:40px}</style>
        <flow-image-tile onmouseenter="this.querySelector('img').src='/new'">
          <img src="/original"><button aria-label="下载">下载</button>
        </flow-image-tile>
        <flow-image-tile onmouseenter="this.nextElementSibling.append(this.querySelector('button'))">
          <img><button aria-label="下载">下载</button>
        </flow-image-tile>
        <flow-image-tile><img></flow-image-tile>"""
    for suffix in ("original", "new"):
        routes[chrome.DEFAULT_FLOW_URL.rstrip("/") + "/" + suffix] = ""
    page_type = type(browser.connect().contexts[0].pages[0])
    monkeypatch.setattr(page_type, "expect_download", lambda *a, **kw: pytest.fail("不应尝试下载"))
    result = flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, lambda *_: pytest.fail("误下载"))
    assert result["skipped"] == 2 and result["saved"] == result["failed"] == 0


def test_offline_hover_lost_or_changed_key_skips(offline_sync, tmp_path, monkeypatch):
    browser, routes = offline_sync
    context = browser.connect().contexts[0]
    events = []
    context.expose_function("recordEvent", events.append)
    routes[FAKE_PROJECT] = """
        <style>flow-image-tile,flow-video-tile {display:block;width:200px;height:80px}
               img,video {width:40px;height:40px}</style>
        <script>
          window.addEventListener('click',()=>recordEvent('click'),true)
          function recycle(tile) {
            recordEvent(tile.id)
            const media=tile.firstElementChild
            if(tile.id==='changed')media.src='/replacement'
            else if(tile.id==='poster')media.removeAttribute('poster')
            else media.removeAttribute('src')
          }
        </script>
        <flow-image-tile id="lost" onmouseenter="recycle(this)">
            <img src="/original"><button aria-label="下载">下载</button></flow-image-tile>
        <flow-image-tile id="changed" onmouseenter="recycle(this)">
            <img src="/original"><button aria-label="下载">下载</button></flow-image-tile>
        <flow-video-tile id="poster" onmouseenter="recycle(this)">
            <video poster="/original"></video><button aria-label="Download">下载</button></flow-video-tile>"""
    for suffix in ("original", "replacement"):
        routes[chrome.DEFAULT_FLOW_URL.rstrip("/") + "/" + suffix] = ""
    monkeypatch.setattr(type(context.pages[0]), "expect_download", lambda *a, **kw: pytest.fail("不应等待下载"))
    result = flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path,
                                          lambda *a, **kw: pytest.fail("不应绑定旧指纹"))
    assert result == dict(saved=0, saved_images=0, saved_videos=0, skipped=3, failed=0, limit=32)
    assert events == ["lost", "changed", "poster"]


def test_offline_sync_uses_only_confirmed_key(offline_sync, tmp_path):
    browser, routes = offline_sync
    events, saved = [], []
    browser.connect().contexts[0].expose_function("recordEvent", events.append)
    routes[FAKE_PROJECT] = """
        <style>flow-image-tile {display:block;width:200px;height:80px} img {width:40px;height:40px}</style>
        <script>
          function save(event) {
            recordEvent(event.isTrusted)
            const link=document.createElement('a')
            link.download='offline.png'
            link.href='data:application/octet-stream;base64,iVBORw0KGgo='
            link.click()
          }
        </script>
        <flow-image-tile onmouseenter="this.firstElementChild.src='/confirmed'">
            <img src="data:,a"><button aria-label="下载" onclick="save(event)"><span>下载</span></button></flow-image-tile>
        <flow-image-tile onmouseenter="this.firstElementChild.src='/confirmed'">
            <img><button aria-label="下载" onclick="save(event)">重复</button></flow-image-tile>
        <flow-image-tile>
            <img src="data:,b"><button aria-label="下载" onclick="save(event)">下载</button></flow-image-tile>"""
    address = chrome.DEFAULT_FLOW_URL.rstrip("/") + "/confirmed"
    routes[address] = ""

    def accept(path, digest, **kwargs):
        assert digest == flow_sync.media_digest(path)
        saved.append(kwargs)
        return True

    accept.has_remote_key = lambda key: {"remote_key": key} in saved
    result = flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, accept)
    assert result == dict(saved=2, saved_images=2, saved_videos=0, skipped=1, failed=0, limit=32)
    assert events == [True, True] and saved == [{"remote_key": flow_sync._remote_key("flow-image-tile", address)}, {}]


def test_offline_native_click_checks_final_target(offline_sync, tmp_path, monkeypatch):
    from playwright.sync_api import ElementHandle
    browser, routes = offline_sync
    events, attempts = [], []
    browser.connect().contexts[0].expose_function("recordEvent", events.append)
    changes = ["move", "replace", "recycle", "lost", "toolbar", "relabel", "video", "detach"]
    routes[FAKE_PROJECT] = """
        <style>flow-image-tile {display:block;width:270px;height:80px} img {width:40px;height:40px}</style>
        <script>
          for(const type of ['pointerdown','mousedown','mouseup','click'])
            window.addEventListener(type,()=>recordEvent(type),true)
        </script>
        """ + "".join(f"""
        <div><flow-image-tile><img src="/original"><button id="{change}" aria-label="下载">下载</button>
        </flow-image-tile></div>""" for change in changes[:6]) + """
        <flow-video-tile style="display:block;height:80px"><video width="40" height="40" preload="none"
          src="data:,first"></video><button id="video" aria-label="下载">下载</button></flow-video-tile>
        <flow-image-tile><img src="/original"><button id="detach" aria-label="下载">下载</button></flow-image-tile>"""
    for suffix in ("original", "replacement"):
        routes[chrome.DEFAULT_FLOW_URL.rstrip("/") + "/" + suffix] = ""
    native = ElementHandle.click

    def move_before_dispatch(button, **kwargs):
        assert not kwargs.get("force")
        attempts.append(button.evaluate("""el => {
            const tile=el.parentElement
            switch(el.id) {
              case 'move': el.style.transform='translateX(40px)'; break
              case 'replace': {
                // 新瓦片复用同一按钮、同一媒体节点、同一位置和指纹。
                const other=tile.cloneNode(false)
                tile.replaceWith(other)
                other.append(...tile.childNodes)
                break
              }
              case 'recycle': tile.firstElementChild.src='/replacement'; break
              case 'lost': tile.firstElementChild.removeAttribute('src'); break
              case 'toolbar': tile.parentElement.setAttribute('role','toolbar'); break
              case 'relabel': el.setAttribute('aria-label','其他操作'); break
              case 'video': tile.firstElementChild.src='data:,second'; break
              case 'detach': el.replaceWith(el.cloneNode(true)); break
            }
            return el.id
        }"""))
        native(button, **kwargs)

    monkeypatch.setattr(ElementHandle, "click", move_before_dispatch)
    monkeypatch.setattr(flow_sync, "DOWNLOAD_EVENT_TIMEOUT_MS", 3000)
    result = flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path,
                                          lambda *a, **kw: pytest.fail("误收复用瓦片"))
    assert attempts == changes and events == []
    assert result == dict(saved=0, saved_images=0, saved_videos=0, skipped=len(changes), failed=0, limit=32)


def test_offline_native_press_isolates_unconfirmed_download(offline_sync, tmp_path):
    browser, routes = offline_sync
    events, progress = [], []
    browser.connect().contexts[0].expose_function("recordEvent", events.append)
    routes[FAKE_PROJECT] = """
        <style>flow-image-tile {display:block;width:200px;height:80px} img {width:40px;height:40px}</style>
        <script>
          window.addEventListener('click',()=>recordEvent('click'),true)
          function recycle(event) {
            recordEvent(event.isTrusted)
            event.target.previousElementSibling.src='/replacement'
          }
        </script>
        <flow-image-tile><img src="/original"><button aria-label="下载" onpointerdown="recycle(event)">
          下载</button></flow-image-tile>
        <flow-image-tile><img><button aria-label="下载" onpointerdown="recordEvent('next')">下载</button></flow-image-tile>"""
    for suffix in ("original", "replacement"):
        routes[chrome.DEFAULT_FLOW_URL.rstrip("/") + "/" + suffix] = ""
    with pytest.raises(flow_sync.SyncError, match="防素材错配"):
        flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path,
                                     lambda *a, **kw: pytest.fail("误收按下后变更的素材"), on_progress=progress.append)
    assert events == [True]
    assert progress[-1] == dict(current=1, total=2, saved_images=0, saved_videos=0, skipped=1, failed=0)


def test_offline_sync_waits_for_opaque_button_and_late_event(offline_sync, tmp_path, monkeypatch):
    browser, routes = offline_sync
    events = []
    browser.connect().contexts[0].expose_function("recordClick", events.append)
    routes[FAKE_PROJECT] = """
        <style>
          flow-video-tile {display:block;width:320px;height:130px}
          video, img {width:50px;height:50px}
          button {opacity:0}
        </style>
        <script>
          function save(event) {
            recordClick(event.isTrusted)
            // 高清素材可能在网页完成准备后才触发原生下载，超过原有 10 秒窗口。
            setTimeout(() => {
              const link=document.createElement('a')
              link.download='offline.mp4'
              link.href='data:application/octet-stream;base64,AAAAHGZ0eXBpc29t'
              link.click()
            },10500)
          }
        </script>
        <flow-video-tile><img><video></video><button aria-label="下载" onclick="save(event)">下载</button></flow-video-tile>
        <flow-video-tile><img><video></video><button aria-label="下载" onclick="recordClick(false)">下载</button></flow-video-tile>"""
    original = flow_sync._download_ready
    ready = []

    def transition(page, tile, button):
        # 浏览器判 visible 时工具栏仍透明。第二张卡片在过渡期间变为工具栏，不能点击。
        assert button.is_visible() and button.evaluate("e => getComputedStyle(e).opacity === '0'")
        button.evaluate("""(e, moved) => setTimeout(() => {
            if (moved) e.parentElement.setAttribute('role','toolbar')
            e.style.opacity='1'
        },250)""", bool(ready))
        assert original(page, tile, button)
        assert button.evaluate("e => getComputedStyle(e).opacity === '1'")
        ready.append(True)
        return True

    monkeypatch.setattr(flow_sync, "_download_ready", transition)
    saved = []

    def accept(path, digest):
        saved.append(path.read_bytes()[4:8])
        return True

    result = flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, accept)
    assert ready == [True, True] and events == [True] and saved == [b"ftyp"]
    assert result["saved_videos"] == result["skipped"] == 1 and result["failed"] == 0


def test_offline_unconfirmed_download_cannot_reach_next_card(offline_sync, tmp_path, monkeypatch):
    browser, routes = offline_sync
    clicks, progress = [], []
    browser.connect().contexts[0].expose_function("recordClick", clicks.append)
    routes[FAKE_PROJECT] = """
        <script>
          function late() {
            recordClick(1)
            setTimeout(() => {
              const link=document.createElement('a')
              link.download='late.png'
              link.href='data:application/octet-stream;base64,iVBORw0KGgo='
              link.click()
            },4000)
          }
        </script>
        <article><img width="40" height="40"><button aria-label="下载" onclick="late()">下载</button></article>
        <article><img width="40" height="40"><button aria-label="下载" onclick="recordClick(2)">下载</button></article>"""
    monkeypatch.setattr(flow_sync, "DOWNLOAD_EVENT_TIMEOUT_MS", 1000)
    with pytest.raises(flow_sync.SyncError, match="防素材错配"):
        flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, lambda *_: pytest.fail("误收迟到下载"),
                                     on_progress=progress.append)
    assert clicks == [1] and progress[-1]["current"] == progress[-1]["failed"] == 1
    assert progress[-1]["total"] == 2 and progress[-1]["saved_images"] == 0


def test_offline_sync_stops_on_hover_redirect(offline_sync, tmp_path, monkeypatch):
    browser, routes = offline_sync
    routes[FAKE_PROJECT] = f"""
        <flow-image-tile style="display:block"
              onmouseenter="history.replaceState(null, '', '{FAKE_PROJECT[:-1]}d')">
          <img width="40" height="40"><button aria-label="下载">下载</button>
        </flow-image-tile>"""
    page_type = type(browser.connect().contexts[0].pages[0])
    monkeypatch.setattr(page_type, "expect_download", lambda *a, **kw: pytest.fail("不应尝试下载"))
    with pytest.raises(flow_sync.SyncError, match="已跳转"):
        flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, lambda *_: pytest.fail("误下载"))


def test_offline_sync_skips_format_choices_and_caps_media(offline_sync, tmp_path, monkeypatch):
    browser, routes = offline_sync
    routes[FAKE_PROJECT] = """
        <flow-image-tile style="display:block"><img width="40" height="40">
          <button aria-label="下载" onclick="document.querySelector('menu').hidden=false">下载</button>
          <menu hidden><button onclick="history.replaceState(null, '', '/unexpected')">原图</button></menu>
        </flow-image-tile>""" + '<button aria-label="下载" type="submit">提交</button>' * 32
    page_type = type(browser.connect().contexts[0].pages[0])
    expect = page_type.expect_download
    monkeypatch.setattr(page_type, "expect_download", lambda page, **kw: expect(page, timeout=1000))
    result = flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, lambda *_: pytest.fail("误下载"))
    assert result == dict(saved=0, saved_images=0, saved_videos=0, skipped=31, failed=1, limit=32)


def test_check_page_requires_same_project_origin_and_login_state(offline_flow):
    page, driver, _ = offline_flow
    browser = driver.browser
    page.goto(FAKE_PROJECT + "?hl=zh-CN")
    flow_sync.check_page(browser, page, FAKE_PROJECT)
    with pytest.raises(flow_sync.SyncError):
        flow_sync.check_page(browser, page, chrome.DEFAULT_FLOW_URL)
    for address in (
        FAKE_PROJECT[:-1] + "d?pli=1", FAKE_PROJECT + "/more", FAKE_PROJECT + "/",
        FAKE_PROJECT.replace("https:", "http:"), FAKE_PROJECT.replace(".com/", ".com.invalid/"),
        FAKE_PROJECT.replace(".com/", ".com:444/"), FAKE_PROJECT + "#other",
        FAKE_PROJECT + "?continue=/other", chrome.DEFAULT_FLOW_URL,
    ):
        page.goto(address)
        with pytest.raises(flow_sync.SyncError, match="已跳转"):
            flow_sync.check_page(browser, page, FAKE_PROJECT)
    page.goto("https://accounts.google.com/login")
    with pytest.raises(chrome.LoginRequiredError):
        flow_sync.check_page(browser, page, FAKE_PROJECT)


def test_offline_sync_rejects_create_buttons_and_nested_tab_controls(offline_sync):
    browser, routes = offline_sync
    clicks = []
    browser.connect().contexts[0].expose_function("reportClick", clicks.append)
    routes[chrome.DEFAULT_FLOW_URL] = f"""
        <script>
          document.addEventListener('click', event => {{
            event.preventDefault()
            reportClick(event.target.closest('#projects') ? 'projects' : 'unsafe')
          }}, true)
        </script>
        <button>项目</button>
        <button><i aria-hidden="true">＋</i>项目</button>
        <button role="tab"><i class="material-symbols-outlined">add</i>项目</button>
        <button role="tab"><span aria-hidden="true">＋</span>新建项目</button>
        <button role="tab">add 项目</button><button role="tab">项目设置</button>
        <button role="tab">grid_view项目</button>
        <a href="/other"><span role="tab">项目</span></a>
        <form><button role="tab" type="button">Projects</button></form>
        <div role="tab">项目<a href="/other"></a></div>
        <div role="tab">项目<span aria-hidden="true"><button>操作</button></span></div>
        <div role="tab">项目<input type="submit"></div>
        <button role="tab" id="projects">grid_view<br>项目</button>
        <a href="{FAKE_PROJECT}">离线画册</a>"""
    assert len(flow_sync.sync_projects(browser, "default")) == 1
    assert clicks == ["projects"]


def test_offline_sync_rejects_toolbar_ancestors_before_and_after_hover(offline_sync, tmp_path):
    browser, routes = offline_sync
    events = []
    browser.connect().contexts[0].expose_function("reportEvent", events.append)
    media = '<img width="40" height="40"><button type="button" aria-label="下载">下载</button>'
    routes[FAKE_PROJECT] = f"""
        <style>flow-image-tile {{ display:block; height:60px }}</style>
        <script>document.addEventListener('click', () => reportEvent('click'), true)</script>
        <div role="toolbar"><div>{media}</div></div>
        <div role="menubar"><flow-image-tile><div>{media}</div></flow-image-tile></div>
        <header><div>{media}</div></header><nav><div>{media}</div></nav>
        <footer><div>{media}</div></footer><form><div>{media}</div></form>
        <div><flow-image-tile onmouseenter="this.parentElement.setAttribute('role','toolbar'); reportEvent('hover')">
            {media}
        </flow-image-tile></div>"""
    result = flow_sync.sync_project_media(browser, FAKE_PROJECT, tmp_path, lambda *_: pytest.fail("误下载"))
    assert events == ["hover"]  # 最后一张悬停后才移入工具栏，所有下载按钮均为零点击。
    assert result == dict(saved=0, saved_images=0, saved_videos=0, skipped=7, failed=0, limit=32)


def test_offline_sync_isolates_nested_cards_and_excludes_title_controls(offline_sync):
    browser, routes = offline_sync
    outer, inner, menu, plain = [FAKE_ID[:-1] + digit for digit in "abcd"]
    routes[chrome.DEFAULT_FLOW_URL] = f"""
        <style>.project-card a {{ display:block; width:100px; height:24px }}</style>
        <button role="tab" aria-selected="true">项目</button>
        <div class="project-card">
          <a href="/project/{outer}" aria-label="Open project 外层回退"></a>
          <div class="project-card">
            <a href="https://flow.google.com/project/{inner}" aria-label="Open project 旧标题"></a>
            <h3>内层<span>标题</span><button>更多选项</button><a href="/other">链接</a>
                <span role="button">重命名</span><span role="menu">删除</span></h3>
          </div>
        </div>
        <div class="project-card">
          <a href="/project/{menu}" aria-label="打开项目：菜单回退"></a>
          <div role="menu"><span>删除</span></div><button>更多选项</button>
        </div>
        <div class="project-card">
          <a href="/project/{plain}"></a>
          <div class="project-card"><h3>嵌套占位</h3></div><span>独立标题</span>
        </div>"""
    projects = flow_sync.sync_projects(browser, "default")
    assert {p.remote_id: p.title for p in projects} == {
        outer: "外层回退", inner: "内层标题", menu: "菜单回退", plain: "独立标题",
    }


def test_bound_project_redirect_blocks_generation(studio, offline_edge, monkeypatch):
    from contextlib import nullcontext
    from src import studio as module
    browser = browser_manager.BrowserManager(studio.manager.settings, studio.manager.selectors)
    visited = []

    def fulfill(route):
        visited.append(route.request.url)
        route.fulfill(body="""<button>制作视频</button><button>16:9</button>
            <div role="textbox" aria-label="制作广告" contenteditable="true"
              oninput="history.replaceState({},'', '/other')"></div>
            <button type="submit" aria-label="开始生成" onclick="window.sent++">生成</button>
            <script>window.sent = 0</script>""", content_type="text/html; charset=utf-8")

    with offline_edge.new_context(offline=True, service_workers="block") as context:
        context.route("**/*", fulfill)
        original = context.new_page()
        original.set_content("<script>window.sent = 0</script>")
        monkeypatch.setattr(browser, "connect", lambda: SimpleNamespace(contexts=[context]))
        monkeypatch.setattr(browser, "human_pause", lambda *args: None)
        monkeypatch.setattr(module, "BrowserManager", lambda *a, **kw: nullcontext(browser))
        studio.merge_projects([remote()])
        studio.select("Flow-" + FAKE_ID, False)
        row = studio.add(2, "离线", "text_to_video", "16:9")
        studio.manager._reserve_browser()
        studio.run([row])
        assert visited == [FAKE_PROJECT]
        assert original.evaluate("sent") == context.pages[-1].evaluate("sent") == 0
        assert row["attempt"] == 1 and "已跳转" in row["error"]


def test_offline_upload_menu(offline_flow, tmp_path):
    page, driver, _ = offline_flow
    page.set_content("""
        <button aria-label="在提示框中添加素材" onclick="upload.hidden=false">添加素材</button>
        <button aria-label="上传" id="upload" hidden onclick="pick()">上传</button>
        <script>
        function pick() {
            const input = document.createElement('input')
            input.type = 'file'
            input.onchange = () => {
                const preview = document.createElement('div')
                preview.dataset.testid = 'thumbnail'
                preview.textContent = input.files[0].name
                document.body.append(preview)
            }
            input.click()
        }
        </script>""")
    image = tmp_path / "offline.png"
    page.locator("button").first.screenshot(path=image)
    driver.settings.flow.upload_wait_timeout_seconds = 3
    driver._upload_reference_images(page, [str(image)])
    assert page.locator("[data-testid=thumbnail]").inner_text() == image.name


@pytest.mark.parametrize("partial", [False, True])
def test_multi_result_capture_and_archive_without_resubmit(studio, offline_flow, monkeypatch, partial):
    from contextlib import nullcontext
    from src import studio as module
    page, driver, _ = offline_flow
    s = studio
    driver.settings.flow.task_timeout_seconds = 6
    page.evaluate("""partial => {
        document.querySelector("button").textContent = "制作图片"
        document.querySelector("[role=textbox]").setAttribute("aria-label", "描述您的目标")
        window.clicks = [0,0,0,0]
        function add(i) {
            const el=document.createElement('a')
            el.download=partial && i===2 ? 'wrong.txt' : 'result.png'
            el.href='data:text/plain,version'+i
            el.textContent='Download'
            el.setAttribute('aria-label','下载')
            el.onclick=()=>clicks[i]++
            const img=document.createElement('img')
            img.width=48
            img.height=48
            img.style.background=['black','red','green','blue'][i]
            document.body.append(img)
            document.body.append(el)
        }
        add(0)
        document.querySelector('#submit').onclick=()=>{
            window.sent++
            add(1)
            setTimeout(()=>{add(2);add(3)},300)
        }
    }""", partial)
    row = s.add(1, "离线画面", "image", "16:9")
    # Playwright 同步对象只能在创建它的线程上使用，直接在该线程运行实际队列。
    monkeypatch.setattr(module, "BrowserManager", lambda *a, **kw: nullcontext(driver.browser))
    monkeypatch.setattr(module, "FlowDriver", lambda *a, **kw: driver)
    s.manager._reserve_browser()
    s.run([row])
    assert page.evaluate("[sent,clicks]") == [1, [0, 1, 2 if partial else 1, 1]]
    s.select(s.name, False)
    stored = s.row(row["id"])
    assert stored["attempt"] == 1 and stored["status"] == ("failed" if partial else "done")
    if partial:
        assert "保留 2" in stored["error"]
    files = [s.media(v["file"]) for v in stored["versions"]]
    assert all(s.media(v["shot"]).read_bytes().startswith(b"\x89PNG") for v in stored["versions"])
    assert [p.read_bytes() for p in files] == [b"version1", *([] if partial else [b"version2"]), b"version3"]


@pytest.mark.parametrize("width", [1020, 1280])
def test_offline_studio_interactions_and_layout(manager, offline_edge, monkeypatch, width):
    """真实 HTML、JS 与本地接口交互，页面请求仅可到本次隔离服务。"""
    s = manager.studio
    s.select("本地样片", True)
    s.merge_projects([remote("离线云端演示")])
    s.select("Flow-" + FAKE_ID, False)
    for _ in range(2):
        row = s.add(2, "离线演示", "text_to_video", "16:9")
        for _ in range(3):
            row["versions"].append(fake_output(s, row))
        row["status"] = "done"
    s.save()
    runs, errors = [], []
    monkeypatch.setattr(s, "start", lambda cmd: runs.append(s.row(cmd["id"])["prompt"]))
    monkeypatch.setattr(s, "export", lambda: s.folder)
    monkeypatch.setattr(os, "startfile", lambda *_: None)
    server = desktop.DesktopLocalServer(manager)
    url = server.start()
    page = offline_edge.new_page(viewport={"width": width, "height": 840}, service_workers="block")
    page.set_default_timeout(5000)
    page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(url + "/") else route.abort())
    page.on("pageerror", lambda error: errors.append(error.name))

    def click(selector):
        page.locator(selector).first.click()
        page.wait_for_function("!working")

    def layout():
        assert page.evaluate("""() => [document.documentElement, ...document.querySelectorAll(
            '#workspace,header,#sidebar,.split,.editor,.params,.versions,.between,#actions,#addBar'
        )].every(e => e.scrollWidth <= e.clientWidth + 1)""")
        assert page.locator("#sidebar").bounding_box()["width"] == 252
        assert page.locator("header").bounding_box()["height"] == 60

    try:
        page.goto(url)
        page.locator("#syncMedia").wait_for()
        page.wait_for_function("document.querySelector('.brand img').naturalWidth === 64")
        click("#collapse")
        assert not page.locator("#sidebar").is_visible()
        click("#expand")
        click("#add")
        area = page.locator("#image_001 textarea")
        assert area.evaluate("el => document.activeElement === el")
        assert page.locator("[data-op=rerun]").is_disabled()
        area.fill("离线\n多行")
        click("[data-op=rerun]")
        assert runs == ["离线\n多行"]
        area.fill("保留草稿")
        click("#add")
        assert page.locator("#image_002 textarea").evaluate("el => document.activeElement === el")
        assert s.row("image_001")["prompt"] == "保留草稿"
        click("#image_002 [data-op=delete]")
        click("#paste")
        page.locator("#lines").fill("两行\n\n测试")
        page.locator("#lines").press("Control+Enter")
        page.locator("#modal").wait_for(state="hidden")
        assert page.locator(".split").count() == 3
        area.fill("切换前最新草稿")
        click("[data-project='本地样片']")
        assert not page.locator("#syncMedia").is_visible()
        click("[data-project^='Flow-']")
        assert area.input_value() == "切换前最新草稿"
        page.locator("#files").set_input_files(dict(
            name="模拟.png", mimeType="image/png",
            buffer=page.locator("#sidebar .brand img").screenshot()
        ))
        page.locator(".art").wait_for()
        click(".art")
        assert page.locator("#modal img").is_visible()
        click("#close")
        layout()
        click("[data-zone='2']")
        click("[data-op=attach]")
        click(".pick label")
        click("#confirm")
        assert s.row("shot_001")["mode"] == "ingredients_to_video"
        assert page.locator(".refs img").count() == 1
        layout()
        click(".refs [data-op=remove]")
        assert not s.row("shot_001")["refs"]
        click("#add")
        assert page.locator("#shot_003 textarea").evaluate("el => document.activeElement === el")
        click("[data-zone='3']")
        click("#shot_001 [data-index='1'] [data-op=choose]")
        click("#shot_002 [data-op=choose]")
        click("#shot_002 [data-op=up]")
        assert s.data["order"] == ["shot_002", "shot_001"]
        assert page.locator(".selected").count() == 2
        layout()
        click("[data-op=export]")
        click("#shot_001 [data-op=back]")
        assert page.locator("#shot_001 textarea").evaluate("el => document.activeElement === el")
        click("#theme")
        assert page.locator("html.dark").count() == 1
        assert not errors
    finally:
        page.close()
        server.stop()
