"""Local project store and single-worker generation queue."""
import base64
import hashlib
import json
import math
import os
import random
import re
import shutil
import stat
import threading
import time
from copy import deepcopy
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from .browser_manager import BrowserConnectionError, BrowserManager, LoginRequiredError
from .chrome_launcher import ProfileOwnershipError
from .config_loader import DEFAULT_FLOW_URL, PROJECT_ROOT, STUDIO_DELAYS
from .flow_sync import SyncError, media_digest
from .flow_driver import (FlowDriver, CircuitBreakerError, GenerationTimeoutError,
                          GenerationFailedError, DownloadFailedError, SelectorNotFoundError,
                          SubmittedTaskError)
from .models import StudioProject, TaskItem, TaskMode

DIRS = ("01_images", "02_videos", "03_selected")
STATE = "project_state.json"
IMAGES = ("image", "character")


def inside(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()) or path == root.resolve():
        raise ValueError("路径超出项目")
    return path


def _plain_directory(path):
    """lstat 不跟随符号链接。Windows 的 junction 等重解析点也不能作为标题存储目录。"""
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and (
        os.name != "nt" or not (info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    )


def reason(error):
    if isinstance(error, (BrowserConnectionError, SyncError)):
        return str(error)
    for kind, label in (
        (CircuitBreakerError, "验证或额度受限，请先在网页处理"),
        (LoginRequiredError, "请打开 Flow 并完成登录"),
        (GenerationTimeoutError, "提交后等待超时，请先到 Flow 网页核对，重试可能重复扣费"),
        (SelectorNotFoundError, "未找到页面控件或上传未完成，请检查页面适配"),
        (GenerationFailedError, "网页生成失败，请检查内容审核提示或修改提示词"),
        (DownloadFailedError, "已生成但下载失败，请到 Flow 网页手动下载，重试会重新生成"),
        (SubmittedTaskError, "提交结果未知，请先到 Flow 网页核对，重试可能重复扣费"),
        (FileNotFoundError, "素材文件缺失，请重新挂载"),
        (ValueError, "请检查提示词和挂图数量，首尾帧限一至两张"),
    ):
        if isinstance(error, kind):
            return label
    return "连接或生成异常，请检查网络和 Flow 页面"


class Studio:
    def __init__(self, manager):
        self.manager = manager
        # _default_outputs_dir 可能已经解析了相对路径，保留配置原路径以识别指回默认根的别名。
        self._configured_root = PROJECT_ROOT / manager.settings.paths.outputs_dir
        self.root = manager._default_outputs_dir().resolve()
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.busy = False
        self.syncing = False
        self.sync_progress = self.sync_result = None
        self._sync_id = 0
        self.until = 0
        self.notice = ""
        self._summaries = {}
        self._flow_titles = {}
        self.clear_selection()

    def clear_selection(self):
        with self.lock:
            if self.sync_progress is not None:
                self.stop.set()
            self.sync_progress = self.sync_result = None
            self.name = ""
            self.data = dict(rows=[], order=[], pace="标准", source="local")
            self.notice = ""

    def begin_media_sync(self):
        """由持有工作台与浏览器锁的调用方分配序号，切换项目或配置也不复用。"""
        self.stop.clear()
        self._sync_id += 1
        self.sync_result = None
        self.sync_progress = dict(id=self._sync_id, current=0, total=0, saved_images=0,
                                  saved_videos=0, skipped=0, failed=0, stopping=False)
        return self.sync_progress

    def binding(self, data=None, *, check_browser=False):
        try:
            project = StudioProject.model_validate(self.data if data is None else data)
        except ValueError:
            raise ValueError("Flow 项目绑定无效，请检查本地项目记录") from None
        if project.source == "flow":
            self.manager.require_profile(project.remote_profile)
            if check_browser:
                # 没有监听时仍可查看本地缓存。端口有监听但归属不明时拒绝操作。
                self.manager._checked_chrome(project.remote_profile)
        return project

    def project_list(self):
        items = []
        for folder in self.root.iterdir():
            if not folder.is_dir() or folder.resolve() != folder or not (folder / STATE).is_file():
                continue
            try:
                path = inside(folder, STATE)
                stat = path.stat()
                stamp = (stat.st_mtime_ns, stat.st_size)
                cached, item = self._summaries.get(folder.name, (None, None))
                if stamp != cached:
                    data = self._read_project(path)
                    project = self.binding(data)
                    item = dict(name=folder.name, **project.model_dump(),
                                images=sum(r["zone"] == 1 for r in data["rows"]),
                                videos=sum(r["zone"] == 2 for r in data["rows"]))
                    self._summaries[folder.name] = (stamp, item)
                if item["source"] == "local" or item["remote_profile"] == self.manager.active_profile:
                    items.append(item.copy())
            except (ValueError, OSError, TypeError, KeyError, ProfileOwnershipError):
                continue
        return sorted(items, key=lambda p: (p["title"] or p["name"]).casefold())

    def projects(self):
        return [item["name"] for item in self.project_list()]

    @property
    def folder(self):
        return inside(self.root, self.name)

    @staticmethod
    def _binding_key(profile, remote_id):
        return hashlib.sha256(f"{profile}\n{remote_id}".encode()).hexdigest()

    def _read_project(self, path):
        data = json.loads(path.read_text(encoding="utf8"))
        if "binding_sha256" in data:
            # 仅对新格式重建规范地址。旧记录仍须通过完整的 URL、ID 和配置校验。
            if data.get("source") != "flow" or "remote_url" in data or "remote_profile" in data:
                raise ValueError("Flow 项目绑定无效")
            key = data.pop("binding_sha256")
            profile, remote_id = self.manager.active_profile, data["remote_id"]
            if key != self._binding_key(profile, remote_id):
                raise ProfileOwnershipError()
            data.update(remote_profile=profile, remote_url=DEFAULT_FLOW_URL.rstrip("/") + "/project/" + remote_id)
            data.setdefault("title", self._flow_titles.get(key, "Flow 项目 " + remote_id[:8]))
        return data

    def _allows_flow_title(self, folder, remote_id):
        default = PROJECT_ROOT / "outputs"
        return (
            self._configured_root == self.root == default and folder.parent == default
            and re.fullmatch(rf"Flow-{re.escape(remote_id)}(?:-[0-9a-f]{{8}})?", folder.name) is not None
            and _plain_directory(default) and _plain_directory(folder)
            and self.root.resolve(strict=True) == default.resolve(strict=True) == default
        )

    def _write(self, name, data):
        requested = self.root / name
        folder = inside(self.root, name)
        project = None
        if data.get("source") == "flow":
            # 保留原项目名比对，防止解析后把同样合法的另一子目录当成本项目覆盖。
            if folder != requested:
                raise ValueError("项目记录路径无效")
            project = self.binding(data)
            key = self._binding_key(project.remote_profile, project.remote_id)
            data = {k: v for k, v in data.items() if k not in ("remote_url", "remote_profile", "title")}
            data["binding_sha256"] = key
        dest = inside(folder, STATE)
        if project is not None and dest != requested / STATE:
            raise ValueError("项目记录路径无效")
        tmp = inside(folder, STATE + "." + uuid4().hex + ".tmp")
        stream = tmp.open("x", encoding="utf8")
        try:
            with stream:
                if project is not None and self._allows_flow_title(requested, project.remote_id):
                    data["title"] = project.title
                json.dump(data, stream, ensure_ascii=False, indent=2)
            tmp.replace(dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        if project is not None:
            self._flow_titles[key] = project.title
        self._summaries.pop(folder.name, None)

    def save(self):
        self.binding()
        self._write(self.name, self.data)

    def merge_projects(self, projects):
        """同 Profile 内按远端 ID 合并。云端标题只用于展示，绝不参与路径拼接。"""
        with self.lock:
            known = {item["remote_id"]: item for item in self.project_list() if item["source"] == "flow"}
            added = 0
            for project in projects:
                binding = self.binding(project)
                if binding.source != "flow":
                    raise ValueError("无效的同步项目")
                existing = known.get(binding.remote_id)
                if existing:
                    if binding.title != existing["title"]:
                        folder = inside(self.root, existing["name"])
                        data = self._read_project(inside(folder, STATE))
                        if self.binding(data).remote_id != binding.remote_id:
                            raise ValueError("项目绑定已变更")
                        data["title"] = binding.title
                        self._write(existing["name"], data)
                        if self.name == folder.name:
                            self.data["title"] = binding.title
                        existing["title"] = binding.title
                    continue
                name = "Flow-" + binding.remote_id
                while (self.root / name).exists():
                    name = "Flow-" + binding.remote_id + "-" + uuid4().hex[:8]
                folder = inside(self.root, name)
                folder.mkdir()
                for sub in DIRS:
                    inside(folder, sub).mkdir()
                self._write(name, dict(rows=[], order=[], pace="标准", **binding.model_dump()))
                known[binding.remote_id] = dict(name=name, title=binding.title)
                added += 1
            return dict(added=added, found=len(projects))

    def media_receiver(self, *, stop_event=None):
        """索引仅属于本次选择。只信仍有任务行和本地文件的版本。"""
        with self.lock:
            selection = self.data
            versions = [v for row in selection["rows"] for v in row["versions"]]
        by_digest, by_key = {}, {}

        def valid(key):
            return isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key)

        def check_selection():
            if self.data is not selection:
                raise SyncError("项目已切换，已停止同步")
            self.binding()

        def exists(version):
            if not version or not any(v is version for r in selection["rows"] for v in r["versions"]):
                return False
            try:
                self.media(version["file"])
                return True
            except FileNotFoundError:
                return False

        for version in versions:
            if stop_event is not None and stop_event.is_set():
                break
            with self.lock:
                check_selection()
                try:
                    file = self.media(version["file"])
                except FileNotFoundError:
                    continue
            # 旧版本可能需要读取大文件，期间允许轮询和停止。
            try:
                by_digest[version.get("digest") or media_digest(file)] = version
            except FileNotFoundError:
                continue
            for key in [version.get("remote_key"), *version.get("remote_aliases", [])]:
                if valid(key):
                    by_key[key] = version

        def has_remote_key(key):
            with self.lock:
                check_selection()
                return exists(by_key.get(key))

        def accept(path, digest, *, remote_key=None):
            if remote_key is not None and not valid(remote_key):
                raise ValueError("素材指纹无效")
            with self.lock:
                check_selection()
                version = by_digest.get(digest)
                if exists(version):
                    if remote_key and not has_remote_key(remote_key):
                        before = version.copy()
                        if valid(version.get("remote_key")):
                            # 多张瓦片可能对应完全相同的文件，保留旧指纹。
                            version["remote_aliases"] = [*version.get("remote_aliases", []), remote_key]
                        else:
                            version["remote_key"] = remote_key
                        version["digest"] = digest
                        try:
                            self.save()
                        except Exception:
                            version.clear()
                            version.update(before)
                            raise
                        by_key[remote_key] = version
                    return False
                zone = 2 if path.suffix == ".mp4" else 1
                relative = f"{DIRS[zone-1]}/{uuid4().hex}{path.suffix}"
                dest = inside(self.folder, relative)
            version = dict(file=relative, shot=None, prompt="", digest=digest)
            if remote_key:
                version["remote_key"] = remote_key
            output = dest.open("xb")
            try:
                with output, path.open("rb") as source:
                    shutil.copyfileobj(source, output)
                with self.lock:
                    check_selection()
                    row = self.add(zone, "", "image" if zone == 1 else "text_to_video", "16:9")
                    row.update(local=True, status="done", source="flow", versions=[version])
                    try:
                        self.save()
                    except Exception:
                        selection["rows"].remove(row)
                        raise
                    by_digest[digest] = version
                    if remote_key:
                        by_key[remote_key] = version
                    return True
            except Exception:
                dest.unlink(missing_ok=True)
                raise

        accept.has_remote_key = has_remote_key
        return accept

    def select(self, name, create):
        if (not re.fullmatch(r"[\w -]{1,60}", name) or name != name.strip()
                or PureWindowsPath(name).is_reserved()):
            raise ValueError("项目名请用文字、数字、空格、横线或下划线")
        folder = inside(self.root, name)
        if create:
            if folder.exists():
                raise ValueError("项目名已使用")
            folder.mkdir()
            data = dict(rows=[], order=[], pace="标准", source="local")
        else:
            if not (folder / STATE).is_file() or folder.name != name or folder != self.root / name:
                raise ValueError("找不到项目")
            data = self._read_project(inside(folder, STATE))
            self.binding(data, check_browser=True)
            data.setdefault("source", "local")
            for row in data["rows"]:
                if row["status"] == "running":
                    row["status"] = "pending"
                    row["error"] = "上次中断，请先核对网页结果"
        for sub in DIRS:
            inside(folder, sub).mkdir(exist_ok=True)
        self.sync_progress = self.sync_result = None
        self.name, self.data, self.notice = name, data, ""
        self.save()

    def row(self, key):
        for row in self.data["rows"]:
            if row["id"] == key:
                return row
        raise ValueError("找不到任务")

    def media(self, relative):
        parts = Path(relative).parts
        if not parts or parts[0] not in DIRS[:2] or ".." in parts:
            raise ValueError("文件无效")
        path = inside(self.folder, relative)
        if path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".mp4"):
            raise ValueError("格式无效")
        if not path.is_file():
            raise FileNotFoundError
        return path

    def add(self, zone, prompt, mode, ratio):
        if mode not in [m.value for m in TaskMode if m.value != "custom"] or (mode in IMAGES) != (zone == 1):
            raise ValueError("生成方式无效")
        if ratio not in ("16:9", "9:16"):
            raise ValueError("画幅无效")
        rows = self.data["rows"]
        numbers = self.data.setdefault("last_id", {})
        n = 1 + max(numbers.get(str(zone), 0),
                    max((int(r["id"].split("_")[-1]) for r in rows if r["zone"] == zone), default=0))
        numbers[str(zone)] = n
        key = ("image" if zone == 1 else "shot") + f"_{n:03}"
        row = dict(id=key, zone=zone, name=key, tag="人物定妆" if mode == "character" else "其他",
                   star=False, prompt=prompt, mode=mode, ratio=ratio, refs=[], versions=[],
                   status="pending", error="", chosen=None, local=False)
        rows.append(row)
        return row

    def export(self):
        folder = inside(self.folder, DIRS[2])
        order = self.data["order"]
        if not order:
            raise ValueError("请先选片")
        sources = []
        for i, key in enumerate(order, 1):
            row = self.row(key)
            src = self.media(row["versions"][row["chosen"]]["file"])
            sources.append((src, inside(folder, f"{i:02}_{key}.mp4")))
        # Keep earlier exports intact when the user changes the order.
        old = [f for f in folder.iterdir() if re.fullmatch(r"\d+_shot_\d+\.mp4", f.name)]
        if old:
            archive = folder / ("历史_" + uuid4().hex[:8])
            archive.mkdir()
            for f in old:
                f.rename(archive / f.name)
        for src, dest in sources:
            shutil.copyfile(src, dest)
        return folder

    def command(self, cmd):
        if cmd["op"] in ("sync_projects", "sync_project_media", "open_project"):
            return self.manager.flow_action(cmd)
        with self.lock:
            op = cmd["op"]
            self.manager.require_profile(cmd.get("profile"), cmd.get("profile_revision"))
            if op == "stop_sync":
                sync_id = cmd.get("sync_id")
                if (type(sync_id) is not int or sync_id <= 0 or not self.syncing or self.sync_progress is None
                        or cmd.get("project") != self.name or sync_id != self._sync_id
                        or sync_id != self.sync_progress["id"]):
                    raise ValueError("当前项目没有对应的素材同步任务")
                self.stop.set()
                self.sync_progress["stopping"] = True
                return
            if op == "stop" and not self.syncing:
                self.stop.set()
                return
            if self.busy or self.syncing:
                raise ValueError("请先等待同步完成或安全停止生成")
            if op in ("create", "select"):
                return self.select(cmd["name"], op == "create")
            if not self.name or cmd.get("project") != self.name:
                raise ValueError("请先新建或选择当前项目")
            self.binding(check_browser=op in ("open", "export"))
            zone = cmd.get("zone", 1)
            if zone not in (1, 2, 3):
                raise ValueError("分区无效")
            if op == "open":
                return os.startfile(self.folder)
            if op == "export":
                return os.startfile(self.export())
            if op == "run":
                return self.start(cmd)
            before = deepcopy(self.data)
            try:
                self.change(op, zone, cmd)
                self.save()
            except Exception:
                self.data = before
                raise

    def change(self, op, zone, cmd):
        if op == "add_blank" and zone in (1, 2):
            self.add(zone, "", "image" if zone == 1 else "text_to_video", "16:9")
        elif op == "add" and zone in (1, 2):
            lines = [s.strip() for s in cmd["prompt"].splitlines() if s.strip()]
            if not lines:
                raise ValueError("请填写提示词")
            for line in lines:
                self.add(zone, line, cmd["mode"], cmd["ratio"])
        elif op == "import":
            raw = base64.b64decode(cmd["content"], validate=True)
            ext = next((e for sig, e in [(b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"),
                                         (b"RIFF", ".webp")] if raw.startswith(sig)), None)
            if not ext or ext == ".webp" and raw[8:12] != b"WEBP":
                raise ValueError("仅支持 PNG、JPEG 和 WebP")
            row = self.add(1, "", "image", "16:9")
            file = f"{DIRS[0]}/{uuid4().hex}{ext}"
            inside(self.folder, file).write_bytes(raw)
            row.update(name=Path(cmd["name"]).stem[:40], local=True, status="done",
                       versions=[dict(file=file, shot=None, prompt="")])
        elif op == "pace" and cmd["pace"] in STUDIO_DELAYS:
            self.data["pace"] = cmd["pace"]
        else:
            row = self.row(cmd["id"])
            key = row["id"]
            order = self.data["order"]
            if op == "delete":
                files = {v["file"] for v in row["versions"]}
                if any(files.intersection(r["refs"]) for r in self.data["rows"]):
                    raise ValueError("这项素材仍被镜头引用，请先解除挂载")
                if key in order:
                    order.remove(key)
                self.data["rows"].remove(row)
            elif op == "edit":
                for field in ("name", "star", "tag", "prompt", "ratio", "refs", "mode"):
                    if field in cmd:
                        row[field] = cmd[field]
                if not isinstance(row["prompt"], str) or not isinstance(row["name"], str):
                    raise ValueError("提示词或名称无效")
                if not isinstance(row["refs"], list) or (row["zone"] != 2 and row["refs"]):
                    raise ValueError("挂载素材无效")
                if row["ratio"] not in ("16:9", "9:16") or (TaskMode(row["mode"]).value in IMAGES) != (row["zone"] == 1) or row["mode"] == "custom":
                    raise ValueError("生成方式无效")
                for ref in row["refs"]:
                    if not any(r["zone"] == 1 and any(v["file"] == ref for v in r["versions"])
                               for r in self.data["rows"]):
                        raise ValueError("请从本项目选择素材")
            elif op == "choose" and row["zone"] == 2 and 0 <= cmd["index"] < len(row["versions"]):
                row["chosen"] = cmd["index"]
                if key not in order:
                    order.append(key)
            elif op == "move" and cmd["step"] in (-1, 1):
                i = order.index(key)
                j = i + cmd["step"]
                if 0 <= j < len(order):
                    order[i], order[j] = order[j], order[i]
            else:
                raise ValueError("操作无效")

    def start(self, cmd):
        self.binding()
        key = cmd.get("id")
        target = "failed" if cmd.get("failed") else "pending"
        rows = [r for r in self.data["rows"] if r["zone"] == cmd["zone"] and r["prompt"].strip()
                and (r["id"] == key if key else r["status"] == target
                     and (target != "pending" or not r["error"]))]
        if not rows:
            raise ValueError("没有可生成的任务，请先填写提示词")
        self.manager._reserve_browser()
        self.stop.clear()
        self.busy = True
        self.notice = ""
        try:
            self.worker = threading.Thread(target=self.run, args=(rows,), daemon=True)
            self.worker.start()
        except Exception:
            self.busy = False
            self.manager._browser_lock.release()
            raise

    def generate(self, row):
        project = self.binding()
        refs = row["refs"]
        if (row["mode"] == "frames_to_video" and not 1 <= len(refs) <= 2
                or row["mode"] == "ingredients_to_video" and not refs
                or row["mode"] == "text_to_video" and refs):
            raise ValueError
        n = len(row["versions"]) + 1
        task = TaskItem(id=f"{row['id']}_v{n}_{uuid4().hex[:8]}", prompt=row["prompt"],
                        mode=row["mode"], aspect_ratio=row["ratio"] if row["zone"] == 2 else None,
                        reference_images=[str(self.media(f)) for f in refs], extra_options={"studio": True},
                        remote_url=project.remote_url)
        m = self.manager
        finished = False
        try:
            m._ensure_profile_browser()
            profile = project.remote_profile or m.active_profile
            m.require_profile(profile)
            with BrowserManager(m.settings, m.selectors, logger=m.logger, profile_name=profile) as browser:
                driver = FlowDriver(browser, m.settings, m.selectors, m.logger, interactive=False)
                result = driver.execute_task(task, inside(self.folder, DIRS[row["zone"]-1]), True)
                finished = True
            return self._versions(row, result)
        except Exception as exc:
            if finished:
                raise SubmittedTaskError("已生成，请检查本地文件") from exc
            raise

    def _versions(self, row, result):
        versions = []
        shots = result.screenshot_paths or [result.screenshot_path]
        for index, path in enumerate(result.output_paths or [result.output_video_path]):
            file = Path(path).relative_to(self.folder).as_posix()
            self.media(file)
            shot = shots[index] if index < len(shots) else None
            if shot:
                shot = Path(shot).relative_to(self.folder).as_posix()
            versions.append(dict(file=file, shot=shot, prompt=row["prompt"], refs=row["refs"],
                                 mode=row["mode"], ratio=row["ratio"]))
        return versions

    def run(self, rows):
        first = True
        try:
            for row in rows:
                retries = self.manager.settings.queue.max_retries
                for attempt in range(retries + 1):
                    if not first:
                        delay = random.uniform(*STUDIO_DELAYS[self.data["pace"]])
                        self.until = time.monotonic() + delay
                        if self.stop.wait(delay):
                            return
                    first = False
                    if self.stop.is_set():
                        return
                    with self.lock:
                        row.update(status="running", error="", attempt=attempt+1)
                        self.save()
                    try:
                        versions = self.generate(row)
                    except Exception as exc:
                        halt = isinstance(exc, (CircuitBreakerError, LoginRequiredError, BrowserConnectionError, SyncError))
                        partial = getattr(exc, "partial_result", None)
                        retry = (not partial and not halt and attempt < retries and getattr(exc, "allow_auto_retry", True)
                                 and not isinstance(exc, (ValueError, FileNotFoundError)))
                        with self.lock:
                            row.update(status="failed", error=reason(exc))
                            if partial:
                                kept = self._versions(row, partial)
                                row["versions"].extend(kept)
                                row["error"] = f"已保留 {len(kept)} 个版本。{row['error']}"
                            self.save()
                        if halt:
                            self.notice = row["error"]
                            return
                        if retry:
                            continue
                    else:
                        with self.lock:
                            row["versions"].extend(versions if isinstance(versions, list) else [versions])
                            row.update(status="done", error="")
                            self.save()
                    break
        except Exception:
            self.notice = "保存进度失败，请检查项目目录及磁盘空间"
        finally:
            with self.lock:
                self.until = 0
                self.busy = False
                self.manager._browser_lock.release()

    def snapshot(self):
        with self.lock:
            self.binding()
            projects = self.project_list()
            return dict(**deepcopy(self.data), name=self.name, projects=[p["name"] for p in projects],
                        project_list=projects, busy=self.busy, syncing=self.syncing,
                        sync_progress=deepcopy(self.sync_progress), sync_result=deepcopy(self.sync_result),
                        stopping=self.busy and self.stop.is_set(), notice=self.notice,
                        wait=max(0, math.ceil(self.until-time.monotonic())))
