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

from .browser_manager import LoginRequiredError
from .config_loader import DEFAULT_FLOW_URL
from .models import StudioProject, project_id

MAX_PROJECTS = 100
MAX_MEDIA = 32
IMAGE_TYPES = (".png", ".jpg", ".jpeg", ".webp")
# expect_download 从点击前开始计时，须覆盖后台页的低帧率和网页准备高清视频的时间。
DOWNLOAD_EVENT_TIMEOUT_MS = 45000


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
        if url != DEFAULT_FLOW_URL:
            # 只在同步素材的临时页先于网页注册捕获监听，用户原有标签页不受影响。
            page.add_init_script(_DOWNLOAD_GUARD)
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


def _remote_key(tile_tag, source):
    """只保留稳定资产路径的单向指纹，缺少有效路径时改用文件内容去重。"""
    if tile_tag not in ("flow-image-tile", "flow-video-tile") or not isinstance(source, str) or not source:
        return None
    try:
        parts = urlsplit(source)
        host = parts.hostname
        if (parts.scheme not in ("http", "https") or not host or parts.username is not None
                or parts.port == 0 or any(c.isspace() for c in host)):
            return None
        if parts.port is not None and parts.port != (443 if parts.scheme == "https" else 80):
            host = f"{host}:{parts.port}"
        path = re.sub(r"=[swh]\d+(?:-[\w]+)*$", "", parts.path)
        if not path.strip("/"):
            return None
        return hashlib.sha256(f"{tile_tag}:{host.lower()}{path}".encode()).hexdigest()
    except ValueError:
        return None


_CARD_SOURCE = """el => {
    const image = el.querySelector('img[src]'), video = el.querySelector('video[poster]');
    return [el.localName, image?.getAttribute('src')?.trim() && image.src,
            video?.getAttribute('poster')?.trim() && video.poster];
}"""


def _source_key(tag, src, poster):
    return _remote_key(tag, src) or _remote_key(tag, poster)


def _card_remote_key(card):
    return _source_key(*card.evaluate(_CARD_SOURCE))


# 悬停前、悬停后及浏览器分发原生事件时使用完全相同的归属判定。
_MEDIA_CARD = """(el, rules) => {
    if (!el.isConnected || el.tagName !== 'BUTTON' || el.form || el.hasAttribute('href')
        || el.closest('a,[role="link"],[role="toolbar"],[role="menubar"],header,nav,footer,form')
        || el.getAttribute('type')?.trim().toLowerCase() === 'submit'
        || !/^(下载|Download)$/i.test(el.getAttribute('aria-label') || '')) return null;
    const tile = el.closest(rules.media_tile);
    let node = el;
    for (let i = 0; i < 8; i++) {
        node = node.parentElement;
        if (!node || node.matches('body,html,main,nav,header')) return null;
        if (tile && node !== tile) continue;
        if (node.querySelector(rules.media_tile) || node.parentElement?.closest(rules.media_tile)) return null;
        const media = [...node.querySelectorAll(rules.media)];
        if (!media.length && !tile) continue;
        const downloads = node.querySelectorAll(rules.download);
        if (downloads.length !== 1 || downloads[0] !== el) return null;
        if (media.length !== 1 && !(tile && node.localName === 'flow-video-tile' && media.length === 2
            && node.querySelectorAll('video').length === 1 && node.querySelectorAll('img').length === 1)) return null;
        return media.some(item => {
            const rect = item.getBoundingClientRect();
            return rect.width > 0 && rect.height > 0 && item.checkVisibility({checkVisibilityCSS:true});
        }) ? node : null;
    }
    return null;
}"""


def _media_card(button, rules):
    """悬停前后均检查完整祖先链。仅独立视频瓦片允许播放器与一张封面共存。"""
    handle = button.evaluate_handle(_MEDIA_CARD, rules)
    card = handle.as_element()
    if card is None:
        handle.dispose()
    return card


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
        candidates = page.locator(rules["download"])
        for _ in range(12):
            page.wait_for_timeout(150)
            if candidates.evaluate_all("""(buttons, [tile, limit]) => buttons.slice(0,limit).some(button =>
                    button.closest('flow-hotbar-container')?.closest(tile) && !button.hidden
                    && !button.getAttribute('aria-haspopup') && getComputedStyle(button).display !== 'none'
                )""", [rules["media_tile"], MAX_MEDIA]):
                break
        yield candidates.element_handles()[:MAX_MEDIA]
    finally:
        control.detach()


def sync_project_media(browser, url, folder, accept, *, stop_event=None, on_progress=None):
    """逐个处理当前项目内的显式下载按钮。已接收的本地文件不受后续失败影响。"""
    project_id(url)
    rules = browser.selectors["sync"]
    counts = dict(saved_images=0, saved_videos=0, skipped=0, failed=0)
    has_remote_key = getattr(accept, "has_remote_key", None)

    def stopped():
        return stop_event is not None and stop_event.is_set()

    def result():
        summary = dict(**counts, saved=counts["saved_images"] + counts["saved_videos"], limit=MAX_MEDIA)
        if stop_event is not None:
            summary["stopped"] = stopped()
        return summary

    if stopped():
        return result()
    with _temporary_page(browser, url) as page, _media_buttons(browser, page, url, rules) as buttons:
        pending_download = False
        if on_progress:
            on_progress(dict(current=0, total=len(buttons), **counts))
        for button in buttons:
            if stopped():
                break
            check_page(browser, page, url)
            outcome = _sync_card(browser, page, url, rules, button, folder, accept, has_remote_key,
                                 pending_download=pending_download)
            if outcome in ("unconfirmed", "interrupted"):
                pending_download = True
                outcome = "failed" if outcome == "unconfirmed" else "skipped"
            counts[outcome] += 1
            if on_progress:
                on_progress(dict(current=sum(counts.values()), total=len(buttons), **counts))
    return result()


# Playwright 的原生 click 会等待可操作性并重新定位。把命中时的快照留在临时页，
# 在事件送达网页前同步复核，期间即便同一个按钮节点被移用，也不会点击新的目标。
_DOWNLOAD_GUARD = """(() => {
    if (window !== top) return;
    const mediaCard = """ + _MEDIA_CARD + """;
    const source = """ + _CARD_SOURCE + """;
    let candidate, armed = false, blocked = false, pressed = false, clicked = false;
    const hits = (el, target) => target instanceof Element && target.closest('button') === el
        && !target.closest('a,[role="link"],input,select,textarea');
    // 无封面的视频没有可入库的指纹，仍须防同一播放器在按下前换源。
    const videoSource = media => media?.localName === 'video'
        ? media.getAttribute('src') ?? media.querySelector('source')?.getAttribute('src') : null;
    function position(el) {
        if (el.matches(':disabled') || el.closest('[inert],[aria-disabled="true"]')
            || !el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})) return null;
        const rect = el.getBoundingClientRect();
        const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
        return hits(el, hit) ? rect : null;
    }
    function matches() {
        const {tile, el, rect, asset, media, video, url, rules} = candidate;
        if (location.href !== url || mediaCard(el, rules) !== tile) return false;
        const now = position(el);
        if (!now || !['x','y','width','height'].every(k => rect[k] === now[k])) return false;
        if (!source(tile).every((v, i) => v === asset[i])) return false;
        return media === (tile.querySelector('video') || tile.querySelector('img')) && videoSource(media) === video;
    }
    function capture(event) {
        if (!armed || !event.isTrusted) return;
        const {el} = candidate;
        if (!blocked && !clicked && event.button === 0 && (pressed || event.type === 'pointerdown') && matches()
            && hits(el, event.target) && hits(el, document.elementFromPoint(event.clientX, event.clientY))) {
            pressed = true;
            if (event.type === 'click') clicked = true;
            return;
        }
        blocked = true;
        event.preventDefault();
        event.stopImmediatePropagation();
    }
    for (const type of ['pointerdown','mousedown','pointerup','mouseup','click'])
        window.addEventListener(type, capture, {capture:true, passive:false});
    Object.defineProperty(window, '__flowSyncDownload', {value: Object.freeze({
        ready(tile, el) {
            if (!el.isConnected || !tile.contains(el)) return 'changed';
            const rect = position(el);
            if (!rect) return false;
            const media = tile.querySelector('video') || tile.querySelector('img');
            candidate = {tile, el, rect, media, video:videoSource(media), asset:source(tile), url:location.href};
            return true;
        },
        confirm(tile, el, rules) {
            if (candidate?.tile !== tile || candidate.el !== el) return null;
            candidate.rules = rules;
            return matches() ? candidate.asset : null;
        },
        arm() {
            blocked = pressed = clicked = false;
            armed = matches();
            return armed;
        },
        finish() {
            armed = false;
            const state = clicked ? 'clicked' : pressed ? 'interrupted'
                : blocked || !matches() ? 'skipped' : 'unconfirmed';
            candidate = null;
            return state;
        }
    })});
})()"""


def _download_ready(page, card, button):
    """visible 包含透明元素。只等同一按钮实际显现并能够接收点击，不等封面移除。"""
    ready = page.wait_for_function("([tile, el]) => window.__flowSyncDownload.ready(tile, el)",
                                   arg=[card, button], polling=100, timeout=6000)
    try:
        return ready.json_value() is True
    finally:
        ready.dispose()


class _ClickAborted(Exception):
    """在 expect_download 内取消等待，避免把随后到达的事件误认作本项下载。"""


def _click_download(page, button):
    if not page.evaluate("() => window.__flowSyncDownload.arm()"):
        raise _ClickAborted("skipped")
    completed = False
    try:
        button.click(timeout=8000)
        completed = True
    except PlaywrightError:
        # 控件脱离文档或被遮挡也会使 click 报错，按实际已分发的事件确定能否继续。
        pass
    finally:
        state = page.evaluate("() => window.__flowSyncDownload.finish()")
    if state != "clicked":
        # 若网页已收到按下事件，按未确认下载隔离后续按钮，防止迟到事件串项。
        raise _ClickAborted(state)
    if not completed:
        raise _ClickAborted("unconfirmed")


def _sync_card(browser, page, url, rules, button, folder, accept, has_remote_key, *, pending_download=False):
    try:
        card = _media_card(button, rules)
        if card is None:
            return "skipped"
        key = _card_remote_key(card)
        if key and has_remote_key and has_remote_key(key):
            return "skipped"
        if pending_download:
            # Playwright 的下载事件属于页面。上次点击未确认时，迟到事件不能记到另一张瓦片。
            raise SyncError("未确认上一项的下载，已停止同步以防素材错配。请检查网页下载状态")
        # hover 自带滚动与可操作性检查。后台页可能降帧，避免额外滚动再等一遍稳定帧。
        card.hover(timeout=8000)
        button.wait_for_element_state("visible", timeout=2500)
        if not _download_ready(page, card, button):
            return "skipped"
        # 悬停可能重绘、换页或复用同一瓦片。即使封面已卸载也必须复核卡片及按钮。
        check_page(browser, page, url)
        source = page.evaluate("args => window.__flowSyncDownload.confirm(...args)", [card, button, rules])
        if not source:
            return "skipped"
        current_key = _source_key(*source)
        if key and current_key != key:
            return "skipped"
        if not key and current_key and has_remote_key and has_remote_key(current_key):
            return "skipped"
    except PlaywrightError:
        return "failed"
    try:
        with page.expect_download(timeout=DOWNLOAD_EVENT_TIMEOUT_MS) as event:
            _click_download(page, button)
            # 明确展开格式菜单时直接结束等待，不代选格式或再次点击。
            if page.evaluate("""() => Array.from(document.querySelectorAll('menu,[role="menu"],[role="listbox"]'))
                    .some(el => el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}))"""):
                raise PlaywrightError("下载需要选择格式")
    except _ClickAborted as exc:
        return exc.args[0]
    except PlaywrightError:
        return "unconfirmed"
    with TemporaryDirectory(dir=folder) as temp:
        try:
            path = save_download(event.value, Path(temp) / uuid4().hex, (*IMAGE_TYPES, ".mp4"))
            if not _matches_media_type(path):
                return "failed"
            digest = media_digest(path)
        except (PlaywrightError, OSError, ValueError):
            return "failed"
        check_page(browser, page, url)
        saved = accept(path, digest, remote_key=current_key) if current_key else accept(path, digest)
        if not saved:
            return "skipped"
        return "saved_videos" if path.suffix == ".mp4" else "saved_images"
