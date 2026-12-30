"""通过当前独立浏览器可见的项目链接、媒体卡片和下载控件同步。"""
from __future__ import annotations

import hashlib
import re
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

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


def _same_flow_page(actual, expected):
    """仅放行浏览器附加的语言和登录提示参数，绑定地址仍须规范。"""
    try:
        if expected not in (DEFAULT_FLOW_URL, DEFAULT_FLOW_URL.rstrip("/")):
            project_id(expected)
        target, current = urlsplit(expected), urlsplit(actual)
    except ValueError:
        return False
    return (
        current.scheme == target.scheme and current.netloc == target.netloc
        and (current.path or "/") == (target.path or "/")
        and not current.fragment
        and (not current.query or all(
            re.fullmatch(r"pli=[0-9]+|hl=[a-zA-Z0-9-]+", part)
            for part in current.query.split("&")
        ))
    )


def check_page(browser, page, url):
    client = _verified_browser(browser)
    if page not in client.contexts[0].pages or page.is_closed() or not _same_flow_page(page.url, url):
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
    """仅收取当前已渲染的列表。给异步渲染留时间，不翻页、不滚动抓取。"""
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


def _is_projects_tab(tab, rules):
    """先排除创建操作与嵌套控件，再核对整个标签的可见文字。"""
    return tab.evaluate(r"""(el, icon) => {
        if (el.getAttribute('role') !== 'tab' || el.form ||
            el.closest('a,form,input,select,textarea,[href],:disabled,[aria-disabled="true"]') ||
            el.getAttribute('type')?.trim().toLowerCase() === 'submit') return false;
        const controls = 'a,button,input,select,textarea,form,[role="button"],[role="link"],[role="tab"],[role="menuitem"]';
        if (el.parentElement?.closest(controls) || el.querySelector(controls)) return false;

        const create = /[+＋]|新建|创建|\b(?:add|create|new)(?:\b|_)/i;
        if (create.test(el.getAttribute('aria-label')) || create.test(el.title)) return false;
        const nodes = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
        const parts = [];
        while (nodes.nextNode()) {
            const node = nodes.currentNode, parent = node.parentElement;
            const text = node.data.trim();
            if (!text || !parent.checkVisibility({checkVisibilityCSS: true})) continue;
            if (create.test(text)) return false;
            if (!parent.closest(icon)) parts.push(text);
        }
        const label = parts.join(' ').replace(/^grid_view\s+/i, '').replace(/\s+/g, '');
        return /^(项目|Projects)$/i.test(label);
    }""", rules["icon"])


def _projects_tab(page, rules):
    candidates = page.locator(rules["projects_tab"]).and_(page.get_by_role("tab"))
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        for tab in candidates.element_handles():
            if _is_projects_tab(tab, rules):
                return tab
        page.wait_for_timeout(150)
    raise SyncError("未找到可见的「项目」标签，请确认已登录并检查页面适配")


def _project_title(link, rules):
    """多项目卡片只信当前链接的标签，单项目卡片只取本层非交互文本。"""
    text = link.evaluate("""(link, rules) => {
        const card = link.closest(rules.project_card);
        if (card && [...card.querySelectorAll('a[href]')].some(
            other => other !== link && other.pathname?.startsWith('/project/'))) return '';

        // 旧版没有卡片容器，标题直接在当前链接内。
        const root = card || link;
        const ignore = rules.project_ignore + ',menu,[role="menu"],[role="menubar"],[role="menuitem"],input,select,textarea';
        const nodes = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        let first = '', heading = null, title = '';
        while (nodes.nextNode()) {
            const node = nodes.currentNode, el = node.parentElement;
            if (!node.data.trim() || el.closest(rules.project_card) !== card ||
                el.closest(rules.icon) || !el.checkVisibility({checkVisibilityCSS: true})) continue;
            const control = el.closest(ignore);
            if (control && !(root === link && control === link)) continue;
            const owner = el.closest(rules.project_title);
            if (owner && root.contains(owner)) {
                heading ||= owner;
                if (owner === heading) title += node.data;
            } else {
                first ||= node.data;
            }
        }
        return (title || first).trim();
    }""", rules)
    if not text:
        label = link.get_attribute("aria-label") or ""
        text = re.sub(r"^(?:Open\s+project\b|打开项目)\s*[:：]?\s*", "", label.strip(), flags=re.I)
    return text.splitlines()[0].strip()[:100] if text else ""


def sync_projects(browser, profile):
    rules = browser.selectors["sync"]
    projects = {}
    with _temporary_page(browser, DEFAULT_FLOW_URL) as page:
        handle = _projects_tab(page, rules)
        check_page(browser, page, DEFAULT_FLOW_URL)
        if not _is_projects_tab(handle, rules):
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
            title = _project_title(card, rules)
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
    """悬停前后均检查整条祖先链，再在八层内核对单媒体、单下载按钮。"""
    if not button.evaluate("""el => el.tagName === 'BUTTON' && !el.form && !el.hasAttribute('href')
        && !el.closest('a,[role="link"],[role="toolbar"],[role="menubar"],header,nav,footer,form')
        && el.getAttribute('type')?.trim().toLowerCase() !== 'submit'
        && /^(下载|Download)$/i.test(el.getAttribute('aria-label') || '')"""):
        return None
    in_tile = button.evaluate("(el, tile) => !!el.closest(tile)", rules["media_tile"])
    node = button
    for _ in range(8):
        node = node.query_selector(rules["parent"])
        if node is None or node.evaluate("el => ['BODY','HTML','MAIN','NAV','HEADER'].includes(el.tagName)"):
            return None
        if in_tile and not node.evaluate("(el, tile) => el.matches(tile)", rules["media_tile"]):
            continue
        if not in_tile and node.query_selector(rules["media_tile"]):
            return None
        media = node.query_selector_all(rules["media"])
        if media or in_tile:
            if len(media) == 1 and media[0].is_visible() and len(node.query_selector_all(rules["download"])) == 1:
                return node
            return None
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


@contextmanager
def _media_buttons(browser, page, url, rules):
    """窄瓦片会按容器宽度收起下载按钮。仅在同步临时页缩小默认字号，让网页自行排版。"""
    buttons = _settled_items(page, rules["download"], MAX_MEDIA)
    compact = page.evaluate("""([buttons, tile]) => buttons.some(button => {
        const bar = button.closest('flow-hotbar-container');
        if (!bar?.closest(tile) || button.hidden || button.getAttribute('aria-haspopup')) return false;
        const width = bar.getBoundingClientRect().width;
        return width > 0 && width < 12 * parseFloat(getComputedStyle(document.documentElement).fontSize)
            && getComputedStyle(bar).containerType === 'inline-size' && getComputedStyle(button).display === 'none';
    })""", [buttons, rules["media_tile"]])
    if not compact:
        yield buttons
        return

    check_page(browser, page, url)
    control = page.context.new_cdp_session(page)
    try:
        control.send("Page.setFontSizes", {"fontSizes": {"standard": 10}})
        # 虚拟列表延迟替换瓦片，数量可能不变。重排后丢弃旧句柄，再按原规则核验。
        page.wait_for_timeout(3000)
        yield _settled_items(page, rules["download"], MAX_MEDIA)
    finally:
        control.detach()


def sync_project_media(browser, url, folder, accept):
    """逐个处理当前项目内的显式下载按钮。已接收的本地文件不受后续失败影响。"""
    project_id(url)
    rules = browser.selectors["sync"]
    saved_images = saved_videos = skipped = failed = 0
    with _temporary_page(browser, url) as page, _media_buttons(browser, page, url, rules) as buttons:
        for button in buttons:
            check_page(browser, page, url)
            with TemporaryDirectory(dir=folder) as temp:
                try:
                    card = _media_card(button, rules)
                    if card is None:
                        skipped += 1
                        continue
                    # 后台页连续下载时，浏览器可能降低用于判断元素稳定性的帧率。
                    card.scroll_into_view_if_needed(timeout=6000)
                    card.hover(timeout=6000)
                    button.wait_for_element_state("visible", timeout=2500)
                    # 视频预览加载时，播放器会与封面短暂共存。等网页移除封面后再做完整校验。
                    if card.evaluate("""el => el.localName === 'flow-video-tile'
                            && el.querySelectorAll('video').length === 1 && el.querySelectorAll('img').length === 1
                            && ![...el.querySelectorAll('video,img')].every(node => node.checkVisibility())"""):
                        try:
                            card.wait_for_selector("img", state="detached", timeout=5000)
                        except PlaywrightTimeoutError:
                            skipped += 1
                            continue
                    # 悬停可以触发重绘、换页或替换按钮。点击前重新核对归属和同一张卡片。
                    current = _media_card(button, rules)
                    if current is None or not card.evaluate("(el, other) => el === other", current):
                        skipped += 1
                        continue
                    check_page(browser, page, url)
                    with page.expect_download(timeout=10000) as event:
                        button.click(timeout=3000)
                    path = save_download(event.value, Path(temp) / uuid4().hex, (*IMAGE_TYPES, ".mp4"))
                    if not _matches_media_type(path):
                        raise ValueError("文件与媒体格式不符")
                except (PlaywrightError, OSError, ValueError):
                    # 仅弹出格式/清晰度菜单时等待下载超时，记本项失败，不代选或再次点击。
                    failed += 1
                    continue
                check_page(browser, page, url)
                if not accept(path, media_digest(path)):
                    skipped += 1
                elif path.suffix == ".mp4":
                    saved_videos += 1
                else:
                    saved_images += 1
    return dict(saved=saved_images + saved_videos, saved_images=saved_images, saved_videos=saved_videos,
                skipped=skipped, failed=failed, limit=MAX_MEDIA)
