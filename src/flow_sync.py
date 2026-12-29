"""通过当前独立浏览器可见的项目链接、媒体卡片和下载控件同步。"""
from __future__ import annotations

import hashlib
import re
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .browser_manager import LoginRequiredError
from .config_loader import DEFAULT_FLOW_URL
from .models import StudioProject, project_id

MAX_PROJECTS = 100
MAX_MEDIA = 32
IMAGE_TYPES = (".png", ".jpg", ".jpeg", ".webp")


class SyncError(RuntimeError):
    """可直接显示给用户的固定提示，不包含页面内容。"""

    allow_auto_retry = False


def _verified_browser(browser):
    client = browser.connect()  # 复用连接时再次核对监听进程及 Profile
    if any(not p.is_closed() and browser.is_login_page(p) for p in client.contexts[0].pages):
        raise LoginRequiredError("请在独立浏览器完成登录后重试")
    return client


def check_page(browser, page, url):
    client = _verified_browser(browser)
    if page not in client.contexts[0].pages or page.url != url:
        raise SyncError("页面已跳转，已停止操作。请检查 Flow 项目地址和访问权限")


def project_page(browser, url):
    """用户主动打开或生成时只复用完全匹配的标签页，保留其他项目。"""
    project_id(url)
    context = _verified_browser(browser).contexts[0]
    page = next((p for p in context.pages if not p.is_closed() and p.url == url), None)
    if page is None:
        page = context.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            check_page(browser, page, url)
        except Exception:
            page.close()
            raise
    check_page(browser, page, url)
    return page


@contextmanager
def _temporary_page(browser, url):
    """只创建一个有唯一标记的后台空白页。所有业务操作均经可见 UI 进行。"""
    if url != DEFAULT_FLOW_URL:
        project_id(url)
    client = _verified_browser(browser)
    context = client.contexts[0]
    blank = "about:blank#flow-" + uuid4().hex
    # 普通 new_page 会抢走当前页焦点。这里只用浏览器的开页命令，不读取任何页面数据。
    control = client.new_browser_cdp_session()
    page = None
    try:
        with context.expect_page(predicate=lambda p: p.url == blank, timeout=5000) as created:
            control.send("Target.createTarget", {"url": blank, "background": True})
        page = created.value
        _verified_browser(browser)
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        check_page(browser, page, url)
        yield page
        check_page(browser, page, url)
    finally:
        try:
            if page is None:
                page = next((p for p in context.pages if p.url == blank), None)
            if page and not page.is_closed():
                page.close()
        finally:
            control.detach()


def _settled_items(page, selector, limit):
    """仅收取当前可见列表。给异步渲染留时间，不翻页、不滚动抓取。"""
    items = page.locator(selector)
    deadline = time.monotonic() + 6
    last = 0
    while time.monotonic() < deadline:
        count = items.count()
        if count and count == last:
            break
        last = count
        page.wait_for_timeout(400)
    return items.element_handles()[:limit]


def sync_projects(browser, profile):
    rules = browser.selectors["sync"]
    projects = {}
    with _temporary_page(browser, DEFAULT_FLOW_URL) as page:
        tab = page.locator(rules["projects_tab"]).filter(
            has_text=re.compile(r"^\s*(项目|Projects)\s*$", re.I)
        ).first
        try:
            tab.wait_for(state="visible", timeout=6000)
        except Exception:
            raise SyncError("未找到可见的「项目」标签，请确认已登录并检查页面适配") from None
        check_page(browser, page, DEFAULT_FLOW_URL)
        # 选择器即使被改动也不能使同步过程点击表单提交或其他操作。
        handle = tab.element_handle()
        if not handle.evaluate("""el => (el.tagName === 'BUTTON' || el.getAttribute('role') === 'tab')
            && !el.form && !el.href && el.getAttribute('type') !== 'submit'
            && /^(项目|Projects)$/i.test(el.innerText.trim())"""):
            raise SyncError("无法确认项目标签，已停止同步")
        if handle.get_attribute("aria-selected") != "true":
            handle.click(timeout=4000)
        cards = _settled_items(page, rules["project_link"], MAX_PROJECTS)
        check_page(browser, page, DEFAULT_FLOW_URL)
        for card in cards:
            href = card.get_attribute("href") or ""
            url = "https://flow.google.com" + href if href.startswith("/project/") else href
            try:
                key = project_id(url)
            except ValueError:
                continue
            if key in projects or not card.is_visible():
                continue
            heading = card.query_selector(rules["project_title"])
            text = (heading or card).inner_text().strip().splitlines()
            title = (text[0] if text else card.get_attribute("aria-label") or "").strip()[:100]
            projects[key] = StudioProject(
                source="flow", remote_id=key, remote_url=url, remote_profile=profile,
                title=title or "Flow 项目 " + key[:8],
            )
    return list(projects.values())


def save_download(download, destination: Path, allowed):
    """只采用浏览器建议文件名的扩展名。临时落盘成功后独占创建，绝不覆盖。"""
    suffix = Path(download.suggested_filename).suffix.lower()
    if suffix not in allowed or download.failure():
        raise ValueError("下载失败或格式不支持")
    destination = destination.with_suffix(suffix)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temp:
        source = Path(temp) / "download"
        download.save_as(str(source))
        if source.stat().st_size == 0:
            raise ValueError("下载文件为空")
        while True:
            try:
                output = destination.open("xb")
                break
            except FileExistsError:
                destination = destination.with_stem(destination.stem + "_" + uuid4().hex[:8])
        try:
            with output, source.open("rb") as data:
                shutil.copyfileobj(data, output)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
    return destination


def media_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as data:
        for block in iter(lambda: data.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _media_card(button, rules):
    """限制在与下载按钮最近、只含一项媒体的卡片，排除工具栏及提交按钮。"""
    if not button.is_visible() or not button.evaluate("""el => el.tagName === 'BUTTON'
        && !(el.form && el.type === 'submit') && el.getAttribute('type') !== 'submit'
        && /^(下载|Download)$/i.test(el.getAttribute('aria-label') || '')"""):
        return None
    node = button
    for _ in range(5):
        node = node.query_selector(rules["parent"])
        if node is None or node.evaluate("el => ['BODY','HTML','MAIN'].includes(el.tagName)"):
            return None
        media = node.query_selector_all(rules["media"])
        if len(media) == 1 and len(node.query_selector_all(rules["download"])) == 1:
            return media[0]
    return None


def _matches_media_type(path):
    with path.open("rb") as stream:
        head = stream.read(12)
    return (
        path.suffix == ".png" and head.startswith(b"\x89PNG\r\n\x1a\n")
        or path.suffix in (".jpg", ".jpeg") and head.startswith(b"\xff\xd8\xff")
        or path.suffix == ".webp" and head.startswith(b"RIFF") and head[8:12] == b"WEBP"
        or path.suffix == ".mp4" and head[4:8] == b"ftyp"
    )


def sync_project_media(browser, url, folder, accept):
    """逐个处理当前项目内的显式下载按钮。已接收的本地文件不受后续失败影响。"""
    project_id(url)
    rules = browser.selectors["sync"]
    saved = skipped = failed = 0
    with _temporary_page(browser, url) as page:
        buttons = _settled_items(page, rules["download"], MAX_MEDIA)
        for button in buttons:
            check_page(browser, page, url)
            with TemporaryDirectory(dir=folder) as temp:
                try:
                    if _media_card(button, rules) is None:
                        skipped += 1
                        continue
                    with page.expect_download(timeout=10000) as event:
                        button.click(timeout=3000)
                    path = save_download(event.value, Path(temp) / uuid4().hex, (*IMAGE_TYPES, ".mp4"))
                    if not _matches_media_type(path):
                        raise ValueError("文件与媒体格式不符")
                except Exception:
                    failed += 1
                    continue
                check_page(browser, page, url)
                if accept(path, media_digest(path)):
                    saved += 1
                else:
                    skipped += 1
    return dict(saved=saved, skipped=skipped, failed=failed, limit=MAX_MEDIA)
