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

import json
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from fastapi.testclient import TestClient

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
    TaskItem,
    TaskResult,
    TaskStatus,
    utc_now_iso,
)
from src.queue_runner import QueueRunner
from src.server import LocalBridgeService, create_app, create_mcp_server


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
    assert settings.cdp.endpoint == "http://127.0.0.1:9222"
    assert settings.server.host == "127.0.0.1"

    tmp_yaml = tmp_path / "settings.yaml"
    settings.flow.task_timeout_seconds = 360
    save_settings(settings, tmp_yaml)
    reloaded = load_settings(tmp_yaml)
    assert reloaded.flow.task_timeout_seconds == 360

    selectors = load_selectors(settings.paths.selectors_file)
    tmp_sel = tmp_path / "selectors.json"
    save_selectors(selectors, tmp_sel)
    reloaded_sel = load_selectors(tmp_sel)
    assert "prompt_input" in reloaded_sel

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
    page = offline_edge.new_page()
    page.context.set_offline(True)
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
    monkeypatch.setattr(browser, "ensure_flow_page", lambda: page)
    monkeypatch.setattr(browser, "human_pause", lambda *args: None)
    driver = FlowDriver(browser, settings, selectors, interactive=False)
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
