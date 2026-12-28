"""Local project store and single-worker generation queue."""
import base64
import json
import math
import os
import random
import re
import shutil
import threading
import time
from copy import deepcopy
from pathlib import Path, PureWindowsPath
from uuid import uuid4

from .browser_manager import BrowserConnectionError, BrowserManager, LoginRequiredError
from .config_loader import STUDIO_DELAYS
from .flow_driver import (FlowDriver, CircuitBreakerError, GenerationTimeoutError,
                          GenerationFailedError, DownloadFailedError, SelectorNotFoundError,
                          SubmittedTaskError)
from .models import TaskItem, TaskMode

DIRS = ("01_images", "02_videos", "03_selected")
STATE = "project_state.json"
IMAGES = ("image", "character")


def inside(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()) or path == root.resolve():
        raise ValueError("路径超出项目")
    return path


def reason(error):
    for kind, label in (
        (CircuitBreakerError, "验证或额度受限，请先在网页处理"),
        ((LoginRequiredError, BrowserConnectionError), "请打开 Flow 并完成登录"),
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
        self.root = manager._default_outputs_dir().resolve()
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.busy = False
        self.until = 0
        self.notice = ""
        self.name = ""
        self.data = dict(rows=[], order=[], pace="标准")

    def projects(self):
        return sorted(p.name for p in self.root.iterdir()
                      if p.resolve().parent == self.root and (p / STATE).is_file())

    @property
    def folder(self):
        return inside(self.root, self.name)

    def save(self):
        dest = inside(self.folder, STATE)
        tmp = inside(self.folder, STATE + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf8")
        tmp.replace(dest)

    def select(self, name, create):
        if (not re.fullmatch(r"[\w -]{1,60}", name) or name != name.strip()
                or PureWindowsPath(name).is_reserved()):
            raise ValueError("项目名请用文字、数字、空格、横线或下划线")
        folder = inside(self.root, name)
        if create:
            if folder.exists():
                raise ValueError("项目名已使用")
            folder.mkdir()
            data = dict(rows=[], order=[], pace="标准")
        else:
            if name not in self.projects():
                raise ValueError("找不到项目")
            data = json.loads(inside(folder, STATE).read_text(encoding="utf8"))
            for row in data["rows"]:
                if row["status"] == "running":
                    row["status"] = "pending"
                    row["error"] = "上次中断，请先核对网页结果"
        for sub in DIRS:
            inside(folder, sub).mkdir(exist_ok=True)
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
        n = 1 + sum(r["zone"] == zone for r in rows)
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
        with self.lock:
            op = cmd["op"]
            if op == "stop":
                self.stop.set()
                return
            if self.busy:
                raise ValueError("请先安全停止生成")
            if op in ("create", "select"):
                return self.select(cmd["name"], op == "create")
            if not self.name or cmd.get("project") != self.name:
                raise ValueError("请先新建或选择当前项目")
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
        if op == "add" and zone in (1, 2):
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
            if op == "edit":
                for field in ("name", "star", "tag", "prompt", "ratio", "refs", "mode"):
                    if field in cmd:
                        row[field] = cmd[field]
                if not row["local"] and not row["prompt"].strip():
                    raise ValueError("提示词不能为空")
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
        key = cmd.get("id")
        rows = [r for r in self.data["rows"] if r["zone"] == cmd["zone"] and not r["local"]
                and (r["id"] == key if key else r["status"] == ("failed" if cmd.get("failed") else "pending"))]
        if not rows:
            raise ValueError("没有符合条件的任务")
        if not self.manager._browser_lock.acquire(False):
            raise ValueError("浏览器正忙，请稍后再试")
        self.stop.clear()
        self.busy = True
        self.notice = ""
        self.worker = threading.Thread(target=self.run, args=(rows,), daemon=True)
        self.worker.start()

    def generate(self, row):
        refs = row["refs"]
        if (row["mode"] == "frames_to_video" and not 1 <= len(refs) <= 2
                or row["mode"] == "ingredients_to_video" and not refs
                or row["mode"] == "text_to_video" and refs):
            raise ValueError
        n = len(row["versions"]) + 1
        task = TaskItem(id=f"{row['id']}_v{n}_{uuid4().hex[:8]}", prompt=row["prompt"],
                        mode=row["mode"], aspect_ratio=row["ratio"] if row["zone"] == 2 else None,
                        reference_images=[str(self.media(f)) for f in refs], extra_options={"studio": True})
        m = self.manager
        finished = False
        try:
            with BrowserManager(m.settings, m.selectors, logger=m.logger) as browser:
                driver = FlowDriver(browser, m.settings, m.selectors, m.logger, interactive=False)
                result = driver.execute_task(task, inside(self.folder, DIRS[row["zone"]-1]), row["zone"] == 2)
                finished = True
            file = Path(result.output_video_path).relative_to(self.folder).as_posix()
            self.media(file)
            shot = Path(result.screenshot_path).relative_to(self.folder).as_posix() if result.screenshot_path else None
            return dict(file=file, shot=shot, prompt=row["prompt"], refs=refs, mode=row["mode"], ratio=row["ratio"])
        except Exception as exc:
            if finished:
                raise SubmittedTaskError("已生成，请检查本地文件") from exc
            raise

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
                        version = self.generate(row)
                    except Exception as exc:
                        halt = isinstance(exc, (CircuitBreakerError, LoginRequiredError, BrowserConnectionError))
                        retry = (not halt and attempt < retries and getattr(exc, "allow_auto_retry", True)
                                 and not isinstance(exc, (ValueError, FileNotFoundError)))
                        with self.lock:
                            row.update(status="failed", error=reason(exc))
                            self.save()
                        if halt:
                            self.notice = row["error"]
                            return
                        if retry:
                            continue
                    else:
                        with self.lock:
                            row["versions"].append(version)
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
            return dict(**deepcopy(self.data), name=self.name, projects=self.projects(), busy=self.busy,
                        stopping=self.busy and self.stop.is_set(), notice=self.notice,
                        wait=max(0, math.ceil(self.until-time.monotonic())))
